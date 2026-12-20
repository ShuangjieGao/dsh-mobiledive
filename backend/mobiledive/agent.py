"""The agent loop: capture -> ask the vision model -> check safety -> execute."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from .brain.base import Brain, BrainError
from .brain.tools import TOOL_SPECS, ToolError
from .config import AppConfig
from .device.base import Device, DeviceError
from .imageutil import data_url, prepare_image
from .latency import StepLatency, summarize_latencies
from .logger import RunLogger
from .prompts import build_system_prompt, build_user_text, render_elements
from .safety import SafetyPolicy
from .types import Action, BrainResult, RunResult, StepRecord
from .ui import ConsoleUI


class AgentSession:
    def __init__(
        self,
        device: Device,
        brain: Brain,
        cfg: AppConfig,
        ui: ConsoleUI,
        safety: SafetyPolicy | None = None,
        voice: Any | None = None,
        logger: RunLogger | None = None,
        assume_yes: bool = False,
    ):
        self.device = device
        self.brain = brain
        self.cfg = cfg
        self.ui = ui
        self.safety = safety or SafetyPolicy(cfg.safety)
        self.voice = voice
        self.logger = logger or RunLogger(enabled=False)
        self.assume_yes = assume_yes
        self.history: list[StepRecord] = []
        self.notes: list[str] = []
        self._system_prompt: str | None = None
        self._image_cache: tuple[str, bytes, str] | None = None
        self.latencies: list[StepLatency] = []
        self.last_latency: StepLatency | None = None
        self._last_action_end: float | None = None

    # -- helpers ----------------------------------------------------------
    def _log(self, event: str, **fields: Any) -> None:
        self.logger.log(event, **fields)

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            if self.voice is not None and self.voice.interrupt_event.is_set():
                break
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    def _prepare_image(self, png: bytes) -> tuple[bytes, str]:
        digest = hashlib.sha1(png).hexdigest()
        if self._image_cache is not None and self._image_cache[0] == digest:
            return self._image_cache[1], self._image_cache[2]
        data, mime = prepare_image(png, self.cfg.image.max_side, self.cfg.image.jpeg_quality)
        self._image_cache = (digest, data, mime)
        return data, mime

    def _check_interrupt(self) -> str | None:
        """Consume a voice barge-in. Returns None when nothing happened."""
        if self.voice is None:
            return None
        if not self.voice.interrupt_event.is_set():
            return None
        self.voice.interrupt_event.clear()
        text = self.voice.take_utterance(timeout=6.0)
        if text:
            self.notes.append(f"用户打断：{text}")
            self.ui.info(f"用户打断：{text}")
            return text
        self.notes.append("用户打断（未识别到新的文字指令）")
        self.ui.info("已打断当前动作")
        return ""

    def _ask(self, question: str) -> str:
        if self.voice is not None:
            return str(self.voice.ask(question) or "").strip()
        self.ui.assistant_text(question)
        return self.ui.ask("> ").strip()

    def _confirm(self, question: str) -> bool:
        if self.voice is not None:
            return bool(self.voice.confirm(question))
        return bool(self.ui.confirm(question))

    def _say(self, text: str) -> None:
        if self.voice is not None:
            self.voice.speak(text)

    def _track_latency(
        self,
        step: int,
        action_name: str,
        step_start: float,
        frame_age_ms: float,
        capture_ms: float,
        prepare_ms: float,
        inference_ms: float,
        safety_ms: float,
        dispatch_ms: float,
        feedback_ms: float | None,
    ) -> StepLatency:
        latency = StepLatency(
            step=step,
            frame_age_ms=frame_age_ms,
            capture_ms=capture_ms,
            prepare_ms=prepare_ms,
            inference_ms=inference_ms,
            safety_ms=safety_ms,
            dispatch_ms=dispatch_ms,
            feedback_ms=feedback_ms,
            total_ms=(time.monotonic() - step_start) * 1000.0,
            action=action_name,
        )
        self.latencies.append(latency)
        self.last_latency = latency
        self._log("latency", **latency.to_dict())
        if self.cfg.agent.hud:
            self.ui.hud(latency.hud_line())
        return latency

    # -- main loop --------------------------------------------------------
    def run(self, task: str) -> RunResult:
        task = (task or "").strip()
        if not task:
            return RunResult(status="error", message="任务为空")
        self.history = []
        self.notes = []
        self._system_prompt = None
        self._image_cache = None
        self.latencies = []
        self.last_latency = None
        self._last_action_end = None
        brain_errors = 0
        capture_failures = 0
        no_action_streak = 0
        device_failures = 0

        self._log("run_start", task=task, device=self.device.name, provider=self.cfg.brain.provider,
                  model=self.cfg.brain.model, max_steps=self.cfg.safety.max_steps,
                  dry_run=self.cfg.safety.dry_run, assume_yes=self.assume_yes)
        self.ui.info(
            f"设备 {self.device.name} · 模型 {self.cfg.brain.model or self.cfg.brain.provider} · "
            f"最多 {self.cfg.safety.max_steps} 步" + (" · dry-run" if self.cfg.safety.dry_run else "")
        )
        try:
            status = self.device.status()
        except Exception as exc:  # defensive: backend bugs should not crash the UI
            status = {"ready": False, "reason": str(exc)}
        if not status.get("ready"):
            reason = status.get("reason") or "未知原因"
            message = f"设备未就绪：{reason}"
            self.ui.warn(message)
            self._log("error", message=message)
            return RunResult(status="error", message=message, steps=[])

        max_steps = self.cfg.safety.max_steps
        for step in range(1, max_steps + 1):
            if self._check_interrupt() is not None:
                continue
            step_start = time.monotonic()

            # 1) capture (streamed backends return the newest frame immediately)
            t_capture = time.monotonic()
            try:
                frame = self.device.capture()
            except DeviceError as exc:
                capture_failures += 1
                self.ui.warn(f"截屏失败：{exc}")
                self._log("capture_error", step=step, error=str(exc))
                if capture_failures >= 3:
                    message = f"连续 {capture_failures} 次截屏失败：{exc}"
                    self.ui.finish(message, status="error")
                    return RunResult(status="error", message=message, steps=list(self.history))
                self._sleep(0.8)
                continue
            capture_failures = 0
            capture_ms = (time.monotonic() - t_capture) * 1000.0
            now_wall = time.time()
            frame_ts = getattr(frame, "captured_at", 0.0) or 0.0
            frame_age_ms = max(0.0, (now_wall - frame_ts) * 1000.0) if frame_ts else 0.0
            feedback_ms: float | None = None
            if self._last_action_end is not None and frame_ts >= self._last_action_end:
                feedback_ms = max(0.0, (frame_ts - self._last_action_end) * 1000.0)
            if self.cfg.agent.save_frames:
                path = self.logger.save_frame(step, frame.png)
                if path:
                    self._log("frame_saved", step=step, path=path)
            self._log("frame", step=step, width=frame.width, height=frame.height,
                      changed=frame.changed, elements=len(frame.elements), activity=frame.activity,
                      capture_ms=round(capture_ms, 1), frame_age_ms=round(frame_age_ms, 1))

            # 2) build prompt
            t_prepare = time.monotonic()
            image_bytes, mime = self._prepare_image(frame.png)
            if self._system_prompt is None:
                self._system_prompt = build_system_prompt(self.device, frame.width, frame.height)
            elements_text, screen_flags = render_elements(frame, self.safety)
            user_text = build_user_text(
                task, self.notes, self.history, frame, elements_text, screen_flags, self.cfg.agent.max_history
            )
            messages = [
                {"role": "system", "content": self._system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": data_url(image_bytes, mime)}},
                    ],
                },
            ]
            prepare_ms = (time.monotonic() - t_prepare) * 1000.0
            self.ui.info(f"[{step}/{max_steps}] 屏幕 {frame.width}x{frame.height} · {len(frame.elements)} 个元素"
                         + ("" if frame.changed else " · 画面无变化"))

            # 3) ask the brain (streaming: grab the first complete action immediately)
            t_inference = time.monotonic()
            try:
                if self.cfg.agent.stream_dispatch and hasattr(self.brain, "stream_decide"):
                    stream = self.brain.stream_decide(messages, TOOL_SPECS, on_text=self.ui.thinking_delta)
                    try:
                        result = next(stream, None)
                    finally:
                        close_stream = getattr(stream, "close", None)
                        if close_stream is not None:
                            close_stream()
                    if result is None:
                        result = BrainResult(action=None)
                else:
                    result = self.brain.decide(messages, TOOL_SPECS, on_text=self.ui.thinking_delta)
            except BrainError as exc:
                brain_errors += 1
                self.ui.warn(f"模型调用失败：{exc}")
                self._log("brain_error", step=step, error=str(exc))
                if brain_errors >= 3:
                    message = f"模型连续 {brain_errors} 次调用失败：{exc}"
                    self.ui.finish(message, status="error")
                    return RunResult(status="error", message=message, steps=list(self.history))
                self._sleep(1.0)
                continue
            except Exception as exc:  # unexpected provider bug: report but keep the session usable
                brain_errors += 1
                self.ui.warn(f"模型调用异常：{type(exc).__name__}: {exc}")
                self._log("brain_exception", step=step, error=f"{type(exc).__name__}: {exc}")
                if brain_errors >= 3:
                    message = f"模型连续 {brain_errors} 次异常：{exc}"
                    self.ui.finish(message, status="error")
                    return RunResult(status="error", message=message, steps=list(self.history))
                continue
            brain_errors = 0
            inference_ms = (time.monotonic() - t_inference) * 1000.0
            self.ui.end_stream(result.text or "")
            if result.usage:
                self._log("usage", step=step, usage=result.usage)

            if self._check_interrupt() is not None:
                continue

            action = result.action
            if action is None:
                if result.error:
                    no_action_streak += 1
                    self.ui.warn(f"模型输出无效：{result.error}")
                    self.history.append(StepRecord(step, Action("invalid", {"error": result.error}), result.error, ok=False))
                    self._log("invalid_action", step=step, error=result.error, text=(result.text or "")[:300])
                elif (result.text or "").strip():
                    no_action_streak += 1
                    self.history.append(StepRecord(step, Action("say", {}), "模型只回复了文字，没有调用工具", ok=True))
                    self._log("assistant_text", step=step, text=result.text[:500])
                else:
                    no_action_streak += 1
                    self.ui.warn("模型没有返回工具调用")
                    self._log("empty_response", step=step)
                if no_action_streak >= 2:
                    message = "模型连续两次没有给出可执行的工具调用，已停止。请检查模型是否支持图片 + 工具调用。"
                    self.ui.finish(message, status="error")
                    return RunResult(status="error", message=message, steps=list(self.history))
                continue
            no_action_streak = 0

            self.ui.action(action)
            self._log("action", step=step, name=action.name, args=action.args, reason=action.reason,
                      text=(result.text or "")[:300])

            # 4) control actions
            if action.name == "done":
                summary = str(action.args.get("summary") or result.text or "任务完成")
                self.ui.finish(summary)
                self._say(summary)
                self._log("run_end", status="completed", steps=step, summary=summary)
                return RunResult(status="completed", message=summary, steps=list(self.history))

            if action.name == "ask_user":
                question = str(action.args.get("question") or "")
                answer = self._ask(question)
                self.history.append(StepRecord(step, action, f"用户回答：{answer or '（未回答）'}", ok=True))
                self._log("ask_user", step=step, question=question, answer=answer)
                continue

            if action.name == "wait":
                seconds = float(action.args.get("seconds", 1.5))
                self._sleep(seconds)
                self.history.append(StepRecord(step, action, f"等待了 {seconds:g} 秒", ok=True))
                self._log("wait", step=step, seconds=seconds)
                continue

            # 5) safety gate
            t_safety = time.monotonic()
            decision = self.safety.check(action, frame)
            if decision.needs_confirm and self.cfg.safety.confirm_sensitive and not self.assume_yes:
                matched = "、".join(decision.matches[:6])
                question = f"{action.describe()}（命中敏感词：{matched}）"
                if decision.note:
                    self.ui.info(f"安全策略：{decision.note}")
                approved = self._confirm(question)
                self._log("confirm", step=step, question=question, matched=decision.matches, approved=approved)
                if not approved:
                    safety_ms = (time.monotonic() - t_safety) * 1000.0
                    self.ui.warn("已取消该敏感操作")
                    self.history.append(StepRecord(step, action, "用户拒绝执行（敏感操作未确认）", ok=False))
                    self._track_latency(step, action.name, step_start, frame_age_ms, capture_ms, prepare_ms,
                                        inference_ms, safety_ms, 0.0, feedback_ms)
                    continue
            elif decision.needs_confirm and self.assume_yes:
                self._log("confirm_auto", step=step, matched=decision.matches)
            safety_ms = (time.monotonic() - t_safety) * 1000.0

            if self.cfg.safety.dry_run:
                self.ui.info("[dry-run] 仅模拟，未真正执行")
                self.history.append(StepRecord(step, action, "[dry-run] 仅模拟，未真正执行", ok=True))
                self._log("dry_run", step=step, name=action.name)
                self._track_latency(step, action.name, step_start, frame_age_ms, capture_ms, prepare_ms,
                                    inference_ms, safety_ms, 0.0, feedback_ms)
                self._sleep(0.1)
                continue

            # 6) execute
            t_dispatch = time.monotonic()
            try:
                output = self.device.execute(action)
                ok = True
            except DeviceError as exc:
                output = f"失败：{exc}"
                ok = False
            except ToolError as exc:  # should be caught earlier; defensive
                output = f"失败：{exc}"
                ok = False
            dispatch_ms = (time.monotonic() - t_dispatch) * 1000.0
            self._last_action_end = time.time()
            self.history.append(StepRecord(step, action, output, ok=ok))
            self.ui.result(output, ok=ok)
            self._log("result", step=step, ok=ok, output=output)
            self._track_latency(step, action.name, step_start, frame_age_ms, capture_ms, prepare_ms,
                                inference_ms, safety_ms, dispatch_ms, feedback_ms)

            if ok:
                device_failures = 0
                waited = False
                if self.cfg.agent.wait_for_frame:
                    try:
                        waited = bool(self.device.wait_for_frame(frame.frame_id, timeout=self.cfg.agent.wait_frame_timeout))
                    except Exception:
                        waited = False
                if not waited:
                    self._sleep(self.cfg.agent.post_action_delay)
            else:
                device_failures += 1
                if device_failures >= 4:
                    message = f"连续 {device_failures} 次设备操作失败，已停止。最后一次：{output}"
                    self.ui.finish(message, status="error")
                    self._log("run_end", status="error", message=message)
                    return RunResult(status="error", message=message, steps=list(self.history))

        message = f"已达到最大步数 {max_steps}，任务可能尚未完成。"
        self.ui.finish(message, status="max_steps")
        self._log("run_end", status="max_steps", steps=max_steps)
        return RunResult(status="max_steps", message=message, steps=list(self.history))

    def close(self) -> None:
        if self.latencies:
            self._log("latency_summary", **summarize_latencies(self.latencies))
        try:
            self.device.close()
        except Exception:
            pass
        self.logger.close()