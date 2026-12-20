"""Microphone capture and energy-based utterance segmentation (16 kHz mono PCM)."""

from __future__ import annotations

import collections
import io
import math
import queue
import shutil
import struct
import subprocess
import threading
import wave

from ..config import VoiceConfig

SAMPLE_RATE = 16000
CHUNK_MS = 50
CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_MS // 1000  # 1600 bytes = 800 int16 samples


def pcm_rms(chunk: bytes) -> float:
    """Root-mean-square amplitude of little-endian signed 16-bit PCM."""
    count = len(chunk) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack("<%dh" % count, chunk[: count * 2])
    return math.sqrt(sum(s * s for s in samples) / count)


def wav_from_pcm(pcm: bytes, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class UtteranceSegmenter:
    """Turn a stream of 50 ms PCM chunks into (start, utterance bytes) events."""

    def __init__(
        self,
        threshold: float = 450.0,
        silence_seconds: float = 0.9,
        start_chunks: int = 2,
        preroll_chunks: int = 6,
        max_seconds: float = 20.0,
        chunk_ms: int = CHUNK_MS,
    ):
        self.threshold = float(threshold)
        self.silence_chunks = max(1, int(round(silence_seconds * 1000 / chunk_ms)))
        self.start_chunks = max(1, int(start_chunks))
        self.preroll_chunks = max(0, int(preroll_chunks))
        self.max_chunks = max(1, int(max_seconds * 1000 / chunk_ms))
        self._pre: collections.deque[bytes] = collections.deque(maxlen=self.preroll_chunks or 1)
        self._buf: list[bytes] = []
        self._speaking = False
        self._voiced = 0
        self._silence = 0

    def feed(self, chunk: bytes):
        """Return "start", a finished utterance (bytes), or None."""
        energy = pcm_rms(chunk)
        self._pre.append(chunk)
        if not self._speaking:
            if energy >= self.threshold:
                self._voiced += 1
                if self._voiced >= self.start_chunks:
                    self._speaking = True
                    self._silence = 0
                    self._buf = list(self._pre) if self.preroll_chunks else [chunk]
                    return "start"
            else:
                self._voiced = 0
            return None
        self._buf.append(chunk)
        if energy < self.threshold:
            self._silence += 1
        else:
            self._silence = 0
        if self._silence >= self.silence_chunks or len(self._buf) >= self.max_chunks:
            data = b"".join(self._buf)
            self._speaking = False
            self._voiced = 0
            self._silence = 0
            self._buf = []
            return data
        return None


def _parse_ffmpeg_devices(text: str, name: str) -> bool:
    """Return True if `ffmpeg -devices` lists an input/output device called *name*.

    Example lines:
        " DE alsa            ALSA audio output"
        " DE pulse           Pulse audio output"
    The device name is one token in the line; the trailing words are a description.
    """
    for line in text.splitlines():
        if name in line.split():
            return True
    return False


def _ffmpeg_has_input(name: str) -> bool:
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-devices"], capture_output=True, timeout=6, text=True).stdout
    except Exception:
        return False
    return _parse_ffmpeg_devices(out, name)


def recorder_command(cfg: VoiceConfig) -> tuple[list[str] | None, str]:
    """Choose an available command that streams 16 kHz mono s16le PCM to stdout."""
    import os

    device = cfg.alsa_device or "default"
    if shutil.which("arecord"):
        cmd = ["arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", "1", "-t", "raw", "-"]
        return cmd, f"arecord -D {device}"
    if shutil.which("parecord"):
        cmd = ["parecord", f"--device={device}", f"--rate={SAMPLE_RATE}", "--channels=1", "--format=s16le", "--raw"]
        return cmd, f"parecord --device={device}"
    if shutil.which("ffmpeg"):
        if _ffmpeg_has_input("alsa") and os.path.exists("/dev/snd"):
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "alsa", "-i", device,
                   "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"]
            return cmd, f"ffmpeg (alsa:{device})"
        if _ffmpeg_has_input("pulse"):
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "pulse", "-i", device,
                   "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"]
            return cmd, f"ffmpeg (pulse:{device})"
    return None, "未找到 arecord / parecord / ffmpeg(alsa)，无法采集麦克风"


class MicListener(threading.Thread):
    """Background microphone reader. Calls callbacks from its own thread."""

    def __init__(
        self,
        cfg: VoiceConfig,
        command: list[str],
        segmenter: UtteranceSegmenter,
        on_speech_start=None,
        on_utterance=None,
        on_error=None,
    ):
        super().__init__(daemon=True, name="mobiledive-mic")
        self.cfg = cfg
        self.command = command
        self.segmenter = segmenter
        self.on_speech_start = on_speech_start
        self.on_utterance = on_utterance
        self.on_error = on_error
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None

    def run(self) -> None:
        try:
            self._proc = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception as exc:
            if self.on_error:
                self.on_error(f"麦克风启动失败: {exc}")
            return
        assert self._proc.stdout is not None
        try:
            while not self._stop.is_set():
                chunk = self._proc.stdout.read(CHUNK_BYTES)
                if not chunk or len(chunk) < CHUNK_BYTES:
                    break
                event = self.segmenter.feed(chunk)
                if event == "start":
                    if self.on_speech_start:
                        self.on_speech_start()
                elif isinstance(event, (bytes, bytearray)):
                    if self.on_utterance:
                        self.on_utterance(bytes(event))
        except Exception as exc:
            if self.on_error and not self._stop.is_set():
                self.on_error(f"麦克风读取失败: {exc}")
        finally:
            if not self._stop.is_set() and self.on_error:
                self.on_error("麦克风输入已结束")

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass


# -- test helper -----------------------------------------------------------

def make_tone_chunks(amplitude: int = 2000, seconds: float = 0.4, silent_seconds: float = 1.0, freq: float = 220.0) -> list[bytes]:
    """Synthesize a tone followed by silence, as 50 ms s16le chunks."""
    import array

    rate = SAMPLE_RATE
    total = array.array("h")
    n = int(rate * seconds)
    for i in range(n):
        total.append(int(amplitude * math.sin(2 * math.pi * freq * i / rate)))
    total.extend([0] * int(rate * silent_seconds))
    raw = total.tobytes()
    return [raw[i : i + CHUNK_BYTES] for i in range(0, len(raw) - CHUNK_BYTES + 1, CHUNK_BYTES)]