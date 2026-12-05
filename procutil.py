import ctypes
import os
import subprocess
from ctypes import wintypes

CREATE_NO_WINDOW = 0x08000000

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))


class _BASIC(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _EXT(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BASIC), ("IoInfo", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_job = None


def _get_job():
    global _job
    if _job is None:
        job = _k32.CreateJobObjectW(None, None)
        info = _EXT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        _k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        _job = job
    return _job


def bind_to_app(pid):
    """Child dies automatically when this app exits (even if the console window is closed)."""
    h = _k32.OpenProcess(0x0100 | 0x0001, False, pid)
    if h:
        _k32.AssignProcessToJobObject(_get_job(), h)
        _k32.CloseHandle(h)


class _PROCESS_MEMORY(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
            "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")
    ]


_k32.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY), wintypes.DWORD)


def private_commit_bytes(pid, *, require_app_job=False):
    """Windows Private Bytes. Venv 的实际服务进程须属于本应用的 Job。"""
    handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        if require_app_job:
            member = wintypes.BOOL()
            if not _job or not _k32.IsProcessInJob(handle, _job, ctypes.byref(member)) or not member.value:
                return None
        counters = _PROCESS_MEMORY(cb=ctypes.sizeof(_PROCESS_MEMORY))
        if _k32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return counters.PrivateUsage
        return None
    finally:
        _k32.CloseHandle(wintypes.HANDLE(handle))


def clean_env(extra=None):
    """Strip variables inherited from a Qoder host so qodercli runs as a normal standalone CLI."""
    env = {k: v for k, v in os.environ.items()
           if not (k.upper().startswith("QODER") and k.upper() != "QODER_PERSONAL_ACCESS_TOKEN")
           and k.upper() != "ELECTRON_RUN_AS_NODE"}
    env.update(extra or {})
    return env


def kill_tree(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=CREATE_NO_WINDOW)


# ---- 以桌面用户（非提权）身份启动进程 ----

_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_adv = ctypes.WinDLL("advapi32", use_last_error=True)

_TH32CS_SNAPPROCESS = 0x00000002
_TOKEN_ALL_ACCESS = 0x000F01FF
_SECURITY_IMPERSONATION = 2
_TOKEN_PRIMARY = 1
_SE_PRIVILEGE_ENABLED = 0x00000002
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESHOWWINDOW = 0x00000001
_SW_HIDE = 0
_WAIT_INFINITE = 0xFFFFFFFF
_WAIT_TIMEOUT = 0x00000102
_STILL_ACTIVE = 259


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


class _STARTUPINFO(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


_k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
_k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_k32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_k32.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_k32.CloseHandle.argtypes = (wintypes.HANDLE,)
_k32.GetCurrentProcess.restype = wintypes.HANDLE
_k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
_k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
_adv.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
_adv.DuplicateTokenEx.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int,
                                  ctypes.c_int, ctypes.POINTER(wintypes.HANDLE))
_adv.LookupPrivilegeValueW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(_LUID))
_adv.LookupPrivilegeValueW.restype = wintypes.BOOL
_adv.AdjustTokenPrivileges.argtypes = (wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(_TOKEN_PRIVILEGES),
                                       wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p)
_adv.CreateProcessWithTokenW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPWSTR,
                                         wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                         ctypes.POINTER(_STARTUPINFO), ctypes.POINTER(_PROCESS_INFORMATION))
_adv.CreateProcessWithTokenW.restype = wintypes.BOOL


def is_elevated():
    try:
        return bool(_shell32.IsUserAnAdmin())
    except OSError:
        return False


def _find_explorer_pid():
    snapshot = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot:
        return None
    try:
        entry = _PROCESSENTRY32W(dwSize=ctypes.sizeof(_PROCESSENTRY32W))
        if not _k32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return None
        session = wintypes.DWORD()
        if not _k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
            return None
        while True:
            if entry.szExeFile.lower() == "explorer.exe":
                other = wintypes.DWORD()
                if (_k32.ProcessIdToSessionId(entry.th32ProcessID, ctypes.byref(other))
                        and other.value == session.value):
                    return entry.th32ProcessID
            if not _k32.Process32NextW(snapshot, ctypes.byref(entry)):
                return None
    finally:
        _k32.CloseHandle(snapshot)


def _enable_impersonate():
    token = wintypes.HANDLE()
    if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), 0x0020 | 0x0008, ctypes.byref(token)):
        return
    try:
        luid = _LUID()
        if _adv.LookupPrivilegeValueW(None, "SeImpersonatePrivilege", ctypes.byref(luid)):
            privileges = _TOKEN_PRIVILEGES()
            privileges.PrivilegeCount = 1
            privileges.Privileges[0].Luid = luid
            privileges.Privileges[0].Attributes = _SE_PRIVILEGE_ENABLED
            _adv.AdjustTokenPrivileges(token, False, ctypes.byref(privileges), 0, None, None)
    finally:
        _k32.CloseHandle(token)


class _TokenProcess:
    """Popen 兼容的最小包装：poll / wait / kill，句柄由 GC 或 wait 关闭。"""

    def __init__(self, pid, handle):
        self.pid = int(pid)
        self._handle = handle

    def poll(self):
        if not self._handle:
            return -1
        code = wintypes.DWORD()
        if not _k32.GetExitCodeProcess(self._handle, ctypes.byref(code)):
            return -1
        return None if code.value == _STILL_ACTIVE else int(code.value)

    def wait(self, timeout=None):
        handle = self._handle
        if not handle:
            return self.poll()
        milliseconds = _WAIT_INFINITE if timeout is None else max(0, int(timeout * 1000))
        result = _k32.WaitForSingleObject(handle, milliseconds)
        if result == _WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self.pid, -1 if timeout is None else timeout)
        code = self.poll()
        self.close()
        return code

    def kill(self):
        if self._handle:
            _k32.TerminateProcess(self._handle, 1)

    def close(self):
        if self._handle:
            _k32.CloseHandle(self._handle)
            self._handle = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _spawn_with_explorer_token(argv, cwd=None):
    explorer = _find_explorer_pid()
    if not explorer:
        raise OSError("找不到当前会话的 explorer.exe")
    process = _k32.OpenProcess(0x0400, False, explorer)  # PROCESS_QUERY_INFORMATION
    if not process:
        raise OSError(f"无法打开 explorer.exe（错误 {ctypes.get_last_error()}）")
    source = wintypes.HANDLE()
    try:
        if not _adv.OpenProcessToken(process, 0x0002 | 0x0008, ctypes.byref(source)):
            raise OSError(f"无法读取 explorer.exe 令牌（错误 {ctypes.get_last_error()}）")
    finally:
        _k32.CloseHandle(process)
    duplicate = wintypes.HANDLE()
    try:
        if not _adv.DuplicateTokenEx(source, _TOKEN_ALL_ACCESS, None, _SECURITY_IMPERSONATION,
                                     _TOKEN_PRIMARY, ctypes.byref(duplicate)):
            raise OSError(f"无法复制桌面令牌（错误 {ctypes.get_last_error()}）")
    finally:
        _k32.CloseHandle(source)
    try:
        _enable_impersonate()
        desktop = ctypes.c_wchar_p("winsta0\\default")
        startup = _STARTUPINFO(cb=ctypes.sizeof(_STARTUPINFO), lpDesktop=desktop,
                               dwFlags=_STARTF_USESHOWWINDOW, wShowWindow=_SW_HIDE)
        info = _PROCESS_INFORMATION()
        command = subprocess.list2cmdline([str(part) for part in argv])
        if not _adv.CreateProcessWithTokenW(duplicate, 0, None, command,
                                            _CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW,
                                            None, cwd, ctypes.byref(startup), ctypes.byref(info)):
            raise OSError(f"无法以桌面用户启动进程（错误 {ctypes.get_last_error()}）")
    finally:
        _k32.CloseHandle(duplicate)
    _k32.CloseHandle(info.hThread)
    return _TokenProcess(info.dwProcessId, info.hProcess)


def start_unelevated(argv, cwd=None):
    """启动子进程；进程已提权时改用桌面用户（explorer）令牌，避免管理员环境。

    提权进程启动 Chromium 时 DevTools 端口往往起不来（Edge 158 实测），
    降权到普通桌面用户才能正常无头渲染。返回 (proc, 方式说明)。
    """
    error = ""
    if is_elevated():
        try:
            return _spawn_with_explorer_token(argv, cwd), "explorer-token"
        except OSError as exc:
            error = str(exc)
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
    return proc, f"Popen（降权失败：{error}）" if error else "Popen"
