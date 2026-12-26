"""Optionally start llama-server with the app (hidden window, log file) and stop it on exit."""
from __future__ import annotations

import logging
import socket
import subprocess
import sys
from urllib.parse import urlparse

log = logging.getLogger("docarchive")


def _port_open(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def start_llm_server(cfg):
    c = cfg.llm
    if not (c.enabled and c.server_exe and c.model_path):
        return None
    import os
    if not (os.path.isfile(c.server_exe) and os.path.isfile(c.model_path)):
        log.warning("LLM 서버 파일이 없음: %s / %s", c.server_exe, c.model_path)
        return None
    u = urlparse(c.base_url)
    host, port = u.hostname or "127.0.0.1", u.port or 8081
    if _port_open(host, port):
        log.info("LLM 서버가 이미 실행 중: %s:%s", host, port)
        return None
    logdir = cfg.app_dir / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    out = open(logdir / "llama-server.log", "ab")
    cmd = [c.server_exe, "-m", c.model_path, "--host", "127.0.0.1", "--port", str(port), *map(str, c.server_args)]
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    except OSError as e:
        log.warning("LLM 서버를 시작하지 못함: %s", e)
        out.close()
        return None
    _bind_to_app(proc)
    log.info("LLM 서버 시작: pid %s", proc.pid)
    return proc


_job = None  # keeps the Windows job handle open for the life of the app


def _bind_to_app(proc) -> None:
    """Windows: put the server we started into a kill-on-close job, so it ends whenever the app ends (even if
    pythonw is killed from Task Manager). A server the user started is never touched."""
    global _job
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if _job is None:
            _job = k32.CreateJobObjectW(None, None)

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

            class EXT(ctypes.Structure):
                _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            info = EXT()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(_job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(_job)
                _job = None
        handle = k32.OpenProcess(0x0101, False, proc.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        ok = bool(_job) and bool(handle) and bool(k32.AssignProcessToJobObject(_job, handle))
        if handle:
            k32.CloseHandle(handle)
        if not ok:
            log.warning("LLM 서버를 앱 수명에 묶지 못함(앱을 강제로 끝내면 서버가 남을 수 있음)")
    except Exception as e:  # never stop the app over this
        log.warning("LLM 서버를 앱 수명에 묶지 못함: %s", e)


def stop_llm_server(proc) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
