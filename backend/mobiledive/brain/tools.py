"""Tool schemas exposed to the vision model, plus tolerant action parsing."""

from __future__ import annotations

import json
import re
from typing import Any

from ..types import Action

MAX_TEXT = 4096
PACKAGE_RE = re.compile(r"^[A-Za-z]\w*(?:\.[A-Za-z]\w*)+$")
KEYS = (
    "back", "enter", "del", "home", "recents",
    "wake", "power", "volume_up", "volume_down", "notification",
)

ALIASES = {
    "click": "tap",
    "tap_text": "tap_element",
    "click_element": "tap_element",
    "input_text": "type_text",
    "type": "type_text",
    "key": "press_key",
    "launch_app": "open_app",
    "launch": "open_app",
    "open": "open_app",
    "finish": "done",
    "complete": "done",
}


class ToolError(ValueError):
    pass


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


_REASON = {"type": "string", "description": "一句简短中文，说明为什么做这个动作。"}
_COORD = {"type": "integer", "minimum": 0, "maximum": 1000}

TOOL_SPECS: list[dict[str, Any]] = [
    _tool(
        "tap",
        "点击屏幕上的一个点。x、y 是 0-1000 的归一化坐标：左上角 (0,0)，右下角 (1000,1000)。",
        {"x": _COORD, "y": _COORD, "reason": _REASON},
        ["x", "y", "reason"],
    ),
    _tool(
        "tap_element",
        "点击当前屏幕 OCR 列表中某个元素（用元素 ID，如 e3）。比坐标点击更准确，优先使用。",
        {"element": {"type": "string", "minLength": 1, "description": "当前屏幕 OCR 元素的 ID，如 e3"}, "reason": _REASON},
        ["element", "reason"],
    ),
    _tool(
        "swipe",
        "在屏幕上滑动。起点 (x1,y1) 到终点 (x2,y2)，均为 0-1000 归一化坐标。",
        {"x1": _COORD, "y1": _COORD, "x2": _COORD, "y2": _COORD, "reason": _REASON},
        ["x1", "y1", "x2", "y2", "reason"],
    ),
    _tool(
        "type_text",
        "向当前聚焦的输入框输入单行文字（支持中文）。需要先点击输入框使其聚焦。",
        {"text": {"type": "string", "minLength": 1, "description": "要输入的单行文字"}, "reason": _REASON},
        ["text", "reason"],
    ),
    _tool(
        "press_key",
        "在设备上按一个按键。息屏时用 wake 点亮屏幕（不要用 power，power 会切换开关屏）。部分设备只支持 back / enter / del / home / recents。",
        {"key": {"type": "string", "enum": list(KEYS)}, "reason": _REASON},
        ["key", "reason"],
    ),
    _tool(
        "open_app",
        "在设备上按 Android 包名打开一个应用（例如 com.android.settings、com.android.calculator2）。",
        {"package": {"type": "string", "minLength": 3, "description": "Android 包名"}, "reason": _REASON},
        ["package", "reason"],
    ),
    _tool(
        "wait",
        "等待一段时间让屏幕加载（1-10 秒）。",
        {"seconds": {"type": "number", "minimum": 0.5, "maximum": 10}, "reason": _REASON},
        ["seconds", "reason"],
    ),
    _tool(
        "ask_user",
        "向用户提问，等待用户回答后再继续。遇到需要用户决定、补充信息或确认选项时使用。",
        {"question": {"type": "string", "minLength": 1, "description": "要问用户的问题"}},
        ["question"],
    ),
    _tool(
        "done",
        "任务完成或确认无法完成时调用，并说明结果。",
        {"summary": {"type": "string", "minLength": 1, "description": "任务结果总结"}},
        ["summary"],
    ),
]

TOOL_NAMES = {tool["function"]["name"] for tool in TOOL_SPECS}


def _get_int(args: dict[str, Any], key: str, lo: int = 0, hi: int = 1000) -> int:
    if key not in args:
        raise ToolError(f"缺少参数 {key}")
    value = args[key]
    if isinstance(value, bool):
        raise ToolError(f"{key} 必须是整数")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError as exc:
            raise ToolError(f"{key} 必须是整数") from exc
    if not isinstance(value, int):
        raise ToolError(f"{key} 必须是整数")
    if value < lo or value > hi:
        raise ToolError(f"{key} 超出范围 {lo}-{hi}: {value}")
    return value


def _get_str(args: dict[str, Any], key: str, max_len: int = 4000, allow_empty: bool = False) -> str:
    if key not in args or args[key] is None:
        if allow_empty:
            return ""
        raise ToolError(f"缺少参数 {key}")
    value = args[key]
    if not isinstance(value, str):
        raise ToolError(f"{key} 必须是字符串")
    if not allow_empty and not value.strip():
        raise ToolError(f"{key} 不能为空")
    if len(value) > max_len:
        value = value[:max_len]
    return value


def parse_action(name: str, args: Any) -> Action:
    """Validate a tool call and build an Action."""
    if not isinstance(name, str) or not name.strip():
        raise ToolError("缺少工具名称")
    key = name.strip()
    key = ALIASES.get(key, key)
    if key not in TOOL_NAMES:
        raise ToolError(f"未知工具: {name}")
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError as exc:
            raise ToolError(f"工具参数不是合法 JSON: {exc}") from exc
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("工具参数必须是 JSON 对象")

    reason = str(args.get("reason", "") or "").strip()[:200]
    out: dict[str, Any] = {}

    if key == "tap":
        out = {"x": _get_int(args, "x"), "y": _get_int(args, "y")}
    elif key == "tap_element":
        out = {"element": _get_str(args, "element", 32).strip()}
    elif key == "swipe":
        out = {
            "x1": _get_int(args, "x1"),
            "y1": _get_int(args, "y1"),
            "x2": _get_int(args, "x2"),
            "y2": _get_int(args, "y2"),
        }
    elif key == "type_text":
        text = _get_str(args, "text", MAX_TEXT)
        if any(ch in text for ch in ("\n", "\r")):
            raise ToolError("type_text 只支持单行文字")
        out = {"text": text}
    elif key == "press_key":
        k = _get_str(args, "key", 20).strip().lower()
        if k not in KEYS:
            raise ToolError(f"不支持的按键: {k}（可用: {', '.join(KEYS)}）")
        out = {"key": k}
    elif key == "open_app":
        pkg = _get_str(args, "package", 200).strip()
        if not PACKAGE_RE.match(pkg):
            raise ToolError(f"不是合法的 Android 包名: {pkg}")
        out = {"package": pkg}
    elif key == "wait":
        if "seconds" not in args:
            raise ToolError("缺少参数 seconds")
        try:
            seconds = float(args["seconds"])
        except (TypeError, ValueError) as exc:
            raise ToolError("seconds 必须是数字") from exc
        if seconds != seconds or seconds < 0.2 or seconds > 60:  # NaN guard
            raise ToolError(f"seconds 超出范围: {seconds}")
        out = {"seconds": round(seconds, 2)}
    elif key == "ask_user":
        out = {"question": _get_str(args, "question", 1000)}
    elif key == "done":
        out = {"summary": _get_str(args, "summary", 2000, allow_empty=True) or "任务完成"}
    return Action(name=key, args=out, reason=reason)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first JSON object from model text (fences / prose tolerated)."""
    if not text:
        return None
    cleaned = text.strip()
    # Strip ```json ... ``` fences if present.
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.S)
    if fence:
        cleaned_candidate = fence.group(1).strip()
    else:
        cleaned_candidate = cleaned
    try:
        obj = json.loads(cleaned_candidate)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    # Scan for the first balanced object.
    start = cleaned_candidate.find("{")
    while start != -1:
        depth = 0
        quote = ""
        escaped = False
        for i in range(start, len(cleaned_candidate)):
            ch = cleaned_candidate[i]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
                continue
            if ch == '"':
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    chunk = cleaned_candidate[start : i + 1]
                    try:
                        obj = json.loads(chunk)
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        break
        start = cleaned_candidate.find("{", start + 1)
    return None


def action_from_content(text: str) -> tuple[Action | None, str]:
    """Fallback parser for models that answer with JSON in plain text."""
    if not text:
        return None, ""
    obj = extract_json_object(text)
    if not obj:
        return None, ""
    if isinstance(obj.get("function"), dict):
        obj = obj["function"]
    name = obj.get("name") or obj.get("tool") or obj.get("action") or obj.get("function_name")
    if not isinstance(name, str):
        return None, ""
    args = obj.get("arguments", obj.get("args", obj.get("parameters", obj.get("input"))))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return None, "JSON 参数解析失败"
    if not isinstance(args, dict):
        meta = {"name", "tool", "action", "function_name", "reason", "thought", "thinking", "type"}
        args = {k: v for k, v in obj.items() if k not in meta}
    if "reason" not in args and obj.get("reason"):
        args["reason"] = obj["reason"]
    try:
        return parse_action(name, args), ""
    except ToolError as exc:
        return None, str(exc)