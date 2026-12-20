"""Voice session: mic listener + STT + TTS with barge-in interruption."""

from __future__ import annotations

import queue
import re
import threading
from typing import Any

from ..config import BrainConfig, VoiceConfig
from .audio import MicListener, UtteranceSegmenter, recorder_command, wav_from_pcm
from .stt import STTError, TermuxSTT, create_stt
from .tts import TTSError, create_tts

_YES_RE = re.compile(r"(确认|确定|可以|好的|好吧|执行|是的|对的|没问题|ok|okay|yes|^y$|^好$)", re.I)
_NO_RE = re.compile(r"(取消|不要|不用|拒绝|不行|不可以|别|停止|算了|不确定|不对|^不$|^no$|^n$)", re.I)


def classify_confirm(text: str) -> bool | None:
    """Interpret a spoken yes/no answer; None means unclear."""
    t = (text or "").strip().lower()
    if not t:
        return None
    if _NO_RE.search(t):
        return False
    if _YES_RE.search(t):
        return True
    return None


class VoiceSession:
    def __init__(self, cfg: VoiceConfig, brain_cfg: BrainConfig, ui):
        self.cfg = cfg
        self.ui = ui
        self.interrupt_event = threading.Event()
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._listener_error_reported = False
        self._tts_failures = 0
        self.recorder_desc = ""
        self.stt = None
        self.tts = None
        try:
            self.stt = create_stt(cfg, brain_cfg)
        except (STTError, OSError) as exc:
            ui.warn(f"语音识别不可用: {exc}")
        try:
            self.tts = create_tts(cfg, brain_cfg)
        except (TTSError, OSError) as exc:
            ui.warn(f"语音播报不可用: {exc}")
        self.listener: MicListener | None = None
        self._start_listener()

    # -- microphone listener ----------------------------------------------
    def _start_listener(self) -> None:
        if self.stt is None or not getattr(self.stt, "accepts_audio", True):
            return
        cmd, desc = recorder_command(self.cfg)
        self.recorder_desc = desc
        if not cmd:
            self.ui.warn(f"语音输入: {desc}")
            return
        segmenter = UtteranceSegmenter(
            threshold=self.cfg.speech_threshold,
            silence_seconds=self.cfg.silence_seconds,
            start_chunks=self.cfg.start_chunks,
        )
        self.listener = MicListener(
            self.cfg,
            cmd,
            segmenter,
            on_speech_start=self._on_speech_start,
            on_utterance=self._on_utterance,
            on_error=self._on_error,
        )
        self.listener.start()

    def _on_speech_start(self) -> None:
        if self.cfg.barge_in:
            self.interrupt_event.set()
            self.stop_speaking()

    def _on_utterance(self, pcm: bytes) -> None:
        wav = wav_from_pcm(pcm)
        threading.Thread(target=self._transcribe_job, args=(wav,), daemon=True, name="mobiledive-stt").start()

    def _transcribe_job(self, wav: bytes) -> None:
        try:
            text = self.stt.transcribe(wav) if self.stt is not None else ""
        except Exception as exc:
            self._on_error(f"语音识别失败: {exc}")
            return
        text = (text or "").strip()
        if text:
            self._queue.put(text)
            self.interrupt_event.set()

    def _on_error(self, message: str) -> None:
        if not self._listener_error_reported:
            self._listener_error_reported = True
            self.ui.warn(f"语音输入: {message}")

    # -- listening --------------------------------------------------------
    @property
    def can_listen(self) -> bool:
        return bool(self.listener is not None or isinstance(self.stt, TermuxSTT))

    def take_utterance(self, timeout: float = 0.0) -> str | None:
        try:
            return self._queue.get(timeout=timeout) if timeout > 0 else self._queue.get_nowait()
        except queue.Empty:
            return None

    def _listen_once(self, timeout: float) -> str | None:
        if self.listener is not None:
            try:
                return self._queue.get(timeout=timeout)
            except queue.Empty:
                return None
        if isinstance(self.stt, TermuxSTT):
            self.ui.info("请对着手机说话…")
            try:
                text = self.stt.transcribe()
            except Exception as exc:
                self.ui.warn(f"语音识别失败: {exc}")
                return None
            return text.strip() or None
        return None

    def ask(self, question: str, timeout: float = 30.0) -> str:
        self.ui.assistant_text(question)
        text = self._listen_once(timeout) if self.can_listen else None
        if text:
            self.ui.info(f"你说：{text}")
            return text
        if self.can_listen:
            self.ui.info("没有听到语音，改为键盘输入。")
        return self.ui.ask("> ").strip()

    def confirm(self, question: str, timeout: float = 20.0) -> bool:
        if not self.can_listen:
            return self.ui.confirm(question)
        self.ui.show_confirm(question)
        self.ui.info("请说“确认”或“取消”…")
        text = self._listen_once(timeout)
        if text is None:
            self.ui.info("没有听到语音，改为键盘确认。")
            return self.ui.read_confirm()
        self.ui.info(f"你说：{text}")
        verdict = classify_confirm(text)
        if verdict is None:
            self.ui.info("没有听清确认词，按“取消”处理。")
            return False
        return verdict

    # -- speaking ---------------------------------------------------------
    def speak(self, text: str) -> None:
        if not self.tts or not text or self._tts_failures >= 2:
            return
        try:
            self.tts.speak(text)
        except Exception as exc:
            self._tts_failures += 1
            self.ui.warn(f"语音播报失败: {exc}")

    def stop_speaking(self) -> None:
        if self.tts is not None:
            try:
                self.tts.stop()
            except Exception:
                pass

    def close(self) -> None:
        if self.listener is not None:
            self.listener.stop()
        self.stop_speaking()


def describe_voice(cfg: VoiceConfig, brain_cfg: BrainConfig) -> dict[str, Any]:
    """Collect provider availability for `mobiledive doctor`."""
    info: dict[str, Any] = {}
    cmd, desc = recorder_command(cfg)
    info["recorder"] = desc if cmd else None
    try:
        stt = create_stt(cfg, brain_cfg)
        info["stt"] = stt.name if stt else None
    except Exception as exc:
        info["stt"] = None
        info["stt_error"] = str(exc)
    try:
        tts = create_tts(cfg, brain_cfg)
        info["tts"] = tts.name if tts else None
    except Exception as exc:
        info["tts"] = None
        info["tts_error"] = str(exc)
    return info