import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from mobiledive.brain.base import BrainError
from mobiledive.brain.openai_compat import OpenAIBrain
from mobiledive.brain.tools import TOOL_SPECS
from mobiledive.config import BrainConfig

MESSAGES = [
    {"role": "system", "content": "系统提示"},
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "打开计算器"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    },
]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = None
        self.server.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        status, ctype, payload = self.server.script.pop(0)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _sse(chunks):
    out = b""
    for chunk in chunks:
        out += b"data: " + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n\n"
    return out + b"data: [DONE]\n\n"


def _json(payload, status=200):
    return status, "application/json", json.dumps(payload, ensure_ascii=False).encode("utf-8")


class OpenAICompatTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.requests = []
        self.server.script = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def brain(self, stream=True, **kwargs):
        cfg = BrainConfig(base_url=self.base_url, api_key="test-key", model="vision-test", stream=stream, **kwargs)
        return OpenAIBrain(cfg, retry_sleep=lambda _: None)

    def test_non_stream_tool_call(self):
        self.server.script.append(_json({
            "choices": [{"message": {"content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "tap_element", "arguments": json.dumps({"element": "e2", "reason": "点计算器"}, ensure_ascii=False)}}
            ]}}],
            "usage": {"total_tokens": 12},
        }))
        result = self.brain(stream=False).decide(MESSAGES, TOOL_SPECS)
        self.assertIsNotNone(result.action)
        self.assertEqual(result.action.name, "tap_element")
        self.assertEqual(result.action.args, {"element": "e2"})
        self.assertEqual(result.action.reason, "点计算器")
        self.assertEqual(result.usage["total_tokens"], 12)
        req = self.server.requests[0]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["headers"].get("Authorization"), "Bearer test-key")
        self.assertEqual(req["body"]["model"], "vision-test")
        self.assertEqual(req["body"]["tool_choice"], "auto")
        self.assertEqual(len(req["body"]["tools"]), len(TOOL_SPECS))
        self.assertEqual(req["body"]["messages"][1]["content"][1]["image_url"]["url"], "data:image/png;base64,AAAA")

    def test_stream_with_content_and_tool_fragments(self):
        chunks = [
            {"choices": [{"delta": {"content": "我来点"}}]},
            {"choices": [{"delta": {"content": "计算器。"}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "tap", "arguments": '{"x": 5'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '00, "y": 800, "reason": "点确定"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"total_tokens": 42}},
        ]
        self.server.script.append((200, "text/event-stream", _sse(chunks)))
        deltas = []
        result = self.brain(stream=True).decide(MESSAGES, TOOL_SPECS, on_text=deltas.append)
        self.assertEqual("".join(deltas), "我来点计算器。")
        self.assertEqual(result.text, "我来点计算器。")
        self.assertEqual(result.action.name, "tap")
        self.assertEqual(result.action.args, {"x": 500, "y": 800})
        self.assertEqual(result.usage["total_tokens"], 42)

    def test_content_json_fallback(self):
        content = '```json\n{"name": "tap", "arguments": {"x": 10, "y": 20, "reason": "点一下"}}\n```'
        self.server.script.append(_json({"choices": [{"message": {"content": content}}]}))
        result = self.brain(stream=False).decide(MESSAGES, TOOL_SPECS)
        self.assertEqual(result.action.name, "tap")
        self.assertEqual(result.action.args, {"x": 10, "y": 20})

    def test_invalid_tool_arguments_reported(self):
        self.server.script.append(_json({"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "tap", "arguments": '{"x": 5000, "y": 1}'}}
        ]}}]}))
        result = self.brain(stream=False).decide(MESSAGES, TOOL_SPECS)
        self.assertIsNone(result.action)
        self.assertIn("超出范围", result.error)

    def test_retry_on_500_then_success(self):
        self.server.script.append(_json({"error": {"message": "boom"}}, status=500))
        self.server.script.append(_json({"choices": [{"message": {"content": "{\"name\": \"wait\", \"arguments\": {\"seconds\": 1, \"reason\": \"等\"}}"}}]}))
        result = self.brain(stream=False).decide(MESSAGES, TOOL_SPECS)
        self.assertEqual(result.action.name, "wait")
        self.assertEqual(len(self.server.requests), 2)

    def test_http_error_not_retried(self):
        self.server.script.append(_json({"error": {"message": "bad key"}}, status=401))
        with self.assertRaises(BrainError) as ctx:
            self.brain(stream=False).decide(MESSAGES, TOOL_SPECS)
        self.assertIn("401", str(ctx.exception))
        self.assertEqual(len(self.server.requests), 1)

    def test_missing_key_for_remote_endpoint(self):
        cfg = BrainConfig(base_url="https://api.example.com/v1", api_key="", model="m")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "", "MOBILEDIVE_API_KEY": ""}):
            with self.assertRaises(BrainError) as ctx:
                OpenAIBrain(cfg).decide(MESSAGES, TOOL_SPECS)
        self.assertIn("API key", str(ctx.exception))

    def test_local_endpoint_allows_empty_key(self):
        self.server.script.append(_json({"choices": [{"message": {"content": "完成", "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "done", "arguments": '{"summary": "ok"}'}}
        ]}}]}))
        cfg = BrainConfig(base_url=self.base_url, api_key="", model="local", stream=False)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "", "MOBILEDIVE_API_KEY": ""}):
            result = OpenAIBrain(cfg).decide(MESSAGES, TOOL_SPECS)
        self.assertEqual(result.action.name, "done")
        self.assertNotIn("Authorization", self.server.requests[0]["headers"])

    def test_custom_headers_sent(self):
        self.server.script.append(_json({"choices": [{"message": {"content": "ok"}}]}))
        cfg = BrainConfig(base_url=self.base_url, api_key="test-key", model="m", stream=False,
                          headers={"X-OpenCode-Route": "opencode-go"})
        OpenAIBrain(cfg).decide(MESSAGES, TOOL_SPECS)
        self.assertEqual(self.server.requests[0]["headers"].get("X-Opencode-Route"), "opencode-go")

    def test_opencode_go_gets_stable_session_header(self):
        cfg = BrainConfig(base_url="https://opencode.ai/inference/go/openai/v1", api_key="k", model="deepseek-v4.1-flash")
        brain = OpenAIBrain(cfg)
        req1 = brain._request({"messages": []}, "k")
        req2 = brain._request({"messages": []}, "k")
        h1 = {k.lower(): v for k, v in req1.header_items()}
        h2 = {k.lower(): v for k, v in req2.header_items()}
        self.assertIn("x-opencode-session", h1)
        self.assertTrue(h1["x-opencode-session"].startswith("mobiledive-"))
        self.assertEqual(h1["x-opencode-session"], h2["x-opencode-session"])

    def test_extra_body_merged(self):
        self.server.script.append(_json({"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "done", "arguments": '{"summary": "ok"}'}}
        ]}}]}))
        brain = self.brain(stream=False)
        brain.cfg.extra = {"reasoning_effort": "low", "model": "should-not-override"}
        brain.decide(MESSAGES, TOOL_SPECS)
        body = self.server.requests[0]["body"]
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(body["model"], "vision-test")


if __name__ == "__main__":
    unittest.main()