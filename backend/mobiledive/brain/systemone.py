"""OpenCode Go SystemOne decision model client (gemini-decision-*).

SystemOne is a fast, single-shot decision API: you give it a state (text plus
an optional screenshot) and one or more typed questions (``choice`` / ``noul``
/ ``score``); it returns the answer with probabilities and confidence.  This
client keeps a pooled HTTP(S) connection alive across calls so repeated fast
loop decisions skip the TLS handshake, and retries transient failures.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any

from ..config import DecisionConfig
from ..imageutil import data_url
from ..types import DecisionResult
from .base import BrainError


class DecisionError(BrainError):
    """The SystemOne decision request failed."""


class SystemOneClient:
    name = "systemone"

    def __init__(self, cfg: DecisionConfig, api_key: str = ""):
        self.cfg = cfg
        self._explicit_key = api_key
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._conn_key: tuple[str, str, int] | None = None
        self._endpoint_parsed: tuple[str, str, int, str] | None = None

    # -- configuration ----------------------------------------------------
    def api_key(self) -> str:
        return (
            self._explicit_key
            or self.cfg.api_key
            or os.environ.get("MOBILEDIVE_DECISION_API_KEY")
            or os.environ.get("OPENCODE_API_KEY")
            or ""
        )

    def endpoint(self) -> str:
        base = (self.cfg.endpoint or "").strip().rstrip("/")
        if not base:
            base = "https://opencode.ai/inference/go/systemone/v1/systemone"
        if "/chat/completions" in base:
            base = base.split("/chat/completions", 1)[0]
        if "opencode.ai" in base:
            if base.endswith("/systemone/v1/systemone"):
                return base
            if base.endswith("/inference/go"):
                return base + "/systemone/v1/systemone"
            if base.endswith("/systemone/v1"):
                return base + "/systemone"
        return base

    def _parsed(self) -> tuple[str, str, int, str]:
        if self._endpoint_parsed is not None:
            return self._endpoint_parsed
        parsed = urllib.parse.urlsplit(self.endpoint())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise DecisionError(f"无效的 decision.endpoint: {self.cfg.endpoint!r}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self._endpoint_parsed = (parsed.scheme, parsed.hostname, port, path)
        return self._endpoint_parsed

    # -- connection -------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            self._close_conn()

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None
        self._conn_key = None

    def _ensure_conn(self) -> http.client.HTTPConnection:
        scheme, host, port, _ = self._parsed()
        key = (scheme, host, port)
        if self._conn is not None and self._conn_key == key:
            return self._conn
        self._close_conn()
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=float(self.cfg.timeout), context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=float(self.cfg.timeout))
        self._conn = conn
        self._conn_key = key
        return conn

    def _post_json(self, body: dict[str, Any]) -> dict[str, Any]:
        key = self.api_key()
        if not key:
            raise DecisionError(
                "未配置 Decision API key：请在 [decision].api_key 填写，或设置 MOBILEDIVE_DECISION_API_KEY / OPENCODE_API_KEY。"
            )
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        _, _, _, path = self._parsed()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"mobiledive/{self._version()}",
            "Authorization": f"Bearer {key}",
            "Connection": "keep-alive",
        }
        retries = max(0, int(self.cfg.max_retries))
        last_error = ""
        with self._lock:
            for attempt in range(retries + 1):
                conn = self._ensure_conn()
                try:
                    conn.request("POST", path, body=data, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    status = resp.status
                    if status < 200 or status >= 300:
                        detail = raw[:500].decode("utf-8", errors="replace").strip()
                        message = f"HTTP {status}" + (f": {detail[:300]}" if detail else "")
                        if status in {408, 409, 425, 429, 500, 502, 503, 504} and attempt < retries:
                            last_error = message
                            self._close_conn()
                            time.sleep(min(2.0, 0.5 * (attempt + 1)))
                            continue
                        raise DecisionError(message)
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError as exc:
                        raise DecisionError(f"Decision 响应不是合法 JSON: {exc}") from exc
                    if not isinstance(obj, dict):
                        raise DecisionError("Decision 响应不是 JSON 对象")
                    return obj
                except DecisionError:
                    raise
                except (http.client.HTTPException, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    self._close_conn()
                    if attempt < retries:
                        time.sleep(min(2.0, 0.5 * (attempt + 1)))
                        continue
                    raise DecisionError(f"Decision 请求失败（重试 {retries + 1} 次）：{last_error}") from exc
        raise DecisionError(f"Decision 请求失败（重试 {retries + 1} 次）：{last_error}")

    @staticmethod
    def _version() -> str:
        try:
            from .. import __version__

            return __version__
        except Exception:
            return "0"

    # -- public API -------------------------------------------------------
    def ask(
        self,
        state_text: str,
        questions: dict[str, dict[str, Any]],
        image: bytes | None = None,
        mime: str = "image/jpeg",
    ) -> dict[str, Any]:
        """Ask one or more typed questions about a text + optional image state."""
        if not isinstance(questions, dict) or not questions:
            raise DecisionError("至少需要一个 decision question")
        if image is not None:
            state: Any = [
                {"type": "text", "text": state_text or "请根据图片回答下面的问题。"},
                {"type": "image_url", "image_url": {"url": data_url(image, mime)}},
            ]
        else:
            state = state_text or ""
        body = {"model": self.cfg.model, "state": state, "questions": questions}
        started = time.monotonic()
        obj = self._post_json(body)
        latency_ms = (time.monotonic() - started) * 1000.0
        raw_answers = obj.get("answers") if isinstance(obj.get("answers"), dict) else {}
        answers: dict[str, DecisionResult] = {}
        for qid in questions:
            entry = raw_answers.get(qid)
            if not isinstance(entry, dict):
                entry = {}
            probs: dict[str, float] = {}
            if isinstance(entry.get("probabilities"), dict):
                for k, v in entry["probabilities"].items():
                    try:
                        probs[str(k)] = float(v)
                    except (TypeError, ValueError):
                        continue
            choice = entry.get("choice")
            if choice is None:
                choice = entry.get("value", "")
            noul_val = entry.get("noul")
            noul: bool | None = None
            if isinstance(noul_val, bool):
                noul = noul_val
            elif isinstance(noul_val, (int, float)):
                noul = bool(noul_val)
            try:
                confidence = float(entry.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            answers[qid] = DecisionResult(
                question_id=qid,
                choice="" if choice is None else str(choice),
                noul=noul,
                confidence=confidence,
                probabilities=probs,
                raw=entry,
            )
        return {
            "model": str(obj.get("model") or self.cfg.model),
            "answers": answers,
            "usage": obj.get("usage") if isinstance(obj.get("usage"), dict) else {},
            "latency_ms": latency_ms,
            "raw": obj,
        }

    def choose(
        self,
        question_id: str,
        instructions: str,
        criteria: dict[str, str],
        state_text: str,
        image: bytes | None = None,
        mime: str = "image/jpeg",
    ) -> DecisionResult:
        """Ask a single-choice question; returns the answer for ``question_id``."""
        question = {"type": "choice", "instructions": instructions, "criteria": criteria}
        result = self.ask(state_text, {question_id: question}, image=image, mime=mime)
        return result["answers"][question_id]

    def noul(self, question_id: str, instructions: str, state_text: str, image: bytes | None = None, mime: str = "image/jpeg") -> DecisionResult:
        """Ask a yes/no (noul) question."""
        result = self.ask(state_text, {question_id: {"type": "noul", "instructions": instructions}}, image=image, mime=mime)
        return result["answers"][question_id]