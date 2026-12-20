"""Scrcpy main-display streaming backend (arm64 Debian chroot on Android).

This backend deliberately does NOT create a virtual/secondary display.  It runs
the scrcpy-server jar on the existing primary display (display 0), consumes its
raw H.264 stream through ``ffmpeg`` and keeps only the newest decoded PNG frame
in memory.  Touch/key/text input is injected on the same display through
Android's ``input`` command using the Android mount namespace (nsenter), the
same root bridge that Debian chroots on Android tablets use for system tools.

Latency profile (compared with the old ADB screencap backend):
  * capture(): returns the latest decoded frame immediately (no per-step
    screencap round-trip); observation latency is the frame age, typically a
    few tens of milliseconds at 30 fps.
  * input: one short-lived Android ``input`` invocation instead of an ADB
    round-trip, with a configurable swipe duration.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..config import DeviceConfig
from ..imageutil import png_size
from ..types import Frame
from .base import Device, DeviceError

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MAX_FRAME = 32 * 1024 * 1024
ANDROID_PATH = "/system/bin:/system/xbin:/vendor/bin:/product/bin"

KEYCODES = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "recents": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER",
    "del": "KEYCODE_DEL",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "power": "KEYCODE_POWER",
    "wake": "KEYCODE_WAKEUP",
    "notification": "KEYCODE_NOTIFICATION",
}


def _enter_command() -> list[str]:
    nsenter = shutil.which("nsenter") or "/usr/bin/nsenter"
    return [nsenter, "-t", "1", "-m", "-r", "-w"]


def android_bridge_available() -> bool:
    """True when this is a Linux Debian chroot able to reach Android's init mount ns."""
    if not sys.platform.startswith("linux"):
        return False
    if not (shutil.which("nsenter") or Path("/usr/bin/nsenter").is_file()):
        return False
    return Path("/proc/1/root/system/bin/app_process").exists() or Path("/system/bin/app_process").exists()


def android(*args: str, timeout: float = 12.0, check: bool = True) -> str:
    """Run an Android ``/system/bin`` command through the nsenter bridge."""
    program, *rest = args
    cmd = [*_enter_command(), "--", "/system/bin/" + program, *rest]
    env = {**os.environ, "PATH": ANDROID_PATH}
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise DeviceError("找不到 nsenter（Debian chroot 需要 util-linux 的 nsenter 与 root 权限）") from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError(f"Android 命令超时：{program}") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise DeviceError(f"Android {program} 失败（{proc.returncode}）：{err[:240]}")
    return proc.stdout.decode("utf-8", errors="replace")


def scrcpy_jar_exists(cfg: DeviceConfig) -> tuple[bool, str]:
    if not android_bridge_available():
        return False, "未检测到 Android nsenter 桥（需要 arm64 Debian chroot + root + /usr/bin/nsenter）"
    jar = cfg.scrcpy_jar
    if not jar:
        return False, "未配置 device.scrcpy_jar"
    try:
        out = android("ls", "-l", jar, check=False, timeout=6)
        if "No such file" in out or "can't access" in out.lower() or not out.strip():
            return False, f"设备上找不到 scrcpy-server：{jar}（请先 adb push 到该路径）"
        return True, f"{jar} 可用"
    except DeviceError as exc:
        return False, str(exc)


def _read_exact(stream, count: int) -> bytes:
    """Read ``count`` bytes from a pipe, tolerating short reads from FileIO."""
    parts: list[bytes] = []
    remaining = count
    while remaining > 0:
        data = stream.read(remaining)
        if not data:
            break
        parts.append(data)
        remaining -= len(data)
    return b"".join(parts)


def read_png(stream) -> bytes | None:
    """Read one PNG image from a binary stream (ffmpeg image2pipe)."""
    sig = _read_exact(stream, 8)
    if not sig:
        return None
    if sig != PNG_SIG:
        raise ValueError("Bad PNG signature from ffmpeg")
    chunks, size = [sig], len(sig)
    while True:
        header = _read_exact(stream, 8)
        if len(header) != 8:
            raise ValueError("Incomplete PNG chunk header")
        count = struct.unpack(">I", header[:4])[0]
        size += 12 + count
        if size > MAX_FRAME:
            raise ValueError("PNG exceeds FRAME limit")
        payload = _read_exact(stream, count + 4)
        if len(payload) != count + 4:
            raise ValueError("Incomplete PNG chunk")
        chunks.extend((header, payload))
        if header[4:] == b"IEND":
            return b"".join(chunks)


class FrameBus:
    """A one-slot latest-frame mailbox fed by the ffmpeg decoder thread."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._cond = threading.Condition(self.lock)
        self.seq = 0
        self.captured_at = 0.0
        self.png = b""
        self.error: str | None = None

    def put(self, png: bytes) -> None:
        with self._cond:
            self.seq += 1
            self.captured_at = time.time()
            self.png = png
            self._cond.notify_all()

    def set_error(self, message: str) -> None:
        with self._cond:
            self.error = message
            self._cond.notify_all()

    def latest(self) -> tuple[int, float, bytes]:
        with self._cond:
            return self.seq, self.captured_at, self.png

    def wait_newer(self, after_seq: int, timeout: float) -> tuple[int, float, bytes] | None:
        """Block until a frame newer than ``after_seq`` arrives or timeout."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self.seq <= after_seq and not self.error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(min(remaining, 0.2))
            if self.seq > after_seq:
                return self.seq, self.captured_at, self.png
            return None


class ScrcpyStreamDevice(Device):
    name = "scrcpy"
    desc = "scrcpy 主屏流式采集 + 低延迟输入（不创建虚拟副屏）"
    supports_elements = False
    supported_keys = (
        "back", "home", "recents", "enter", "del",
        "wake", "power", "volume_up", "volume_down", "notification",
    )

    def __init__(self, cfg: DeviceConfig):
        super().__init__()
        self.cfg = cfg
        self._bus = FrameBus()
        self._server: subprocess.Popen | None = None
        self._decoder: subprocess.Popen | None = None
        self._video_sock: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._events: list[float] = []  # frame arrival timestamps for fps estimate
        self._lock = threading.Lock()
        self._started = False
        self._frame_size: tuple[int, int] | None = None
        self._physical_size: tuple[int, int] | None = None
        self._scid = ""
        self._start_error: str | None = None
        self._start_thread: threading.Thread | None = None
        self._last_start_attempt = 0.0

    # -- lifecycle --------------------------------------------------------
    def _server_options(self) -> list[str]:
        opts = [
            self.cfg.scrcpy_version or "4.1",
            f"scid={self._scid}",
            "log_level=info",
            "tunnel_forward=true",
            "audio=false",
            "control=false",
            "raw_stream=true",
            "cleanup=false",
            "power_on=true",
            "video_codec=h264",
            f"video_bit_rate={int(self.cfg.scrcpy_bit_rate)}",
            f"max_fps={int(self.cfg.scrcpy_max_fps)}",
        ]
        if int(self.cfg.scrcpy_max_size) > 0:
            opts.append(f"max_size={int(self.cfg.scrcpy_max_size)}")
        # Notice: no new_display=... option here, on purpose: the main display is mirrored.
        return opts

    def _start_android_server(self) -> subprocess.Popen:
        try:
            pids = android("pidof", "adbd", check=False).split()
        except DeviceError:
            pids = []
        if not pids:
            pids = android("pidof", "zygote64", check=False).split()
        if not pids:
            raise DeviceError("找不到 Android adbd/zygote64 进程，无法启动 scrcpy-server")
        pid = pids[0]
        try:
            raw = Path("/proc", pid, "environ").read_bytes().split(b"\0")
        except OSError as exc:
            raise DeviceError(f"无法读取 Android 进程环境（/proc/{pid}/environ）：{exc}") from exc
        env: dict[str, str] = {}
        for row in raw:
            if b"=" in row:
                key, value = row.split(b"=", 1)
                env[key.decode("utf-8", errors="replace")] = value.decode("utf-8", errors="replace")
        env["PATH"] = ANDROID_PATH
        env["CLASSPATH"] = self.cfg.scrcpy_jar
        argv = [
            *_enter_command(), "--setgid=2000", "--setuid=2000", "--no-fork", "--",
            "/system/bin/app_process", "/", "com.genymobile.scrcpy.Server", *self._server_options(),
        ]
        return subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def _connect_video(self, server: subprocess.Popen, timeout: float = 12.0) -> socket.socket:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server.poll() is not None:
                raise DeviceError(f"Android scrcpy-server 退出（状态 {server.returncode}）")
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect("\0scrcpy_" + self._scid)
                return client
            except (FileNotFoundError, ConnectionRefusedError):
                client.close()
                time.sleep(0.08)
            except OSError as exc:
                client.close()
                raise DeviceError(f"连接 scrcpy 视频 socket 失败：{exc}") from exc
        raise DeviceError("等待 scrcpy Android socket 超时")

    def _read_frames(self, stream) -> None:
        try:
            while True:
                png = read_png(stream)
                if png is None:
                    self._bus.set_error("视频流结束（scrcpy-server/ffmpeg 已退出）")
                    return
                self._bus.put(png)
                now = time.monotonic()
                self._events.append(now)
                # keep the last 2 seconds for an approximate fps
                cutoff = now - 2.0
                while self._events and self._events[0] < cutoff:
                    self._events.pop(0)
        except Exception as exc:  # noqa: BLE001
            self._bus.set_error(f"帧解码失败：{exc}")

    def _start(self) -> None:
        with self._lock:
            if self._started:
                return
            if not android_bridge_available():
                raise DeviceError(
                    "scrcpy 后端需要 arm64 Debian chroot（root + nsenter + Android app_process）。"
                    "普通 Linux 主机请使用 --device adb。"
                )
            if not shutil.which("ffmpeg"):
                raise DeviceError("找不到 ffmpeg：scrcpy 后端需要 ffmpeg 解码 H.264 视频流")
            ok, detail = scrcpy_jar_exists(self.cfg)
            if not ok:
                raise DeviceError(detail)
            self._scid = f"{secrets.randbits(31):08x}"
            self._bus = FrameBus()
            self._events = []
            server = None
            decoder = None
            video = None
            try:
                server = self._start_android_server()
                self._server = server
                video = self._connect_video(server)
                self._video_sock = video
                decoder_cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-probesize", "65536",
                    "-analyzeduration", "0", "-threads", "1", "-flags", "low_delay",
                    "-f", "h264", "-i", "pipe:0", "-an", "-fps_mode", "passthrough",
                    "-threads", "1", "-c:v", "png", "-compression_level", "1",
                    "-f", "image2pipe", "pipe:1",
                ]
                decoder = subprocess.Popen(
                    decoder_cmd, stdin=video.fileno(), stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0,
                )
                self._decoder = decoder
                self._reader = threading.Thread(target=self._read_frames, args=(decoder.stdout,), daemon=True)
                self._reader.start()
                deadline = time.monotonic() + max(5.0, float(self.cfg.scrcpy_start_timeout))
                while time.monotonic() < deadline:
                    if self._bus.error:
                        raise DeviceError(self._bus.error)
                    if server.poll() is not None:
                        raise DeviceError(f"scrcpy-server 启动后退出（状态 {server.returncode}）")
                    seq, ts, png = self._bus.latest()
                    if seq and png:
                        w, h = png_size(png)
                        self._frame_size = (w, h)
                        self._started = True
                        return
                    time.sleep(0.05)
                raise DeviceError("等待首帧超时（确认屏幕已亮且 scrcpy-server 版本与 jar 匹配）")
            except Exception:
                self._cleanup_processes()
                raise

    def _cleanup_processes(self) -> None:
        if self._video_sock is not None:
            with contextlib.suppress(OSError):
                self._video_sock.close()
            self._video_sock = None
        for proc in (self._decoder, self._server):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        self._decoder = None
        self._server = None
        self._started = False

    def _ensure_started(self) -> None:
        if not self._started:
            self._start()

    def _ensure_start_async(self) -> None:
        """Start scrcpy in the background so /health never blocks on first frame."""
        with self._lock:
            if self._started:
                return
            if self._start_thread is not None and self._start_thread.is_alive():
                return
            if self._start_error and time.monotonic() - self._last_start_attempt < 2.0:
                return
            self._last_start_attempt = time.monotonic()
            self._start_error = None

            def runner() -> None:
                try:
                    self._start()
                except Exception as exc:  # noqa: BLE001
                    self._start_error = str(exc)

            thread = threading.Thread(target=runner, name="scrcpy-start", daemon=True)
            self._start_thread = thread
            thread.start()

    def warmup_async(self) -> None:
        """Begin opening the screen stream without waiting for readiness."""
        self._ensure_start_async()

    def health_status(self) -> dict[str, Any]:
        """Fast, non-blocking health snapshot for the HTTP control plane."""
        if self._started:
            if self._bus.error:
                return {
                    "ready": False,
                    "backend": "scrcpy",
                    "reason": f"帧流错误：{self._bus.error}",
                }
            w, h = self._frame_size or (0, 0)
            return {"ready": True, "backend": "scrcpy", "width": w, "height": h, "activity": "", "reason": ""}
        if not android_bridge_available():
            return {
                "ready": False,
                "backend": "scrcpy",
                "reason": "scrcpy 后端需要 arm64 Debian chroot（root + nsenter + Android app_process）",
            }
        if not shutil.which("ffmpeg"):
            return {"ready": False, "backend": "scrcpy", "reason": "找不到 ffmpeg：scrcpy 后端需要 ffmpeg 解码视频流"}
        self._ensure_start_async()
        reason = self._start_error or "正在启动 scrcpy 屏幕流"
        return {"ready": False, "backend": "scrcpy", "reason": reason}

    # -- coordinate mapping ----------------------------------------------
    def _get_physical_size(self) -> tuple[int, int]:
        if self._physical_size is not None:
            return self._physical_size
        out = android("wm", "size", check=False)
        override = physical = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("Override size:"):
                override = line.split(":", 1)[1].strip()
            elif line.startswith("Physical size:"):
                physical = line.split(":", 1)[1].strip()
        value = override or physical or ""
        try:
            w, h = value.lower().split("x")
            self._physical_size = (int(w), int(h))
        except Exception:
            self._physical_size = self._frame_size or (0, 0)
        return self._physical_size

    def _scale(self) -> tuple[float, float]:
        if not self._frame_size:
            return 1.0, 1.0
        fw, fh = self._frame_size
        pw, ph = self._get_physical_size()
        if (fw > fh) != (pw > ph):  # frame is landscape while wm size reports natural portrait (or vice versa)
            pw, ph = ph, pw
        if fw <= 0 or fh <= 0 or pw <= 0 or ph <= 0:
            return 1.0, 1.0
        return pw / fw, ph / fh

    def _map_point(self, x: int, y: int) -> tuple[int, int]:
        sx, sy = self._scale()
        return max(0, int(round(x * sx))), max(0, int(round(y * sy)))

    # -- Device API -------------------------------------------------------
    def status(self) -> dict[str, Any]:
        try:
            self._ensure_started()
        except DeviceError as exc:
            return {"ready": False, "backend": "scrcpy", "reason": str(exc)}
        w, h = self._frame_size or (0, 0)
        return {"ready": True, "backend": "scrcpy", "width": w, "height": h, "activity": "", "reason": ""}

    def capture(self) -> Frame:
        self._ensure_started()
        if self._bus.error:
            raise DeviceError(self._bus.error)
        seq, captured_at, png = self._bus.latest()
        if not seq or not png:
            raise DeviceError("还没有可用的 scrcpy 帧")
        w, h = png_size(png)
        self._frame_size = (w, h)
        frame = Frame(
            png=png, width=w, height=h, activity="", backend="scrcpy",
            frame_id=f"f{seq}", changed=True, captured_at=captured_at,
        )
        return self._mark_frame(frame)

    def wait_for_frame(self, frame_id: str | None, timeout: float = 1.0) -> bool:
        """Wait until a frame newer than ``frame_id`` (e.g. ``f123``) arrives."""
        self._ensure_started()
        try:
            after = int(str(frame_id or "").lstrip("f"))
        except ValueError:
            after = self._bus.latest()[0]
        return self._bus.wait_newer(after, timeout) is not None

    def stream_info(self) -> dict[str, Any]:
        """Diagnostics for doctor / latency logs."""
        seq, ts, png = self._bus.latest()
        fps = len(self._events) / 2.0 if self._events else 0.0
        return {
            "frame_seq": seq,
            "frame_age_ms": round((time.time() - ts) * 1000.0, 1) if ts else None,
            "fps_2s": round(fps, 1),
            "frame_size": self._frame_size,
            "physical_size": self._physical_size,
            "stream_error": self._bus.error,
        }

    def tap(self, x: int, y: int) -> None:
        px, py = self._map_point(int(x), int(y))
        android("input", "tap", str(px), str(py))

    def swipe(self, x1: int, y1: int, x2: int, y2: int) -> None:
        px1, py1 = self._map_point(int(x1), int(y1))
        px2, py2 = self._map_point(int(x2), int(y2))
        duration = max(20, int(self.cfg.scrcpy_swipe_ms))
        android("input", "swipe", str(px1), str(py1), str(px2), str(py2), str(duration))

    def type_text(self, text: str) -> None:
        if any(ch in text for ch in ("\n", "\r")):
            raise DeviceError("type_text 只支持单行文字")
        if all(32 <= ord(ch) < 127 for ch in text):
            android("input", "text", text.replace(" ", "%s"))
            return
        # Unicode: ADBKeyboard broadcast over the same Android bridge.
        android("am", "broadcast", "-a", "ADB_INPUT_TEXT", "--es", "msg", text)
        time.sleep(0.12)

    def press_key(self, key: str) -> None:
        code = KEYCODES.get(key)
        if code is None:
            raise DeviceError(f"scrcpy 后端不支持按键 {key}")
        android("input", "keyevent", code)

    def open_app(self, package: str) -> None:
        out = android("monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1", check=False)
        if "No activities found" in out or "aborted" in out.lower():
            raise DeviceError(f"手机上找不到可启动的应用 {package}")

    def wake(self) -> None:
        with contextlib.suppress(DeviceError):
            android("input", "keyevent", "KEYCODE_WAKEUP")

    def close(self) -> None:
        self._cleanup_processes()