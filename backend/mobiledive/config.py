"""Configuration handling (TOML with a dependency-free fallback parser)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

try:  # Python >= 3.11
    import tomllib as _toml
except ImportError:  # pragma: no cover - exercised on older Debian Python
    _toml = None


DEFAULT_CONFIG_PATH = "~/.config/mobiledive/config.toml"


@dataclass
class BrainConfig:
    provider: str = "openai"  # openai (OpenAI-compatible chat/completions) | mock
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    timeout: float = 60.0
    max_tokens: int = 1024
    temperature: float = 0.2
    stream: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class DeviceConfig:
    backend: str = "auto"  # auto | scrcpy | adb | mock
    adb_bin: str = "adb"
    adb_serial: str = ""
    # scrcpy main-display stream (no virtual display is created)
    scrcpy_jar: str = "/data/local/tmp/scrcpy-server-v4.1.jar"
    scrcpy_version: str = "4.1"
    scrcpy_max_size: int = 1280  # 0 = native resolution
    scrcpy_max_fps: int = 30
    scrcpy_bit_rate: int = 8_000_000
    scrcpy_swipe_ms: int = 120
    scrcpy_start_timeout: float = 15.0
    mock_size: str = "900x1600"


@dataclass
class VoiceConfig:
    enabled: bool = False
    stt: str = "auto"  # auto | openai | whisper_cpp | termux | none
    tts: str = "auto"  # auto | openai | espeak_ng | piper | termux | none
    language: str = "zh"
    whisper_bin: str = "whisper-cli"
    whisper_model: str = ""
    stt_model: str = "whisper-1"
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"
    espeak_voice: str = "cmn"
    piper_model: str = ""
    alsa_device: str = "default"
    speech_threshold: float = 450.0
    silence_seconds: float = 0.9
    start_chunks: int = 2
    barge_in: bool = True


@dataclass
class SafetyConfig:
    confirm_sensitive: bool = True
    dry_run: bool = False
    max_steps: int = 25
    extra_patterns: list[str] = field(default_factory=list)


@dataclass
class AgentConfig:
    post_action_delay: float = 0.08
    max_history: int = 14
    save_frames: bool = False
    log_enabled: bool = True
    stream_dispatch: bool = True  # execute the first complete streamed action immediately
    hud: bool = True  # print the one-line six-clock latency HUD after every action
    wait_for_frame: bool = True  # wait for a newer streamed frame after an action instead of sleeping
    wait_frame_timeout: float = 1.2


@dataclass
class ImageConfig:
    max_side: int = 1024
    jpeg_quality: int = 70


@dataclass
class DecisionConfig:
    """Fast System One decision model (OpenCode Go SystemOne / gemini-decision-*).

    Used for low-latency visual choice/noul/score decisions and the fast
    choice loop. It is separate from the instruction brain (deepseek / OpenAI).
    """

    enabled: bool = True
    endpoint: str = "https://opencode.ai/inference/go/systemone/v1/systemone"
    api_key: str = ""
    model: str = "gemini-decision-2"
    timeout: float = 20.0
    max_retries: int = 2
    image_side: int = 720
    jpeg_quality: int = 70


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 17853
    token: str = ""


@dataclass
class AppConfig:
    brain: BrainConfig = field(default_factory=BrainConfig)
    device: DeviceConfig = field(default_factory=DeviceConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    decision: DecisionConfig = field(default_factory=DecisionConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    source_path: str = ""  # config file actually loaded ("" when defaults only)

    def to_dict(self) -> dict[str, Any]:
        return {f.name: _dataclass_to_dict(getattr(self, f.name)) for f in fields(self) if is_dataclass(getattr(self, f.name))}


def _dataclass_to_dict(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields(obj):
        value = getattr(obj, f.name)
        out[f.name] = _dataclass_to_dict(value) if is_dataclass(value) else value
    return out


def default_config_path() -> Path:
    env = os.environ.get("MOBILEDIVE_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path(DEFAULT_CONFIG_PATH).expanduser()


# --------------------------------------------------------------------------
# Minimal TOML subset parser (sections, dotted sections, scalars, arrays)
# --------------------------------------------------------------------------

def _strip_comment(line: str) -> str:
    out = []
    quote = ""
    escaped = False
    for ch in line:
        if quote:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = ""
        else:
            if ch in ('"', "'"):
                quote = ch
                out.append(ch)
            elif ch == "#":
                break
            else:
                out.append(ch)
    return "".join(out).strip()


def _split_array(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    escaped = False
    depth = 0
    for ch in text:
        if quote:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        inner = text[1:-1]
        try:
            import json

            return json.loads('"' + inner + '"')
        except Exception:
            return inner.replace('\\"', '"').replace("\\\\", "\\")
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1]
    low = text.lower()
    if low in ("true", "false"):
        return low == "true"
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_array(inner)]
    if text.startswith("{") and text.endswith("}"):
        inner = text[1:-1].strip()
        result: dict[str, Any] = {}
        if inner:
            for item in _split_array(inner):
                if "=" in item:
                    k, v = item.split("=", 1)
                    result[k.strip().strip('"\'')] = _parse_scalar(v)
        return result
    cleaned = text.replace("_", "")
    try:
        return int(cleaned)
    except ValueError:
        pass
    try:
        return float(cleaned)
    except ValueError:
        return text


def mini_toml_loads(text: str) -> dict[str, Any]:
    """Parse the flat/dotted-section TOML subset used by mobiledive configs."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    for raw_line in text.splitlines():
        line = _strip_comment(raw_line)
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            name = line[1:-1].strip()
            node = root
            for part in name.split("."):
                part = part.strip().strip('"\'')
                if not isinstance(node.get(part), dict):
                    node[part] = {}
                node = node[part]
            current = node
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().strip('"\'')
        current[key] = _parse_scalar(value)
    return root


def _load_toml_text(text: str) -> dict[str, Any]:
    if _toml is not None:
        try:
            return _toml.loads(text)
        except Exception:
            # Fall through to the lenient parser so one small typo does not
            # make the whole configuration unusable.
            return mini_toml_loads(text)
    return mini_toml_loads(text)


def _apply_section(obj: Any, values: Any) -> None:
    if not isinstance(values, dict):
        return
    known = {f.name: f for f in fields(obj)}
    for key, value in values.items():
        if key not in known:
            continue
        current = getattr(obj, key)
        if is_dataclass(current) and isinstance(value, dict):
            _apply_section(current, value)
        elif key == "extra_patterns":
            if isinstance(value, list):
                setattr(obj, key, [str(v) for v in value])
        elif value is None:
            continue
        else:
            setattr(obj, key, value)


def apply_env_overrides(cfg: AppConfig, env: dict[str, str] | None = None) -> AppConfig:
    env = os.environ if env is None else env
    b = cfg.brain
    if env.get("MOBILEDIVE_PROVIDER"):
        b.provider = env["MOBILEDIVE_PROVIDER"]
    if env.get("MOBILEDIVE_BASE_URL"):
        b.base_url = env["MOBILEDIVE_BASE_URL"]
    if env.get("MOBILEDIVE_API_KEY"):
        b.api_key = env["MOBILEDIVE_API_KEY"]
    elif env.get("OPENAI_API_KEY") and not b.api_key:
        b.api_key = env["OPENAI_API_KEY"]
    if env.get("MOBILEDIVE_MODEL"):
        b.model = env["MOBILEDIVE_MODEL"]
    if env.get("MOBILEDIVE_DEVICE"):
        cfg.device.backend = env["MOBILEDIVE_DEVICE"]
    if env.get("MOBILEDIVE_VOICE") in ("1", "true", "yes", "on"):
        cfg.voice.enabled = True
    if env.get("MOBILEDIVE_MAX_STEPS"):
        try:
            cfg.safety.max_steps = int(env["MOBILEDIVE_MAX_STEPS"])
        except ValueError:
            pass
    if env.get("MOBILEDIVE_SCRCPY_JAR"):
        cfg.device.scrcpy_jar = env["MOBILEDIVE_SCRCPY_JAR"]
    d = cfg.decision
    if env.get("MOBILEDIVE_DECISION_ENDPOINT"):
        d.endpoint = env["MOBILEDIVE_DECISION_ENDPOINT"]
    if env.get("MOBILEDIVE_DECISION_API_KEY"):
        d.api_key = env["MOBILEDIVE_DECISION_API_KEY"]
    elif env.get("OPENCODE_API_KEY") and not d.api_key:
        d.api_key = env["OPENCODE_API_KEY"]
    if env.get("MOBILEDIVE_DECISION_MODEL"):
        d.model = env["MOBILEDIVE_DECISION_MODEL"]
    if env.get("MOBILEDIVE_SERVER_TOKEN"):
        cfg.server.token = env["MOBILEDIVE_SERVER_TOKEN"]
    if env.get("MOBILEDIVE_SERVER_PORT"):
        try:
            cfg.server.port = int(env["MOBILEDIVE_SERVER_PORT"])
        except ValueError:
            pass
    return cfg


def load_config(path: str | os.PathLike[str] | None = None, env: dict[str, str] | None = None) -> AppConfig:
    cfg = AppConfig()
    config_path = Path(path).expanduser() if path else default_config_path()
    if config_path.is_file():
        try:
            data = _load_toml_text(config_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ConfigError(f"无法读取配置文件 {config_path}: {exc}") from exc
        for section in ("brain", "device", "voice", "safety", "agent", "image", "decision", "server"):
            if section in data:
                _apply_section(getattr(cfg, section), data[section])
        if "source" in data:  # reserved, ignored
            pass
        cfg.source_path = str(config_path)
    apply_env_overrides(cfg, env)
    _validate(cfg)
    return cfg


def _validate(cfg: AppConfig) -> None:
    if cfg.safety.max_steps < 1:
        cfg.safety.max_steps = 1
    if cfg.image.max_side < 128:
        cfg.image.max_side = 128
    cfg.image.jpeg_quality = max(30, min(95, int(cfg.image.jpeg_quality)))
    if cfg.agent.max_history < 2:
        cfg.agent.max_history = 2
    cfg.decision.image_side = max(256, min(2048, int(cfg.decision.image_side)))
    cfg.decision.jpeg_quality = max(30, min(95, int(cfg.decision.jpeg_quality)))
    if cfg.decision.timeout <= 0:
        cfg.decision.timeout = 20.0
    if cfg.server.port <= 0 or cfg.server.port > 65535:
        cfg.server.port = 17853


class ConfigError(RuntimeError):
    pass


DEFAULT_CONFIG_TEMPLATE = """# Mobiledive 配置文件（TOML）
# 位置: ~/.config/mobiledive/config.toml
# 也可用环境变量 MOBILEDIVE_CONFIG 指定其他路径。

[brain]
# provider: openai（任意 OpenAI 兼容的 /chat/completions 视觉+工具模型）或 mock
provider = "openai"
base_url = "https://api.openai.com/v1"
# 也可以留空，改用环境变量 MOBILEDIVE_API_KEY 或 OPENAI_API_KEY
api_key = ""
# 需要支持图片输入 + 工具调用（function calling）的模型
model = "gpt-4o-mini"
timeout = 60.0
max_tokens = 1024
temperature = 0.2
stream = true
# 可选：额外的 HTTP 请求头（例如 x-opencode-session）。注意：写在这里会保存到配置文件。
# headers = { "x-opencode-session" = "my-session" }

[device]
# backend: auto / scrcpy / adb / mock
#   scrcpy: arm64 Debian chroot 内通过 nsenter + scrcpy-server 流式采集主屏（不创建虚拟副屏）
#   adb:    通过 adb 控制一台 Android 手机（screencap 截图，兼容性兜底）
#   mock:   虚拟屏幕，用于离线演示和测试
backend = "auto"
scrcpy_jar = "/data/local/tmp/scrcpy-server-v4.1.jar"
scrcpy_version = "4.1"
scrcpy_max_size = 1280
scrcpy_max_fps = 30
scrcpy_bit_rate = 8000000
scrcpy_swipe_ms = 120
scrcpy_start_timeout = 15.0
adb_bin = "adb"
adb_serial = ""
mock_size = "900x1600"

[voice]
enabled = false
# stt: auto / openai / whisper_cpp / termux / none
stt = "auto"
# tts: auto / openai / espeak_ng / piper / termux / none
tts = "auto"
language = "zh"
whisper_bin = "whisper-cli"
whisper_model = ""
stt_model = "whisper-1"
tts_model = "tts-1"
tts_voice = "alloy"
espeak_voice = "cmn"
piper_model = ""
alsa_device = "default"
speech_threshold = 450
silence_seconds = 0.9
barge_in = true

[safety]
confirm_sensitive = true
dry_run = false
max_steps = 25
extra_patterns = []

[agent]
post_action_delay = 0.08
max_history = 14
save_frames = false
log_enabled = true
stream_dispatch = true
hud = true
wait_for_frame = true
wait_frame_timeout = 1.2

[image]
max_side = 1024
jpeg_quality = 70

[decision]
# 快速 System One 决策模型（OpenCode Go SystemOne）。默认 gemini-decision-2。
# 也可用环境变量 MOBILEDIVE_DECISION_API_KEY / OPENCODE_API_KEY 提供 key。
enabled = true
endpoint = "https://opencode.ai/inference/go/systemone/v1/systemone"
api_key = ""
model = "gemini-decision-2"
timeout = 20.0
max_retries = 2
image_side = 720
jpeg_quality = 70

[server]
# `mobiledive serve` 的本地 HTTP 控制接口（供 DSH 插件使用，仅监听回环）。
host = "127.0.0.1"
port = 17853
token = ""
"""


def write_default_config(path: str | os.PathLike[str] | None = None, force: bool = False) -> Path:
    target = Path(path).expanduser() if path else default_config_path()
    if target.exists() and not force:
        raise ConfigError(f"配置文件已存在：{target}（使用 --force 覆盖）")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DEFAULT_CONFIG_TEMPLATE, encoding="utf-8")
    try:
        target.chmod(0o600)  # may contain an API key
    except OSError:
        pass
    return target