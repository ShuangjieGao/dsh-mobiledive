"""Command line interface for mobiledive."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .agent import AgentSession
from .brain import BrainError, ScriptedBrain, create_brain, create_decision_client
from .config import (
    AppConfig,
    ConfigError,
    load_config,
    write_default_config,
)
from .device import DeviceError, create_device, describe_backends
from .logger import RunLogger, _default_state_dir
from .loop import run_fast_loop
from .server import MobilediveService, serve
from .types import Action
from .ui import ConsoleUI

DEMO_TASK = "打开计算器，计算 24×20，然后告诉我结果"


def _demo_actions() -> list[Action]:
    return [
        Action("tap_element", {"element": "e2"}, "点击桌面上的计算器图标"),
        Action("tap_element", {"element": "e12"}, "输入数字 2"),
        Action("tap_element", {"element": "e14"}, "输入数字 4"),
        Action("tap_element", {"element": "e13"}, "按乘号"),
        Action("tap_element", {"element": "e12"}, "输入数字 2"),
        Action("tap_element", {"element": "e15"}, "输入数字 0"),
        Action("tap_element", {"element": "e17"}, "按等号查看结果"),
        Action("done", {"summary": "计算器显示 480，24×20=480"}, "任务完成"),
    ]


def _apply_cli_overrides(cfg: AppConfig, args: argparse.Namespace) -> None:
    if getattr(args, "device", None):
        cfg.device.backend = args.device
    if getattr(args, "provider", None):
        cfg.brain.provider = args.provider
    if getattr(args, "base_url", None):
        cfg.brain.base_url = args.base_url
    if getattr(args, "api_key", None):
        cfg.brain.api_key = args.api_key
    if getattr(args, "model", None):
        cfg.brain.model = args.model
    if getattr(args, "max_steps", None):
        cfg.safety.max_steps = max(1, int(args.max_steps))
    if getattr(args, "dry_run", False):
        cfg.safety.dry_run = True
    if getattr(args, "voice", False):
        cfg.voice.enabled = True
    if getattr(args, "no_voice", False):
        cfg.voice.enabled = False
    if getattr(args, "decision_model", None):
        cfg.decision.model = args.decision_model
    if getattr(args, "decision_endpoint", None):
        cfg.decision.endpoint = args.decision_endpoint
    if getattr(args, "adb_bin", None):
        cfg.device.adb_bin = args.adb_bin
    if getattr(args, "adb_serial", None):
        cfg.device.adb_serial = args.adb_serial


def _masked_config(cfg: AppConfig) -> dict[str, Any]:
    data = cfg.to_dict()
    key = data.get("brain", {}).get("api_key", "")
    if key:
        data["brain"]["api_key"] = "***（已设置，长度 %d）" % len(key)
    return data


def _cmd_config(args: argparse.Namespace) -> int:
    sub = getattr(args, "config_command", None)
    if sub == "init":
        try:
            path = write_default_config(getattr(args, "path", None), getattr(args, "force", False))
        except ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已写入默认配置：{path}")
        print("请填入 [brain].api_key / model（或设置环境变量 MOBILEDIVE_API_KEY），然后运行 `mobiledive doctor`。")
        return 0
    if sub == "show":
        cfg = load_config(getattr(args, "config", None))
        print(f"# 配置文件：{cfg.source_path or '（未找到，使用默认值）'}")
        print(json.dumps(_masked_config(cfg), ensure_ascii=False, indent=2))
        return 0
    print("用法：mobiledive config {init|show} [--path PATH] [--force]")
    return 1


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------

class _Report:
    def __init__(self) -> None:
        self.ok = True

    @staticmethod
    def line(mark: str, text: str) -> None:
        print(f"  {mark} {text}")

    def good(self, text: str) -> None:
        self.line("✓", text)

    def warn(self, text: str) -> None:
        self.line("!", text)

    def bad(self, text: str) -> None:
        self.ok = False
        self.line("✗", text)


def _debian_version() -> str:
    for path in ("/etc/debian_version",):
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return ""


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(getattr(args, "config", None))
    if getattr(args, "device", None):
        cfg.device.backend = args.device
    rep = _Report()

    print(f"Mobiledive doctor  v{__version__}")
    print("\n[系统]")
    rep.good(f"架构 {platform.machine()} · Python {platform.python_version()}"
             + (f" · Debian {_debian_version()}" if _debian_version() else ""))
    if sys.version_info < (3, 9):
        rep.bad("需要 Python 3.9 或更高版本")
    try:
        import PIL  # type: ignore

        rep.good(f"Pillow {PIL.__version__}（可缩放/压缩截图，减少流量）")
    except Exception:
        rep.warn("未安装 Pillow（python3-pil）：截图将以原始 PNG 发送，速度较慢")
    if shutil.which("ffmpeg"):
        rep.good("ffmpeg 已安装（scrcpy 主屏 H.264→PNG 流式解码与部分语音功能需要）")
    else:
        rep.warn("未安装 ffmpeg（scrcpy 后端解码 H.264 视频流与部分语音功能需要）")

    print("\n[配置与模型]")
    if cfg.source_path:
        rep.good(f"配置文件：{cfg.source_path}")
    else:
        rep.warn("未找到配置文件（使用默认值）— 可运行 `mobiledive config init` 生成")
    key = cfg.brain.api_key or os.environ.get("MOBILEDIVE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    rep.good(f"provider={cfg.brain.provider} · model={cfg.brain.model} · base_url={cfg.brain.base_url}")
    if key:
        rep.good(f"API key 已配置（长度 {len(key)}，未显示）")
    elif cfg.brain.provider == "mock":
        rep.good("provider=mock，无需 API key")
    else:
        rep.warn("未配置 API key：在配置文件 [brain].api_key 填写，或设置 MOBILEDIVE_API_KEY / OPENAI_API_KEY")

    print("\n[设备后端]")
    backends = describe_backends(cfg.device)
    sc = backends["scrcpy"]
    if sc["bridge"]:
        rep.good("Android nsenter 桥可用（arm64 Debian chroot + root）")
    else:
        rep.warn("未检测到 Android nsenter 桥（scrcpy 主屏流式后端需要 arm64 Debian chroot + root + nsenter）")
    if sc["jar"]:
        rep.good(f"scrcpy-server jar：{sc['jar_detail']}（v{cfg.device.scrcpy_version}，主屏模式不创建虚拟副屏）")
    else:
        rep.warn(f"scrcpy-server jar 不可用：{sc['jar_detail']}")
    rep.line(" ", f"流参数：max_size={sc['max_size']} · max_fps={sc['max_fps']} · bit_rate={sc['bit_rate']} · swipe_ms={cfg.device.scrcpy_swipe_ms}")
    adb = backends["adb"]
    if adb["binary"]:
        rep.good(f"adb：{adb['detail']}")
    else:
        rep.warn("未安装 adb（仅在使用 adb 后端时需要）")
    rep.good("mock 后端可用（`mobiledive demo`）")
    if cfg.device.backend == "auto":
        if sc["bridge"] and sc["jar"]:
            rep.good("auto 将选择：scrcpy（主屏流式采集）")
        elif adb["device"]:
            rep.good("auto 将选择：adb")
        else:
            rep.warn("auto 当前没有可用设备（scrcpy 桥/jar 未就绪且没有 adb 设备）")
    else:
        rep.good(f"已指定设备后端：{cfg.device.backend}")

    print("\n[Decision / SystemOne]")
    dkey = cfg.decision.api_key or os.environ.get("MOBILEDIVE_DECISION_API_KEY") or os.environ.get("OPENCODE_API_KEY") or ""
    rep.good(f"model={cfg.decision.model} · endpoint={cfg.decision.endpoint}")
    if dkey:
        rep.good(f"Decision API key 已配置（长度 {len(dkey)}，未显示）")
    else:
        rep.warn("未配置 Decision API key：设置 MOBILEDIVE_DECISION_API_KEY 或 OPENCODE_API_KEY，或在 [decision].api_key 填写")
    rep.line(" ", f"图片参数：max_side={cfg.decision.image_side} · jpeg_quality={cfg.decision.jpeg_quality} · enabled={cfg.decision.enabled}")
    rep.line(" ", f"本地 HTTP 控制面：{cfg.server.host}:{cfg.server.port}（`mobiledive serve`，供 DSH 插件连接）")

    print("\n[语音]")
    from .voice import describe_voice

    v = describe_voice(cfg.voice, cfg.brain)
    if v.get("recorder"):
        rep.good(f"麦克风采集：{v['recorder']}")
    else:
        rep.warn("未找到麦克风采集命令（arecord / parecord / ffmpeg）")
    if v.get("stt"):
        rep.good(f"语音识别 STT：{v['stt']}")
    else:
        rep.warn("语音识别不可用：" + str(v.get("stt_error") or "未配置 whisper 模型且无 API key / Termux API"))
    if v.get("tts"):
        rep.good(f"语音播报 TTS：{v['tts']}")
    else:
        rep.warn("语音播报不可用：" + str(v.get("tts_error") or "未找到可用 TTS 引擎（termux-tts-speak / espeak-ng / piper；OpenAI TTS 需要 API key 且本机有 ffplay/aplay/paplay/mpv）"))
    if cfg.voice.enabled:
        rep.good("配置中已启用语音（voice.enabled=true）")
    else:
        rep.line(" ", "提示：加 --voice 或把 [voice].enabled 设为 true 可启用语音；不加时用键盘文字交互")

    print("\n结论：" + ("核心环境正常" if rep.ok else "存在需要处理的问题，请查看上面的 ✗ / !"))
    return 0 if rep.ok else 1


# --------------------------------------------------------------------------
# run / demo
# --------------------------------------------------------------------------

def _make_logger(cfg: AppConfig, save_frames_arg: str | None) -> RunLogger:
    frames_dir = save_frames_arg
    if frames_dir is None and cfg.agent.save_frames:
        frames_dir = str(_default_state_dir() / "frames")
    return RunLogger(save_frames_dir=frames_dir, enabled=cfg.agent.log_enabled)


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(getattr(args, "config", None))
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _apply_cli_overrides(cfg, args)
    if getattr(args, "save_frames", None):
        cfg.agent.save_frames = True
    ui = ConsoleUI()

    try:
        device = create_device(cfg.device)
    except DeviceError as exc:
        ui.warn(str(exc))
        return 2
    try:
        brain = create_brain(cfg.brain)
    except BrainError as exc:
        ui.warn(str(exc))
        device.close()
        return 2

    voice = None
    if cfg.voice.enabled:
        from .voice import VoiceSession

        voice = VoiceSession(cfg.voice, cfg.brain, ui)

    logger = _make_logger(cfg, getattr(args, "save_frames", None))
    session = AgentSession(device, brain, cfg, ui, voice=voice, logger=logger, assume_yes=bool(args.yes))
    ui.banner(
        f"Mobiledive {__version__}",
        [
            f"设备后端: {device.name}",
            f"模型: {cfg.brain.model or cfg.brain.provider} @ {cfg.brain.base_url}",
            f"语音: {'开启' if cfg.voice.enabled else '关闭（键盘文字交互）'} · 敏感确认: {'关闭' if not cfg.safety.confirm_sensitive else ('自动确认(--yes)' if args.yes else '开启')}",
            f"运行日志: {logger.path or '未写入'}",
        ],
    )
    code = 0
    try:
        if args.task:
            result = session.run(args.task)
            code = 0 if result.status == "completed" else 1
        else:
            first = True
            while True:
                if voice is not None:
                    task = voice.ask("请告诉我你想让我在手机上做什么？") if first else voice.ask("还有什么要做的？")
                else:
                    task = ui.ask("任务（直接回车退出）> ").strip()
                first = False
                if not task:
                    break
                if task.lower() in ("exit", "quit", "q", "退出"):
                    break
                result = session.run(task)
                if not sys.stdin.isatty() and voice is None:
                    break
    except KeyboardInterrupt:
        ui.warn("已中断（Ctrl+C）")
        code = 130
    finally:
        session.close()
        if voice is not None:
            voice.close()
        logger.close()
    return code


def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(getattr(args, "config", None))
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _apply_cli_overrides(cfg, args)
    host = getattr(args, "host", None) or cfg.server.host
    port = getattr(args, "port", None) or cfg.server.port
    token = getattr(args, "token", None)
    if token is None:
        token = cfg.server.token or os.environ.get("MOBILEDIVE_SERVER_TOKEN") or ""
    try:
        device = create_device(cfg.device)
    except DeviceError as exc:
        print(f"设备后端不可用：{exc}", file=sys.stderr)
        return 2
    try:
        decision = create_decision_client(cfg.decision) if cfg.decision.enabled else None
    except BrainError as exc:
        print(f"Decision 配置错误：{exc}", file=sys.stderr)
        device.close()
        return 2
    return serve(cfg, device, decision, host=host, port=port, token=token)


def _parse_choices_arg(raw: str) -> dict[str, str]:
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("choices JSON 必须是对象")
        return {str(k): str(v) for k, v in obj.items()}
    out: dict[str, str] = {}
    for item in text.split(","):
        if not item.strip():
            continue
        if "=" in item:
            key, value = item.split("=", 1)
            out[key.strip()] = value.strip()
        else:
            out[item.strip()] = item.strip()
    return out


def _cmd_decide(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(getattr(args, "config", None))
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _apply_cli_overrides(cfg, args)
    try:
        device = create_device(cfg.device)
        decision = create_decision_client(cfg.decision)
    except (DeviceError, BrainError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    service = MobilediveService(cfg, device, decision)
    try:
        payload: dict[str, Any] = {
            "question": args.question,
            "question_id": args.question_id,
            "type": args.type,
            "context": args.context or "",
            "image_side": args.image_side or cfg.decision.image_side,
        }
        if args.choices:
            payload["choices"] = _parse_choices_arg(args.choices)
        elif args.choices_json:
            payload["choices"] = json.loads(args.choices_json)
        if args.crop:
            payload["crop"] = [int(x) for x in args.crop.split(",")]
        if args.text_only:
            payload["text_only"] = True
        out = service.decide_payload(payload)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        try:
            device.close()
        except Exception:
            pass


def _cmd_loop(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(getattr(args, "config", None))
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _apply_cli_overrides(cfg, args)
    try:
        spec_data = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"无法读取 loop spec: {exc}", file=sys.stderr)
        return 2
    try:
        device = create_device(cfg.device)
        decision = create_decision_client(cfg.decision)
    except (DeviceError, BrainError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        result = run_fast_loop(device, decision, cfg, spec_data)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") in ("stopped", "max_steps", "timeout", "cancelled", "low_confidence") else 1
    finally:
        try:
            device.close()
        except Exception:
            pass


def _cmd_demo(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(getattr(args, "config", None))
    except ConfigError:
        cfg = AppConfig()
    cfg.brain.provider = "mock"
    cfg.brain.model = "scripted-demo"
    cfg.device.backend = "mock"
    cfg.safety.dry_run = False
    cfg.safety.confirm_sensitive = True
    cfg.agent.post_action_delay = 0.12
    cfg.agent.log_enabled = False
    cfg.safety.max_steps = max(cfg.safety.max_steps, 12)
    if getattr(args, "voice", False):
        cfg.voice.enabled = True
    ui = ConsoleUI()
    device = create_device(cfg.device)
    brain = ScriptedBrain(_demo_actions())
    voice = None
    if cfg.voice.enabled:
        from .voice import VoiceSession

        voice = VoiceSession(cfg.voice, cfg.brain, ui)
    session = AgentSession(device, brain, cfg, ui, voice=voice, logger=RunLogger(enabled=False))
    ui.banner(f"Mobiledive {__version__} · 离线演示", ["mock 虚拟手机 + 脚本模型，不联网、不碰真实设备"])
    try:
        result = session.run(DEMO_TASK)
    finally:
        session.close()
        if voice is not None:
            voice.close()
    return 0 if result.status == "completed" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mobiledive",
        description="Skydive 式语音 + 屏幕实时手机操作 Agent（arm64 Debian）",
    )
    parser.add_argument("--version", action="version", version=f"mobiledive {__version__}")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="运行 Agent")
    run_p.add_argument("-t", "--task", help="任务文本；不填则交互式输入（语音模式下说话输入）")
    run_p.add_argument("--config", help="配置文件路径（默认 ~/.config/mobiledive/config.toml）")
    run_p.add_argument("--device", choices=["auto", "scrcpy", "adb", "mock"], help="设备后端")
    run_p.add_argument("--provider", choices=["openai", "mock"], help="模型提供方")
    run_p.add_argument("--base-url", help="OpenAI 兼容接口地址，例如 https://api.openai.com/v1")
    run_p.add_argument("--api-key", help="API key（也可用环境变量 MOBILEDIVE_API_KEY）")
    run_p.add_argument("--model", help="视觉+工具调用模型名")
    run_p.add_argument("--voice", action="store_true", help="启用语音输入输出")
    run_p.add_argument("--no-voice", action="store_true", help="强制关闭语音")
    run_p.add_argument("--dry-run", action="store_true", help="只规划不执行（不触碰设备）")
    run_p.add_argument("--yes", action="store_true", help="自动确认敏感操作（危险，慎用）")
    run_p.add_argument("--max-steps", type=int, help="单个任务最大步数")
    run_p.add_argument("--save-frames", metavar="DIR", help="把每步截图保存到目录")
    run_p.add_argument("--adb-bin", help="adb 可执行文件路径（adb 后端）")
    run_p.add_argument("--adb-serial", help="adb 设备序列号（adb 后端）")
    run_p.set_defaults(func=_cmd_run)

    doc_p = sub.add_parser("doctor", help="检查运行环境与依赖")
    doc_p.add_argument("--config", help="配置文件路径")
    doc_p.add_argument("--device", choices=["auto", "scrcpy", "adb", "mock"])
    doc_p.add_argument("--adb-bin")
    doc_p.add_argument("--adb-serial")
    doc_p.set_defaults(func=_cmd_doctor)

    cfg_p = sub.add_parser("config", help="配置文件管理")
    cfg_sub = cfg_p.add_subparsers(dest="config_command")
    init_p = cfg_sub.add_parser("init", help="写入默认配置模板")
    init_p.add_argument("--path", help="目标路径")
    init_p.add_argument("--force", action="store_true", help="覆盖已有文件")
    init_p.set_defaults(func=_cmd_config)
    show_p = cfg_sub.add_parser("show", help="显示当前生效配置（隐藏 key）")
    show_p.add_argument("--config")
    show_p.set_defaults(func=_cmd_config)

    demo_p = sub.add_parser("demo", help="mock 设备 + 脚本模型的离线演示")
    demo_p.add_argument("--config")
    demo_p.add_argument("--voice", action="store_true")
    demo_p.set_defaults(func=_cmd_demo)

    serve_p = sub.add_parser("serve", help="启动本地 HTTP 控制面（供 DSH 插件使用）")
    serve_p.add_argument("--config")
    serve_p.add_argument("--device", choices=["auto", "scrcpy", "adb", "mock"])
    serve_p.add_argument("--adb-bin")
    serve_p.add_argument("--adb-serial")
    serve_p.add_argument("--decision-model")
    serve_p.add_argument("--decision-endpoint")
    serve_p.add_argument("--host", help="监听地址（默认读取 [server].host，127.0.0.1）")
    serve_p.add_argument("--port", type=int, help="监听端口（默认读取 [server].port，17853）")
    serve_p.add_argument("--token", help="可选 Bearer token（默认读取 [server].token / MOBILEDIVE_SERVER_TOKEN）")
    serve_p.set_defaults(func=_cmd_serve)

    decide_p = sub.add_parser("decide", help="用 gemini-decision-2 对当前屏幕做一次快速判断")
    decide_p.add_argument("--config")
    decide_p.add_argument("--device", choices=["auto", "scrcpy", "adb", "mock"])
    decide_p.add_argument("--adb-bin")
    decide_p.add_argument("--adb-serial")
    decide_p.add_argument("--decision-model")
    decide_p.add_argument("--decision-endpoint")
    decide_p.add_argument("--question", default="根据当前屏幕，下一步应该选择哪个选项？")
    decide_p.add_argument("--question-id", default="next")
    decide_p.add_argument("--type", choices=["choice", "noul", "score"], default="choice")
    decide_p.add_argument("--choices", help='选项，例如 "left=向左,right=向右" 或 JSON 对象')
    decide_p.add_argument("--choices-json", help="选项 JSON（对象或列表）")
    decide_p.add_argument("--context", default="")
    decide_p.add_argument("--image-side", type=int, default=0)
    decide_p.add_argument("--crop", help="裁剪区域 x1,y1,x2,y2（0-1000 归一化坐标）")
    decide_p.add_argument("--text-only", action="store_true")
    decide_p.set_defaults(func=_cmd_decide)

    loop_p = sub.add_parser("loop", help="运行 JSON 描述的快速 choice 循环（Decision 模型 + 固定动作）")
    loop_p.add_argument("--config")
    loop_p.add_argument("--device", choices=["auto", "scrcpy", "adb", "mock"])
    loop_p.add_argument("--adb-bin")
    loop_p.add_argument("--adb-serial")
    loop_p.add_argument("--decision-model")
    loop_p.add_argument("--decision-endpoint")
    loop_p.add_argument("--spec", required=True, help="loop spec JSON 文件路径")
    loop_p.set_defaults(func=_cmd_loop)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 0
    return int(func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())