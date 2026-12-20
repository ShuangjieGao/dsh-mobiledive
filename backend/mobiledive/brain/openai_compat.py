"""OpenAI-compatible Chat Completions brain (vision + function calling + SSE)."""

from __future__ import annotations

import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterator

from ..config import BrainConfig
from ..types import BrainResult
from .base import Brain, BrainError
from .tools import ToolError, action_from_content, extract_json_object, parse_action

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class _Retryable(Exception):
    pass


def _is_local_url(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(url).hostname or ""
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


class OpenAIBrain(Brain):
    name = "openai"

    def __init__(self, cfg: BrainConfig, retry_sleep: Callable[[float], None] | None = None):
        self.cfg = cfg
        self._sleep = retry_sleep or time.sleep
        self._session_id = "mobiledive-" + secrets.token_hex(12)

    # -- helpers ----------------------------------------------------------
    def _api_key(self) -> str:
        return self.cfg.api_key or os.environ.get("MOBILEDIVE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""

    def _endpoint(self) -> str:
        base = (self.cfg.base_url or "").strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def _build_body(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "stream": bool(self.cfg.stream),
        }
        if self.cfg.temperature is not None:
            body["temperature"] = self.cfg.temperature
        if self.cfg.max_tokens:
            body["max_tokens"] = self.cfg.max_tokens
        if isinstance(self.cfg.extra, dict):
            for k, v in self.cfg.extra.items():
                if k not in ("model", "messages", "tools", "stream"):
                    body[k] = v
        return body

    def _request(self, body: dict[str, Any], api_key: str) -> urllib.request.Request:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
            "User-Agent": "mobiledive/0.1",
        }
        if isinstance(self.cfg.headers, dict):
            for key, value in self.cfg.headers.items():
                headers[str(key)] = str(value)
        # OpenCode Go requires a stable per-conversation session header.
        if "x-opencode-session" not in {k.lower() for k in headers} and "opencode.ai" in self._endpoint():
            headers["x-opencode-session"] = self._session_id
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return urllib.request.Request(self._endpoint(), data=data, headers=headers, method="POST")

    # -- one attempt ------------------------------------------------------
    def _call_once(self, body: dict[str, Any], api_key: str, on_text: Callable[[str], None] | None):
        req = self._request(body, api_key)
        try:
            resp = urllib.request.urlopen(req, timeout=self.cfg.timeout)
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read()[:500].decode("utf-8", errors="replace").strip()
            except Exception:
                detail = ""
            message = f"HTTP {exc.code}"
            if detail:
                message += f": {detail[:300]}"
            if exc.code in RETRY_STATUS:
                raise _Retryable(message) from exc
            raise BrainError(message) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise _Retryable(str(exc)) from exc

        with resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if body.get("stream") and "text/event-stream" in content_type:
                return self._consume_stream(resp, on_text)
            raw = resp.read()
        return self._consume_json(raw)

    def _consume_stream(self, resp, on_text: Callable[[str], None] | None):
        content_parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        usage: dict[str, Any] | None = None
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip() if isinstance(raw_line, bytes) else str(raw_line).strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk, dict) and chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or choice.get("message") or {}
                text = delta.get("content")
                if isinstance(text, str) and text:
                    content_parts.append(text)
                    if on_text:
                        on_text(text)
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", 0)
                    entry = calls.setdefault(idx, {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] = self._merge_name(entry["name"], str(fn["name"]))
                    if isinstance(fn.get("arguments"), str):
                        entry["args"] += fn["arguments"]
                    elif isinstance(fn.get("arguments"), dict):
                        entry["args"] = json.dumps(fn["arguments"], ensure_ascii=False)
        content = "".join(content_parts)
        name, args_raw = self._first_call(calls)
        return content, name, args_raw, usage

    @staticmethod
    def _merge_name(current: str, piece: str) -> str:
        # Most providers send the name once; a few stream it in fragments.
        if not current:
            return piece
        if piece.startswith(current):
            return piece
        return current + piece

    @staticmethod
    def _first_call(calls: dict[int, dict[str, str]]) -> tuple[str, str]:
        if not calls:
            return "", ""
        for idx in sorted(calls):
            entry = calls[idx]
            if entry.get("name"):
                return entry["name"], entry.get("args", "")
        return "", ""

    @staticmethod
    def _consume_json(raw: bytes):
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise BrainError(f"响应不是合法 JSON: {exc}") from exc
        choices = obj.get("choices") if isinstance(obj, dict) else None
        if not choices:
            error = obj.get("error") if isinstance(obj, dict) else None
            if error:
                msg = error.get("message") if isinstance(error, dict) else str(error)
                raise BrainError(f"模型返回错误: {msg}")
            raise BrainError("响应缺少 choices")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        if not isinstance(content, str):
            content = ""
        name, args_raw = "", ""
        tool_calls = message.get("tool_calls") or []
        if tool_calls and isinstance(tool_calls[0], dict):
            fn = tool_calls[0].get("function") or {}
            name = str(fn.get("name") or "")
            arguments = fn.get("arguments")
            if isinstance(arguments, dict):
                args_raw = json.dumps(arguments, ensure_ascii=False)
            elif isinstance(arguments, str):
                args_raw = arguments
        return content, name, args_raw, obj.get("usage")

    # -- streaming dispatch -----------------------------------------------
    def _open_stream(self, body: dict[str, Any], api_key: str):
        last_error = ""
        for attempt in range(3):
            req = self._request(body, api_key)
            try:
                return urllib.request.urlopen(req, timeout=self.cfg.timeout)
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read()[:500].decode("utf-8", errors="replace").strip()
                except Exception:
                    detail = ""
                message = f"HTTP {exc.code}"
                if detail:
                    message += f": {detail[:300]}"
                if exc.code in RETRY_STATUS:
                    last_error = message
                    if attempt < 2:
                        self._sleep(1.2 * (attempt + 1))
                        continue
                    raise BrainError(f"模型请求失败（重试 3 次）：{last_error}") from exc
                raise BrainError(message) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = str(exc)
                if attempt < 2:
                    self._sleep(1.2 * (attempt + 1))
                    continue
                raise BrainError(f"模型请求失败（重试 3 次）：{last_error}") from exc
        raise BrainError(f"模型请求失败（重试 3 次）：{last_error}")

    @staticmethod
    def _parse_call(name: str, raw_args: str, text: str, usage: dict[str, Any] | None = None) -> BrainResult:
        raw = raw_args.strip() or "{}"
        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError:
            parsed = extract_json_object(raw)
            if parsed is None:
                return BrainResult(
                    action=None, text=text, usage=usage,
                    error=f"工具 {name} 的参数不是合法 JSON: {raw[:120]}",
                )
        try:
            return BrainResult(action=parse_action(name, parsed), text=text, usage=usage)
        except ToolError as exc:
            return BrainResult(action=None, text=text, usage=usage, error=f"工具调用无效（{name}）：{exc}")

    def _stream_action_results(self, resp, on_text: Callable[[str], None] | None) -> Iterator[BrainResult]:
        """Yield each tool call the moment its JSON arguments become complete."""
        content_parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        yielded: set[int] = set()
        usage: dict[str, Any] | None = None
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip() if isinstance(raw_line, bytes) else str(raw_line).strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk, dict) and chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or choice.get("message") or {}
                text = delta.get("content")
                if isinstance(text, str) and text:
                    content_parts.append(text)
                    if on_text:
                        on_text(text)
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = int(tc.get("index", 0))
                    entry = calls.setdefault(idx, {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] = self._merge_name(entry["name"], str(fn["name"]))
                    if isinstance(fn.get("arguments"), str):
                        entry["args"] += fn["arguments"]
                    elif isinstance(fn.get("arguments"), dict):
                        entry["args"] = json.dumps(fn["arguments"], ensure_ascii=False)
            # Emit any tool call whose arguments now parse: first complete action wins latency.
            for idx in sorted(calls):
                if idx in yielded:
                    continue
                entry = calls[idx]
                name, raw_args = entry.get("name", ""), entry.get("args", "")
                if not name or not raw_args.strip():
                    continue
                try:
                    json.loads(raw_args)
                except json.JSONDecodeError:
                    continue
                yielded.add(idx)
                yield self._parse_call(name, raw_args, "".join(content_parts), usage)

        if not yielded:
            content = "".join(content_parts)
            if content.strip():
                action, error = action_from_content(content)
                yield BrainResult(action=action, text=content, usage=usage, error=error or "")
                return
            # Some providers send arguments as "" for zero-argument tools.
            for idx in sorted(calls):
                entry = calls[idx]
                if entry.get("name"):
                    yield self._parse_call(entry["name"], entry.get("args", ""), content, usage)
                    return
            yield BrainResult(action=None, text=content, usage=usage)

    def stream_decide(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None] | None = None,
    ) -> Iterator[BrainResult]:
        api_key = self._api_key()
        if not api_key and not _is_local_url(self.cfg.base_url):
            raise BrainError(
                "未配置模型 API key：请在配置文件 [brain].api_key 填写，或设置环境变量 MOBILEDIVE_API_KEY / OPENAI_API_KEY。"
            )
        if not self.cfg.stream:
            yield self.decide(messages, tools, on_text=on_text)
            return
        body = self._build_body(messages, tools)
        resp = self._open_stream(body, api_key)
        with resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in content_type:
                yield from self._stream_action_results(resp, on_text)
                return
            raw = resp.read()
        yield self._consume_json(raw)

    # -- public API -------------------------------------------------------
    def decide(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None] | None = None,
    ) -> BrainResult:
        api_key = self._api_key()
        if not api_key and not _is_local_url(self.cfg.base_url):
            raise BrainError(
                "未配置模型 API key：请在配置文件 [brain].api_key 填写，或设置环境变量 MOBILEDIVE_API_KEY / OPENAI_API_KEY。"
            )
        body = self._build_body(messages, tools)
        last_error = ""
        for attempt in range(3):
            try:
                content, name, args_raw, usage = self._call_once(body, api_key, on_text)
                break
            except _Retryable as exc:
                last_error = str(exc)
                if attempt < 2:
                    self._sleep(1.2 * (attempt + 1))
            except BrainError:
                raise
        else:
            raise BrainError(f"模型请求失败（重试 3 次）：{last_error}")

        if name:
            raw_args = args_raw.strip() or "{}"
            parsed_args: Any
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError:
                parsed_args = extract_json_object(raw_args)
                if parsed_args is None:
                    return BrainResult(
                        action=None,
                        text=content,
                        usage=usage,
                        error=f"工具 {name} 的参数不是合法 JSON: {raw_args[:120]}",
                    )
            try:
                action = parse_action(name, parsed_args)
                return BrainResult(action=action, text=content, usage=usage)
            except ToolError as exc:
                return BrainResult(action=None, text=content, usage=usage, error=f"工具调用无效（{name}）：{exc}")

        if content.strip():
            action, error = action_from_content(content)
            if action is not None:
                return BrainResult(action=action, text=content, usage=usage)
            if error:
                return BrainResult(action=None, text=content, usage=usage, error=error)
        return BrainResult(action=None, text=content, usage=usage)