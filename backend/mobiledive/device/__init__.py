"""Device backend selection."""

from __future__ import annotations

import shutil
import subprocess
from typing import Any

from ..config import DeviceConfig
from .adb import AdbDevice
from .base import Device, DeviceError
from .mock import MockDevice
from .scrcpy_stream import ScrcpyStreamDevice, android_bridge_available, scrcpy_jar_exists

__all__ = [
    "AdbDevice",
    "Device",
    "DeviceError",
    "MockDevice",
    "ScrcpyStreamDevice",
    "create_device",
    "detect_backend",
    "describe_backends",
]

BACKENDS = ("scrcpy", "adb", "mock")


def _adb_has_device(cfg: DeviceConfig) -> tuple[bool, str]:
    adb = cfg.adb_bin or "adb"
    if not shutil.which(adb):
        return False, f"找不到 {adb}"
    try:
        cmd = [adb] + (["-s", cfg.adb_serial] if cfg.adb_serial else []) + ["devices"]
        out = subprocess.run(cmd, capture_output=True, timeout=8, text=True).stdout
    except Exception as exc:
        return False, str(exc)
    lines = [l.strip() for l in out.splitlines()[1:] if l.strip()]
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return True, parts[0]
    return False, "adb 未发现在线设备"


def describe_backends(cfg: DeviceConfig) -> dict[str, dict[str, Any]]:
    """Collect availability info for `doctor` and auto-detection."""
    bridge = android_bridge_available()
    jar_ok, jar_detail = scrcpy_jar_exists(cfg) if bridge else (False, "未检测到 Android nsenter 桥")
    adb_ok, adb_detail = _adb_has_device(cfg)
    return {
        "scrcpy": {
            "bridge": bridge,
            "jar": jar_ok,
            "jar_detail": jar_detail,
            "manifest": cfg.scrcpy_jar,
            "max_size": cfg.scrcpy_max_size,
            "max_fps": cfg.scrcpy_max_fps,
            "bit_rate": cfg.scrcpy_bit_rate,
        },
        "adb": {"binary": bool(shutil.which(cfg.adb_bin or "adb")), "device": adb_ok, "detail": adb_detail},
        "mock": {"available": True},
    }


def detect_backend(cfg: DeviceConfig) -> str:
    info = describe_backends(cfg)
    sc = info["scrcpy"]
    if sc["bridge"] and sc["jar"]:
        return "scrcpy"
    if info["adb"]["device"]:
        return "adb"
    if sc["bridge"] and not sc["jar"]:
        raise DeviceError(
            f"检测到 Android 桥，但 {sc['jar_detail']}。\n"
            f"  先把 scrcpy-server（版本 {cfg.scrcpy_version}）推送到 {cfg.scrcpy_jar}，例如：\n"
            f"    adb push scrcpy-server {cfg.scrcpy_jar}\n"
            "  或使用 --device adb / --device mock。运行 `mobiledive doctor` 查看详细状态。"
        )
    if info["adb"]["binary"] and not info["adb"]["device"]:
        raise DeviceError(
            "adb 已安装，但没有发现在线设备。请连接 USB 或执行 `adb connect <手机IP>:<端口>`，"
            "或使用 --device mock 运行离线演示。"
        )
    raise DeviceError(
        "未检测到可用的设备后端：既没有 arm64 Debian chroot 的 Android nsenter 桥，也没有可用的 adb 设备。"
        "可以使用 --device mock 运行离线演示，或运行 `mobiledive doctor` 查看环境检查结果。"
    )


def create_device(cfg: DeviceConfig) -> Device:
    backend = (cfg.backend or "auto").strip().lower()
    if backend == "auto":
        backend = detect_backend(cfg)
    if backend == "scrcpy":
        return ScrcpyStreamDevice(cfg)
    if backend == "adb":
        return AdbDevice(cfg)
    if backend == "mock":
        return MockDevice(cfg.mock_size)
    raise DeviceError(f"未知的设备后端: {cfg.backend}（可用: auto / scrcpy / adb / mock）")