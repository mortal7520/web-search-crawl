"""Cross-platform path and remediation helpers."""

from __future__ import annotations

import ctypes
import functools
import os
import re
import shlex
import stat
import sys
import tempfile
from pathlib import Path

if sys.platform == "win32":
    from ctypes import wintypes


class PrivatePathError(RuntimeError):
    """Raised when a private write could be redirected through a symlink."""


def home_dir() -> Path:
    """Return the explicit HOME first, including on Windows.

    Windows' ``expanduser("~")`` ignores HOME and resolves USERPROFILE.  Agent
    Reach uses HOME as an isolation boundary in tests, containers and managed
    agent environments, so credential paths must honor it consistently.
    """
    explicit_home = os.environ.get("HOME")
    if explicit_home:
        return Path(os.path.abspath(explicit_home))

    expanded = os.path.expanduser("~")
    if expanded and expanded != "~":
        return Path(expanded)
    return Path.home()


_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)


def _is_reparse_redirect(st: os.stat_result) -> bool:
    """Detect POSIX symlinks as well as Windows NTFS symlinks, junctions, WSL links, and reparse points."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if sys.platform == "win32":
        if (getattr(st, "st_file_attributes", 0) or 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
        tag = getattr(st, "st_reparse_tag", 0) or 0
        if tag in (_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT):
            return True
    return False


if sys.platform == "win32":
    @functools.lru_cache(maxsize=1)
    def _win32_security_api():
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        kernel32.GetCurrentProcess.argtypes = ()
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel32.LocalFree.restype = ctypes.c_void_p

        advapi32.OpenProcessToken.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        )
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        )
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        advapi32.GetSecurityDescriptorDacl.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.BOOL),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.BOOL),
        )
        advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
        advapi32.SetNamedSecurityInfoW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
        advapi32.GetNamedSecurityInfoW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        )
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
        return kernel32, advapi32

    @functools.lru_cache(maxsize=1)
    def _current_windows_user_sid() -> str:
        kernel32, advapi32 = _win32_security_api()
        token = wintypes.HANDLE()
        TOKEN_QUERY = 0x0008
        TokenUser = 1
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
            if needed.value <= 0:
                raise OSError(ctypes.get_last_error(), "GetTokenInformation sizing failed")
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(token, TokenUser, buf, needed.value, ctypes.byref(needed)):
                raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
            user_sid_ptr = ctypes.c_void_p.from_buffer(buf).value
            if not user_sid_ptr:
                raise OSError("Missing user SID pointer")
            sid_str_ptr = ctypes.c_void_p()
            if not advapi32.ConvertSidToStringSidW(user_sid_ptr, ctypes.byref(sid_str_ptr)):
                raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
            try:
                return ctypes.wstring_at(sid_str_ptr.value)
            finally:
                if sid_str_ptr.value:
                    kernel32.LocalFree(sid_str_ptr.value)
        finally:
            kernel32.CloseHandle(token)

    def _restrict_windows_acl(path: Path, *, is_dir: bool) -> bool:
        """Apply a protected owner-only NTFS DACL (no inherited broad ACEs)."""
        kernel32, advapi32 = _win32_security_api()
        try:
            sid = _current_windows_user_sid()
        except OSError:
            return False
        sddl = f"D:P(A;OICI;FA;;;{sid})" if is_dir else f"D:P(A;;FA;;;{sid})"
        sd = ctypes.c_void_p()
        SDDL_REVISION_1 = 1
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd), None
        ):
            return False
        try:
            present = wintypes.BOOL(0)
            defaulted = wintypes.BOOL(0)
            dacl = ctypes.c_void_p()
            if not advapi32.GetSecurityDescriptorDacl(
                sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
            ):
                return False
            SE_FILE_OBJECT = 1
            DACL_SECURITY_INFORMATION = 0x00000004
            PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
            rc = advapi32.SetNamedSecurityInfoW(
                str(path),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                dacl,
                None,
            )
            return rc == 0
        finally:
            if sd.value:
                kernel32.LocalFree(sd.value)

    def is_windows_owner_only(path: str | Path) -> bool:
        """Return True iff the file/dir has a protected NTFS DACL allowing only the current user."""
        kernel32, advapi32 = _win32_security_api()
        sid = _current_windows_user_sid()
        sd = ctypes.c_void_p()
        SE_FILE_OBJECT = 1
        DACL_SECURITY_INFORMATION = 0x00000004
        SDDL_REVISION_1 = 1
        rc = advapi32.GetNamedSecurityInfoW(
            str(path),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            None,
            None,
            None,
            None,
            ctypes.byref(sd),
        )
        if rc != 0 or not sd.value:
            return False
        sddl_ptr = ctypes.c_void_p()
        try:
            if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                sd.value,
                SDDL_REVISION_1,
                DACL_SECURITY_INFORMATION,
                ctypes.byref(sddl_ptr),
                None,
            ):
                return False
            sddl = ctypes.wstring_at(sddl_ptr.value)
        finally:
            if sddl_ptr.value:
                kernel32.LocalFree(sddl_ptr.value)
            kernel32.LocalFree(sd.value)

        if not sddl.startswith("D:"):
            return False
        first_paren = sddl.find("(")
        header = sddl[2:first_paren] if first_paren != -1 else sddl[2:]
        if "P" not in header:
            return False
        aces = re.findall(r"\(([^()]+)\)", sddl)
        if not aces:
            return False
        for ace in aces:
            parts = ace.split(";")
            if len(parts) != 6 or parts[0] != "A":
                return False
            if parts[5].upper() != sid.upper():
                return False
        return True
else:
    def _restrict_windows_acl(path: Path, *, is_dir: bool) -> bool:
        return True

    def is_windows_owner_only(path: str | Path) -> bool:
        return False


def ensure_no_symlink_path(path: str | Path, label: str = "路径") -> Path:
    """Reject any existing symlink or Windows NTFS junction component without resolving."""
    target = Path(path)
    absolute = Path(os.path.abspath(os.fspath(target)))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            continue
        if _is_reparse_redirect(st):
            raise PrivatePathError(f"{label}不能经过符号链接或目录联接：{current}")
    return target


def make_private_dir(path: str | Path) -> Path:
    """Create a directory restricted to the current user where supported."""
    target = ensure_no_symlink_path(path, "私密目录")
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_no_symlink_path(target, "私密目录")
    if sys.platform != "win32":
        flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        dir_fd = os.open(target, flags)
        try:
            ensure_no_symlink_path(target, "私密目录")
            if hasattr(os, "fchmod"):
                os.fchmod(dir_fd, 0o700)
        finally:
            os.close(dir_fd)
    else:
        if not _restrict_windows_acl(target, is_dir=True) or not is_windows_owner_only(target):
            raise PrivatePathError(f"无法将私密目录权限收紧为仅当前用户：{target}")
    return target


def atomic_write_private_text(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
) -> Path:
    """Atomically replace a private text file without following symlinks.

    The parent is owner-only, the temporary file is created beside the target
    with mode ``0o600`` (or protected owner-only NTFS DACL on Windows), and both
    the parent and target are checked before the final rename. ``os.replace``
    replaces a late target symlink itself rather than following it into another file.
    """
    target = Path(path)
    parent = target.parent
    ensure_no_symlink_path(parent, "父目录")
    make_private_dir(parent)
    ensure_no_symlink_path(parent, "父目录")
    ensure_no_symlink_path(target, "目标文件")

    fd, tmp_name = tempfile.mkstemp(
        dir=str(parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        handle = os.fdopen(fd, "w", encoding=encoding, newline="\n")
        fd = -1
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if sys.platform == "win32":
            if not _restrict_windows_acl(tmp_path, is_dir=False):
                raise PrivatePathError(f"无法将临时私密文件权限收紧为仅当前用户：{tmp_path}")

        ensure_no_symlink_path(parent, "父目录")
        ensure_no_symlink_path(target, "目标文件")
        for attempt in range(10):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if sys.platform != "win32" or attempt == 9:
                    raise
                import time as _time
                _time.sleep(0.025 * (attempt + 1))
        if sys.platform == "win32":
            if not _restrict_windows_acl(target, is_dir=False) or not is_windows_owner_only(target):
                raise PrivatePathError(f"无法验证私密文件仅限当前用户访问：{target}")

        if os.name != "nt" and hasattr(os, "O_DIRECTORY"):
            try:
                dir_fd = os.open(
                    parent,
                    os.O_RDONLY
                    | os.O_DIRECTORY
                    | getattr(os, "O_NOFOLLOW", 0),
                )
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def read_small_text_no_follow(
    path: str | Path,
    *,
    max_bytes: int,
    encoding: str = "utf-8",
) -> str | None:
    """Read a bounded regular file while refusing every symlink component."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")

    target = ensure_no_symlink_path(path, "读取路径")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return None

    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise PrivatePathError(f"读取目标不是常规文件：{target}")
        if file_stat.st_size > max_bytes:
            raise PrivatePathError(f"读取目标超过大小上限：{target}")

        chunks = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        if len(payload) > max_bytes:
            raise PrivatePathError(f"读取目标超过大小上限：{target}")
        ensure_no_symlink_path(target, "读取路径")
    finally:
        os.close(fd)
    if encoding.lower() in ("utf-8", "utf8") and payload.startswith(b"\xef\xbb\xbf"):
        return payload.decode("utf-8-sig")
    return payload.decode(encoding)


def get_ytdlp_config_dir() -> Path:
    """Return yt-dlp's first user config directory.

    yt-dlp checks ``$XDG_CONFIG_HOME/yt-dlp`` first on every supported
    platform, falling back to ``~/.config/yt-dlp`` when the variable is not
    set. Writing anywhere else can make Agent Reach and Doctor agree with each
    other while the real yt-dlp process silently ignores the setting.
    """

    xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
    config_home = Path(xdg_config_home) if xdg_config_home else Path.home() / ".config"
    return config_home / "yt-dlp"


def get_ytdlp_config_path() -> Path:
    """Return the yt-dlp user config file path for this OS."""

    return get_ytdlp_config_dir() / "config"


def render_ytdlp_fix_command() -> str:
    """Return an OS-appropriate command to enable Node.js as yt-dlp JS runtime."""

    config_path = get_ytdlp_config_path()
    if sys.platform == "win32":
        escaped = str(config_path).replace("'", "''")
        return (
            f"$cfg = '{escaped}'\n"
            "New-Item -ItemType Directory -Force -Path (Split-Path $cfg) | Out-Null\n"
            "if (-not (Test-Path $cfg) -or -not (Select-String -Path $cfg -Pattern '--js-runtimes' -Quiet)) {\n"
            "  Add-Content -Path $cfg -Value '--js-runtimes node'\n"
            "}"
        )
    config_dir = shlex.quote(str(config_path.parent))
    config_file = shlex.quote(str(config_path))
    return (
        f"mkdir -p {config_dir} && "
        "{ "
        f"grep -qxF -- '--js-runtimes node' {config_file} 2>/dev/null || "
        f"printf '%s\\n' '--js-runtimes node' >> {config_file}; "
        "}"
    )
