"""Local HTTP control plane for Mobiledive (used by the DSH plugin).

Runs a loopback-only service around one persistent device backend and the
SystemOne decision client.  Endpoints are deliberately platform-neutral so the
same DSH plugin works on Android/Debian (scrcpy backend), Windows/Linux/macOS
with an ADB-connected phone (adb backend), and the mock backend for tests.
"""

from __future__ import annotations

import base64
import hmac
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__
from .brain.systemone import DecisionError
from .brain.tools import ToolError, parse_action
from .config import AppConfig
from .device.base import DeviceError
from .imageutil import prepare_image
from .loop import ChoiceLoopSpec, run_fast_loop
from .safety import SafetyPolicy


class ServiceError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _json_copy(obj: Any) -> Any:
    """Convert dataclasses / tuples into lossless JSON values."""
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _json_copy(getattr(obj, k)) for k in obj.__dataclass_fields__}
    if isinstance(obj, dict):
        return {str(k): _json_copy(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_copy(v) for v in obj]
    return obj


def _parse_choices(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        out = {str(k): str(v) for k, v in raw.items()}
    elif isinstance(raw, list):
        out = {}
        for item in raw:
            if isinstance(item, str):
                out[item] = item
            elif isinstance(item, dict):
                key = item.get("id", item.get("label", item.get("value")))
                if key is None:
                    raise ServiceError("choices 列表项缺少 id")
                out[str(key)] = str(item.get("description") or item.get("instructions") or item.get("label") or key)
            else:
                raise ServiceError("choices 列表项必须是字符串或对象")
    else:
        raise ServiceError("choices 必须是对象或列表")
    if len(out) < 2:
        raise ServiceError("choice 题至少需要 2 个选项")
    return out


class MobilediveService:
    def __init__(self, cfg: AppConfig, device, decision, device_lock: threading.RLock | None = None):
        self.cfg = cfg
        self.device = device
        self.decision = decision
        self.lock = device_lock or threading.RLock()
        self.safety = SafetyPolicy(cfg.safety)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._jobs_lock = threading.Lock()

    # -- helpers ----------------------------------------------------------
    @property
    def device_lock(self) -> threading.RLock:
        return self.lock

    def _frame_meta(self, frame, capture_ms: float = 0.0, age_ms: float | None = None) -> dict[str, Any]:
        now = time.time()
        captured_at = float(getattr(frame, "captured_at", 0.0) or 0.0)
        if age_ms is None:
            age_ms = max(0.0, (now - captured_at) * 1000.0) if captured_at else 0.0
        return {
            "frame_id": str(getattr(frame, "frame_id", "") or ""),
            "width": int(frame.width),
            "height": int(frame.height),
            "backend": str(getattr(frame, "backend", "") or self.device.name),
            "captured_at": captured_at,
            "age_ms": round(float(age_ms), 1),
            "capture_ms": round(float(capture_ms), 1),
            "changed": bool(getattr(frame, "changed", True)),
        }

    def _capture(self, fresh_ms: float = 0.0):
        with self.lock:
            frame = self.device.capture()
            if fresh_ms > 0 and getattr(frame, "frame_id", ""):
                try:
                    waited = bool(self.device.wait_for_frame(frame.frame_id, timeout=fresh_ms / 1000.0))
                except Exception:
                    waited = False
                if waited:
                    frame = self.device.capture()
            return frame

    # -- health / metrics -------------------------------------------------
    def health(self) -> dict[str, Any]:
        with self.lock:
            try:
                health_status = getattr(self.device, "health_status", None)
                status = health_status() if callable(health_status) else self.device.status()
            except Exception as exc:  # noqa: BLE001
                status = {"ready": False, "reason": str(exc)}
            stream = {}
            if hasattr(self.device, "stream_info"):
                try:
                    stream = self.device.stream_info()
                except Exception:
                    stream = {}
        key = ""
        if self.decision is not None:
            try:
                key = self.decision.api_key()
            except Exception:
                key = ""
        decision_info = {
            "enabled": bool(self.cfg.decision.enabled),
            "model": self.cfg.decision.model,
            "endpoint": self.cfg.decision.endpoint,
            "key_configured": bool(key),
        }
        return {
            "ok": bool(status.get("ready")),
            "service": "mobiledive",
            "version": __version__,
            "device": status,
            "stream": stream,
            "decision": decision_info,
            "config": {
                "device_backend": self.cfg.device.backend,
                "safety": {
                    "confirm_sensitive": self.cfg.safety.confirm_sensitive,
                    "dry_run": self.cfg.safety.dry_run,
                },
                "image_side": self.cfg.decision.image_side,
            },
            "loops_running": sum(1 for j in self._jobs.values() if j.get("status") in ("queued", "running")),
        }

    # -- screenshot -------------------------------------------------------
    def frame_payload(self, payload: dict[str, Any] | None = None, raw: bool = False):
        payload = payload or {}
        fresh_ms = float(payload.get("fresh_ms") or 0.0)
        t0 = time.monotonic()
        frame = self._capture(fresh_ms)
        capture_ms = (time.monotonic() - t0) * 1000.0
        meta = self._frame_meta(frame, capture_ms=capture_ms)
        max_side = int(payload.get("max_side") or self.cfg.image.max_side)
        quality = int(payload.get("quality") or self.cfg.image.jpeg_quality)
        crop = payload.get("crop")
        if isinstance(crop, str) and crop.strip():
            try:
                crop = [int(float(v)) for v in crop.split(",")]
            except ValueError as exc:
                raise ServiceError("crop 必须是 x1,y1,x2,y2") from exc
        if crop is not None and (not isinstance(crop, list) or len(crop) != 4):
            raise ServiceError("crop 必须是 [x1,y1,x2,y2] 归一化坐标")
        try:
            image, mime = prepare_image(frame.png, max_side, quality, crop=crop)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        if raw:
            return image, mime, meta
        return {
            "ok": True,
            "frame": meta,
            "image": {
                "base64": base64.b64encode(image).decode("ascii"),
                "mime": mime,
                "bytes": len(image),
                "max_side": max_side,
            },
            "timings": {"capture_ms": round(capture_ms, 1)},
        }

    # -- one-shot decision ------------------------------------------------
    def decide_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not payload:
            raise ServiceError("decide 需要 JSON 请求体")
        if not self.cfg.decision.enabled:
            raise ServiceError("decision 已在配置中禁用（[decision].enabled = false）", 503)
        if self.decision is None:
            raise ServiceError("Decision 客户端不可用", 503)

        question_id = str(payload.get("question_id") or "next")
        raw_questions = payload.get("questions")
        if isinstance(raw_questions, dict) and raw_questions:
            questions = raw_questions
        else:
            qtype = str(payload.get("type") or "choice").strip().lower()
            instructions = str(
                payload.get("question")
                or payload.get("instructions")
                or ("根据当前屏幕，下一步应该选择哪个选项？" if qtype == "choice" else "请根据当前屏幕回答。")
            )
            if qtype == "choice":
                choices = _parse_choices(payload.get("choices") if payload.get("choices") is not None else payload.get("criteria"))
                question: dict[str, Any] = {"type": "choice", "instructions": instructions, "criteria": choices}
            elif qtype == "noul":
                question = {"type": "noul", "instructions": instructions}
            elif qtype == "score":
                criteria = payload.get("criteria")
                if criteria is None:
                    raise ServiceError("score 题需要 criteria")
                question = {"type": "score", "instructions": instructions, "criteria": criteria}
            else:
                raise ServiceError(f"不支持的题型: {qtype}（可用 choice / noul / score）")
            questions = {question_id: question}

        context = str(payload.get("context") or payload.get("state") or "")
        state_text = "\n".join(part for part in (context, "以下是当前手机屏幕截图。请根据画面回答；只给结论。") if part)

        image: bytes | None = None
        mime = "image/jpeg"
        frame_meta: dict[str, Any] | None = None
        prepare_ms = 0.0
        capture_ms = 0.0
        if not payload.get("text_only"):
            fresh_ms = float(payload.get("fresh_ms") or 0.0)
            t_cap = time.monotonic()
            frame = self._capture(fresh_ms)
            capture_ms = (time.monotonic() - t_cap) * 1000.0
            frame_meta = self._frame_meta(frame, capture_ms=capture_ms)
            t_prep = time.monotonic()
            image_side = int(payload.get("image_side") or self.cfg.decision.image_side)
            crop = payload.get("crop")
            if crop is not None and (not isinstance(crop, list) or len(crop) != 4):
                raise ServiceError("crop 必须是 [x1,y1,x2,y2] 归一化坐标")
            try:
                image, mime = prepare_image(frame.png, image_side, self.cfg.decision.jpeg_quality, crop=crop)
            except ValueError as exc:
                raise ServiceError(str(exc)) from exc
            prepare_ms = (time.monotonic() - t_prep) * 1000.0

        t_infer = time.monotonic()
        try:
            result = self.decision.ask(state_text, questions, image=image, mime=mime)
        except DecisionError as exc:
            raise ServiceError(str(exc), 502) from exc
        inference_ms = (time.monotonic() - t_infer) * 1000.0
        answers: dict[str, Any] = {}
        for qid, ans in result["answers"].items():
            answers[qid] = {
                "choice": ans.choice,
                "noul": ans.noul,
                "confidence": round(float(ans.confidence), 6),
                "probabilities": {k: round(float(v), 6) for k, v in ans.probabilities.items()},
                "raw": _json_copy(ans.raw),
            }
        usage = _json_copy(result.get("usage") or {})
        return {
            "ok": True,
            "model": result.get("model") or self.cfg.decision.model,
            "question_id": question_id,
            "answers": answers,
            "usage": usage,
            "frame": frame_meta,
            "image": {"mime": mime, "bytes": len(image)} if image is not None else None,
            "timings": {
                "capture_ms": round(capture_ms, 1),
                "prepare_ms": round(prepare_ms, 1),
                "inference_ms": round(inference_ms, 1),
                "total_ms": round(capture_ms + prepare_ms + inference_ms, 1),
            },
        }

    # -- one-shot action --------------------------------------------------
    def act_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not payload:
            raise ServiceError("act 需要 JSON 请求体")
        name = payload.get("action") or payload.get("name") or payload.get("tool")
        raw_args = payload.get("args")
        if raw_args is None:
            reserved = {"action", "name", "tool", "args", "confirm", "assume_yes"}
            raw_args = {k: v for k, v in payload.items() if k not in reserved}
        if not isinstance(raw_args, dict):
            raise ServiceError("args 必须是对象")
        if payload.get("reason") and "reason" not in raw_args:
            raw_args = {**raw_args, "reason": payload["reason"]}
        try:
            action = parse_action(str(name or ""), raw_args)
        except ToolError as exc:
            raise ServiceError(str(exc)) from exc

        if action.name == "done":
            return {"ok": True, "action": "done", "output": str(action.args.get("summary") or "任务完成")}
        if action.name == "wait":
            seconds = float(action.args.get("seconds", 1.0))
            time.sleep(max(0.0, seconds))
            return {"ok": True, "action": "wait", "output": f"等待了 {seconds:g} 秒", "dispatch_ms": seconds * 1000.0}

        with self.lock:
            frame = self.device.last_frame or self._capture(0)
            safety = self.safety.check(action, frame)
            if safety.needs_confirm and self.cfg.safety.confirm_sensitive and not payload.get("confirm") and not payload.get("assume_yes"):
                return {
                    "ok": False,
                    "needs_confirm": True,
                    "matches": safety.matches,
                    "question": f"{action.describe()}（命中敏感词：{'、'.join(safety.matches[:6])}）",
                    "action": action.describe(),
                }
            if self.cfg.safety.dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "action": action.describe(),
                    "output": "[dry-run] 仅模拟，未真正执行",
                    "dispatch_ms": 0.0,
                }
            t0 = time.monotonic()
            try:
                output = self.device.execute(action)
                ok = True
            except (DeviceError, ToolError) as exc:
                output = f"失败：{exc}"
                ok = False
            except Exception as exc:  # noqa: BLE001
                output = f"失败：{type(exc).__name__}: {exc}"
                ok = False
            dispatch_ms = (time.monotonic() - t0) * 1000.0
            return {
                "ok": ok,
                "action": action.describe(),
                "output": output,
                "result": output,
                "dispatch_ms": round(dispatch_ms, 1),
                "frame_id": str(getattr(frame, "frame_id", "") or ""),
            }

    # -- background fast loop --------------------------------------------
    def _job_public(self, job: dict[str, Any], full: bool = False) -> dict[str, Any]:
        result = job.get("result")
        out = {
            "ok": True,
            "id": job["id"],
            "status": job["status"],
            "name": job.get("name", ""),
            "model": job.get("model", self.cfg.decision.model),
            "created_at": job.get("created_at"),
            "started_at": job.get("started_at"),
            "ended_at": job.get("ended_at"),
            "wall_seconds": job.get("wall_seconds"),
            "total_steps": job.get("total_steps", 0),
            "valid_steps": job.get("valid_steps", 0),
            "last_step": job.get("last_step"),
            "recent_steps": job.get("steps", [])[-20:],
            "message": job.get("message", ""),
            "error": job.get("error", ""),
        }
        if result is not None:
            result_copy = dict(result)
            steps = result_copy.get("steps") or []
            if not full:
                result_copy["steps"] = steps[-20:]
                result_copy["steps_truncated"] = len(steps) > 20
            out["result"] = result_copy
        return out

    def loop_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        spec_data = payload.get("spec") if isinstance(payload.get("spec"), dict) else payload
        try:
            spec = ChoiceLoopSpec.from_dict(spec_data)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        job_id = "loop-" + secrets.token_hex(4)
        cancel = threading.Event()
        job: dict[str, Any] = {
            "id": job_id,
            "status": "queued",
            "name": spec.name,
            "model": self.cfg.decision.model,
            "created_at": time.time(),
            "started_at": None,
            "ended_at": None,
            "wall_seconds": None,
            "total_steps": 0,
            "valid_steps": 0,
            "last_step": None,
            "steps": [],
            "message": "",
            "error": "",
            "cancel": cancel,
            "result": None,
        }
        with self._jobs_lock:
            self._jobs[job_id] = job

        def on_step(record: dict[str, Any]) -> None:
            with self._jobs_lock:
                job["status"] = "running"
                job["steps"].append(record)
                if len(job["steps"]) > 2000:
                    job["steps"] = job["steps"][-2000:]
                job["total_steps"] = int(record.get("step") or job["total_steps"] + 1)
                if record.get("ok"):
                    job["valid_steps"] = int(job.get("valid_steps", 0)) + 1
                job["last_step"] = record

        def runner() -> None:
            with self._jobs_lock:
                job["status"] = "running"
                job["started_at"] = time.time()
            try:
                result = run_fast_loop(
                    self.device, self.decision, self.cfg, spec,
                    on_step=on_step, cancel=cancel, device_lock=self.lock,
                )
                with self._jobs_lock:
                    job["result"] = result
                    job["status"] = "completed" if result.get("status") in ("stopped", "max_steps", "timeout", "cancelled", "low_confidence") else "error"
                    job["ended_at"] = time.time()
                    job["wall_seconds"] = result.get("wall_seconds")
                    job["total_steps"] = result.get("steps_count", job["total_steps"])
                    job["valid_steps"] = result.get("valid_steps", job["valid_steps"])
                    job["message"] = result.get("message", "")
            except Exception as exc:  # noqa: BLE001
                with self._jobs_lock:
                    job["status"] = "error"
                    job["ended_at"] = time.time()
                    job["error"] = f"{type(exc).__name__}: {exc}"
                    job["message"] = job["error"]

        thread = threading.Thread(target=runner, name=f"mobiledive-{job_id}", daemon=True)
        job["thread"] = thread
        thread.start()
        with self._jobs_lock:
            return {"ok": True, "job": self._job_public(job, full=False)}

    def loop_status(self, job_id: str, full: bool = False) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ServiceError(f"找不到 loop job: {job_id}", 404)
            return {"ok": True, "job": self._job_public(job, full=full)}

    def loop_stop(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ServiceError(f"找不到 loop job: {job_id}", 404)
            job["cancel"].set()
            return {"ok": True, "job": self._job_public(job, full=False)}

    def loops(self) -> dict[str, Any]:
        with self._jobs_lock:
            return {"ok": True, "jobs": [self._job_public(j, full=False) for j in self._jobs.values()]}

    def shutdown(self) -> None:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job["cancel"].set()
        for job in jobs:
            thread = job.get("thread")
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class MobilediveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler, service: MobilediveService, token: str = ""):
        super().__init__(server_address, handler)
        self.service = service
        self.token = token or ""


def _make_handler():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"mobiledive/{__version__}"

        # -- low-level ----------------------------------------------------
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            import os

            if os.environ.get("MOBILEDIVE_SERVER_LOG") in ("1", "true", "yes"):
                super().log_message(fmt, *args)

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _error(self, message: str, status: int = 400) -> None:
            self._send_json({"ok": False, "error": message}, status=status)

        def _authorized(self) -> bool:
            token = getattr(self.server, "token", "")
            if not token:
                return True
            header = self.headers.get("Authorization", "")
            if header.lower().startswith("bearer ") and hmac.compare_digest(header[7:].strip(), token):
                return True
            if self.headers.get("X-Mobiledive-Token"):
                return hmac.compare_digest(self.headers.get("X-Mobiledive-Token", ""), token)
            return False

        def _read_json(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ServiceError("无效的 Content-Length")
            if length > 4 * 1024 * 1024:
                raise ServiceError("请求体过大", 413)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                raise ServiceError(f"请求体不是合法 JSON: {exc}") from exc
            if not isinstance(obj, dict):
                raise ServiceError("请求体必须是 JSON 对象")
            return obj

        # -- routes -------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized():
                self._error("unauthorized", 401)
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            service: MobilediveService = self.server.service
            try:
                if path == "/health":
                    self._send_json(service.health())
                    return
                if path == "/frame":
                    if query.get("raw") in ("1", "true", "yes"):
                        image, mime, meta = service.frame_payload(query, raw=True)
                        self._send_bytes(200, image, mime)
                        return
                    self._send_json(service.frame_payload(query))
                    return
                if path == "/loops":
                    self._send_json(service.loops())
                    return
                if path == "/loop/status":
                    job_id = query.get("id") or ""
                    full = query.get("full") in ("1", "true", "yes")
                    self._send_json(service.loop_status(job_id, full=full))
                    return
                self._error(f"not found: {path}", 404)
            except ServiceError as exc:
                self._error(str(exc), exc.status)
            except Exception as exc:  # noqa: BLE001
                self._error(f"{type(exc).__name__}: {exc}", 500)

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                self._error("unauthorized", 401)
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            service: MobilediveService = self.server.service
            try:
                body = self._read_json()
                if path == "/decide":
                    self._send_json(service.decide_payload(body))
                    return
                if path == "/act":
                    self._send_json(service.act_payload(body))
                    return
                if path == "/loop/start":
                    self._send_json(service.loop_start(body))
                    return
                if path == "/loop/stop":
                    job_id = str(body.get("id") or body.get("job_id") or "")
                    self._send_json(service.loop_stop(job_id))
                    return
                self._error(f"not found: {path}", 404)
            except ServiceError as exc:
                self._error(str(exc), exc.status)
            except Exception as exc:  # noqa: BLE001
                self._error(f"{type(exc).__name__}: {exc}", 500)

    return Handler


def create_server(cfg: AppConfig, device, decision, host: str | None = None, port: int | None = None, token: str | None = None) -> MobilediveHTTPServer:
    bind_host = host or cfg.server.host or "127.0.0.1"
    bind_port = int(port if port is not None else cfg.server.port)
    auth_token = cfg.server.token if token is None else token
    service = MobilediveService(cfg, device, decision)
    server = MobilediveHTTPServer((bind_host, bind_port), _make_handler(), service, token=auth_token)
    return server


def serve(cfg: AppConfig, device, decision, host: str | None = None, port: int | None = None, token: str | None = None) -> int:
    server = create_server(cfg, device, decision, host=host, port=port, token=token)
    warmup = getattr(device, "warmup_async", None)
    if callable(warmup):
        try:
            warmup()
        except Exception:
            pass
    actual_host, actual_port = server.server_address[:2]
    print(json.dumps({
        "event": "listening",
        "service": "mobiledive",
        "version": __version__,
        "host": actual_host,
        "port": actual_port,
        "device": device.name,
        "decision_model": cfg.decision.model,
        "auth": bool(server.token),
    }, ensure_ascii=False), flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.service.shutdown()
        server.server_close()
        try:
            device.close()
        except Exception:
            pass
    return 0