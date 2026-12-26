"""What the screen can switch: automatic organizing, the AI server, the program itself, starting with Windows."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("docarchive")
TASK = "DocArchive"
STARTUP_LNK = "문서 검색 (자동 시작).lnk"
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
STATE_FILE = "switches.json"  # in app_dir: the screen's 자동 정리 / AI switches survive a restart


def _state_path(app_dir) -> Path:
    return Path(app_dir) / STATE_FILE


def saved_switches(app_dir) -> dict:
    try:
        d = json.loads(_state_path(app_dir).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


_SAVE_LOCK = threading.Lock()  # two switches flipped at once must not lose each other's state


def save_switch(app_dir, key: str, value: bool | None) -> None:
    """Remember a switch (None: forget it, e.g. after a new model was set up: the config decides again)."""
    with _SAVE_LOCK:
        _save_switch(app_dir, key, value)


def _save_switch(app_dir, key: str, value: bool | None) -> None:
    d = saved_switches(app_dir)
    if value is None:
        d.pop(key, None)
    else:
        d[key] = bool(value)
    try:
        p = _state_path(app_dir)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        log.warning("스위치 상태를 저장하지 못함: %s", e)


class Control:
    def __init__(self, cfg, ingestor=None, llm_proc=None):
        self.cfg, self.ingestor, self.llm_proc = cfg, ingestor, llm_proc
        self.server = None          # uvicorn.Server when running as the app (quit needs it)
        self._lock = threading.Lock()
        self._ready = (0.0, False)  # cached "the AI answers" (the screen asks every few seconds)
        saved = saved_switches(cfg.app_dir)  # what the user switched off stays off after a restart
        if saved.get("auto") is False and ingestor is not None:
            ingestor.paused.set()
        if saved.get("ai") is False and cfg.llm.enabled:
            from .llmproc import stop_llm_server
            cfg.llm.enabled = False
            stop_llm_server(llm_proc)
            self.llm_proc = None

    # -------------------------------------------------------------- state
    def state(self) -> dict:
        c = self.cfg.llm
        managed = bool(c.server_exe and c.model_path)
        # the server this program started has ended (crashed, or the model did not fit): say so, not "loading"
        stopped = bool(c.enabled) and managed and (self.llm_proc is None or self.llm_proc.poll() is not None)
        if stopped and self.llm_proc is None and self.ai_ready():
            stopped = False  # a server already running on the port (started before us) answers: it is in use
        return {"auto": not (self.ingestor is not None and self.ingestor.paused.is_set()),
                "ai": {"on": bool(c.enabled), "managed": managed, "stopped": stopped,
                       "ready": bool(c.enabled) and not stopped and self.ai_ready()},
                "can_quit": self.server is not None}

    def ai_ready(self) -> bool:
        t, ok = self._ready
        if time.time() - t > 5:
            from ..ingest.service import ai_alive
            ok = ai_alive(self.cfg)
            self._ready = (time.time(), ok)
        return ok

    # -------------------------------------------------------------- switches
    def set_auto(self, on: bool) -> None:
        if self.ingestor is None:
            return
        (self.ingestor.paused.clear if on else self.ingestor.paused.set)()
        save_switch(self.cfg.app_dir, "auto", on)
        log.info("자동 정리 %s", "켬" if on else "멈춤")

    def set_ai(self, on: bool) -> str | None:
        """None when done, else why not. Off: the server is stopped (memory freed); searching and organizing go on by
        rules, and what the AI would have judged waits in 분류대기 until it is back."""
        from .llmproc import start_llm_server, stop_llm_server
        with self._lock:
            c = self.cfg.llm
            if not on:
                c.enabled = False
                stop_llm_server(self.llm_proc)
                self.llm_proc = None
            else:
                if not (c.server_exe and c.model_path):
                    return "설정에 AI 서버(server_exe, model_path)가 없습니다"
                c.enabled = True
                if self.llm_proc is None or self.llm_proc.poll() is not None:
                    self.llm_proc = start_llm_server(self.cfg)
            self._ready = (0.0, False)
        save_switch(self.cfg.app_dir, "ai", on)
        log.info("AI %s", "켬" if on else "끔")
        return None

    def quit(self) -> bool:
        if self.server is None:
            return False
        threading.Timer(0.5, lambda: setattr(self.server, "should_exit", True)).start()  # after the answer is sent
        return True

    # -------------------------------------------------------------- start with Windows
    def autostart(self) -> str | None:
        """'on' / 'off', or None where it does not apply (not Windows) or cannot be read."""
        if sys.platform != "win32":
            return None
        try:
            r = subprocess.run(["schtasks", "/Query", "/TN", TASK, "/XML"], capture_output=True, timeout=15,
                               creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            r = None
        if r is not None and r.returncode == 0:
            xml = r.stdout.decode("utf-16", "ignore") if r.stdout[:2] in (b"\xff\xfe", b"\xfe\xff") else \
                r.stdout.decode("utf-8", "ignore")
            m = re.search(r"<Settings>.*?<Enabled>(true|false)</Enabled>", xml, re.S)  # locale-independent
            return "off" if m and m.group(1) == "false" else "on"
        return "on" if _startup_lnk().exists() else "off"

    def set_autostart(self, on: bool) -> str | None:
        if sys.platform != "win32":
            return "Windows에서만 쓰는 설정입니다"
        try:
            r = subprocess.run(["schtasks", "/Change", "/TN", TASK, "/ENABLE" if on else "/DISABLE"],
                               capture_output=True, timeout=15, creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            return f"작업 스케줄러를 바꾸지 못함: {e}"
        if r.returncode == 0:
            return None
        lnk = _startup_lnk()  # installed through the Startup folder (task scheduler was blocked)
        if not on and lnk.exists():
            try:
                lnk.unlink()
                return None
            except OSError as e:
                return f"시작프로그램 바로가기를 지우지 못함: {e}"
        return "자동 시작 등록이 없습니다. 켜려면 install.ps1을 다시 실행하세요"


def _startup_lnk() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_LNK
