"""Use the user's macOS default Keychain from an isolated Antigravity home."""

from __future__ import annotations

import os
import pwd
import shlex
import stat
import sys
from pathlib import Path

from .common import RouteError, run_process


_LINK = Path("Library/Keychains/login.keychain-db")


def _default_keychain(home: Path) -> Path:
    result = run_process(
        ["/usr/bin/security", "default-keychain", "-d", "user"],
        cwd=home, env={"HOME": str(home), "PATH": os.defpath, "LC_ALL": "C"},
        timeout=5, max_output_bytes=8192,
    )
    try:
        if result.status != "ok":
            raise ValueError
        name, = shlex.split(result.stdout)
        path = Path(name)
        if not path.is_absolute():
            raise ValueError
        path = path.resolve(strict=True)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise RouteError("Cannot find this user's default macOS Keychain.") from None
    return path


def configure_keychain(home: Path, *, create: bool) -> None:
    """Set up or check the single Keychain link in a locked profile."""
    if sys.platform != "darwin":
        return
    link = home / _LINK
    created = False
    try:
        account_home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        expected = _default_keychain(account_home)
        if expected.is_relative_to(home):
            raise RouteError("The default macOS Keychain must be outside the Council profile.")
        for directory in (link.parent.parent, link.parent):
            if create:
                directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise RouteError("Antigravity Keychain directories must be private directories owned by this user.")
        if create and not os.path.lexists(link):
            link.symlink_to(expected)
            created = True
        if not link.is_symlink() or link.readlink() != expected:
            raise RouteError("The Antigravity Keychain link is missing or does not match this user's default Keychain.")
        if _default_keychain(home) != expected:
            raise RouteError("The Antigravity profile cannot find this user's default macOS Keychain.")
    except (KeyError, OSError, RuntimeError, RouteError) as error:
        if created and link.is_symlink() and link.readlink() == expected:
            link.unlink()
        detail = str(error) if isinstance(error, RouteError) else "Cannot access the Antigravity Keychain link."
        raise RouteError(f"{detail} Check the user's Keychain and run agy-profile refresh.") from None
