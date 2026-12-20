import unittest

from mobiledive.latency import StepLatency, percentile, summarize_latencies


class LatencyTest(unittest.TestCase):
    def test_hud_line_contains_clocks(self):
        row = StepLatency(step=3, frame_age_ms=12, capture_ms=1, prepare_ms=8, inference_ms=420,
                          safety_ms=2, dispatch_ms=55, feedback_ms=40, total_ms=540, action="tap")
        text = row.hud_line()
        self.assertIn("HUD #3 tap", text)
        self.assertIn("obs 12ms", text)
        self.assertIn("think 420ms", text)
        self.assertIn("dispatch 55ms", text)
        self.assertIn("feedback 40ms", text)
        self.assertIn("total 540ms", text)

    def test_hud_without_feedback(self):
        row = StepLatency(step=1, inference_ms=100, action="done")
        self.assertIn("feedback —", row.hud_line())

    def test_percentile(self):
        self.assertEqual(percentile([], 50), 0)
        self.assertEqual(percentile([10], 95), 10)
        self.assertAlmostEqual(percentile([0, 100], 50), 50)
        self.assertAlmostEqual(percentile([0, 100], 95), 95)

    def test_summarize(self):
        rows = [
            StepLatency(step=1, inference_ms=100, dispatch_ms=20, feedback_ms=None, total_ms=130),
            StepLatency(step=2, inference_ms=300, dispatch_ms=40, feedback_ms=50, total_ms=400),
        ]
        summary = summarize_latencies(rows)
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["clocks"]["inference_ms"]["p50"], 200)
        self.assertEqual(summary["clocks"]["dispatch_ms"]["p95"], 39)
        self.assertEqual(summary["clocks"]["feedback_ms"]["p50"], 50)
        self.assertEqual(summary["first_action_ms"], 120)

    def test_to_dict_rounds(self):
        row = StepLatency(step=1, inference_ms=123.456, feedback_ms=7.89, action="tap")
        data = row.to_dict()
        self.assertEqual(data["inference_ms"], 123.5)
        self.assertEqual(data["feedback_ms"], 7.9)
        self.assertEqual(data["action"], "tap")


if __name__ == "__main__":
    unittest.main()