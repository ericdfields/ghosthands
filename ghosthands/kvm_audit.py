"""Append-only JSONL audit logger with secret redaction for Ghosthands KVM.

Stores events in ``~/.config/ghosthands/audit/events.jsonl`` (mode ``0600``,
parent dir ``0700``) and optionally saves bounded frame thumbnails under
``frames/`` (retaining the last ``max_frames`` files).
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_AUDIT_DIR = Path.home() / ".config" / "ghosthands" / "audit"
DEFAULT_MAX_EVENTS = 5000
DEFAULT_MAX_FRAMES = 200
_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def _redact_payload(payload: dict[str, Any], sensitive: bool) -> dict[str, Any]:
    clean = copy.deepcopy(payload) if isinstance(payload, dict) else {"value": payload}
    if sensitive and "text" in clean and clean["text"] is not None:
        text_val = clean["text"]
        clean["text"] = f"[REDACTED len={len(str(text_val))}]"
    return clean


def _frame_ext(frame_bytes: bytes) -> str:
    if frame_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    return ".jpg"


class AuditLogger:
    """Thread-safe append-only JSONL audit logger with bounded retention."""

    def __init__(
        self,
        audit_dir: str | Path | None = None,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_frames: int = DEFAULT_MAX_FRAMES,
    ) -> None:
        self.audit_dir = (
            Path(audit_dir).expanduser() if audit_dir is not None else DEFAULT_AUDIT_DIR
        )
        self.events_path = self.audit_dir / "events.jsonl"
        self.frames_dir = self.audit_dir / "frames"
        self.max_events = max(1, int(max_events))
        self.max_frames = max(0, int(max_frames))
        self._lock = threading.Lock()
        self._line_count: int | None = None
        self._frame_seq = 0

    def _ensure_dir_locked(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)

    def _save_frame_locked(self, frame_bytes: bytes, ts: float, action: str) -> str:
        self._ensure_dir_locked(self.frames_dir)
        self._frame_seq += 1
        safe_action = _SAFE_NAME_RE.sub("_", str(action)).strip("_")[:32] or "action"
        ts_ms = int(ts * 1000)
        ext = _frame_ext(frame_bytes)
        filename = f"{ts_ms:013d}_{self._frame_seq:06d}_{safe_action}{ext}"
        full_path = self.frames_dir / filename

        fd = os.open(str(full_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(frame_bytes)
        finally:
            try:
                os.chmod(full_path, 0o600)
            except OSError:
                pass

        self._prune_frames_locked()
        return f"frames/{filename}"

    def _prune_frames_locked(self) -> None:
        if not self.frames_dir.exists():
            return
        files = [p for p in self.frames_dir.iterdir() if p.is_file()]
        if len(files) <= self.max_frames:
            return
        files.sort(key=lambda p: p.name)
        to_remove = len(files) - self.max_frames
        for old in files[:to_remove]:
            try:
                old.unlink()
            except OSError:
                pass

    def _append_event_locked(self, event: dict[str, Any]) -> None:
        self._ensure_dir_locked(self.audit_dir)
        line = json.dumps(event, separators=(",", ":")) + "\n"
        encoded = line.encode("utf-8")

        if self._line_count is None:
            if self.events_path.exists():
                with self.events_path.open("rb") as fh:
                    self._line_count = sum(1 for _ in fh)
            else:
                self._line_count = 0

        fd = os.open(
            str(self.events_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        try:
            with os.fdopen(fd, "ab") as fh:
                fh.write(encoded)
        finally:
            try:
                os.chmod(self.events_path, 0o600)
            except OSError:
                pass

        self._line_count += 1
        if self._line_count > self.max_events:
            self._compact_locked()

    def _compact_locked(self) -> None:
        try:
            raw_lines = self.events_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            self._line_count = 0
            return
        kept = raw_lines[-self.max_events :]
        payload = "\n".join(kept) + ("\n" if kept else "")
        fd, tmp_path = tempfile.mkstemp(prefix=".events.", dir=str(self.audit_dir))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.events_path)
            os.chmod(self.events_path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        self._line_count = len(kept)

    def log(
        self,
        caller_id: str,
        action: str,
        payload: dict[str, Any],
        ok: bool,
        result: dict[str, Any] | None = None,
        sensitive: bool = False,
        frame_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Append one audit event and return the recorded dict."""
        ts = time.time()
        clean_payload = _redact_payload(payload, sensitive=bool(sensitive))
        event: dict[str, Any] = {
            "ts": ts,
            "caller_id": str(caller_id),
            "action": str(action),
            "payload": clean_payload,
            "ok": bool(ok),
            "sensitive": bool(sensitive),
        }
        if result is not None:
            event["result"] = copy.deepcopy(result)

        with self._lock:
            if frame_bytes is not None and self.max_frames > 0:
                event["frame"] = self._save_frame_locked(
                    bytes(frame_bytes), ts, action
                )
            self._append_event_locked(event)
        return copy.deepcopy(event)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to the last ``limit`` recorded audit events."""
        cap = int(limit)
        if cap <= 0:
            return []
        with self._lock:
            if not self.events_path.exists():
                return []
            raw_lines = self.events_path.read_text(encoding="utf-8").splitlines()
        events: list[dict[str, Any]] = []
        for line in raw_lines[-cap:]:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
        return events
