"""One account per portfolio folder, one live portfolio per account on this PC.

Two full installs can run side by side, each with its own account and its
own folders. ``settings.yaml`` and ``portfolio.yaml`` are copied by hand at
every upgrade, so a mixed-up copy could trade one account twice, or write
one account's trades into the other's records. Both are refused before the
portfolio takes a lock or sends an order.

The account number itself is never written. The folder keeps a short hash
of it, and a live portfolio holds a Windows named mutex with that hash in
its name. Windows drops the mutex with the process, so a crash leaves
nothing to clean up.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

ACCOUNT_ID_FILENAME = "account_id"
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183


def account_id(account: str) -> str:
    """16 hex digits that stand for the account, "" when it is not known."""
    account = str(account or "").strip()
    return hashlib.sha256(account.encode("utf-8")).hexdigest()[:16] if account else ""


def folder_refusal(state_dir: str | os.PathLike, account: str) -> str:
    """Why ``account`` may not use this folder, or "". Writes nothing.

    An unknown account, a folder without the file, or a file that cannot
    be read refuses nothing: the start goes on as it did before this check.
    """
    mine = account_id(account)
    path = Path(state_dir) / ACCOUNT_ID_FILENAME
    try:
        saved = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except (OSError, UnicodeDecodeError):
        return ""
    if mine and saved and saved != mine:
        return (f"{path.parent} belongs to another account. Check settings.yaml and the "
                f"paths in portfolio.yaml; delete {path} only when this set really "
                "changed accounts")
    return ""


def keep_folder(state_dir: str | os.PathLike, account: str) -> None:
    """The first account that starts here keeps the folder.

    Called once a start is accepted. A refused start (a wrong login, or the
    other set's paths) must not mark a folder that is not its own.
    """
    mine = account_id(account)
    path = Path(state_dir) / ACCOUNT_ID_FILENAME
    try:
        if mine and not path.exists():
            path.write_text(mine + "\n", encoding="utf-8")
    except OSError:
        pass


class AccountClaim:
    """Held while a live portfolio trades the account."""

    def __init__(self) -> None:
        self._handle = None

    def take(self, account: str) -> str:
        """Why the account cannot be claimed, or "". Windows only, like SKCOM."""
        name = account_id(account)
        if not name or os.name != "nt" or self._handle:
            return ""
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateMutexW
        create.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        create.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        handle = create(None, False, f"Global\\tai-robot-portfolio-{name}")
        err = ctypes.get_last_error()
        if handle and err != _ERROR_ALREADY_EXISTS:
            self._handle = handle
            return ""
        if handle:
            _close(handle)
        elif err != _ERROR_ACCESS_DENIED:   # denied = held under another Windows user
            return ""
        return "another live portfolio on this PC already trades this account"

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            _close(handle)


def _close(handle) -> None:
    import ctypes
    from ctypes import wintypes

    close = ctypes.WinDLL("kernel32").CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close(handle)
