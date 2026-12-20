"""Prompt construction for the vision model."""

from __future__ import annotations

from .safety import SafetyPolicy
from .types import Frame, StepRecord

SYSTEM_PROMPT = """你是 Mobiledive（手机潜水员），一个运行在 arm64 Debian 上的“语音 + 屏幕”实时手机操作助手。
你能看到当前手机屏幕的截图（以及可选的 OCR 文字区域），并通过工具一步一步完成用户的任务。

【当前设备】
- 后端: {device_name}（{device_desc}）
- 屏幕逻辑分辨率: {width} x {height} 像素
- 支持按键: {keys}
- OCR 元素: {elements_supported}

【坐标规则】
- tap / swipe 使用 0-1000 的归一化整数坐标，相对整块屏幕：左上角 (0,0)，右下角 (1000,1000)。
- OCR 文字元素格式为 `[元素ID] 文字 @ (x,y)`，(x,y) 是该区域中心的归一化坐标；带 ⚠ 的元素命中敏感词。
- 目标有元素 ID 时，优先用 tap_element 点击，比坐标更准。

【执行规则】
1. 每次只调用一个工具。动作执行后，下一轮会提供新的截图。
2. reason 用一句简短中文说明原因。
3. 输入文字前先点击输入框；输入后需要提交时，再点击“发送/搜索/确定”或按 enter。
4. 动作后画面可能还在加载：若没变化，可 wait 1~2 秒再观察；不要盲目重复失败的动作。
5. 需要用户决定、补充信息或验证时，调用 ask_user。
6. 任务完成或确认无法完成时，调用 done，并在 summary 中说明结果。
7. 系统会自动拦截并请求用户确认敏感操作（支付、删除、发送消息、修改密码等）。你正常提出动作即可，不要尝试绕过；用户拒绝后换一种方式或询问用户。
8. 只依据截图和 OCR 内容行动，不要编造屏幕上不存在的信息。"""


def build_system_prompt(device, width: int, height: int) -> str:
    return SYSTEM_PROMPT.format(
        device_name=device.name,
        device_desc=device.describe(),
        width=width,
        height=height,
        keys=" / ".join(device.supported_keys),
        elements_supported="支持（可用 tap_element）" if getattr(device, "supports_elements", False) else "不支持（请用 tap 坐标）",
    )


def render_elements(frame: Frame, safety: SafetyPolicy, max_elements: int = 60) -> tuple[str, list[str]]:
    """Render OCR elements as prompt lines; return (text, sensitive_tokens)."""
    lines: list[str] = []
    flagged: list[str] = []
    for element in frame.elements[:max_elements]:
        hits = safety.scan(element.text)
        for token in hits:
            if token not in flagged:
                flagged.append(token)
        text = " ".join(element.text.split())
        if len(text) > 48:
            text = text[:47] + "…"
        x, y = element.center_norm(frame.width, frame.height)
        warn = "⚠ " if hits else ""
        lines.append(f"- [{element.id}] {warn}{text} @ ({x},{y})")
    if len(frame.elements) > max_elements:
        lines.append(f"- … 其余 {len(frame.elements) - max_elements} 个元素已省略")
    return "\n".join(lines), flagged


def render_history(records: list[StepRecord], max_items: int = 14) -> str:
    if not records:
        return ""
    lines: list[str] = []
    omitted = max(0, len(records) - max_items)
    if omitted:
        lines.append(f"（更早的 {omitted} 步已省略）")
    for record in records[omitted:]:
        lines.append(record.to_prompt_line())
    return "\n".join(lines)


def build_user_text(
    task: str,
    notes: list[str],
    history: list[StepRecord],
    frame: Frame,
    elements_text: str,
    screen_flags: list[str],
    max_history: int = 14,
) -> str:
    sections: list[str] = ["【任务】\n" + task]
    if notes:
        sections.append("【用户补充 / 打断】\n" + "\n".join(f"- {n}" for n in notes[-8:]))
    history_text = render_history(history, max_history)
    if history_text:
        sections.append("【最近步骤】\n" + history_text)
    current = [
        f"- 屏幕: {frame.width} x {frame.height}；与上一步相比: " + ("有变化" if frame.changed else "无变化（画面与上一步相同）"),
        f"- 前台应用: {frame.activity or '未知'}",
    ]
    sections.append("【当前屏幕】\n" + "\n".join(current))
    if elements_text:
        sections.append("【当前屏幕 OCR 元素】\n" + elements_text)
    if screen_flags:
        sections.append("【安全提示】\n- 屏幕包含敏感词: " + "、".join(screen_flags) + "。点击或输入这些区域时系统会请求用户确认。")
    sections.append("【当前屏幕截图】见下方图片。请决定下一步动作。")
    return "\n\n".join(sections)