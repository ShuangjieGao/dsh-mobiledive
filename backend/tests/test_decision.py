import json
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mobiledive.brain.systemone import DecisionError, SystemOneClient
from mobiledive.config import AppConfig, DecisionConfig, DeviceConfig, SafetyConfig
from mobiledive.device.mock import MockDevice
from mobiledive.imageutil import prepare_image
from mobiledive.loop import ChoiceLoopSpec, run_fast_loop
from mobiledive.server import create_server
from mobiledive.types import DecisionResult

try:
    import PIL  # noqa: F401
    HAS_PIL = True
except Exception:  # pragma: no cover - Windows dev box without Pillow
    HAS_PIL = False


class FakeDecision:
    def __init__(self, choices):
        self.cfg = DecisionConfig(enabled=True, model="gemini-decision-2", image_side=320, api_key="test")
        self.choices = list(choices)
        self.calls = []
        self.images = []

    def api_key(self):
        return "test"

    def ask(self, state_text, questions, image=None, mime="image/jpeg"):
        self.calls.append((state_text, questions))
        self.images.append((image, mime))
        choice = self.choices.pop(0) if self.choices else "done"
        qid = next(iter(questions))
        ans = DecisionResult(
            question_id=qid,
            choice=choice,
            confidence=0.87,
            probabilities={choice: 0.87, "other": 0.13},
            raw={"choice": choice, "confidence": 0.87},
        )
        return {
            "model": "gemini-decision-2",
            "answers": {qid: ans},
            "usage": {"input_tokens": 123, "output_tokens": 0},
            "latency_ms": 12.5,
            "raw": {"answers": {qid: {"choice": choice, "confidence": 0.87}}},
        }


class MiniSystemOneServer:
    def __init__(self):
        self.requests = []
        self.fail_first = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.requests.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})
                if outer.fail_first and len(outer.requests) == 1:
                    raw = b'{"error":"server busy"}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = json.dumps({
                    "model": body.get("model"),
                    "answers": {
                        "next": {
                            "choice": "left",
                            "confidence": 0.859,
                            "probabilities": {"left": 0.859, "up": 0.1, "right": 0.041},
                        }
                    },
                    "usage": {"input_tokens": 1229, "output_tokens": 0},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/systemone/v1/systemone"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class SystemOneClientTest(unittest.TestCase):
    def test_endpoint_normalization_key_and_parse(self):
        stub = MiniSystemOneServer()
        try:
            cfg = DecisionConfig(
                endpoint="https://opencode.ai/inference/go/",
                model="gemini-decision-2",
                api_key="k",
                max_retries=0,
                timeout=5,
            )
            client = SystemOneClient(cfg)
            self.assertEqual(client.endpoint(), "https://opencode.ai/inference/go/systemone/v1/systemone")

            cfg.endpoint = stub.url
            client = SystemOneClient(cfg)
            res = client.ask(
                "棋盘",
                {"next": {"type": "choice", "instructions": "选方向", "criteria": {"left": "左", "right": "右"}}},
                image=b"img",
                mime="image/jpeg",
            )
            self.assertEqual(res["answers"]["next"].choice, "left")
            self.assertAlmostEqual(res["answers"]["next"].confidence, 0.859)
            self.assertEqual(stub.requests[0]["auth"], "Bearer k")
            state = stub.requests[0]["body"]["state"]
            self.assertEqual(state[0]["type"], "text")
            self.assertEqual(state[1]["image_url"]["url"][:23], "data:image/jpeg;base64,")
            client.close()
        finally:
            stub.close()

    def test_retry_on_5xx(self):
        stub = MiniSystemOneServer()
        stub.fail_first = True
        try:
            cfg = DecisionConfig(endpoint=stub.url, api_key="k", max_retries=1, timeout=5)
            client = SystemOneClient(cfg)
            res = client.noul("next", "是否结束？", "棋盘")
            self.assertEqual(res.choice, "left")
            self.assertEqual(len(stub.requests), 2)
            client.close()
        finally:
            stub.close()

    def test_missing_key_raises(self):
        cfg = DecisionConfig(endpoint="http://127.0.0.1:9/x", api_key="")
        client = SystemOneClient(cfg)
        old = __import__("os").environ.pop("OPENCODE_API_KEY", None)
        old2 = __import__("os").environ.pop("MOBILEDIVE_DECISION_API_KEY", None)
        try:
            with self.assertRaises(DecisionError):
                client.ask("x", {"next": {"type": "noul", "instructions": "?"}})
        finally:
            if old is not None:
                __import__("os").environ["OPENCODE_API_KEY"] = old
            if old2 is not None:
                __import__("os").environ["MOBILEDIVE_DECISION_API_KEY"] = old2


class ImageUtilTest(unittest.TestCase):
    def test_crop_and_resize(self):
        try:
            from PIL import Image
        except Exception:
            self.skipTest("Pillow not installed")
        import io

        png = MockDevice("400x200").capture().png
        out, mime = prepare_image(png, max_side=100, jpeg_quality=60, crop=(0, 0, 500, 1000))
        self.assertEqual(mime, "image/jpeg")
        with Image.open(io.BytesIO(out)) as img:
            self.assertEqual(img.size, (100, 100))

    def test_invalid_crop(self):
        try:
            import PIL  # noqa: F401
        except Exception:
            self.skipTest("Pillow not installed")
        with self.assertRaises(ValueError):
            prepare_image(MockDevice("100x100").capture().png, crop=(0, 0, 1, 1))


class LoopAndServerTest(unittest.TestCase):
    def test_choice_loop_actions(self):
        device = MockDevice("400x400")
        decision = FakeDecision(["left", "done"])
        cfg = AppConfig(device=DeviceConfig(backend="mock"), decision=DecisionConfig(enabled=True, model="gemini-decision-2"), safety=SafetyConfig(dry_run=False))
        spec = {
            "name": "test-loop",
            "question": "方向？",
            "choices": {"left": "左", "right": "右", "done": "结束"},
            "actions": {
                "left": {"action": "swipe", "args": {"x1": 650, "y1": 500, "x2": 350, "y2": 500}},
                "right": {"action": "swipe", "args": {"x1": 350, "y1": 500, "x2": 650, "y2": 500}},
            },
            "stop_choices": ["done"],
            "max_steps": 5,
            "max_seconds": 10,
            "post_action_delay": 0,
            "wait_frame_timeout": 0,
        }
        result = run_fast_loop(device, decision, cfg, spec)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["steps_count"], 2)
        self.assertEqual(result["valid_steps"], 1)
        self.assertEqual(device.actions[0][0], "swipe")
        self.assertEqual(len(decision.images), 2)
        self.assertIsNotNone(decision.images[0][0])
        self.assertEqual(decision.images[0][1], "image/jpeg" if HAS_PIL else "image/png")

    def test_server_endpoints(self):
        device = MockDevice("400x400")
        decision = FakeDecision(["left", "left", "done"])
        cfg = AppConfig(
            device=DeviceConfig(backend="mock"),
            decision=DecisionConfig(enabled=True, model="gemini-decision-2", image_side=320),
            safety=SafetyConfig(dry_run=False, confirm_sensitive=False),
        )
        server = create_server(cfg, device, decision, host="127.0.0.1", port=0, token="")
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(base + "/health", timeout=5) as resp:
                health = json.loads(resp.read().decode())
            self.assertTrue(health["ok"])
            self.assertEqual(health["decision"]["model"], "gemini-decision-2")
            self.assertEqual(health["device"]["backend"], "mock")

            with urllib.request.urlopen(base + "/frame?max_side=200", timeout=5) as resp:
                frame = json.loads(resp.read().decode())
            self.assertEqual(frame["image"]["mime"], "image/jpeg" if HAS_PIL else "image/png")
            self.assertGreater(len(frame["image"]["base64"]), 10)

            req = urllib.request.Request(
                base + "/decide",
                data=json.dumps({"question": "选方向", "choices": {"left": "左", "right": "右"}}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                dec = json.loads(resp.read().decode())
            self.assertEqual(dec["answers"]["next"]["choice"], "left")
            self.assertGreaterEqual(dec["timings"]["inference_ms"], 0.0)

            req = urllib.request.Request(
                base + "/act",
                data=json.dumps({"action": "swipe", "x1": 650, "y1": 500, "x2": 350, "y2": 500}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                act = json.loads(resp.read().decode())
            self.assertTrue(act["ok"])
            self.assertEqual(device.actions[-1][0], "swipe")

            spec = {
                "name": "server-loop",
                "choices": {"left": "左", "right": "右", "done": "结束"},
                "actions": {
                    "left": {"action": "swipe", "args": {"x1": 650, "y1": 500, "x2": 350, "y2": 500}},
                    "right": {"action": "swipe", "args": {"x1": 350, "y1": 500, "x2": 650, "y2": 500}},
                },
                "stop_choices": ["done"],
                "max_steps": 3,
                "max_seconds": 5,
                "post_action_delay": 0,
                "wait_frame_timeout": 0,
            }
            req = urllib.request.Request(
                base + "/loop/start",
                data=json.dumps({"spec": spec}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                started = json.loads(resp.read().decode())
            job_id = started["job"]["id"]
            job = None
            for _ in range(50):
                with urllib.request.urlopen(base + f"/loop/status?id={job_id}", timeout=5) as resp:
                    job = json.loads(resp.read().decode())["job"]
                if job["status"] not in ("queued", "running"):
                    break
                time.sleep(0.05)
            self.assertIn(job["status"], ("completed", "error"))
            self.assertEqual(job["total_steps"], 2)
            self.assertEqual(job["result"]["status"], "stopped")
        finally:
            server.shutdown()
            server.server_close()
            server.service.shutdown()


if __name__ == "__main__":
    unittest.main()