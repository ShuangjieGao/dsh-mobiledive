"""Six-clock latency measurement for the Skydive-style fast loop.

The clocks follow the observable pipeline of one action:

  observation  frame_age_ms  - how old the newest streamed frame already was
  capture      capture_ms    - device.capture() call duration
  prepare      prepare_ms    - image resize/encode + prompt construction
  inference    inference_ms  - model stream until the FIRST complete action
  safety       safety_ms     - safety policy check (+ confirmation if any)
  dispatch     dispatch_ms   - touch/key command until the input call returns
  feedback     feedback_ms   - last action end -> captured_at of the next frame

``total_ms`` is the wall time of one agent step.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Iterable


def _round(value: float | None) -> float | None:
    return None if value is None else round(float(value), 1)


@dataclass
class StepLatency:
    step: int
    frame_age_ms: float = 0.0
    capture_ms: float = 0.0
    prepare_ms: float = 0.0
    inference_ms: float = 0.0
    safety_ms: float = 0.0
    dispatch_ms: float = 0.0
    feedback_ms: float | None = None
    total_ms: float = 0.0
    action: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("frame_age_ms", "capture_ms", "prepare_ms", "inference_ms", "safety_ms", "dispatch_ms", "total_ms"):
            data[key] = _round(data[key])
        data["feedback_ms"] = _round(self.feedback_ms)
        return data

    def hud_line(self) -> str:
        fb = "—" if self.feedback_ms is None else f"{self.feedback_ms:.0f}ms"
        return (
            f"HUD #{self.step} {self.action or '—'} | obs {self.frame_age_ms:.0f}ms"
            f" (cap {self.capture_ms:.0f}ms) · prep {self.prepare_ms:.0f}ms · think {self.inference_ms:.0f}ms"
            f" · safe {self.safety_ms:.0f}ms · dispatch {self.dispatch_ms:.0f}ms · feedback {fb}"
            f" · total {self.total_ms:.0f}ms"
        )


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "mean": 0.0, "max": 0.0}
    return {
        "p50": round(percentile(values, 50), 1),
        "p95": round(percentile(values, 95), 1),
        "mean": round(sum(values) / len(values), 1),
        "max": round(max(values), 1),
    }


def summarize_latencies(samples: Iterable[StepLatency]) -> dict[str, Any]:
    rows = list(samples)
    summary: dict[str, Any] = {"count": len(rows), "clocks": {}}
    if not rows:
        return summary
    fields = ("frame_age_ms", "capture_ms", "prepare_ms", "inference_ms", "safety_ms", "dispatch_ms", "total_ms")
    for name in fields:
        summary["clocks"][name] = _stats([getattr(r, name) for r in rows])
    feedback = [r.feedback_ms for r in rows if r.feedback_ms is not None]
    summary["clocks"]["feedback_ms"] = _stats(feedback)
    summary["first_action_ms"] = _round(rows[0].inference_ms + rows[0].safety_ms + rows[0].dispatch_ms)
    summary["action_loop_p50_ms"] = _round(rows[0].total_ms if len(rows) == 1 else percentile([r.total_ms for r in rows], 50))
    return summary