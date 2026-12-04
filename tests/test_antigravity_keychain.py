"""Check Keychain lookup and the managed profile link with local fixtures."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from council_runtime import antigravity_keychain as keychain
from council_runtime.common import ProcessResult, RouteError


class DefaultKeychainLookupTests(unittest.TestCase):
    def test_reads_only_the_default_keychain_path_for_the_selected_home(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="council-keychain-lookup-"))
        home = Path(temporary).resolve()
        database = home / "Keychain with spaces.keychain-db"
        database.touch()
        with patch.object(keychain, "run_process", return_value=ProcessResult(
                f'    "{database}"\n', "", 0, "ok", 0)) as process:
            self.assertEqual(keychain._default_keychain(home), database)
        self.assertEqual(process.call_args.args[0], ["/usr/bin/security", "default-keychain", "-d", "user"])
        self.assertEqual(process.call_args.kwargs["env"]["HOME"], str(home))
        self.assertEqual(process.call_args.kwargs["cwd"], home)
        self.assertGreater(process.call_args.kwargs["timeout"], 0)

    def test_rejects_missing_relative_and_nonfile_paths(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="council-keychain-lookup-"))
        home = Path(temporary).resolve()
        for output, status in ((str(home), "ok"), ("relative.keychain-db", "ok"), ("", "process_error")):
            with self.subTest(status=status, output_present=bool(output)):
                with patch.object(keychain, "run_process", return_value=ProcessResult(output, "", 1, status, 0)):
                    with self.assertRaisesRegex(RouteError, "default macOS Keychain"):
                        keychain._default_keychain(home)


class AntigravityKeychainTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="council-keychain-test-"))
        self.root = Path(temporary).resolve()
        self.profile = self.root / "profile"
        self.profile.mkdir(mode=0o700)
        self.system_keychain = self.root / "Existing Keychain.keychain-db"
        self.system_keychain.write_bytes(b"fixture data")
        self.system_keychain.chmod(0o644)
        self.link = self.profile / "Library" / "Keychains" / "login.keychain-db"
        self.enterContext(patch.object(keychain.sys, "platform", "darwin"))
        self.lookup = self.enterContext(patch.object(keychain, "_default_keychain", side_effect=self.lookup_keychain))

    def lookup_keychain(self, home):
        if home == self.profile:
            return self.link.resolve(strict=True)
        return self.system_keychain

    def test_creates_one_link_and_accepts_it_on_later_calls(self):
        keychain.configure_keychain(self.profile, create=True)
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(self.link.readlink(), self.system_keychain)
        saved_link = self.link.lstat()
        keychain.configure_keychain(self.profile, create=True)
        keychain.configure_keychain(self.profile, create=False)
        self.assertEqual(self.link.lstat().st_ino, saved_link.st_ino)
        self.assertEqual(list(self.link.parent.iterdir()), [self.link])
        for directory in (self.link.parent, self.link.parent.parent):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.system_keychain.read_bytes(), b"fixture data")
        self.assertEqual(self.system_keychain.stat().st_mode & 0o777, 0o644)
        self.assertGreaterEqual(sum(call.args == (self.profile,) for call in self.lookup.call_args_list), 3)

    def test_check_leaves_a_profile_with_no_link_unchanged(self):
        with self.assertRaises(RouteError):
            keychain.configure_keychain(self.profile, create=False)
        self.assertEqual(list(self.profile.iterdir()), [])

    def test_preserves_an_existing_file_or_a_link_to_another_keychain(self):
        self.link.parent.parent.mkdir(mode=0o700)
        self.link.parent.mkdir(mode=0o700)
        self.link.write_text("fixture file")
        with self.assertRaises(RouteError):
            keychain.configure_keychain(self.profile, create=True)
        self.assertEqual(self.link.read_text(), "fixture file")
        self.link.unlink()
        other = self.root / "other.keychain-db"
        other.write_text("other fixture")
        self.link.symlink_to(other)
        with self.assertRaises(RouteError):
            keychain.configure_keychain(self.profile, create=True)
        self.assertEqual(self.link.readlink(), other)

    def test_rejects_unsafe_profile_directories(self):
        library = self.link.parent.parent
        library.mkdir(mode=0o755)
        library.chmod(0o755)
        with self.assertRaises(RouteError):
            keychain.configure_keychain(self.profile, create=True)
        self.assertFalse(self.link.parent.exists())
        library.rmdir()
        library.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(RouteError):
            keychain.configure_keychain(self.profile, create=True)
        self.assertEqual(library.readlink(), self.root)

    def test_failed_isolated_lookup_removes_the_new_link(self):
        def lookup(home):
            if home == self.profile:
                raise RouteError("Fixture lookup error.")
            return self.system_keychain

        self.lookup.side_effect = lookup
        with self.assertRaises(RouteError):
            keychain.configure_keychain(self.profile, create=True)
        self.assertFalse(self.link.is_symlink())
        self.assertEqual(self.system_keychain.read_bytes(), b"fixture data")

    def test_non_darwin_does_not_read_or_change_keychains(self):
        with patch.object(keychain.sys, "platform", "linux"):
            keychain.configure_keychain(self.profile, create=True)
            keychain.configure_keychain(self.profile, create=False)
        self.lookup.assert_not_called()
        self.assertEqual(list(self.profile.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
