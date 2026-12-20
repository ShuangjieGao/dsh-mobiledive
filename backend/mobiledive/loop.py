"""Fast decision-driven choice loop (System One policy + device actions).

This is the low-latency path used by the 1024 benchmark and the DSH plugin:
each iteration captures the newest frame, asks a SystemOne decision model one
``choice`` question, maps the chosen option to a fixed action, executes it, and
waits for the next streamed frame.  No instruction LLM is in the inner loop.
"""

from __future__ import annotations

import hashlib
import statistics
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .brain.base import BrainError
from .brain.tools import ToolError, parse_action
from .config import AppConfig
from .device.base import DeviceError
from .imageutil import prepare_image
from .safety import SafetyPolicy


@dataclass
class ChoiceLoopSpec:
    name: str = "fast-choice-loop"
    question_id: str = "next"
    question: str = "根据当前屏幕，下一步应该选择哪个选项？"
    context: str = ""
    choices: dict[str, str] = field(default_factory=dict)
    actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    stop_choices: list[str] = field(default_factory=list)
    max_steps: int = 200
    max_seconds: float = 300.0
    min_confidence: float = 0.0
    image_side: int | None = None
    crop: list[int] | None = None
    wait_frame_timeout: float = 1.0
    post_action_delay: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChoiceLoopSpec":
        if not isinstance(data, dict):
            raise ValueError("loop spec 必须是 JSON 对象")
        raw_choices = data.get("choices")
        if isinstance(raw_choices, dict):
            choices = {str(k): str(v) for k, v in raw_choices.items()}
        elif isinstance(raw_choices, list):
            choices = {}
            for item in raw_choices:
                if isinstance(item, str):
                    choices[item] = item
                elif isinstance(item, dict) and item.get("id") is not None:
                    qid = str(item["id"])
                    choices[qid] = str(item.get("description") or item.get("label") or qid)
        else:
            raise ValueError("loop spec 需要 choices（对象或列表）")
        if len(choices) < 2:
            raise ValueError("loop spec 至少需要 2 个 choices")
        stop_choices = [str(c) for c in (data.get("stop_choices") or [])]
        raw_actions = data.get("actions") or {}
        if not isinstance(raw_actions, dict):
            raise ValueError("loop spec 的 actions 必须是对象")
        actions: dict[str, dict[str, Any]] = {}
        for key, value in raw_actions.items():
            if not isinstance(value, dict):
                raise ValueError(f"choice {key!r} 的 action 必须是对象")
            name = str(value.get("action") or value.get("tool") or value.get("name") or "").strip()
            args = value.get("args")
            if args is None:
                args = {k: v for k, v in value.items() if k not in ("action", "tool", "name", "reason")}
            if not isinstance(args, dict):
                raise ValueError(f"choice {key!r} 的 action args 必须是对象")
            if value.get("reason") and "reason" not in args:
                args = {**args, "reason": value["reason"]}
            actions[str(key)] = {"action": name, "args": args}
        for choice in choices:
            if choice in stop_choices:
                continue
            if choice not in actions:
                raise ValueError(f"choice {choice!r} 缺少对应的 action")
        crop = data.get("crop")
        if crop is not None:
            if not isinstance(crop, list) or len(crop) != 4:
                raise ValueError("crop 必须是 [x1,y1,x2,y2]（0-1000 归一化坐标）")
            crop = [int(v) for v in crop]
        return cls(
            name=str(data.get("name") or "fast-choice-loop"),
            question_id=str(data.get("question_id") or "next"),
            question=str(data.get("question") or "根据当前屏幕，下一步应该选择哪个选项？"),
            context=str(data.get("context") or ""),
            choices=choices,
            actions=actions,
            stop_choices=stop_choices,
            max_steps=max(1, int(data.get("max_steps") or 200)),
            max_seconds=max(1.0, float(data.get("max_seconds") or 300.0)),
            min_confidence=max(0.0, min(1.0, float(data.get("min_confidence") or 0.0))),
            image_side=int(data["image_side"]) if data.get("image_side") else None,
            crop=crop,
            wait_frame_timeout=max(0.0, float(data.get("wait_frame_timeout", 1.0))),
            post_action_delay=max(0.0, float(data.get("post_action_delay") or 0.0)),
        )


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "mean": round(statistics.fmean(ordered), 1),
        "p50": round(ordered[len(ordered) // 2], 1),
        "p95": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 1),
        "max": round(ordered[-1], 1),
    }


def run_fast_loop(
    device,
    decision,
    cfg: AppConfig,
    spec_data: dict[str, Any] | ChoiceLoopSpec,
    *,
    on_step: Callable[[dict[str, Any]], None] | None = None,
    cancel: threading.Event | None = None,
    should_stop: Callable[[], bool] | None = None,
    device_lock: threading.RLock | None = None,
) -> dict[str, Any]:
    spec = spec_data if isinstance(spec_data, ChoiceLoopSpec) else ChoiceLoopSpec.from_dict(spec_data)
    safety = SafetyPolicy(cfg.safety)
    lock = device_lock or threading.RLock()
    started_wall = time.time()
    started = time.monotonic()
    steps: list[dict[str, Any]] = []
    inference_ms_values: list[float] = []
    total_ms_values: list[float] = []
    model_calls = 0
    valid_steps = 0
    device_failures = 0
    last_frame_id: str | None = None
    last_image_digest: str | None = None
    last_choice = ""
    status = "max_steps"
    message = f"达到最大步数 {spec.max_steps}"
    model_name = getattr(getattr(decision, "cfg", None), "model", "")
    state_text = "\n".join(part for part in (spec.context, "以下是当前手机屏幕截图。请根据画面直接选择；不要解释。") if part)

    def emit(record: dict[str, Any]) -> None:
        if on_step is not None:
            try:
                on_step(record)
            except Exception:
                pass

    step = 0
    while step < spec.max_steps:
        if cancel is not None and cancel.is_set():
            status, message = "cancelled", "已取消"
            break
        elapsed = time.monotonic() - started
        if elapsed >= spec.max_seconds:
            status, message = "timeout", f"达到时间上限 {spec.max_seconds:g}s"
            break
        if should_stop is not None:
            try:
                done = should_stop()
            except Exception:
                done = False
            if done:
                status, message = "stopped", "外部停止条件满足"
                break

        step_start = time.monotonic()
        # Wait for a fresher frame than the one we acted on, when the backend streams.
        waited = False
        if last_frame_id is not None and spec.wait_frame_timeout > 0:
            try:
                with lock:
                    waited = bool(device.wait_for_frame(last_frame_id, timeout=spec.wait_frame_timeout))
            except Exception:
                waited = False
        if last_frame_id is not None and not waited and spec.post_action_delay > 0:
            time.sleep(spec.post_action_delay)

        t_capture = time.monotonic()
        try:
            with lock:
                frame = device.capture()
        except DeviceError as exc:
            status, message = "error", f"截屏失败：{exc}"
            break
        capture_ms = (time.monotonic() - t_capture) * 1000.0
        frame_age_ms = max(0.0, (time.time() - frame.captured_at) * 1000.0) if frame.captured_at else 0.0
        last_frame_id = frame.frame_id or None
        digest = hashlib.sha1(frame.png).hexdigest()
        repeated_frame = digest == last_image_digest
        last_image_digest = digest

        t_prepare = time.monotonic()
        image_side = spec.image_side or cfg.decision.image_side
        try:
            image, mime = prepare_image(frame.png, image_side, cfg.decision.jpeg_quality, crop=spec.crop)
        except ValueError as exc:
            status, message = "error", f"处理截图失败：{exc}"
            break
        prepare_ms = (time.monotonic() - t_prepare) * 1000.0

        t_infer = time.monotonic()
        question = {
            "type": "choice",
            "instructions": spec.question,
            "criteria": spec.choices,
        }
        try:
            result = decision.ask(state_text, {spec.question_id: question}, image=image, mime=mime)
        except BrainError as exc:
            status, message = "error", f"Decision 模型失败：{exc}"
            break
        inference_ms = (time.monotonic() - t_infer) * 1000.0
        model_calls += 1
        inference_ms_values.append(inference_ms)
        answer = result["answers"][spec.question_id]
        choice = answer.choice.strip()
        last_choice = choice

        if choice not in spec.choices:
            record = {
                "step": step + 1, "frame_id": frame.frame_id, "choice": choice, "confidence": answer.confidence,
                "probabilities": answer.probabilities, "ok": False, "output": f"未知选项 {choice!r}",
                "inference_ms": round(inference_ms, 1), "capture_ms": round(capture_ms, 1),
                "prepare_ms": round(prepare_ms, 1), "frame_age_ms": round(frame_age_ms, 1),
                "total_ms": round((time.monotonic() - step_start) * 1000.0, 1),
                "frame_repeated": repeated_frame, "model": result.get("model", model_name),
            }
            steps.append(record)
            emit(record)
            status, message = "error", f"Decision 返回未知选项：{choice!r}"
            break

        if choice in spec.stop_choices:
            record = {
                "step": step + 1, "frame_id": frame.frame_id, "choice": choice, "confidence": answer.confidence,
                "probabilities": answer.probabilities, "ok": True, "output": f"停止选项 {choice}",
                "inference_ms": round(inference_ms, 1), "capture_ms": round(capture_ms, 1),
                "prepare_ms": round(prepare_ms, 1), "frame_age_ms": round(frame_age_ms, 1),
                "total_ms": round((time.monotonic() - step_start) * 1000.0, 1),
                "frame_repeated": repeated_frame, "model": result.get("model", model_name),
            }
            steps.append(record)
            emit(record)
            status, message = "stopped", f"命中停止选项 {choice}"
            break

        if answer.confidence and spec.min_confidence and answer.confidence < spec.min_confidence:
            record = {
                "step": step + 1, "frame_id": frame.frame_id, "choice": choice, "confidence": answer.confidence,
                "probabilities": answer.probabilities, "ok": False,
                "output": f"置信度 {answer.confidence:.3f} 低于阈值 {spec.min_confidence:.3f}",
                "inference_ms": round(inference_ms, 1), "capture_ms": round(capture_ms, 1),
                "prepare_ms": round(prepare_ms, 1), "frame_age_ms": round(frame_age_ms, 1),
                "total_ms": round((time.monotonic() - step_start) * 1000.0, 1),
                "frame_repeated": repeated_frame, "model": result.get("model", model_name),
            }
            steps.append(record)
            emit(record)
            status, message = "low_confidence", f"置信度低于阈值：{choice} ({answer.confidence:.3f})"
            break

        action_def = spec.actions[choice]
        try:
            action = parse_action(action_def["action"], action_def.get("args") or {})
        except ToolError as exc:
            status, message = "error", f"循环动作配置无效：{exc}"
            break

        if action.name == "done":
            record = {
                "step": step + 1, "frame_id": frame.frame_id, "choice": choice, "confidence": answer.confidence,
                "probabilities": answer.probabilities, "ok": True, "output": action.describe(),
                "inference_ms": round(inference_ms, 1), "capture_ms": round(capture_ms, 1),
                "prepare_ms": round(prepare_ms, 1), "frame_age_ms": round(frame_age_ms, 1),
                "total_ms": round((time.monotonic() - step_start) * 1000.0, 1),
                "frame_repeated": repeated_frame, "model": result.get("model", model_name),
            }
            steps.append(record)
            emit(record)
            status, message = "stopped", str(action.args.get("summary") or f"选择 {choice} 结束")
            break

        decision_safety = safety.check(action, frame)
        if decision_safety.needs_confirm and cfg.safety.confirm_sensitive:
            record = {
                "step": step + 1, "frame_id": frame.frame_id, "choice": choice, "confidence": answer.confidence,
                "probabilities": answer.probabilities, "ok": False,
                "output": f"需要确认：{'、'.join(decision_safety.matches[:6])}",
                "inference_ms": round(inference_ms, 1), "capture_ms": round(capture_ms, 1),
                "prepare_ms": round(prepare_ms, 1), "frame_age_ms": round(frame_age_ms, 1),
                "total_ms": round((time.monotonic() - step_start) * 1000.0, 1),
                "frame_repeated": repeated_frame, "model": result.get("model", model_name),
            }
            steps.append(record)
            emit(record)
            status, message = "needs_confirm", f"动作命中敏感词，需确认：{decision_safety.matches[:6]}"
            break

        t_dispatch = time.monotonic()
        ok = True
        if action.name == "wait":
            seconds = float(action.args.get("seconds", 1.0))
            time.sleep(max(0.0, seconds))
            output = f"等待了 {seconds:g} 秒"
        elif cfg.safety.dry_run:
            output = "[dry-run] 仅模拟，未真正执行"
        else:
            try:
                with lock:
                    output = device.execute(action)
            except (DeviceError, ToolError) as exc:
                ok = False
                output = f"失败：{exc}"
            except Exception as exc:  # noqa: BLE001
                ok = False
                output = f"失败：{type(exc).__name__}: {exc}"
        dispatch_ms = (time.monotonic() - t_dispatch) * 1000.0
        total_ms = (time.monotonic() - step_start) * 1000.0
        total_ms_values.append(total_ms)
        if ok:
            valid_steps += 1
            device_failures = 0
        else:
            device_failures += 1
        record = {
            "step": step + 1,
            "frame_id": frame.frame_id,
            "choice": choice,
            "confidence": answer.confidence,
            "probabilities": answer.probabilities,
            "action": action.describe(),
            "ok": ok,
            "output": output,
            "inference_ms": round(inference_ms, 1),
            "capture_ms": round(capture_ms, 1),
            "prepare_ms": round(prepare_ms, 1),
            "dispatch_ms": round(dispatch_ms, 1),
            "frame_age_ms": round(frame_age_ms, 1),
            "total_ms": round(total_ms, 1),
            "frame_repeated": repeated_frame,
            "model": result.get("model", model_name),
        }
        steps.append(record)
        emit(record)
        step += 1
        if device_failures >= 3:
            status, message = "error", f"连续 {device_failures} 次设备操作失败：{output}"
            break

    if status == "max_steps" and step >= spec.max_steps:
        message = f"达到最大步数 {spec.max_steps}"
    wall = time.time() - started_wall
    return {
        "status": status,
        "message": message,
        "name": spec.name,
        "model": steps[-1].get("model") if steps else model_name,
        "wall_seconds": round(wall, 3),
        "started_at": started_wall,
        "steps": steps,
        "model_calls": model_calls,
        "valid_steps": valid_steps,
        "last_choice": last_choice,
        "step_time_ms": _stats(total_ms_values),
        "inference_ms": _stats(inference_ms_values),
        "steps_count": len(steps),
    }