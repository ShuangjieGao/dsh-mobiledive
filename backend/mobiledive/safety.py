"""Rule-based safety checks: which actions need explicit user confirmation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .config import SafetyConfig
from .types import Action, Element, Frame

# Pattern groups. Each group describes a class of risky operations; matches are
# reported to the user so they can see *why* a confirmation was requested.
BASE_GROUPS: dict[str, str] = {
    "money": (
        r"支付(?:密码|宝)?|付款|转账|收款码|余额|提现|充值|红包|免密|银行卡|花呗|白条|分期|"
        r"下单|提交订单|确认购买|立即购买|购买|结算|缴费|打赏"
    ),
    "credential": r"支付密码|输入密码|密码|验证码|短信验证码|身份证号|银行卡号",
    "destructive": (
        r"删除|清空|卸载|格式化|恢复出厂|注销|退出登录|解绑|重置|修改密码|改密码|更换手机号|移除设备"
    ),
    "send": r"发送|发消息|发布|提交|拨号|拨打|打电话|发短信|添加好友|关注|评论|转发|分享",
    "confirm": r"确认(?:支付|付款|转账|删除|卸载|退出|发送|提交|下单|购买|充值|提现)",
}


@dataclass
class SafetyDecision:
    needs_confirm: bool = False
    blocked: bool = False
    matches: list[str] = field(default_factory=list)
    note: str = ""


class SafetyPolicy:
    def __init__(self, cfg: SafetyConfig | None = None):
        self.cfg = cfg or SafetyConfig()
        self._groups: dict[str, re.Pattern[str]] = {
            name: re.compile(pattern) for name, pattern in BASE_GROUPS.items()
        }
        if self.cfg.extra_patterns:
            self._groups["custom"] = re.compile("|".join(f"(?:{p})" for p in self.cfg.extra_patterns))

    # -- text scanning ----------------------------------------------------
    def scan(self, text: str, groups: tuple[str, ...] | None = None) -> list[str]:
        if not text:
            return []
        found: list[str] = []
        for name, pattern in self._groups.items():
            if groups is not None and name not in groups:
                continue
            for match in pattern.finditer(text):
                token = match.group(0)
                if token and token not in found:
                    found.append(token)
                if len(found) >= 6:
                    return found
        return found

    def scan_screen(self, frame: Frame) -> list[str]:
        found: list[str] = []
        for element in frame.elements:
            for token in self.scan(element.text):
                if token not in found:
                    found.append(token)
        return found

    # -- action checking --------------------------------------------------
    def _target_texts(self, action: Action, frame: Frame) -> list[str]:
        if action.name == "tap_element":
            target = action.args.get("element")
            return [e.text for e in frame.elements if e.id == target]
        if action.name == "tap":
            x, y = action.args.get("x"), action.args.get("y")
            if not isinstance(x, int) or not isinstance(y, int):
                return []
            return [e.text for e in frame.elements if e.contains_norm_point(x, y, frame.width, frame.height)]
        return []

    def check(self, action: Action, frame: Frame) -> SafetyDecision:
        if not self.cfg.confirm_sensitive:
            return SafetyDecision()
        matches: list[str] = []
        reasons: list[str] = []

        arg_text = json.dumps(action.args, ensure_ascii=False)
        for token in self.scan(f"{action.reason} {arg_text}"):
            if token not in matches:
                matches.append(token)
        if matches:
            reasons.append("动作描述命中敏感词")

        target_texts = self._target_texts(action, frame)
        target_hits: list[str] = []
        for text in target_texts:
            for token in self.scan(text):
                if token not in target_hits:
                    target_hits.append(token)
                if token not in matches:
                    matches.append(token)
        if target_hits:
            reasons.append("目标元素文字命中敏感词")

        # Typing into password / verification-code / payment fields.
        if action.name == "type_text":
            for element in frame.elements:
                hits = self.scan(element.text, groups=("credential",))
                if hits:
                    for token in hits:
                        if token not in matches:
                            matches.append(token)
                    reasons.append("正在向密码/验证码/证件类输入框输入内容")
                    break

        # Pressing Enter often submits a form or sends a message.
        if action.name == "press_key" and action.args.get("key") == "enter":
            for element in frame.elements:
                hits = self.scan(element.text, groups=("send", "confirm"))
                if hits:
                    for token in hits:
                        if token not in matches:
                            matches.append(token)
                    reasons.append("按下回车可能发送消息或提交表单")
                    break

        return SafetyDecision(needs_confirm=bool(matches), matches=matches, note="；".join(dict.fromkeys(reasons)))