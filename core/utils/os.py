from __future__ import annotations

import asyncio
import logging
import ntpath
import os
import pickle
import platform
import psutil
import stat
import sys

from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Generator

if sys.platform == 'win32':
    import ctypes
    import pywintypes
    import warnings
    import win32api
    import win32console
    import winreg

    # pywinauto 0.6.9 docstrings carry invalid escape sequences (SyntaxWarning from Python 3.12 on)
    warnings.filterwarnings('ignore', category=SyntaxWarning, module=r'pywinauto(\.|$)')

    from pywinauto.win32defines import SEE_MASK_NOCLOSEPROCESS, SW_HIDE

    class SHELLEXECUTEINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("fMask", ctypes.c_ulong),
            ("hwnd", ctypes.c_void_p),
            ("lpVerb", ctypes.c_wchar_p),
            ("lpFile", ctypes.c_wchar_p),
            ("lpParameters", ctypes.c_wchar_p),
            ("lpDirectory", ctypes.c_wchar_p),
            ("nShow", ctypes.c_int),
            ("hInstApp", ctypes.c_void_p),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", ctypes.c_wchar_p),
            ("hkeyClass", ctypes.c_void_p),
            ("dwHotKey", ctypes.c_ulong),
            ("hIcon", ctypes.c_void_p),
            ("hProcess", ctypes.c_void_p),
        ]


__all__ = [
    "find_process",
    "find_process_async",
    "get_windows_version",
    "get_drive_space",
    "disk_root",
    "drive_label",
    "disk_usage",
    "list_all_files",
    "make_unix_filename",
    "safe_rmtree",
    "is_junction",
    "terminate_process",
    "quick_edit_mode",
    "create_secret_dir",
    "set_password",
    "get_password",
    "delete_password",
    "resolve_within",
    "sanitize_filename",
    "get_win32_error_message",
    "CloudRotatingFileHandler",
    "run_elevated",
    "is_uac_enabled",
    "start_elevated"
]

logger = logging.getLogger(__name__)


def find_process(proc: str, instance: str | None = None) -> Generator[psutil.Process, None, None]:
    proc_set = {name.casefold() for name in proc.split("|")}

    # Get all processes at once with their info
    processes = {p.pid: p for p in psutil.process_iter(['name', 'cmdline'])}

    # Filter by name first
    matching_processes = {pid: p for pid, p in processes.items()
                          if p.info['name'] and p.info['name'].casefold() in proc_set}

    # Then check instance if needed
    for p in matching_processes.values():
        try:
            if instance:
                cmdline = p.info['cmdline']
                if not cmdline:
                    continue
                if any(instance.casefold() in c.replace('\\', '/').casefold().split('/')
                       for c in cmdline):
                    yield p
            else:
                yield p
        except (psutil.AccessDenied, psutil.NoSuchProcess, IndexError):
            continue


async def find_process_async(proc: str, instance: str | None = None):
    def _find_first_match():
        return next(find_process(proc, instance), None)

    return await asyncio.to_thread(_find_first_match)


MS_LSB_MULTIPLIER = 65536


def get_windows_version(cmd: str) -> str | None:
    if sys.platform != 'win32':
        return None
    try:
        # noinspection PyUnresolvedReferences
        info = win32api.GetFileVersionInfo(os.path.expandvars(cmd), '\\')
        version = "%d.%d.%d.%d" % (info['FileVersionMS'] / MS_LSB_MULTIPLIER,
                                   info['FileVersionMS'] % MS_LSB_MULTIPLIER,
                                   info['FileVersionLS'] / MS_LSB_MULTIPLIER,
                                   info['FileVersionLS'] % MS_LSB_MULTIPLIER)
    except pywintypes.error:
        version = None
    return version


def get_drive_space(directory) -> tuple[int, int]:
    if platform.system() == 'Windows':
        free_bytes = ctypes.c_ulonglong(0)
        total_bytes = ctypes.c_ulonglong(0)

        # noinspection PyUnresolvedReferences
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(directory),
                                                   ctypes.pointer(free_bytes),
                                                   ctypes.pointer(total_bytes),
                                                   None)
        return total_bytes.value, free_bytes.value
    else:
        st = os.statvfs(directory)
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        return total, free


def disk_root(path) -> str:
    """The nearest EXISTING ancestor of *path* — the directory whose filesystem holds it.

    A destination directory is created by the write that first lands in it, so the space it will
    occupy has to be measured on the closest ancestor that exists NOW. The walk climbs parents until
    one exists; ``""`` is answered when nothing on the way up does (a path on a drive that is not
    mounted, an unreadable path).
    """
    text = str(path or "").strip()
    if not text:
        return ""
    try:
        probe = Path(os.path.expandvars(text))
    except (TypeError, ValueError):
        return ""
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            return ""
        probe = parent
    return str(probe)


def drive_label(path) -> str:
    """The DRIVE a path lives on, as the short label a person reads: ``D:`` or a mount point.

    A Windows path is decided by its own SPELLING (``D:``, or ``\\\\host\\share``), so a path that
    belongs to another node is labelled exactly as that node would label it — no filesystem access is
    needed and none is done. Anything else is a POSIX path: the mount point of the nearest EXISTING
    ancestor, climbed to the root. For a POSIX path that does not exist in THIS process it cannot be
    known which mount holds it, so the topmost component (``/``) is the answer.
    """
    text = str(path or "")
    drive, _ = ntpath.splitdrive(text)
    if drive and ((len(drive) == 2 and drive[1] == ":") or drive.startswith(("\\\\", "//"))):
        return drive
    root = disk_root(text)
    here = os.path.abspath(root or text or os.sep)
    while True:
        parent = os.path.dirname(here)
        if parent == here or os.path.ismount(here):
            return here
        here = parent


def disk_usage(path) -> dict | None:
    """``{"drive", "free", "total"}`` for the filesystem holding *path*, or ``None``.

    The figure is measured on :func:`disk_root`'s directory, so a directory the write has not created
    yet is answered by the drive it will land on. ``None`` — never an exception — is what an
    unmeasurable path answers, so a caller can render "unknown" instead of failing the page.
    """
    root = disk_root(path)
    if not root:
        return None
    try:
        total, free = get_drive_space(root)
    except (OSError, ValueError):
        return None
    total, free = int(total), int(free)
    if total <= 0:
        return None
    return {"drive": drive_label(path), "free": free, "total": total}


def list_all_files(path: str) -> list[str]:
    """
    Returns a list of all files in a given directory path, including files in subdirectories.

    :param path: The path of the directory to search for files.
    :return: A list of file paths relative to the given directory path.
    """
    # If we only have one file, return that
    if not os.path.isdir(path):
        return [os.path.basename(path)]
    file_paths = []
    for dirpath, dirnames, filenames in os.walk(path):
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            relative_path = os.path.relpath(full_path, path)
            file_paths.append(relative_path)
    return file_paths


def make_unix_filename(*args) -> str:
    return '/'.join(arg.replace('\\', '/').strip('/') for arg in args)


#: Records the commit of the MAIN branch this installation was last updated to. A checkout answers
#: that from git itself; an installation that came from an archive has nothing to ask, so the update
#: that installs it writes the answer here. It lives beside the code, never in the configuration:
#: it describes the installation, not the operator's setup. Ignored by git.
VERSION_MARKER_FILE = 'version.sha'


def read_version_marker() -> str | None:
    """The commit the last successful update recorded, or ``None`` when this installation has none.

    ``None`` means UNKNOWN, never "up to date": an installation with no marker has never been
    updated through the archive path, so there is nothing to compare a branch tip against.
    """
    try:
        with open(VERSION_MARKER_FILE, 'r', encoding='utf-8') as marker:
            return marker.read().strip() or None
    except FileNotFoundError:
        return None


def write_version_marker(commit: str) -> None:
    """Record *commit* as the state this installation was updated to.

    Written only once an update has actually completed - files AND the environment - so a failed
    run stays pending and is retried by the next one.
    """
    with open(VERSION_MARKER_FILE, 'w', encoding='utf-8') as marker:
        marker.write(commit)


def safe_rmtree(path: str | Path):
    # if path is a single file, delete that
    if os.path.isfile(path):
        os.chmod(path, stat.S_IWUSR)
        with suppress(FileNotFoundError):
            os.remove(path)
        return
    # otherwise delete the tree
    elif os.path.isdir(path):
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                filename = os.path.join(root, name)
                os.chmod(filename, stat.S_IWUSR)
                with suppress(FileNotFoundError):
                    os.remove(filename)
            for name in dirs:
                dirname = os.path.join(root, name)
                os.chmod(dirname, stat.S_IWUSR)
                with suppress(FileNotFoundError):
                    os.rmdir(dirname)
        os.chmod(path, stat.S_IWUSR)
        with suppress(FileNotFoundError):
            os.rmdir(path)


def is_junction(path):
    if not os.path.exists(path):
        return False
    if os.path.islink(path):
        return True
    # noinspection PyUnresolvedReferences
    attrs = ctypes.windll.kernel32.GetFileAttributesW(path)
    if attrs == -1:
        raise ctypes.WinError()
    return bool(attrs & 0x0400)


def terminate_process(process: psutil.Process | None):
    if process is not None and process.is_running():
        process.terminate()
        try:
            process.wait(timeout=3)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def quick_edit_mode(turn_on=None) -> bool:
    """ Enable/Disable windows console Quick Edit Mode """
    if sys.platform != 'win32':
        return False

    ENABLE_QUICK_EDIT_MODE = 0x40
    ENABLE_EXTENDED_FLAGS = 0x80

    screen_buffer = win32console.GetStdHandle(-10)
    orig_mode = screen_buffer.GetConsoleMode()
    is_on = (orig_mode & ENABLE_QUICK_EDIT_MODE)
    if is_on != turn_on and turn_on is not None:
        if turn_on:
            new_mode = orig_mode | ENABLE_QUICK_EDIT_MODE
        else:
            new_mode = orig_mode & ~ENABLE_QUICK_EDIT_MODE
        screen_buffer.SetConsoleMode(new_mode | ENABLE_EXTENDED_FLAGS)

    return is_on if turn_on is None else turn_on


def create_secret_dir(config_dir='config'):
    path = os.path.join(config_dir, '.secret')
    if not os.path.exists(path):
        os.makedirs(path, exist_ok=True)
        if sys.platform == 'win32':
            import ctypes

            # noinspection PyUnresolvedReferences
            ctypes.windll.kernel32.SetFileAttributesW(path, 2)
    if sys.platform != 'win32':
        # owner-only: only the account that runs the bot may enter or list the store. Applied to an
        # existing directory too, so one an older build or a permissive umask left wide is narrowed.
        with suppress(OSError):
            os.chmod(path, 0o700)


def set_password(key: str, password: str, config_dir='config'):
    create_secret_dir(config_dir)
    path = os.path.join(config_dir, '.secret', f'{key}.pkl')
    if sys.platform == 'win32':
        with open(path, mode='wb') as f:
            pickle.dump(password, f)
        return
    # 0600 from the first byte: the file is created owner-only (never a moment at a wider mode),
    # and an existing file keeps its own mode through open(), so it is narrowed before the write.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, mode='wb') as f:
            fd = -1
            pickle.dump(password, f)
    finally:
        if fd >= 0:
            os.close(fd)


def get_password(key: str, config_dir='config') -> str:
    try:
        with open(os.path.join(config_dir, '.secret', f'{key}.pkl'), mode='rb') as f:
            return str(pickle.load(f))
    except FileNotFoundError:
        raise ValueError(key)


def delete_password(key: str, config_dir='config'):
    try:
        os.remove(os.path.join(config_dir, '.secret', f'{key}.pkl'))
    except FileNotFoundError:
        raise ValueError(key)


def resolve_within(root: str | Path, path: str | Path) -> str | None:
    """``path``'s REAL path when it sits inside ``root``'s real path, or ``None``.

    The one containment rule of this codebase, for a READ and for a WRITE alike: both ends are
    resolved (``realpath`` also resolves a symbolic link and a Windows junction), and the answer is
    decided on the resolved pair — never on the joined string. A lexical ``abspath`` + ``commonpath``
    pair, or an ``isdir`` on the parent, follows a link out of the tree while claiming the path is
    inside it. *path* need not exist: a resolved parent plus a leaf is enough, which is what a write
    has.

    ``None`` means "not a path inside *root*": it leaves the tree, it IS the root itself, or the two
    are on different drives (no common path exists at all). The value returned is the RESOLVED path,
    so a caller that hands it to a writer cannot follow a different route than the one checked.
    """
    try:
        base = os.path.realpath(os.path.expandvars(str(root)))
        candidate = os.path.realpath(os.path.expandvars(str(path)))
    except (OSError, ValueError):
        return None
    folded_base = os.path.normcase(base)
    folded = os.path.normcase(candidate)
    if folded == folded_base:
        return None
    try:
        if os.path.commonpath([folded, folded_base]) != folded_base:
            return None
    except ValueError:                      # different drives: there is no common path at all
        return None
    return candidate


def sanitize_filename(
    filename: str,
    base_directory: str | Path,
    *,
    return_absolute: bool = True,
) -> Path:
    """
    Convert *filename* into a safe path that **cannot** escape *base_directory*.

    Parameters
    ----------
    filename:
        The user‑supplied relative path.  It may contain `..`, symlinks,
        or even invalid characters for the underlying OS.
    base_directory:
        The directory that *must* contain the resulting file.
    return_absolute:
        If ``True`` (default) return an absolute path; if ``False`` return
        the relative path that lives inside *base_directory*.

    Returns
    -------
    pathlib.Path
        A safe, validated path.

    Raises
    ------
    ValueError
        If the path tries to escape the base directory or contains
        prohibited characters.
    """

    # 1. Normalize the inputs
    base = Path(base_directory).resolve(strict=False)
    user_path = Path(filename)

    # 2. Containment is decided on the RESOLVED pair, by the ONE shared rule: a joined path, a
    #    symbolic link or a junction that leaves *base* is refused whatever the spelling looked like
    joined = user_path if user_path.is_absolute() else base / user_path
    contained = resolve_within(base, joined)
    if contained is None:
        raise ValueError(f"Attempt to escape base directory: {filename!r}")
    resolved = Path(contained)

    # 3. Strip OS‑specific illegal characters
    #    Windows:  < > : " / \ | ? *   and NUL (chr(0))
    #    Linux:    /   and NUL (chr(0))
    illegal_chars = (r'/', r'<>:"/\|?*')[sys.platform.startswith("win")]

    cleaned = "".join(c for c in resolved.name if c not in illegal_chars)

    if not cleaned:
        raise ValueError(f"Filename contains only illegal characters: {filename!r}")

    resolved = resolved.with_name(cleaned)

    # 4. Return the requested representation
    return resolved if return_absolute else resolved.relative_to(base)


def get_win32_error_message(error_code: int) -> str:
    # Load the system message corresponding to the error code
    if sys.platform != 'win32':
        return ""

    buffer = ctypes.create_unicode_buffer(512)
    # noinspection PyUnresolvedReferences
    ctypes.windll.kernel32.FormatMessageW(
        0x00001000,  # FORMAT_MESSAGE_FROM_SYSTEM
        None,
        error_code,
        0,  # Default language
        buffer,
        len(buffer),
        None
    )
    return buffer.value.strip()


class CloudRotatingFileHandler(RotatingFileHandler):
    def shouldRollover(self, record):
        """
        Determine if rollover should occur by comparing the log file size to
        the size specified when the handler was created.
        """
        if self.maxBytes > 0:  # are we rolling over?
            log_file_size = os.path.getsize(self.baseFilename)
            if log_file_size >= self.maxBytes:
                return 1
        return 0


def run_elevated(exe_path, cwd, *args):
    """Start *exe_path* as Administrator and return the return code."""
    if sys.platform != 'win32':
        return -1

    sei = SHELLEXECUTEINFO()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask  = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = os.path.abspath(exe_path)
    sei.lpDirectory = os.path.abspath(cwd) if cwd else os.path.dirname(exe_path)
    sei.lpParameters = ' '.join(map(str, args))
    sei.nShow = SW_HIDE

    # noinspection PyUnresolvedReferences
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        raise ctypes.WinError()

    hproc = sei.hProcess
    # noinspection PyUnresolvedReferences
    ctypes.windll.kernel32.WaitForSingleObject(hproc, ctypes.c_ulong(-1))

    exit_code = ctypes.c_ulong()
    # noinspection PyUnresolvedReferences
    ctypes.windll.kernel32.GetExitCodeProcess(hproc, ctypes.byref(exit_code))

    return ctypes.c_int32(exit_code.value).value


def is_uac_enabled() -> bool:
    """Return True if UAC is enabled; False if it is disabled."""
    if sys.platform != 'win32':
        # non Win32 systems don't have a UAC, but need to tackle permissions differently
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"Software\Microsoft\Windows\CurrentVersion\Policies\System",
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            # check if UAC is enabled at all
            lua_enabled, _ = winreg.QueryValueEx(key, 'EnableLUA')
            if lua_enabled == 0:
                return False
            # now check if we get prompted (if not, treat UAC as disabled)
            admin_behaviour, _ = winreg.QueryValueEx(key, "ConsentPromptBehaviorAdmin")
            return admin_behaviour > 0          # > 0 => True, 0 = False
    except (FileNotFoundError, PermissionError):
        # if not found or permission is denied, fall back to a safe default.
        return True


def start_elevated(exe_path: str, cwd: str, *args) -> psutil.Process | None:
    """
    Start exe_path as Administrator and return a psutil.Process for the started process (Popen-like).
    Returns None on non-Windows platforms.

    Note: The returned handle refers to the primary process created by ShellExecuteExW.
    """
    if sys.platform != 'win32':
        return None

    sei = SHELLEXECUTEINFO()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = os.path.abspath(exe_path)
    sei.lpDirectory = os.path.abspath(cwd) if cwd else os.path.dirname(exe_path)
    sei.lpParameters = ' '.join(map(str, args))
    sei.nShow = SW_HIDE

    # noinspection PyUnresolvedReferences
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        raise ctypes.WinError()

    hproc = sei.hProcess

    # Try to get PID from the handle to wrap in psutil.Process.
    # Kernel32 GetProcessId returns DWORD PID.
    GetProcessId = ctypes.windll.kernel32.GetProcessId  # type: ignore[attr-defined]
    GetProcessId.argtypes = [ctypes.c_void_p]
    GetProcessId.restype = ctypes.c_ulong
    pid = GetProcessId(hproc)

    if pid:
        try:
            return psutil.Process(pid)
        except psutil.NoSuchProcess:
            return None
    else:
        return None
