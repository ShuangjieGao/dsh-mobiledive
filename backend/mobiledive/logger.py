"""JSONL run logger (actions, model text, safety decisions; never API keys)."""

from __future__ import annotations

import datetime as _dt
import json
import os
import time
from pathlib import Path
from typing import Any


def _default_state_dir() -> Path:
    env = os.environ.get("MOBILEDIVE_LOG_DIR")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "mobiledive"


class RunLogger:
    def __init__(
        self,
        log_dir: str | os.PathLike[str] | None = None,
        save_frames_dir: str | os.PathLike[str] | None = None,
        enabled: bool = True,
    ):
        self.enabled = enabled
        self.dir = Path(log_dir).expanduser() if log_dir else _default_state_dir() / "logs"
        self.frames_dir = Path(save_frames_dir).expanduser() if save_frames_dir else None
        self.path: Path | None = None
        self._file = None
        if self.enabled:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                self.path = self.dir / f"run-{stamp}-{os.getpid()}.jsonl"
                self._file = self.path.open("a", encoding="utf-8")
            except OSError:
                self.enabled = False
        if self.frames_dir is not None:
            try:
                self.frames_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.frames_dir = None

    def log(self, event: str, **fields: Any) -> None:
        if not self.enabled or self._file is None:
            return
        record = {
            "ts": _dt.datetime.now().isoformat(timespec="seconds"),
            "event": event,
            **fields,
        }
        try:
            self._file.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            self._file.flush()
        except OSError:
            pass

    def save_frame(self, step: int, png: bytes) -> str:
        if self.frames_dir is None:
            return ""
        path = self.frames_dir / f"step-{step:02d}.png"
        try:
            path.write_bytes(png)
            return str(path)
        except OSError:
            return ""

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

    def __enter__(self) -> "RunLogger":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()