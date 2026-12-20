"""Text-to-speech providers (OpenAI-compatible, espeak-ng, piper, Termux API)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod

from ..config import BrainConfig, VoiceConfig


class TTSError(RuntimeError):
    pass


def _resolve_player(path: str) -> list[str] | None:
    if shutil.which("ffplay"):
        return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path]
    if shutil.which("aplay"):
        return ["aplay", "-q", path]
    if shutil.which("paplay"):
        return ["paplay", path]
    if shutil.which("mpv"):
        return ["mpv", "--no-video", "--really-quiet", path]
    return None


def has_player() -> bool:
    return bool(shutil.which("ffplay") or shutil.which("aplay") or shutil.which("paplay") or shutil.which("mpv"))


class TTS(ABC):
    name = "base"

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None

    def _run(self, cmd: list[str], input_bytes: bytes | None = None, timeout: float = 120.0) -> None:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise TTSError(f"无法启动 {cmd[0]}: {exc}") from exc
        self._proc = proc
        try:
            _, err = proc.communicate(input_bytes, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            self.stop()
            raise TTSError("语音播报超时") from exc
        finally:
            self._proc = None
        if proc.returncode not in (0, -15, 143) and err:
            text = err.decode("utf-8", errors="replace").strip()
            if text:
                raise TTSError(text[:200])

    def _play(self, path: str) -> None:
        cmd = _resolve_player(path)
        if cmd is None:
            raise TTSError("未找到音频播放器（ffplay / aplay / paplay / mpv）")
        self._run(cmd)

    def stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    @abstractmethod
    def speak(self, text: str) -> None:
        ...


class TermuxTTS(TTS):
    name = "termux"

    def __init__(self, cfg: VoiceConfig):
        super().__init__()
        self.cfg = cfg

    def speak(self, text: str) -> None:
        self._run(["termux-tts-speak", "-l", self.cfg.language or "zh", text])


class EspeakTTS(TTS):
    name = "espeak_ng"

    def __init__(self, cfg: VoiceConfig, binary: str):
        super().__init__()
        self.cfg = cfg
        self.binary = binary

    def speak(self, text: str) -> None:
        self._run([self.binary, "-v", self.cfg.espeak_voice or "cmn", "-s", "165", text])


class PiperTTS(TTS):
    name = "piper"

    def __init__(self, cfg: VoiceConfig):
        super().__init__()
        self.cfg = cfg

    def speak(self, text: str) -> None:
        if not self.cfg.piper_model or not os.path.isfile(self.cfg.piper_model):
            raise TTSError("voice.piper_model 未配置或文件不存在")
        path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
                path = fh.name
            self._run(["piper", "--model", self.cfg.piper_model, "--output_file", path], input_bytes=text.encode("utf-8"))
            self._play(path)
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


class OpenAITTS(TTS):
    name = "openai"

    def __init__(self, brain_cfg: BrainConfig, voice_cfg: VoiceConfig):
        super().__init__()
        self.brain = brain_cfg
        self.voice = voice_cfg

    def _key(self) -> str:
        return self.brain.api_key or os.environ.get("MOBILEDIVE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""

    def _endpoint(self) -> str:
        base = (self.brain.base_url or "").strip().rstrip("/")
        return base + "/audio/speech"

    def speak(self, text: str) -> None:
        payload = {
            "model": self.voice.tts_model or "tts-1",
            "voice": self.voice.tts_voice or "alloy",
            "input": text,
            "response_format": "wav",
        }
        headers = {"Content-Type": "application/json", "User-Agent": "mobiledive/0.1"}
        key = self._key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(
            self._endpoint(), data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.brain.timeout) as resp:
                audio = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read()[:200].decode("utf-8", errors="replace")
            except Exception:
                pass
            raise TTSError(f"语音合成 HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TTSError(f"语音合成请求失败: {exc}") from exc
        path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
                fh.write(audio)
                path = fh.name
            self._play(path)
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def create_tts(voice_cfg: VoiceConfig, brain_cfg: BrainConfig) -> TTS | None:
    choice = (voice_cfg.tts or "auto").strip().lower()
    termux_ok = bool(shutil.which("termux-tts-speak"))
    espeak_bin = shutil.which("espeak-ng") or shutil.which("espeak")
    piper_ok = bool(voice_cfg.piper_model) and bool(shutil.which("piper")) and has_player()
    key = brain_cfg.api_key or os.environ.get("MOBILEDIVE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    host = urllib.parse.urlparse(brain_cfg.base_url or "").hostname or ""
    openai_ok = (bool(key) or host in ("localhost", "127.0.0.1", "::1")) and has_player()
    if choice == "none":
        return None
    if choice == "termux":
        if not termux_ok:
            raise TTSError("未找到 termux-tts-speak")
        return TermuxTTS(voice_cfg)
    if choice in ("espeak_ng", "espeak", "espeak-ng"):
        if not espeak_bin:
            raise TTSError("未找到 espeak-ng / espeak")
        return EspeakTTS(voice_cfg, espeak_bin)
    if choice == "piper":
        if not (shutil.which("piper") and voice_cfg.piper_model):
            raise TTSError("piper 或 voice.piper_model 未配置")
        if not has_player():
            raise TTSError("未找到音频播放器（ffplay / aplay / paplay / mpv）")
        return PiperTTS(voice_cfg)
    if choice in ("openai", "openai_compat", "openai-compatible"):
        if not has_player():
            raise TTSError("未找到音频播放器（ffplay / aplay / paplay / mpv）")
        return OpenAITTS(brain_cfg, voice_cfg)
    if choice != "auto":
        raise TTSError(f"未知的 voice.tts: {voice_cfg.tts}")
    if termux_ok:
        return TermuxTTS(voice_cfg)
    if openai_ok:
        return OpenAITTS(brain_cfg, voice_cfg)
    if piper_ok:
        return PiperTTS(voice_cfg)
    if espeak_bin:
        return EspeakTTS(voice_cfg, espeak_bin)
    return None