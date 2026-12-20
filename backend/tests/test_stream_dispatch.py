import io
import json
import tempfile
import unittest

from mobiledive.agent import AgentSession
from mobiledive.brain import openai_compat
from mobiledive.brain.base import Brain
from mobiledive.brain.openai_compat import OpenAIBrain
from mobiledive.config import AppConfig, BrainConfig
from mobiledive.device.mock import MockDevice
from mobiledive.logger import RunLogger
from mobiledive.types import Action, BrainResult, RunResult
from mobiledive.ui import ConsoleUI


def _sse_chunk(delta: dict, finish_reason=None) -> str:
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}) + "\n\n"


class _FakeSSEResponse:
    def __init__(self, chunks: list[str], content_type: str = "text/event-stream"):
        self._chunks = chunks
        self.headers = {"Content-Type": content_type}
        self.consumed = 0

    def __iter__(self):
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk.encode("utf-8")

    def read(self):
        return "".join(self._chunks).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class StreamDecideTest(unittest.TestCase):
    def _brain(self, *chunks):
        cfg = BrainConfig(base_url="http://127.0.0.1:9/v1", model="m", stream=True, api_key="x")
        brain = OpenAIBrain(cfg)
        resp = _FakeSSEResponse(list(chunks))
        return brain, resp

    def test_yields_action_before_stream_finishes(self):
        brain, resp = self._brain(
            _sse_chunk({"tool_calls": [{"index": 0, "function": {"name": "tap", "arguments": "{\"x\": 5"}}]}),
            _sse_chunk({"tool_calls": [{"index": 0, "function": {"arguments": "00, \"y\": 250}"}}]}),
            _sse_chunk({"content": "后面还有没读完的流"}),
        )
        gen = brain._stream_action_results(resp, None)
        first = next(gen)
        self.assertIsInstance(first, BrainResult)
        self.assertEqual(first.action.name, "tap")
        self.assertEqual(first.action.args["x"], 500)
        self.assertEqual(first.action.args["y"], 250)
        # 第 3 个 chunk 还不应该被消费：首个完整工具调用已立即产出
        self.assertEqual(resp.consumed, 2)
        gen.close()

    def test_first_call_wins_when_multiple_tool_calls_stream(self):
        brain, resp = self._brain(
            _sse_chunk({"tool_calls": [
                {"index": 0, "function": {"name": "tap", "arguments": "{\"x\":100,\"y\":200}"}},
                {"index": 1, "function": {"name": "swipe", "arguments": "{\"x1\":1,\"y1\":2,\"x2\":3,\"y2\":4}"}},
            ]}),
        )
        out = list(brain._stream_action_results(resp, None))
        self.assertEqual([r.action.name for r in out], ["tap", "swipe"])

    def test_content_fallback_when_no_tool_call(self):
        brain, resp = self._brain(_sse_chunk({"content": '{"tool":"press_key","key":"back"}'}))
        out = list(brain._stream_action_results(resp, None))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].action.name, "press_key")
        self.assertEqual(out[0].action.args["key"], "back")

    def test_stream_decide_non_stream_falls_back_to_decide(self):
        cfg = BrainConfig(base_url="http://127.0.0.1:9/v1", model="m", stream=False, api_key="x")
        brain = OpenAIBrain(cfg)
        brain.decide = lambda *a, **k: BrainResult(action=Action("wait", {"seconds": 1}))
        out = list(brain.stream_decide([], []))
        self.assertEqual(out[0].action.name, "wait")


class StreamingBrain(Brain):
    name = "streaming"

    def __init__(self, actions):
        self.actions = list(actions)
        self.decide_called = False

    def decide(self, messages, tools, on_text=None):
        self.decide_called = True
        return self.actions.pop(0)

    def stream_decide(self, messages, tools, on_text=None):
        yield self.actions.pop(0)


class AgentStreamingLatencyTest(unittest.TestCase):
    def test_stream_dispatch_executes_stream_and_records_latency(self):
        cfg = AppConfig()
        cfg.agent.post_action_delay = 0
        cfg.agent.log_enabled = True
        cfg.agent.save_frames = False
        cfg.safety.max_steps = 5
        stream = io.StringIO()
        ui = ConsoleUI(stream=stream, input_fn=lambda p: "", color=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        logger = RunLogger(log_dir=tmp.name, enabled=True)
        try:
            brain = StreamingBrain([
                BrainResult(action=Action("tap", {"x": 500, "y": 500}, "点屏幕")),
                BrainResult(action=Action("done", {"summary": "完成"}, "结束")),
            ])
            device = MockDevice()
            session = AgentSession(device, brain, cfg, ui, logger=logger, assume_yes=True)
            result = session.run("点一下")
            self.assertEqual(result.status, "completed")
            self.assertFalse(brain.decide_called)
            self.assertEqual(len(session.latencies), 1)
            self.assertEqual(session.latencies[0].action, "tap")
            self.assertGreaterEqual(session.latencies[0].total_ms, 0)
            text = stream.getvalue()
            self.assertIn("HUD #1 tap", text)
        finally:
            session.close()
        log_text = logger.path.read_text(encoding="utf-8")
        events = [json.loads(line) for line in log_text.splitlines() if line.strip()]
        latency_events = [e for e in events if e.get("event") == "latency"]
        self.assertEqual(len(latency_events), 1)
        self.assertIn("inference_ms", latency_events[0])
        self.assertIn("dispatch_ms", latency_events[0])
        self.assertTrue(any(e.get("event") == "latency_summary" for e in events))


if __name__ == "__main__":
    unittest.main()