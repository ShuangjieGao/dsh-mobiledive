import unittest

from mobiledive.config import SafetyConfig
from mobiledive.safety import SafetyPolicy
from mobiledive.types import Action, Element, Frame


def make_frame():
    return Frame(
        png=b"",
        width=900,
        height=1600,
        elements=[
            Element("e1", "设置", (90, 300, 330, 540)),
            Element("e2", "确认支付 ￥99", (400, 1400, 800, 1500)),
            Element("e3", "发送", (760, 1480, 860, 1540)),
            Element("e4", "输入支付密码", (100, 600, 500, 680)),
        ],
    )


class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.policy = SafetyPolicy(SafetyConfig())
        self.frame = make_frame()

    def test_innocent_action_needs_no_confirmation(self):
        # (100, 100) normalized -> (90, 160) px, blank area above all elements.
        d = self.policy.check(Action("tap", {"x": 100, "y": 100}, "打开设置"), self.frame)
        self.assertFalse(d.needs_confirm)
        d2 = self.policy.check(Action("tap_element", {"element": "e1"}, "打开设置"), self.frame)
        self.assertFalse(d2.needs_confirm)

    def test_tap_on_sensitive_element_by_coordinates(self):
        # e2 center is (600, 1450) px -> normalized (667, 906)
        d = self.policy.check(Action("tap", {"x": 667, "y": 906}, "点击按钮"), self.frame)
        self.assertTrue(d.needs_confirm)
        self.assertTrue(any("支付" in m for m in d.matches))

    def test_tap_element_sensitive(self):
        d = self.policy.check(Action("tap_element", {"element": "e3"}, "点一下"), self.frame)
        self.assertTrue(d.needs_confirm)
        self.assertIn("发送", d.matches)

    def test_reason_keyword(self):
        d = self.policy.check(Action("swipe", {"x1": 1, "y1": 1, "x2": 2, "y2": 2}, "确认删除这条记录"), self.frame)
        self.assertTrue(d.needs_confirm)
        self.assertTrue(d.matches)

    def test_type_text_into_credential_field(self):
        d = self.policy.check(Action("type_text", {"text": "123456"}, "输入密码"), self.frame)
        self.assertTrue(d.needs_confirm)

    def test_enter_with_send_button_visible(self):
        d = self.policy.check(Action("press_key", {"key": "enter"}, "回车"), self.frame)
        self.assertTrue(d.needs_confirm)

    def test_confirm_sensitive_disabled(self):
        policy = SafetyPolicy(SafetyConfig(confirm_sensitive=False))
        d = policy.check(Action("tap_element", {"element": "e2"}, "确认支付"), self.frame)
        self.assertFalse(d.needs_confirm)

    def test_extra_patterns(self):
        policy = SafetyPolicy(SafetyConfig(extra_patterns=[r"清空聊天记录"]))
        d = policy.check(Action("tap_element", {"element": "e1"}, "清空聊天记录"), self.frame)
        self.assertTrue(d.needs_confirm)
        self.assertIn("清空聊天记录", d.matches)

    def test_scan_screen(self):
        hits = self.policy.scan_screen(self.frame)
        self.assertTrue(any("支付" in h for h in hits))
        self.assertFalse(self.policy.scan("今天天气不错"))


if __name__ == "__main__":
    unittest.main()