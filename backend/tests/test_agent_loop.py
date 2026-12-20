import io
import unittest

from mobiledive.agent import AgentSession
from mobiledive.brain.base import Brain, BrainError
from mobiledive.brain.mock import ScriptedBrain
from mobiledive.config import AppConfig
from mobiledive.device.base import Device, DeviceError
from mobiledive.device.mock import MockDevice
from mobiledive.types import Action, BrainResult, Element, Frame
from mobiledive.ui import ConsoleUI


class StaticDevice(Device):
    name = "static"
    desc = "测试设备"
    supports_elements = True

    def __init__(self, ready=True):
        super().__init__()
        self.calls = []
        self.ready = ready
        self._seq = 0

    def status(self):
        return {"ready": self.ready, "reason": "" if self.ready else "模拟未就绪"}

    def capture(self):
        self._seq += 1
        frame = Frame(
            png=b"fake-png-" + str(self._seq).encode(),
            width=900,
            height=1600,
            elements=[
                Element("e1", "设置", (90, 300, 330, 540)),
                Element("e2", "确认支付 ￥99", (400, 1400, 800, 1500)),
                Element("e3", "发送", (760, 1480, 860, 1540)),
            ],
            activity="com.test/.Main",
            backend="static",
        )
        return self._mark_frame(frame)

    def tap(self, x, y):
        self.calls.append(("tap", x, y))

    def tap_element(self, element):
        self.calls.append(("tap_element", element.id))

    def swipe(self, x1, y1, x2, y2):
        self.calls.append(("swipe", x1, y1, x2, y2))

    def type_text(self, text):
        self.calls.append(("type_text", text))

    def press_key(self, key):
        self.calls.append(("press_key", key))

    def open_app(self, package):
        self.calls.append(("open_app", package))


class FlakyBrain(Brain):
    name = "flaky"

    def __init__(self, failures, then_action):
        self.failures = failures
        self.then_action = then_action
        self.calls = 0

    def decide(self, messages, tools, on_text=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise BrainError("暂时失败")
        return BrainResult(action=self.then_action)


class FailingCaptureDevice(StaticDevice):
    def capture(self):
        raise DeviceError("截屏坏了")


def make_cfg(**kwargs):
    cfg = AppConfig()
    cfg.agent.post_action_delay = 0
    cfg.agent.log_enabled = False
    cfg.safety.max_steps = 15
    for key, value in kwargs.items():
        setattr(cfg.safety, key, value)
    return cfg


def make_ui(answers=None, lines=None):
    answers = list(answers or [])

    def input_fn(prompt):
        lines.append(("input", prompt))
        if not answers:
            raise EOFError
        return answers.pop(0)

    lines = [] if lines is None else lines
    stream = io.StringIO()
    ui = ConsoleUI(stream=stream, input_fn=input_fn, color=False)
    return ui, stream, lines


class AgentLoopTest(unittest.TestCase):
    def test_happy_path_with_mock_device(self):
        device = MockDevice()
        brain = ScriptedBrain([
            Action("tap_element", {"element": "e2"}, "打开计算器"),
            Action("tap_element", {"element": "e12"}, "输入 2"),
            Action("tap_element", {"element": "e14"}, "输入 4"),
            Action("tap_element", {"element": "e13"}, "乘"),
            Action("tap_element", {"element": "e12"}, "输入 2"),
            Action("tap_element", {"element": "e15"}, "输入 0"),
            Action("tap_element", {"element": "e17"}, "等号"),
            Action("done", {"summary": "结果是 480"}),
        ])
        ui, stream, _ = make_ui()
        session = AgentSession(device, brain, make_cfg(), ui)
        result = session.run("算 24×20")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.message, "结果是 480")
        self.assertEqual(device.display_text, "显示: 480")
        self.assertEqual(len(result.steps), 7)
        self.assertIn("✔ 完成：结果是 480", stream.getvalue())

    def test_sensitive_confirm_denied_does_not_execute(self):
        device = StaticDevice()
        brain = ScriptedBrain([
            Action("tap_element", {"element": "e2"}, "点这个按钮"),
            Action("done", {"summary": "已跳过"}),
        ])
        ui, stream, _ = make_ui(["n"])
        session = AgentSession(device, brain, make_cfg(), ui)
        result = session.run("随便点点")
        self.assertEqual(result.status, "completed")
        self.assertEqual(device.calls, [])
        self.assertTrue(any("用户拒绝执行" in s.result for s in session.history))
        self.assertIn("敏感操作确认", stream.getvalue())

    def test_sensitive_confirm_accepted_executes(self):
        device = StaticDevice()
        brain = ScriptedBrain([
            Action("tap_element", {"element": "e2"}, "点这个按钮"),
            Action("done", {"summary": "完成"}),
        ])
        ui, _, _ = make_ui(["y"])
        session = AgentSession(device, brain, make_cfg(), ui)
        result = session.run("点它")
        self.assertEqual(result.status, "completed")
        self.assertEqual(device.calls, [("tap_element", "e2")])

    def test_assume_yes_skips_prompt(self):
        device = StaticDevice()
        brain = ScriptedBrain([Action("tap_element", {"element": "e2"}, "点"), Action("done", {"summary": "ok"})])

        def input_fn(prompt):
            raise AssertionError("assume_yes 不应弹确认")

        ui = ConsoleUI(stream=io.StringIO(), input_fn=input_fn, color=False)
        session = AgentSession(device, brain, make_cfg(), ui, assume_yes=True)
        result = session.run("点它")
        self.assertEqual(result.status, "completed")
        self.assertEqual(device.calls, [("tap_element", "e2")])

    def test_dry_run_does_not_execute(self):
        device = StaticDevice()
        brain = ScriptedBrain([Action("tap", {"x": 100, "y": 200}, "点空白"), Action("done", {"summary": "计划完毕"})])
        cfg = make_cfg(dry_run=True)
        ui, stream, _ = make_ui()
        session = AgentSession(device, brain, cfg, ui)
        result = session.run("点一下")
        self.assertEqual(result.status, "completed")
        self.assertEqual(device.calls, [])
        self.assertTrue(any("dry-run" in s.result for s in session.history))

    def test_ask_user_and_continue(self):
        device = StaticDevice()
        brain = ScriptedBrain([
            Action("ask_user", {"question": "要打开设置吗？"}),
            Action("done", {"summary": "用户确认了"}),
        ])
        ui, stream, _ = make_ui(["要"])
        session = AgentSession(device, brain, make_cfg(), ui)
        result = session.run("做点什么")
        self.assertEqual(result.status, "completed")
        self.assertIn("用户回答：要", session.history[0].result)
        self.assertIn("要打开设置吗？", stream.getvalue())

    def test_max_steps(self):
        device = StaticDevice()
        brain = ScriptedBrain([Action("tap", {"x": 10, "y": 10}, "点点")] * 5)
        cfg = make_cfg(max_steps=2)
        ui, _, _ = make_ui()
        session = AgentSession(device, brain, cfg, ui)
        result = session.run("无限点")
        self.assertEqual(result.status, "max_steps")
        self.assertEqual(len(result.steps), 2)

    def test_device_not_ready(self):
        device = StaticDevice(ready=False)
        ui, stream, _ = make_ui()
        session = AgentSession(device, ScriptedBrain([]), make_cfg(), ui)
        result = session.run("任务")
        self.assertEqual(result.status, "error")
        self.assertIn("设备未就绪", result.message)
        self.assertIn("模拟未就绪", stream.getvalue())

    def test_brain_errors_then_recover(self):
        device = StaticDevice()
        brain = FlakyBrain(2, Action("done", {"summary": "恢复了"}))
        ui, _, _ = make_ui()
        session = AgentSession(device, brain, make_cfg(), ui)
        session._sleep = lambda seconds: None
        result = session.run("任务")
        self.assertEqual(result.status, "completed")
        self.assertEqual(brain.calls, 3)

    def test_brain_errors_three_times_abort(self):
        device = StaticDevice()
        brain = FlakyBrain(5, Action("done", {"summary": "x"}))
        ui, _, _ = make_ui()
        session = AgentSession(device, brain, make_cfg(), ui)
        session._sleep = lambda seconds: None
        result = session.run("任务")
        self.assertEqual(result.status, "error")
        self.assertIn("模型连续 3 次调用失败", result.message)

    def test_capture_failures_abort(self):
        device = FailingCaptureDevice()
        ui, _, _ = make_ui()
        session = AgentSession(device, ScriptedBrain([]), make_cfg(), ui)
        session._sleep = lambda seconds: None
        result = session.run("任务")
        self.assertEqual(result.status, "error")
        self.assertIn("连续 3 次截屏失败", result.message)

    def test_wait_action(self):
        device = StaticDevice()
        brain = ScriptedBrain([Action("wait", {"seconds": 0.01}, "等加载"), Action("done", {"summary": "ok"})])
        ui, _, _ = make_ui()
        session = AgentSession(device, brain, make_cfg(), ui)
        result = session.run("任务")
        self.assertEqual(result.status, "completed")
        self.assertIn("等待了 0.01 秒", session.history[0].result)

    def test_text_only_response_then_done(self):
        device = StaticDevice()
        brain = ScriptedBrain(["我先看看屏幕。", Action("done", {"summary": "完成"})])
        ui, stream, _ = make_ui()
        session = AgentSession(device, brain, make_cfg(), ui)
        result = session.run("任务")
        self.assertEqual(result.status, "completed")
        self.assertIn("我先看看屏幕。", stream.getvalue())


if __name__ == "__main__":
    unittest.main()