"""Minimal OpenAI-compatible chat client for a local llama-server / Ollama. JSON output enforced by schema."""
from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager

import httpx

from ..config import LLMConfig


class LLMError(Exception):
    pass


# The screen's requests (search, chat) go first: a background call (classification, grouping) waits while one is in
# flight, so a person waits for one background answer at most, not for the queue behind it. One GPU, one model.
_gate = threading.Condition()
_screen = 0
SCREEN_WAIT = 90.0  # a background call waits at most this long, then goes anyway


@contextmanager
def _turn(screen: bool):
    global _screen
    if not screen:
        with _gate:
            _gate.wait_for(lambda: _screen == 0, timeout=SCREEN_WAIT)
        yield
        return
    with _gate:
        _screen += 1
    try:
        yield
    finally:
        with _gate:
            _screen -= 1
            _gate.notify_all()


class LLMClient:
    def __init__(self, cfg: LLMConfig, *, screen: bool = False):
        self.cfg = cfg
        self.screen = screen  # True: a person is waiting for this answer (search, chat)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    def chat_json(self, system: str, user: str, schema: dict, *, max_tokens: int = 512, timeout: float | None = None) -> dict:
        if not self.enabled:
            raise LLMError("LLM 꺼짐")
        body = {
            "model": self.cfg.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": schema, "strict": True}},
            # Qwen3.x etc.: without this the model spends the budget on reasoning (KBS showed 0 scores)
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            with _turn(self.screen):
                r = httpx.post(self.cfg.base_url.rstrip("/") + "/chat/completions", json=body,
                               headers={"Authorization": f"Bearer {self.cfg.api_key}"},
                               timeout=timeout or self.cfg.timeout, trust_env=False)  # local server, no proxy
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"] or ""
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as e:
            raise LLMError(f"LLM 호출 실패: {type(e).__name__}: {e}") from e
        if not isinstance(content, str):
            raise LLMError("LLM 응답 형식이 다름")
        return parse_json_object(content)


def parse_json_object(text: str) -> dict:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    try:
        v = json.loads(text)
        if isinstance(v, dict):
            return v
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            v = json.loads(m.group(0))
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
    raise LLMError("LLM 응답이 JSON이 아님")
