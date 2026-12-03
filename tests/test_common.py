"""Real local subprocess checks, with no provider CLIs or credentials."""

import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import (  # noqa: E402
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

    def assert_process_not_running(self, pid):
        """A killed orphan can briefly remain as a zombie on Linux/macOS."""
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            proc_stat = Path(f"/proc/{pid}/stat")
            try:
                # procfs can disappear between exists/open, or produce an empty
                # read while the task is exiting. Observe again on that case.
                if proc_stat.exists() and proc_stat.read_text().rpartition(") ")[2].startswith("Z"):
                    return
            except (FileNotFoundError, ProcessLookupError):
                return
            if not proc_stat.exists() and shutil.which("ps"):
                result = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
                if not result.stdout.strip() or result.stdout.strip().startswith("Z"):
                    return
            time.sleep(0.02)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.fail(f"child process {pid} survived completion")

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

    @unittest.skipUnless(os.name == "posix", "process-group lifecycle is POSIX-specific")
    def test_timeout_kills_child_holding_pipe_after_parent_exit(self):
        code = (
            "import subprocess,sys\n"
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'])\n"
            "print(p.pid,flush=True)\n"
        )
        result = self.run_stub(code, timeout=0.3)
        self.assertEqual(result.status, "timeout")
        self.assertLess(result.duration_seconds, 2)
        self.assert_process_not_running(int(result.stdout.strip()))

    @unittest.skipUnless(os.name == "posix", "process-group lifecycle is POSIX-specific")
    def test_success_also_reaps_background_child(self):
        code = (
            "import subprocess,sys\n"
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],"
            "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
            "print(p.pid,flush=True)\n"
        )
        result = self.run_stub(code, timeout=2)
        self.assertEqual(result.status, "ok")
        self.assert_process_not_running(int(result.stdout.strip()))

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

    def test_command_resolution_rejects_shell_string_and_preserves_launcher(self):
        link = self.root / "provider-launcher"
        link.symlink_to(sys.executable)
        self.assertEqual(resolve_command([str(link), "--flag"]), [str(link), "--flag"])
        for command in ["gemini --prompt", [], ["not-a-real-council-executable"], [sys.executable, "bad\0arg"], [None]]:
            with self.subTest(command=command), self.assertRaises(RouteError):
                resolve_command(command)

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


def json_dump(value):
    import json
    return json.dumps(value)


if __name__ == "__main__":
    unittest.main()
