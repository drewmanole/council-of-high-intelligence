"""Real local subprocess checks, with no provider CLIs or credentials."""

import errno
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import (  # noqa: E402
    CollectionCancelled,
    RouteError,
    clean_environment,
    redact,
    resolve_command,
    run_process,
    verify_version,
    write_private,
)


class CommonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = clean_environment(self.root / "state", [sys.executable])

    def tearDown(self):
        self.temp.cleanup()

    def run_stub(self, code, **kwargs):
        return run_process([sys.executable, "-c", code], cwd=self.root, env=self.env, **kwargs)

    def run_with_background_child(self, *, sleep_with_output, timeout):
        fifo = self.root / "child-lifetime"
        os.mkfifo(fifo)
        ready = self.root / "child-ready"
        child = (
            "import os,pathlib,time\n"
            f"fd=os.open({str(fifo)!r},os.O_WRONLY)\n"
            "os.write(fd,b'R')\n"
            f"pathlib.Path({str(ready)!r}).touch()\n"
            "time.sleep(20)\n"
        )
        streams = "" if sleep_with_output else (
            ",stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL"
        )
        parent = (
            "import pathlib,subprocess,sys,time\n"
            f"p=subprocess.Popen([sys.executable,'-c',{child!r}]{streams})\n"
            f"while not pathlib.Path({str(ready)!r}).exists(): time.sleep(0.01)\n"
            "print(p.pid,flush=True)\n"
        )
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        try:
            result = self.run_stub(parent, timeout=timeout)
            pid = int(result.stdout.strip())
            self.assertEqual(os.read(fd, 1), b"R")
            for _ in range(30):
                try:
                    self.assertEqual(os.read(fd, 1), b"")
                    return result
                except BlockingIOError:
                    time.sleep(0.02)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.fail(f"Child process {pid} survived completion")
        finally:
            os.close(fd)

    def test_large_stdin_and_both_output_pipes_make_progress(self):
        # The child fills both output pipes before consuming an input larger
        # than the pipe buffer. Sequential write-then-read implementations hang.
        code = (
            "import os,sys\n"
            "os.write(1,b'O'*262144)\n"
            "os.write(2,b'E'*262144)\n"
            "data=sys.stdin.buffer.read()\n"
            "print('\\nINPUT_BYTES='+str(len(data)),flush=True)\n"
        )
        prompt = "x" * 1048576
        result = self.run_stub(code, prompt=prompt, timeout=3, max_output_bytes=1048576)
        self.assertEqual(result.status, "ok", result)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("INPUT_BYTES=1048576", result.stdout)
        self.assertEqual(result.stdout.count("O"), 262144)
        self.assertEqual(result.stderr, "E" * 262144)

    def test_antigravity_prompt_is_one_utf8_record(self):
        prompt = "Review the café.\nDo not run commands.\n"
        result = self.run_stub("import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
                               prompt=prompt, stdin_format="antigravity_ndjson", timeout=2)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.stdout.count("\n"), 1)
        self.assertIn("café", result.stdout)
        self.assertEqual(json.loads(result.stdout), {"event": "user", "message": {"content": prompt}})

    @unittest.skipUnless(os.name == "posix", "process-group lifecycle is POSIX-specific")
    def test_timeout_kills_child_holding_pipe_after_parent_exit(self):
        result = self.run_with_background_child(sleep_with_output=True, timeout=0.5)
        self.assertEqual(result.status, "timeout")
        self.assertLess(result.duration_seconds, 2)

    @unittest.skipUnless(os.name == "posix", "process-group lifecycle is POSIX-specific")
    def test_success_also_reaps_background_child(self):
        result = self.run_with_background_child(sleep_with_output=False, timeout=2)
        self.assertEqual(result.status, "ok")

    def test_group_signal_again_after_permission_error_kills_background_child(self):
        kill_group = os.killpg
        attempts = []

        def signal_group(pid, signum):
            attempts.append(pid)
            if len(attempts) == 1:
                raise PermissionError(errno.EPERM, "Permission denied")
            kill_group(pid, signum)

        with patch("council_runtime.common.os.killpg", side_effect=signal_group):
            result = self.run_with_background_child(sleep_with_output=False, timeout=2)
        self.assertEqual(result.status, "ok")
        self.assertIsNone(result.cleanup_error)
        self.assertEqual(len(attempts), 2)

    def test_cleanup_error_keeps_primary_status_and_closes_streams(self):
        cases = (
            ("timeout", "import time; print('ready', flush=True); time.sleep(10)", 0.15, 100),
            ("output_limit", "import os; os.write(1,b'ready'); os.write(2,b'other')", 2, 5),
        )
        popen = subprocess.Popen
        processes = []

        def start(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch("council_runtime.common.subprocess.Popen", side_effect=start), patch(
            "council_runtime.common.os.killpg", side_effect=PermissionError(errno.EPERM, "Permission denied"),
        ):
            for status, code, timeout, limit in cases:
                with self.subTest(status=status):
                    result = self.run_stub(code, timeout=timeout, max_output_bytes=limit)
                    self.assertEqual(result.status, status)
                    self.assertIn("process group", result.cleanup_error)
                    self.assertLess(result.duration_seconds, 1.5)
                    self.assertIsNotNone(result.exit_code)
                    process = processes[-1]
                    for stream in (process.stdin, process.stdout, process.stderr):
                        self.assertTrue(stream.closed)

    def test_output_limit_is_combined_and_stops_process(self):
        code = "import os\nwhile True:\n os.write(1,b'A'*4096)\n os.write(2,b'B'*4096)\n"
        result = self.run_stub(code, timeout=2, max_output_bytes=12000)
        self.assertEqual(result.status, "output_limit")
        self.assertEqual(len(result.stdout.encode()) + len(result.stderr.encode()), 12000)
        self.assertLess(result.duration_seconds, 2)

    def test_nonzero_error_is_retained_and_never_retried(self):
        counter = self.root / "calls"
        code = (
            "import pathlib,sys\n"
            f"p=pathlib.Path({str(counter)!r})\n"
            "p.write_text(p.read_text()+'call\\n' if p.exists() else 'call\\n')\n"
            "print('partial response')\nprint('provider failure',file=sys.stderr)\nsys.exit(7)\n"
        )
        result = self.run_stub(code, timeout=2)
        self.assertEqual(result.status, "process_error")
        self.assertEqual(result.exit_code, 7)
        self.assertEqual(result.stdout, "partial response\n")
        self.assertEqual(result.stderr, "provider failure\n")
        self.assertEqual(counter.read_text(), "call\n")

    def test_closed_stdin_does_not_hang(self):
        result = self.run_stub("print('done',flush=True)", prompt="p" * 1048576, timeout=2)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.stdout.strip(), "done")

    def test_argv_is_not_interpreted_by_shell(self):
        literal = "$(touch injected-marker); echo unexpected"
        result = run_process(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", literal],
            cwd=self.root, env=self.env, timeout=2,
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.stdout.strip(), literal)
        self.assertFalse((self.root / "injected-marker").exists())

    def test_environment_discards_host_startup_hooks_and_unselected_auth(self):
        hostile = {
            "HOME": "/hostile-home", "PATH": "/hostile-bin", "HTTP_PROXY": "http://hostile.invalid",
            "HTTPS_PROXY": "http://hostile.invalid", "ALL_PROXY": "socks://hostile.invalid", "NO_PROXY": "*",
            "NODE_OPTIONS": "--require /hostile.js", "BUN_OPTIONS": "--preload /hostile.js",
            "PYTHONPATH": "/hostile-python", "BASH_ENV": "/hostile-bash", "ENV": "/hostile-shell",
            "OPENAI_API_KEY": "dummy-openai", "GEMINI_API_KEY": "dummy-gemini", "GOOGLE_API_KEY": "dummy-google",
            "VENICE_API_KEY": "dummy-venice", "OPENCODE_CONFIG": "/hostile.json",
            "GEMINI_CLI_SYSTEM_SETTINGS_PATH": "/hostile-settings.json", "GOOGLE_APPLICATION_CREDENTIALS": "/hostile-auth",
        }
        with patch.dict(os.environ, hostile):
            env = clean_environment(self.root / "isolated", [sys.executable])
        for name in hostile:
            if name not in {"HOME", "PATH"}:
                self.assertNotIn(name, env)
        self.assertNotIn("hostile", json_dump(env))
        self.assertEqual(Path(env["HOME"]), self.root / "isolated" / "home")
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(Path(sys.executable).parent))
        for key in ["HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"]:
            self.assertEqual(stat.S_IMODE(Path(env[key]).stat().st_mode), 0o700)

    def test_version_pin_accepts_only_single_exact_stable_version(self):
        accepted = [[sys.executable, "-c", "print('1.2.3')"], [sys.executable, "-c", "print('opencode v1.2.3')"]]
        for command in accepted:
            self.assertEqual(verify_version(command, "1.2.3", self.root, self.env), "1.2.3")
        rejected = [
            "print('1.2.4')", "print('1.2.3-beta.1')", "print('1.2.3+patched')",
            "print('1.2.3\\n2.0.0')", "import sys; print('1.2.3'); sys.exit(1)", "print('unknown')",
        ]
        for code in rejected:
            with self.subTest(code=code), self.assertRaises(RouteError):
                verify_version([sys.executable, "-c", code], "1.2.3", self.root, self.env)
        marker = self.root / "should-not-exist"
        for version in ["latest", "^1.2.3", "1.2", "1.2.3-beta"]:
            with self.subTest(version=version), self.assertRaises(RouteError):
                verify_version([sys.executable, "-c", f"open({str(marker)!r},'w').close()"], version, self.root, self.env)
        self.assertFalse(marker.exists())

    def test_cancellation_stops_a_running_version_check(self):
        marker = self.root / "version-check-started"
        cancelled = threading.Event()
        command = [sys.executable, "-c", (
            "import pathlib,time\n"
            f"pathlib.Path({str(marker)!r}).touch()\n"
            "time.sleep(6)\n"
            "print('1.2.3')\n"
        )]

        def stop_after_start():
            deadline = time.monotonic() + 3
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            cancelled.set()

        requester = threading.Thread(target=stop_after_start)
        requester.start()
        started = time.monotonic()
        try:
            with self.assertRaises(CollectionCancelled):
                verify_version(command, "1.2.3", self.root, self.env, cancel_event=cancelled)
        finally:
            requester.join(timeout=4)
        self.assertTrue(marker.is_file())
        self.assertLess(time.monotonic() - started, 4)

    def test_command_resolution_rejects_shell_string_and_preserves_launcher(self):
        link = self.root / "provider-launcher"
        link.symlink_to(sys.executable)
        self.assertEqual(resolve_command([str(link), "--flag"]), [str(link), "--flag"])
        for command in ["gemini --prompt", [], ["not-a-real-council-executable"], [sys.executable, "bad\0arg"], [None]]:
            with self.subTest(command=command), self.assertRaises(RouteError):
                resolve_command(command)

    def test_node_launcher_uses_the_selected_node_outside_clean_path(self):
        launcher_dir = self.root / "launchers"
        launcher_dir.mkdir()
        launcher = launcher_dir / "gemini"
        launcher.write_text("#!/usr/bin/env node\nprint('fixture')\n")
        launcher.chmod(0o700)
        node_dir = self.root / "node manager" / "bin"
        node_dir.mkdir(parents=True)
        node = node_dir / "node"
        node.symlink_to(sys.executable)
        other = self.root / "unrelated bin"
        with patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, (node_dir, launcher_dir, other)))}):
            command = resolve_command(["gemini"], node_launcher=True)
            env = clean_environment(self.root / "node-state", command)
        self.assertEqual(command, [str(node), str(launcher)])
        self.assertNotIn(str(other), env["PATH"].split(os.pathsep))
        result = run_process(command, cwd=self.root, env=env, timeout=2)
        self.assertEqual(result.status, "ok", result)
        self.assertEqual(result.stdout, "fixture\n")

    def test_private_artifacts_and_recursive_secret_redaction(self):
        path = self.root / "private" / "request.json"
        write_private(path, "one")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        write_private(path, "two")
        self.assertEqual(path.read_text(), "two")
        secret = "not-a-real-token-12345"
        value = {"stderr": f"provider echoed {secret}", "nested": [{"body": secret}], "number": 3}
        self.assertEqual(redact(value, [secret]), {
            "stderr": "provider echoed [REDACTED]", "nested": [{"body": "[REDACTED]"}], "number": 3,
        })
        self.assertEqual(value["nested"][0]["body"], secret)

    def test_private_write_is_atomic_when_encoding_or_replace_fails(self):
        path = self.root / "request.json"
        write_private(path, "previous")
        with self.assertRaises(UnicodeEncodeError):
            write_private(path, "\ud800")
        self.assertEqual(path.read_text(), "previous")
        with patch("council_runtime.common.os.replace", side_effect=OSError), self.assertRaises(OSError):
            write_private(path, "new")
        self.assertEqual(path.read_text(), "previous")
        self.assertEqual(list(self.root.glob(".request.json.*")), [])


def json_dump(value):
    import json
    return json.dumps(value)


if __name__ == "__main__":
    unittest.main()
