"""Speech-to-text providers (OpenAI-compatible, whisper.cpp, Termux API)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from abc import ABC, abstractmethod

from ..config import BrainConfig, VoiceConfig


class STTError(RuntimeError):
    pass


def encode_multipart(fields: dict[str, str], files: dict[str, tuple[str, str, bytes]]) -> tuple[bytes, str]:
    boundary = "----mobiledive" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
            + str(value).encode("utf-8")
            + b"\r\n"
        )
    for key, (filename, content_type, data) in files.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class STT(ABC):
    name = "base"
    accepts_audio = True  # True: expects WAV bytes; False: records by itself (Termux)

    @abstractmethod
    def transcribe(self, wav: bytes | None = None) -> str:
        ...


class TermuxSTT(STT):
    name = "termux"
    accepts_audio = False

    def transcribe(self, wav: bytes | None = None) -> str:
        cmd = shutil.which("termux-speech-to-text") or "termux-speech-to-text"
        try:
            proc = subprocess.run([cmd], capture_output=True, timeout=60)
        except FileNotFoundError as exc:
            raise STTError("未安装 Termux:API（termux-speech-to-text）") from exc
        except subprocess.TimeoutExpired as exc:
            raise STTError("termux-speech-to-text 超时") from exc
        if proc.returncode != 0:
            raise STTError(proc.stderr.decode("utf-8", errors="replace").strip()[:200] or "termux-speech-to-text 失败")
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        if not out:
            return ""
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return out
        if isinstance(data, list):
            return "".join(str(x) for x in data).strip()
        if isinstance(data, dict):
            return str(data.get("text") or data.get("value") or "").strip()
        return str(data).strip()


class WhisperCppSTT(STT):
    name = "whisper_cpp"

    def __init__(self, cfg: VoiceConfig):
        self.cfg = cfg
        self.bin = cfg.whisper_bin or "whisper-cli"

    def transcribe(self, wav: bytes | None = None) -> str:
        if not wav:
            raise STTError("缺少音频数据")
        if not self.cfg.whisper_model or not os.path.isfile(self.cfg.whisper_model):
            raise STTError("voice.whisper_model 未配置或文件不存在")
        binary = shutil.which(self.bin) or self.bin
        if not shutil.which(self.bin) and not os.path.isfile(self.bin):
            raise STTError(f"找不到 whisper.cpp 可执行文件: {self.bin}")
        path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
                fh.write(wav)
                path = fh.name
            proc = subprocess.run(
                [binary, "-m", self.cfg.whisper_model, "-f", path, "-l", self.cfg.language or "auto", "-nt"],
                capture_output=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise STTError("whisper.cpp 识别超时") from exc
        except OSError as exc:
            raise STTError(f"whisper.cpp 启动失败: {exc}") from exc
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise STTError(err[:200] or "whisper.cpp 识别失败")
        return " ".join(proc.stdout.decode("utf-8", errors="replace").split())


class OpenAISTT(STT):
    name = "openai"

    def __init__(self, brain_cfg: BrainConfig, voice_cfg: VoiceConfig):
        self.brain = brain_cfg
        self.voice = voice_cfg

    def _key(self) -> str:
        return self.brain.api_key or os.environ.get("MOBILEDIVE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""

    def _endpoint(self) -> str:
        base = (self.brain.base_url or "").strip().rstrip("/")
        return base + "/audio/transcriptions"

    def transcribe(self, wav: bytes | None = None) -> str:
        if not wav:
            raise STTError("缺少音频数据")
        fields = {"model": self.voice.stt_model or "whisper-1"}
        if self.voice.language:
            fields["language"] = self.voice.language
        body, content_type = encode_multipart(fields, {"file": ("audio.wav", "audio/wav", wav)})
        headers = {"Content-Type": content_type, "User-Agent": "mobiledive/0.1"}
        key = self._key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(self._endpoint(), data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.brain.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read()[:300].decode("utf-8", errors="replace")
            except Exception:
                pass
            raise STTError(f"语音识别 HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise STTError(f"语音识别请求失败: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise STTError("语音识别响应不是 JSON") from exc
        return str(data.get("text") or "").strip()


def create_stt(voice_cfg: VoiceConfig, brain_cfg: BrainConfig) -> STT | None:
    choice = (voice_cfg.stt or "auto").strip().lower()
    termux_ok = bool(shutil.which("termux-speech-to-text"))
    whisper_ok = bool(voice_cfg.whisper_model) and bool(shutil.which(voice_cfg.whisper_bin or "whisper-cli"))
    key = brain_cfg.api_key or os.environ.get("MOBILEDIVE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    host = urllib.parse.urlparse(brain_cfg.base_url or "").hostname or ""
    openai_ok = bool(key) or host in ("localhost", "127.0.0.1", "::1")
    if choice == "none":
        return None
    if choice == "termux":
        if not termux_ok:
            raise STTError("未找到 termux-speech-to-text")
        return TermuxSTT()
    if choice == "whisper_cpp":
        return WhisperCppSTT(voice_cfg)
    if choice in ("openai", "openai_compat", "openai-compatible"):
        return OpenAISTT(brain_cfg, voice_cfg)
    if choice != "auto":
        raise STTError(f"未知的 voice.stt: {voice_cfg.stt}")
    if termux_ok:
        return TermuxSTT()
    if whisper_ok:
        return WhisperCppSTT(voice_cfg)
    if openai_ok:
        return OpenAISTT(brain_cfg, voice_cfg)
    return None