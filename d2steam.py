# -*- coding: utf-8 -*-
"""
D2steam - stateless, self-healing Steam overlay blocker for Destiny 2.

Design goals (in contrast to the original D2SteamFix):
  1. STATELESS: no steamfix.dat backup, nothing to go out of sync.
     "Restore" means removing only the exact DENY EXECUTE ACE that we added
     for the current user, matched by (type, flags, mask, SID) - not by file
     hash. A Steam update replacing the DLL can never break recovery.
  2. SELF-HEALING & IDEMPOTENT: every launch first clears any leftover DENY
     ACE, so a crash / force-kill / power loss self-repairs on next launch.
  3. FAIL-CLOSED: if ACL protection cannot be applied, the game is NOT
     launched; a dialog shows the precise diagnosis and offers a self-repair
     (retry) button, so the overlay can never silently inject and hurt FPS.
  4. NO FILE DELETION: never deletes Steam files, never relies on Steam's
     incremental updater to recreate anything.
  5. KERNEL-LEVEL LIFETIME: a Job Object tracks the whole process tree, so
     there is no fragile process-name polling.
  6. ON-DEMAND ELEVATION: main binary runs unelevated (so Steam can launch it
     and the game stays unelevated); ACL changes spawn an elevated child of
     the same exe via ShellExecuteEx("runas").
"""

import ctypes
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
ERROR_SUCCESS = 0
ERROR_ACCESS_DENIED = 5

FILE_EXECUTE = 0x00000020
DENY_ACCESS = 3
TRUSTEE_IS_SID = 0
TRUSTEE_IS_USER = 1
NO_INHERITANCE = 0
ACCESS_DENIED_ACE_TYPE = 1
AclSizeInformation = 2
TokenUser = 1

TOKEN_QUERY = 0x0008
CREATE_SUSPENDED = 0x00000004
INFINITE = 0xFFFFFFFF
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
SW_HIDE = 0
SEE_MASK_NOCLOSEPROCESS = 0x00000040

JobObjectAssociateCompletionPortInformation = 7
JobObjectBasicLimitInformation = 2
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO = 4
COMPLETION_KEY = 0x44534446  # arbitrary tag for our completion packets
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
EXIT_POLL_MS = 500       # check launcher exit while waiting for full job-tree exit
EXIT_GRACE_SEC = 30      # after launcher exits, force-clean lingering job processes

MB_OK = 0x00000000
MB_RETRYCANCEL = 0x00000005
MB_ICONERROR = 0x00000010
IDRETRY = 4
IDCANCEL = 2

SC_CLOSE = 0xF060
MF_BYCOMMAND = 0x00000000
STD_ERROR_HANDLE = -12
GENERIC_WRITE = 0x40000000
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
SPI_GETWORKAREA = 0x0030
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004

STARTUP_TOTAL_SEC = 5.0   # total lifetime of the startup console (from pop-up)
SHUTDOWN_TOTAL_SEC = 5.0  # total lifetime of the shutdown console (from pop-up)
STEP_PACE_SEC = 1.0       # visible pace between startup steps

ERROR_CANCELLED = 1223
WIN32_ERR_DESC = {
    2: ("找不到文件（覆盖层 DLL 可能被删除或移动）",
        "File not found (overlay DLL may have been removed or moved)"),
    5: ("拒绝访问（权限不足 / ACL 被锁定 / 安全软件拦截）",
        "Access denied (insufficient rights / ACL locked / security software blocked)"),
    32: ("文件正被其他进程占用",
         "File is in use by another process"),
    50: ("不支持该操作",
         "Operation not supported"),
    1223: ("用户取消了 UAC 提权弹窗（点了「否」）",
           "User cancelled the UAC elevation prompt (clicked No)"),
}

ULONG_PTR = ctypes.c_size_t

# ---------------------------------------------------------------------------
# Structures
# ---------------------------------------------------------------------------
class ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", wintypes.BYTE),
        ("AceFlags", wintypes.BYTE),
        ("AceSize", wintypes.WORD),
    ]


class ACCESS_DENIED_ACE(ctypes.Structure):
    _fields_ = [
        ("Header", ACE_HEADER),
        ("Mask", wintypes.DWORD),
        # SID follows at offset 8
    ]


class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wintypes.DWORD),
    ]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]


class TRUSTEE_W(ctypes.Structure):
    pass


TRUSTEE_W._fields_ = [
    ("pMultipleTrustee", ctypes.POINTER(TRUSTEE_W)),
    ("MultipleTrusteeOperation", wintypes.DWORD),
    ("TrusteeForm", wintypes.DWORD),
    ("TrusteeType", wintypes.DWORD),
    ("ptstrName", wintypes.LPWSTR),
]


class EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", wintypes.DWORD),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", TRUSTEE_W),
    ]


class JOBOBJECT_ASSOCIATE_COMPLETION_PORT(ctypes.Structure):
    _fields_ = [
        ("CompletionKey", ctypes.c_void_p),
        ("CompletionPort", wintypes.HANDLE),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.DWORD),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


# ---------------------------------------------------------------------------
# Win32 bindings
# ---------------------------------------------------------------------------
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

advapi32.GetNamedSecurityInfoW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
]
advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD

advapi32.SetNamedSecurityInfoW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
]
advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

advapi32.GetAclInformation.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
]
advapi32.GetAclInformation.restype = wintypes.BOOL

advapi32.GetAce.argtypes = [
    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
]
advapi32.GetAce.restype = wintypes.BOOL

advapi32.DeleteAce.argtypes = [ctypes.c_void_p, wintypes.DWORD]
advapi32.DeleteAce.restype = wintypes.BOOL

advapi32.SetEntriesInAclW.argtypes = [
    wintypes.DWORD, ctypes.POINTER(EXPLICIT_ACCESS_W),
    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
]
advapi32.SetEntriesInAclW.restype = wintypes.DWORD

advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
]
advapi32.OpenProcessToken.restype = wintypes.BOOL

advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL

advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
advapi32.EqualSid.restype = wintypes.BOOL

kernel32.LocalFree.argtypes = [ctypes.c_void_p]
kernel32.LocalFree.restype = ctypes.c_void_p

kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE

kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR,
    ctypes.POINTER(SECURITY_ATTRIBUTES),
    ctypes.POINTER(SECURITY_ATTRIBUTES),
    wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
    ctypes.POINTER(STARTUPINFOW),
    ctypes.POINTER(PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = wintypes.BOOL

kernel32.CreateJobObjectW.argtypes = [
    ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.LPCWSTR,
]
kernel32.CreateJobObjectW.restype = wintypes.HANDLE

kernel32.CreateIoCompletionPort.argtypes = [
    wintypes.HANDLE, wintypes.HANDLE, ULONG_PTR, wintypes.DWORD,
]
kernel32.CreateIoCompletionPort.restype = wintypes.HANDLE

kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
]
kernel32.SetInformationJobObject.restype = wintypes.BOOL

kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateJobObject.restype = wintypes.BOOL

kernel32.GetExitCodeProcess.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL

kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
kernel32.ResumeThread.restype = wintypes.DWORD

kernel32.GetQueuedCompletionStatus.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(ULONG_PTR), ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD,
]
kernel32.GetQueuedCompletionStatus.restype = wintypes.BOOL

kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

shell32.IsUserAnAdmin.argtypes = []
shell32.IsUserAnAdmin.restype = wintypes.BOOL

shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
shell32.ShellExecuteExW.restype = wintypes.BOOL

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.MessageBoxW.argtypes = [
    wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT,
]
user32.MessageBoxW.restype = ctypes.c_int

kernel32.AllocConsole.argtypes = []
kernel32.AllocConsole.restype = wintypes.BOOL
kernel32.FreeConsole.argtypes = []
kernel32.FreeConsole.restype = wintypes.BOOL
kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
kernel32.GetStdHandle.restype = wintypes.HANDLE
kernel32.SetConsoleTitleW.argtypes = [wintypes.LPCWSTR]
kernel32.SetConsoleTitleW.restype = wintypes.BOOL
kernel32.WriteConsoleW.argtypes = [
    wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
]
kernel32.WriteConsoleW.restype = wintypes.BOOL
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE

kernel32.GetConsoleWindow.argtypes = []
kernel32.GetConsoleWindow.restype = wintypes.HWND
user32.GetSystemMenu.argtypes = [wintypes.HWND, wintypes.BOOL]
user32.GetSystemMenu.restype = ctypes.c_void_p
user32.DeleteMenu.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
user32.DeleteMenu.restype = wintypes.BOOL
kernel32.GetUserDefaultUILanguage.argtypes = []
kernel32.GetUserDefaultUILanguage.restype = wintypes.WORD

user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.SystemParametersInfoW.argtypes = [
    wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT,
]
user32.SystemParametersInfoW.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL


# ---------------------------------------------------------------------------
# Language auto-fallback: Chinese when the system can render CJK, else English
# ---------------------------------------------------------------------------
def _detect_zh():
    """True if the system can display Chinese text cleanly.

    A GUI-subsystem console/MsgBox uses a single font; without any CJK font
    installed (e.g. English Windows without the East Asian language pack),
    Chinese characters render as tofu boxes. Detect via UI language or on-disk
    CJK fonts so we can fall back to English on such machines.
    """
    try:
        if (kernel32.GetUserDefaultUILanguage() & 0x3FF) == 0x04:  # LANG_CHINESE
            return True
    except Exception:
        pass
    fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    for name in ("simsun.ttc", "simsun.ttf", "msyh.ttc", "msyhbd.ttc",
                 "msyh.ttf", "simhei.ttf", "deng.ttf", "simkai.ttf",
                 "simfang.ttf", "mingliu.ttc", "yugothm.ttc", "malgun.ttf"):
        if os.path.isfile(os.path.join(fonts, name)):
            return True
    return False


ZH = _detect_zh()


def T(zh, en):
    """Pick a Chinese or English UI string according to system capability."""
    return zh if ZH else en


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_PATH = None
_CONSOLE_OPEN = False
_CONSOLE_OUT = None
_CONSOLE_T0 = None  # monotonic timestamp when the current console window popped up
DIAG = {
    "runas_error": None,        # ShellExecuteExW("runas") last error
    "elevated_exit": None,      # elevated child exit code
    "direct_errors": [],        # [(action, path, win32_errno), ...]
}
EXIT_INFO = {
    "force_cleaned": False,     # lingering job processes were force-terminated
    "launcher_exit_code": None, # launcher process exit code (crash detection)
    "restore_retries": 0,       # extra restore attempts needed after crash
}

def reset_diag():
    DIAG["runas_error"] = None
    DIAG["elevated_exit"] = None
    DIAG["direct_errors"] = []

def _win_errno(exc):
    """Extract Win32 error code from OSError raised with a Win32 result."""
    if isinstance(exc.args[0], int):
        return exc.args[0]
    return getattr(exc, "winerror", None)


# ---------------------------------------------------------------------------
# Startup console (AllocConsole on a GUI-subsystem binary)
# ---------------------------------------------------------------------------
def _disable_console_close():
    """Remove the Close item from the console system menu (blocks X and Alt+F4)."""
    hwnd = kernel32.GetConsoleWindow()
    if not hwnd:
        return
    menu = user32.GetSystemMenu(hwnd, False)
    if menu:
        user32.DeleteMenu(menu, SC_CLOSE, MF_BYCOMMAND)


def _enable_console_close():
    """Reset system menu to default so the Close button works on failure."""
    hwnd = kernel32.GetConsoleWindow()
    if not hwnd:
        return
    # bRevert=TRUE restores the default system menu (including SC_CLOSE).
    user32.GetSystemMenu(hwnd, True)


def _center_console():
    """Center the console window within the work area (excluding taskbar)."""
    hwnd = kernel32.GetConsoleWindow()
    if not hwnd:
        return
    wr = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(wr)):
        return
    wa = wintypes.RECT()
    if not user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(wa), 0):
        return
    win_w = wr.right - wr.left
    win_h = wr.bottom - wr.top
    area_w = wa.right - wa.left
    area_h = wa.bottom - wa.top
    x = wa.left + (area_w - win_w) // 2
    y = wa.top + (area_h - win_h) // 2
    user32.SetWindowPos(hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER)


def open_console(title):
    """Create a console window with Close disabled (blocks X and Alt+F4)."""
    global _CONSOLE_OPEN, _CONSOLE_OUT, _CONSOLE_T0
    if _CONSOLE_OPEN or not kernel32.AllocConsole():
        return
    _CONSOLE_OPEN = True
    _CONSOLE_T0 = time.monotonic()
    # GUI-subsystem process: GetStdHandle() returns a bogus handle that
    # WriteConsoleW rejects. Open the real console output buffer via CONOUT$.
    h = kernel32.CreateFileW(
        "CONOUT$", GENERIC_WRITE, FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
    )
    _CONSOLE_OUT = h if (h and h != INVALID_HANDLE_VALUE) else None
    kernel32.SetConsoleTitleW(title)
    _disable_console_close()
    _center_console()


def open_startup_console():
    """Create a console window to show startup progress, with close disabled."""
    open_console("D2steam - startup")


def open_shutdown_console():
    """Create a console window to show exit/cleanup progress, close disabled."""
    open_console("D2steam - finishing")


def close_startup_console():
    """Auto-dismiss the console once the game has started."""
    global _CONSOLE_OPEN, _CONSOLE_OUT
    if _CONSOLE_OPEN:
        kernel32.FreeConsole()
        _CONSOLE_OPEN = False
    if _CONSOLE_OUT:
        kernel32.CloseHandle(_CONSOLE_OUT)
        _CONSOLE_OUT = None


def _wait_until(target_sec):
    """Sleep until target_sec after the console popped up (no-op if past)."""
    if _CONSOLE_T0 is None:
        return
    remain = (_CONSOLE_T0 + target_sec) - time.monotonic()
    if remain > 0:
        time.sleep(remain)


def finish_startup_console():
    """Called once the game process is up: show success, then close at total budget."""
    write_console(T("[完成] 覆盖层已屏蔽，命运2 已启动，窗口即将自动关闭...\n",
                    "[DONE] Overlay blocked, Destiny 2 launched, closing shortly...\n"))
    _wait_until(STARTUP_TOTAL_SEC)
    close_startup_console()


def write_console(line):
    h = _CONSOLE_OUT
    if not h:
        return
    written = wintypes.DWORD()
    try:
        kernel32.WriteConsoleW(h, line, len(line), ctypes.byref(written), None)
    except Exception:
        pass


def log(level, msg):
    line = "[v2.0] [%s] %s\n" % (level, msg)
    write_console(line)
    # In --noconsole (GUI subsystem) builds sys.stderr is None; never assume it.
    if sys.stderr is not None:
        try:
            sys.stderr.write(line)
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# SID helpers
# ---------------------------------------------------------------------------
def current_user_sid():
    """Return the binary SID of the current user as a ctypes.c_void_p."""
    h_token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY,
                                     ctypes.byref(h_token)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(h_token, TokenUser, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(h_token, TokenUser, buf, needed.value,
                                            ctypes.byref(needed)):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
        tu = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
        # Copy SID bytes out of the token buffer so it outlives buf.
        sid_len = None
        # Use GetLengthSid via advapi32 if available; else copy generous chunk.
        advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
        advapi32.GetLengthSid.restype = wintypes.DWORD
        sid_len = advapi32.GetLengthSid(tu.User.Sid)
        sid_copy = ctypes.create_string_buffer(sid_len)
        ctypes.memmove(sid_copy, tu.User.Sid, sid_len)
        return sid_copy
    finally:
        kernel32.CloseHandle(h_token)


def sid_bytes(sid_buf):
    """Return raw SID bytes from a create_string_buffer holding a SID."""
    advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi32.GetLengthSid.restype = wintypes.DWORD
    n = advapi32.GetLengthSid(ctypes.cast(sid_buf, ctypes.c_void_p))
    return ctypes.string_at(sid_buf, n)


# ---------------------------------------------------------------------------
# ACL inspection / modification
# ---------------------------------------------------------------------------
def enumerate_aces(path):
    """Return (p_sd, p_dacl, [(ace_ptr, ace_type, ace_flags, mask, sid_ptr)...])."""
    p_sd = ctypes.c_void_p()
    p_dacl = ctypes.c_void_p()
    res = advapi32.GetNamedSecurityInfoW(
        path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd),
    )
    if res != ERROR_SUCCESS:
        raise OSError(res, "GetNamedSecurityInfoW failed for %s" % path)
    aces = []
    try:
        if not p_dacl.value:
            return p_sd, p_dacl, aces
        info = ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(p_dacl, ctypes.byref(info),
                                          ctypes.sizeof(info), AclSizeInformation):
            raise OSError(ctypes.get_last_error(), "GetAclInformation failed")
        for i in range(info.AceCount):
            p_ace = ctypes.c_void_p()
            if not advapi32.GetAce(p_dacl, i, ctypes.byref(p_ace)):
                raise OSError(ctypes.get_last_error(), "GetAce failed")
            hdr = ctypes.cast(p_ace, ctypes.POINTER(ACE_HEADER)).contents
            mask = None
            sid_ptr = None
            if hdr.AceType in (ACCESS_DENIED_ACE_TYPE, 0):  # DENY or ALLOW
                ace = ctypes.cast(p_ace, ctypes.POINTER(ACCESS_DENIED_ACE)).contents
                mask = ace.Mask
                sid_ptr = ctypes.c_void_p(p_ace.value + 8)
            aces.append((p_ace.value, hdr.AceType, hdr.AceFlags, mask, sid_ptr))
        return p_sd, p_dacl, aces
    except Exception:
        kernel32.LocalFree(p_sd)
        raise


def is_our_deny(ace_type, ace_flags, mask, sid_ptr, user_sid_buf):
    """Exact match for the single DENY EXECUTE ACE that we add for current user."""
    if ace_type != ACCESS_DENIED_ACE_TYPE:
        return False
    if ace_flags != 0:          # non-inherited, object-only
        return False
    if mask != FILE_EXECUTE:
        return False
    if not sid_ptr or not sid_ptr.value:
        return False
    return bool(advapi32.EqualSid(sid_ptr, ctypes.cast(user_sid_buf, ctypes.c_void_p)))


def has_our_deny(path, user_sid_buf):
    p_sd, p_dacl, aces = enumerate_aces(path)
    try:
        return any(is_our_deny(t, f, m, s, user_sid_buf) for (_, t, f, m, s) in aces)
    finally:
        kernel32.LocalFree(p_sd)


def add_deny(path, user_sid_buf):
    """Idempotently add our exact DENY EXECUTE ACE to path."""
    p_sd, p_dacl, aces = enumerate_aces(path)
    try:
        if any(is_our_deny(t, f, m, s, user_sid_buf) for (_, t, f, m, s) in aces):
            return True  # already protected
        ea = EXPLICIT_ACCESS_W()
        ea.grfAccessPermissions = FILE_EXECUTE
        ea.grfAccessMode = DENY_ACCESS
        ea.grfInheritance = NO_INHERITANCE
        ea.Trustee.TrusteeForm = TRUSTEE_IS_SID
        ea.Trustee.TrusteeType = TRUSTEE_IS_USER
        ea.Trustee.ptstrName = ctypes.cast(user_sid_buf, wintypes.LPWSTR)
        p_new = ctypes.c_void_p()
        res = advapi32.SetEntriesInAclW(1, ctypes.byref(ea), p_dacl, ctypes.byref(p_new))
        if res != ERROR_SUCCESS:
            raise OSError(res, "SetEntriesInAclW failed")
        try:
            res = advapi32.SetNamedSecurityInfoW(
                path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                None, None, p_new, None,
            )
            if res != ERROR_SUCCESS:
                raise OSError(res, "SetNamedSecurityInfoW failed")
        finally:
            kernel32.LocalFree(p_new)
        return True
    finally:
        kernel32.LocalFree(p_sd)


def remove_deny(path, user_sid_buf):
    """Remove only our exact DENY EXECUTE ACE(s); leave every other ACE intact."""
    p_sd, p_dacl, aces = enumerate_aces(path)
    try:
        targets = [i for i, (_, t, f, m, s) in enumerate(aces)
                   if is_our_deny(t, f, m, s, user_sid_buf)]
        if not targets:
            return True  # nothing to do
        # Delete from highest index down so earlier indices stay valid.
        for i in reversed(targets):
            if not advapi32.DeleteAce(p_dacl, i):
                raise OSError(ctypes.get_last_error(), "DeleteAce failed")
        res = advapi32.SetNamedSecurityInfoW(
            path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
            None, None, p_dacl, None,
        )
        if res != ERROR_SUCCESS:
            raise OSError(res, "SetNamedSecurityInfoW failed")
        return True
    finally:
        kernel32.LocalFree(p_sd)


# ---------------------------------------------------------------------------
# Target discovery
# ---------------------------------------------------------------------------
def find_steam_dir():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            v, _ = winreg.QueryValueEx(k, "SteamPath")
            if v and os.path.isdir(v):
                return v
    except OSError:
        pass
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\WOW6432Node\Valve\Steam") as k:
            v, _ = winreg.QueryValueEx(k, "InstallPath")
            if v and os.path.isdir(v):
                return v
    except OSError:
        pass
    return r"C:\Program Files (x86)\Steam"


def find_renderers():
    steam = find_steam_dir()
    candidates = ["GameOverlayRenderer64.dll", "GameOverlayRenderer.dll"]
    found = [os.path.join(steam, n) for n in candidates
             if os.path.isfile(os.path.join(steam, n))]
    return steam, found


# ---------------------------------------------------------------------------
# Elevation
# ---------------------------------------------------------------------------
def run_elevated(action):
    """Spawn this same exe elevated to perform the ACL action; wait & return success."""
    exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0])
    params = "--elevated %s" % action
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = params
    sei.nShow = SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        DIAG["runas_error"] = err
        log("WARN", "runas declined or failed (err=%d) for %s" % (err, action))
        return False
    try:
        kernel32.WaitForSingleObject(sei.hProcess, 120000)
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        DIAG["elevated_exit"] = code.value
        return code.value == 0
    finally:
        kernel32.CloseHandle(sei.hProcess)


def apply_acl(action, renderers, user_sid_buf):
    """Apply protect/restore directly if elevated, else via runas; verify result."""
    fn = add_deny if action == "protect" else remove_deny
    want = (action == "protect")
    elevated = bool(shell32.IsUserAnAdmin())

    def local_try():
        ok = True
        for p in renderers:
            try:
                fn(p, user_sid_buf)
            except OSError as e:
                ok = False
                DIAG["direct_errors"].append((action, p, _win_errno(e)))
                log("WARN", "direct %s failed on %s: %s" % (action, p, e))
        return ok

    if not elevated:
        # Try direct first (may succeed if ACL already grants WRITE_DAC);
        # otherwise escalate.
        direct = local_try()
        verified = all(has_our_deny(p, user_sid_buf) == want for p in renderers)
        if not verified:
            log("INFO", "requesting elevation for %s" % action)
            run_elevated(action)
    else:
        local_try()

    # Verify final state; report accurately.
    try:
        state = all(has_our_deny(p, user_sid_buf) == want for p in renderers)
    except OSError as e:
        log("ERROR", "could not verify %s state: %s" % (action, e))
        return False
    if not state:
        log("ERROR", "%s did not reach desired state" % action)
    return state


# ---------------------------------------------------------------------------
# Process tree launch + wait (Job Object)
# ---------------------------------------------------------------------------
def launch_and_wait(cmdline, cwd, on_started=None, on_exiting=None):
    si = STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    pi = PROCESS_INFORMATION()
    mutable = ctypes.create_unicode_buffer(cmdline)
    ok = kernel32.CreateProcessW(
        None, mutable, None, None, False, CREATE_SUSPENDED,
        None, cwd, ctypes.byref(si), ctypes.byref(pi),
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "CreateProcessW failed")
    h_proc, h_thread = pi.hProcess, pi.hThread
    log("INFO", "launched game pid=%d" % pi.dwProcessId)

    h_job = kernel32.CreateJobObjectW(None, None)
    h_iocp = None
    assigned = False
    exit_mode = "launcher_only"
    EXIT_INFO["force_cleaned"] = False
    EXIT_INFO["launcher_exit_code"] = None
    try:
        if h_job:
            # Safety net: if this launcher dies unexpectedly (force-kill, crash),
            # the OS tears down the whole game tree so no orphan keeps running
            # while the overlay DENY might still be applied.
            lim = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            lim.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            kernel32.SetInformationJobObject(
                h_job, JobObjectExtendedLimitInformation,
                ctypes.byref(lim), ctypes.sizeof(lim),
            )
            h_iocp = kernel32.CreateIoCompletionPort(INVALID_HANDLE_VALUE, None, 0, 1)
            assoc = JOBOBJECT_ASSOCIATE_COMPLETION_PORT()
            assoc.CompletionKey = ctypes.c_void_p(COMPLETION_KEY)
            assoc.CompletionPort = h_iocp
            if kernel32.SetInformationJobObject(
                h_job, JobObjectAssociateCompletionPortInformation,
                ctypes.byref(assoc), ctypes.sizeof(assoc),
            ):
                assigned = bool(kernel32.AssignProcessToJobObject(h_job, h_proc))
                if not assigned:
                    log("WARN", "AssignProcessToJobObject failed (err=%d); "
                        "falling back to launcher handle wait"
                        % ctypes.get_last_error())
            else:
                log("WARN", "SetInformationJobObject failed; falling back")
        kernel32.ResumeThread(h_thread)
        if on_started:
            on_started()

        if assigned:
            # Kernel notification when the last process in the job exits.
            # MSDN: lpNumberOfBytes carries the JOB_OBJECT_MSG_* message id;
            # lpOverlapped carries the PID for NEW_PROCESS / EXIT_PROCESS.
            # Poll with a short timeout so we can detect the launcher exiting
            # (start of the shutdown window) even if a stray child lingers, and
            # force-clean after a grace period (e.g. crash / VRAM OOM leaving a
            # hung crash-reporter or zombie child in the job).
            exiting_announced = False
            launcher_gone_since = None
            while True:
                msg = wintypes.DWORD()
                key = ULONG_PTR()
                pid = ctypes.c_void_p()
                got = kernel32.GetQueuedCompletionStatus(
                    h_iocp, ctypes.byref(msg), ctypes.byref(key),
                    ctypes.byref(pid), EXIT_POLL_MS,
                )
                if not got:
                    err = ctypes.get_last_error()
                    if err == WAIT_TIMEOUT:
                        launcher_gone = kernel32.WaitForSingleObject(h_proc, 0) == WAIT_OBJECT_0
                        if launcher_gone:
                            code = wintypes.DWORD()
                            if kernel32.GetExitCodeProcess(h_proc, ctypes.byref(code)):
                                EXIT_INFO["launcher_exit_code"] = code.value
                            if on_exiting and not exiting_announced:
                                exiting_announced = True
                                on_exiting()
                            if launcher_gone_since is None:
                                launcher_gone_since = time.monotonic()
                            elif time.monotonic() - launcher_gone_since >= EXIT_GRACE_SEC:
                                # Crash/abnormal exit left a lingering child in the job.
                                log("WARN", "launcher gone for %.0fs but job still alive; "
                                    "force-terminating lingering processes" % EXIT_GRACE_SEC)
                                kernel32.TerminateJobObject(h_job, 1)
                                EXIT_INFO["force_cleaned"] = True
                                launcher_gone_since = None  # avoid repeated calls
                        continue
                    log("WARN", "GetQueuedCompletionStatus failed (err=%d)"
                        % err)
                    break
                if key.value == COMPLETION_KEY and msg.value == JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO:
                    break
            log("INFO", "job process tree exited%s"
                % (" (force-cleaned)" if EXIT_INFO["force_cleaned"] else ""))
            exit_mode = "job_clean"
        else:
            kernel32.WaitForSingleObject(h_proc, INFINITE)
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(h_proc, ctypes.byref(code)):
                EXIT_INFO["launcher_exit_code"] = code.value
            log("INFO", "launcher process exited")
            exit_mode = "launcher_only"
    finally:
        for h in (h_thread, h_proc, h_iocp, h_job):
            if h:
                kernel32.CloseHandle(h)
    return exit_mode


# ---------------------------------------------------------------------------
# Strict-mode diagnostics & user notification
# ---------------------------------------------------------------------------
def diagnose_protection(renderers, sid):
    """Precisely report why overlay protection failed, based on captured signals."""
    lines = []
    sys_err = T("系统错误", "System error")

    def err_desc(code):
        pair = WIN32_ERR_DESC.get(code)
        return T(*pair) if pair else sys_err

    # 1) Per-DLL observed state (confirmed fact).
    states = []
    for p in renderers:
        try:
            ok = has_our_deny(p, sid)
            states.append("%s: %s" % (os.path.basename(p),
                                      T("已保护", "protected") if ok
                                      else T("未写入拒绝执行权限", "DENY execute not applied")))
        except OSError as e:
            states.append("%s: %s" % (os.path.basename(p),
                                      T("读取权限失败(Win32 err=%s)",
                                        "failed to read ACL (Win32 err=%s)") % _win_errno(e)))
    lines.append(T("各 DLL 实际状态：%s", "Per-DLL status: %s")
                 % ("; ".join(states) if states else T("未找到覆盖层 DLL", "no overlay DLL found")))

    # 2) Precise root-cause signals.
    runas_err = DIAG.get("runas_error")
    if runas_err is not None:
        lines.append(T("提权请求（UAC）结果：失败，Win32 错误 %d（%s）",
                       "Elevation (UAC) result: failed, Win32 error %d (%s)")
                     % (runas_err, err_desc(runas_err)))
        if runas_err == ERROR_CANCELLED:
            lines.append(T("  → 已确认：UAC 弹窗被点了「否」或提权被取消。点「重试」后会再次弹窗，请点「是」。",
                           "  -> Confirmed: UAC prompt was denied/cancelled. Click Retry to prompt again, then click Yes."))
    elif DIAG.get("elevated_exit") is not None:
        lines.append(T("提权子进程退出码：%d", "Elevated child exit code: %d")
                     % DIAG["elevated_exit"])
    else:
        lines.append(T("提权请求（UAC）：未触发（直接写入即失败）",
                       "Elevation (UAC): not triggered (direct write failed immediately)"))

    errs = DIAG.get("direct_errors", [])
    if errs:
        seen = sorted(set((act, eno) for act, _, eno in errs))
        for act, eno in seen:
            lines.append(T("ACL 操作 %s 失败：Win32 错误 %s（%s）",
                           "ACL operation %s failed: Win32 error %s (%s)")
                         % (act, eno, err_desc(eno)))
        codes = set(eno for _, _, eno in errs)
        if 5 in codes:
            lines.append(T("  → 错误 5 可能来自：安全软件（Windows Defender / 第三方杀软）实时拦截，"
                           "或 Steam 目录 ACL 被特殊锁定。两者在 Windows 报错相同，需按下方步骤核实。",
                           "  -> Error 5 can come from real-time security software (Windows Defender / "
                           "3rd-party AV) or a locked Steam directory ACL. Windows reports the same code "
                           "for both; verify using the steps below."))
    return "\n".join(lines)


def message_box(title, text, retry=False):
    """Show a modal message box; return IDRETRY/IDCANCEL when retry=True."""
    try:
        flags = MB_RETRYCANCEL | MB_ICONERROR if retry else MB_OK | MB_ICONERROR
        return user32.MessageBoxW(None, text, title, flags)
    except Exception as e:
        log("WARN", "could not display message box: %r" % e)
        return IDCANCEL


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def _acl_snapshot(path):
    """Raw snapshot of all ACEs as (type, flags, mask, sid_bytes) tuples."""
    p_sd, _, aces = enumerate_aces(path)
    try:
        out = []
        for (_, t, f, m, s) in aces:
            sid_raw = ctypes.string_at(s, advapi32.GetLengthSid(s)) if (s and s.value) else b""
            out.append((t, f, m, sid_raw))
        return out
    finally:
        kernel32.LocalFree(p_sd)


def selftest():
    """Exercise ACL add/remove/idempotency and Job Object wait (no Steam files touched)."""
    # --- Part A: ACL logic ---
    sid = current_user_sid()
    fd, path = tempfile.mkstemp(prefix="d2steam_selftest_")
    os.close(fd)
    try:
        def state():
            return has_our_deny(path, sid)
        before = _acl_snapshot(path)
        assert state() is False, "initial state should be unprotected"
        add_deny(path, sid)
        assert state() is True, "add_deny did not set our ACE"
        add_deny(path, sid)  # idempotent
        assert state() is True, "add_deny not idempotent"
        p_sd, _, aces = enumerate_aces(path)
        try:
            ours = sum(1 for (_, t, f, m, s) in aces
                       if is_our_deny(t, f, m, s, sid))
            assert ours == 1, "expected exactly 1 our-ACE, got %d" % ours
        finally:
            kernel32.LocalFree(p_sd)
        remove_deny(path, sid)
        assert state() is False, "remove_deny did not clear our ACE"
        remove_deny(path, sid)  # idempotent
        assert state() is False, "remove_deny not idempotent"
        after = _acl_snapshot(path)
        assert before == after, "ACL not restored to exact original state"
        print("SELFTEST A OK: add/remove DENY, idempotency, exact ACL restore")
    finally:
        os.remove(path)

    # --- Part B: Job Object process-tree wait ---
    # When frozen, sys.executable is D2steam.exe itself, so use cmd.exe to
    # spawn a detached child instead of re-entering our own main().
    if getattr(sys, "frozen", False):
        cmdline = subprocess.list2cmdline(
            ["cmd.exe", "/c", "start /b cmd.exe /c ping -n 2 127.0.0.1 >nul"])
    else:
        code = (
            "import subprocess,sys;"
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(0.6)']);"
            "sys.exit(0)"
        )
        cmdline = subprocess.list2cmdline([sys.executable, "-c", code])
    launch_and_wait(cmdline, os.getcwd())
    print("SELFTEST B OK: Job Object waited for child process tree to exit")

    # --- Part C: target discovery ---
    steam, renderers = find_renderers()
    print("SELFTEST C OK: steam=%s renderers=%s" % (steam, [os.path.basename(r) for r in renderers]))


def show_failure_and_wait(headline):
    """On startup failure: show console, allow closing, stay open for diagnosis."""
    open_startup_console()
    _enable_console_close()  # allow user to close the window once done reading
    write_console("\n" + "=" * 56 + "\n")
    write_console(T("[启动失败] %s\n", "[STARTUP FAILED] %s\n") % headline)
    write_console(T("窗口不会自动关闭，可查看上方日志排错；关闭此窗口即可退出。\n",
                    "This window stays open for diagnosis; read the log above and close it to exit.\n"))
    write_console("=" * 56 + "\n")
    log("ERROR", "startup failed; holding console: %s" % headline)
    # Keep process alive until the user closes the console window.
    while True:
        time.sleep(0.5)
    return 1


def restore_with_retry(renderers, sid, attempts=4, delay=0.4):
    """Exit self-heal: remove our DENY ACE, retrying briefly if a crashing game
    still holds a transient lock on the DLL."""
    for i in range(attempts):
        if apply_acl("restore", renderers, sid):
            return True
        EXIT_INFO["restore_retries"] = i + 1
        if i + 1 < attempts:
            log("WARN", "restore attempt %d/%d did not fully clear; retrying in %.1fs"
                % (i + 1, attempts, delay))
            time.sleep(delay)
    return False


_SHUTDOWN_BANNER = False


def on_game_exiting():
    """Called when the game starts exiting (launcher gone, children may linger)."""
    global _SHUTDOWN_BANNER
    open_shutdown_console()
    if not _SHUTDOWN_BANNER:
        _SHUTDOWN_BANNER = True
        write_console("\n" + "=" * 56 + "\n")
        write_console(T("  D2steam - 游戏退出收尾中\n", "  D2steam - finishing game shutdown\n"))
        write_console("=" * 56 + "\n")
    write_console(T("[收尾 1/3] 检测到游戏退出，等待所有子进程完全结束...\n",
                    "[1/3] Game exit detected, waiting for all child processes to finish...\n"))


def show_shutdown_and_wait(restore_ok, exit_mode, headline_extra=""):
    """Show exit-phase status, then auto-close (success) or hold for diagnosis.

    Close (X / Alt+F4) stays disabled throughout so a stray click or prank
    cannot interrupt cleanup; on failure Close is restored so the user can exit.
    """
    global _SHUTDOWN_BANNER
    open_shutdown_console()
    if not _SHUTDOWN_BANNER:
        _SHUTDOWN_BANNER = True
        write_console("\n" + "=" * 56 + "\n")
        write_console(T("  D2steam - 游戏退出收尾中\n", "  D2steam - finishing game shutdown\n"))
        write_console("=" * 56 + "\n")
    if EXIT_INFO["force_cleaned"]:
        write_console(T("[收尾 2/3] 检测到异常退出（崩溃/残留进程），已清理残留进程树\n",
                        "[2/3] Abnormal exit detected (crash/lingering processes); cleaned up process tree\n"))
    elif exit_mode == "job_clean":
        write_console(T("[收尾 2/3] 所有游戏进程已彻底退出（进程树干净结束）\n",
                        "[2/3] All game processes exited cleanly (process tree ended)\n"))
    else:
        write_console(T("[收尾 2/3] 启动器已退出，按启动器句柄判定结束\n",
                        "[2/3] Launcher exited; completion determined by launcher handle\n"))
    if EXIT_INFO["restore_retries"]:
        write_console(T("            还原时遇到短暂占用，已自动重试 %d 次并成功\n",
                        "            Brief lock during restore; auto-retried %d times and succeeded\n")
                      % EXIT_INFO["restore_retries"])
    if restore_ok:
        write_console(T("[收尾 3/3] Steam 覆盖层权限已精确还原，覆盖层恢复正常\n",
                        "[3/3] Steam overlay ACL restored exactly; overlay back to normal\n"))
        if headline_extra:
            write_console("            %s\n" % headline_extra)
        write_console(T("收尾完成，窗口即将自动关闭。\n",
                        "Shutdown complete, closing shortly.\n"))
        write_console("=" * 56 + "\n")
        log("INFO", "done")
        _wait_until(SHUTDOWN_TOTAL_SEC)
        close_startup_console()
        return 0
    # Restore incomplete: keep window for diagnosis and re-enable Close.
    write_console(T("[收尾 3/3] 权限还原未完全成功！\n",
                    "[3/3] ACL restore did not fully succeed!\n"))
    if headline_extra:
        write_console("            %s\n" % headline_extra)
    write_console(T("下次启动游戏时会自动自愈（先清理残留保护再重新加保护）。\n",
                    "Next launch will self-heal (clear leftover protection, then re-apply).\n"))
    write_console(T("已恢复关闭按钮，查看完毕后点 X 退出。\n",
                    "Close button re-enabled; click X when done reading.\n"))
    write_console("=" * 56 + "\n")
    log("ERROR", "shutdown restore incomplete; holding console")
    _enable_console_close()
    while True:
        time.sleep(0.5)


def main():
    global LOG_PATH
    args = sys.argv[1:]

    if args == ["--selftest"]:
        selftest()
        return 0

    # Elevated helper mode (invoked by run_elevated).
    if len(args) == 2 and args[0] == "--elevated" and args[1] in ("protect", "restore"):
        _, renderers = find_renderers()
        sid = current_user_sid()
        fn = add_deny if args[1] == "protect" else remove_deny
        for p in renderers:
            fn(p, sid)
        return 0

    # Single mode (fail-closed): protection failure always aborts launch with a
    # diagnostic dialog + self-repair button. Ignore a leftover --strict token
    # so an old launch option never gets mistaken for the launcher path.
    args = [a for a in args if a != "--strict"]

    launcher = args[0] if args else ""
    game_dir = os.path.dirname(os.path.abspath(launcher)) if launcher else os.getcwd()
    LOG_PATH = os.path.join(game_dir, "D2steam.log")

    # Always show startup console with Close disabled; auto-dismiss on success.
    open_startup_console()
    log("INFO", "startup; launcher=%s" % (launcher or "(none)"))
    write_console(T("[1/3] 自愈并检查 Steam 覆盖层...\n",
                    "[1/3] Self-healing and checking Steam overlay...\n"))
    _wait_until(1 * STEP_PACE_SEC)

    _, renderers = find_renderers()
    if not renderers:
        log("ERROR", "no Steam overlay renderer DLLs found")
        message_box(
            T("D2steam - 无法屏蔽 Steam 覆盖层", "D2steam - cannot block Steam overlay"),
            T("未找到 Steam 覆盖层渲染器 DLL（GameOverlayRenderer*.dll），"
              "无法设置保护，已中止启动，避免覆盖层注入导致帧数异常。\n\n"
              "请确认 Steam 客户端文件完整（Steam → 帮助 → 检查 Steam 客户端文件完整性），"
              "完成后重新从 Steam 启动游戏。\n\n"
              "日志：%s",
              "Steam overlay renderer DLLs (GameOverlayRenderer*.dll) were not found, "
              "so protection could not be applied. Launch aborted to avoid overlay "
              "injection hurting FPS.\n\n"
              "Verify Steam client file integrity (Steam -> Help -> Verify integrity of "
              "Steam files), then launch the game from Steam again.\n\n"
              "Log: %s") % (LOG_PATH or T("(无)", "(none)")),
        )
        return show_failure_and_wait(T("未找到 GameOverlayRenderer*.dll",
                                       "GameOverlayRenderer*.dll not found"))

    sid = current_user_sid()

    while True:
        reset_diag()
        # 1) Self-heal: clear any leftover DENY from an interrupted session.
        apply_acl("restore", renderers, sid)
        # 2) Protect: add exact DENY EXECUTE for current user.
        write_console(T("[2/3] 屏蔽 Steam 覆盖层渲染器...\n",
                        "[2/3] Blocking Steam overlay renderers...\n"))
        _wait_until(2 * STEP_PACE_SEC)
        protected = apply_acl("protect", renderers, sid)
        if protected:
            break

        # Protection failed: undo any partial protection, then offer a
        # self-repair (retry) button with precise diagnostics.
        apply_acl("restore", renderers, sid)
        reason = diagnose_protection(renderers, sid)
        log("ERROR", "protection failed; %s" % reason)
        choice = message_box(
            T("D2steam - 无法屏蔽 Steam 覆盖层", "D2steam - cannot block Steam overlay"),
            T("无法为 Steam 覆盖层 DLL 设置拒绝执行权限，已中止启动，"
               "避免覆盖层注入导致游戏帧数异常。\n\n"
               "【精确诊断】\n%s\n\n"
               "【处理建议】\n"
               "  1) 若为 UAC 被拒：点「重试」重新请求权限，弹窗出现时点「是」；\n"
               "  2) 若为错误 5：打开 Windows 安全中心 → 病毒和威胁防护 → 保护历史记录，"
               "看是否隔离/拦截了 D2steam.exe 或 GameOverlayRenderer64.dll，放行后点「重试」；\n"
               "  3) 若仍失败：Steam → 帮助 → 检查 Steam 客户端文件完整性，再点「重试」。\n\n"
               "点「重试」= 自修复（重新尝试加保护，成功后直接进游戏）；\n"
               "点「取消」= 放弃本次启动。\n\n"
               "日志：%s",
               "Could not set DENY EXECUTE on the Steam overlay DLLs. Launch aborted "
               "to avoid overlay injection hurting FPS.\n\n"
               "[Precise diagnosis]\n%s\n\n"
               "[What to do]\n"
               "  1) UAC denied: click Retry to request elevation again, then click Yes;\n"
               "  2) Error 5: open Windows Security -> Virus & threat protection -> "
               "Protection history, check whether D2steam.exe or GameOverlayRenderer64.dll "
               "was quarantined/blocked, allow it, then click Retry;\n"
               "  3) Still failing: Steam -> Help -> Verify integrity of Steam files, "
               "then click Retry.\n\n"
               "Retry = self-repair (re-apply protection, then enter game on success);\n"
               "Cancel = abort this launch.\n\n"
               "Log: %s") % (reason, LOG_PATH or T("(无)", "(none)")),
            retry=True,
        )
        if choice != IDRETRY:
            log("INFO", "user cancelled / intentional abort (no game launched)")
            return show_failure_and_wait(T("保护失败，用户取消启动",
                                           "Protection failed; user cancelled launch"))
        log("INFO", "user requested self-repair, retrying protection")

    write_console(T("[3/3] 启动命运2...\n", "[3/3] Launching Destiny 2...\n"))
    _wait_until(3 * STEP_PACE_SEC)
    try:
        cmdline = subprocess.list2cmdline(args)
        exit_mode = launch_and_wait(cmdline, game_dir,
                                    on_started=finish_startup_console,
                                    on_exiting=on_game_exiting)
    except OSError as e:
        # Still clear any protection we added before reporting startup failure.
        apply_acl("restore", renderers, sid)
        return show_failure_and_wait(T("启动游戏进程失败：%s", "Failed to start game process: %s") % e)

    # 3) Restore (self-healing): remove only our DENY ACE, whatever happened.
    EXIT_INFO["restore_retries"] = 0
    restore_ok = restore_with_retry(renderers, sid)
    return show_shutdown_and_wait(restore_ok, exit_mode)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        try:
            log("ERROR", "unhandled exception: %r" % exc)
        except Exception:
            pass
        sys.exit(1)
