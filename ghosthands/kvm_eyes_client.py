"""Unix domain socket client for ``GhosthandsEyes.app``.

Speaks newline-delimited JSON over ``~/.config/ghosthands/eyes.sock`` and maps
socket/protocol/permission errors cleanly to ``EyesUnavailableError``.
"""

from __future__ import annotations

import base64
import binascii
import json
import socket
import time
from pathlib import Path
from typing import Any

DEFAULT_EYES_SOCKET = Path.home() / ".config" / "ghosthands" / "eyes.sock"
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024  # 32 MiB safety cap

# Valid 1x1 RGB JPEG and RGBA PNG images for offline mocks/tests.
_FAKE_1X1_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP////////////////////////////////////////"
    "//////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAA"
    "AAAAAAAAAAAAAAAAAP/aAAgBAQABPxA="
)
_FAKE_1X1_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class EyesUnavailableError(Exception):
    """Raised when ``GhosthandsEyes.app`` is unreachable or returns an error."""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"{self.code}: {self.message}")


class EyesClient:
    """Newline-delimited JSON client over a Unix domain socket."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.socket_path = (
            Path(socket_path).expanduser()
            if socket_path is not None
            else DEFAULT_EYES_SOCKET
        )
        self.timeout = max(0.1, float(timeout))

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        encoded = (json.dumps(payload) + "\n").encode("utf-8")
        deadline = time.monotonic() + self.timeout
        sock_str = str(self.socket_path)

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(sock_str)
                sock.sendall(encoded)

                chunks: list[bytes] = []
                total = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise EyesUnavailableError(
                            "timeout",
                            f"timed out waiting for Eyes response after {self.timeout:.2f}s",
                        )
                    sock.settimeout(remaining)
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    nl = chunk.find(b"\n")
                    if nl >= 0:
                        chunks.append(chunk[:nl])
                        total += nl
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > _MAX_RESPONSE_BYTES:
                        raise EyesUnavailableError(
                            "bad_response",
                            "Eyes response exceeded maximum allowed size",
                        )
        except EyesUnavailableError:
            raise
        except FileNotFoundError as exc:
            raise EyesUnavailableError(
                "socket_missing",
                f"Eyes socket not found at {sock_str}: {exc}",
            ) from exc
        except ConnectionRefusedError as exc:
            raise EyesUnavailableError(
                "connection_refused",
                f"Eyes socket refused connection at {sock_str}: {exc}",
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise EyesUnavailableError(
                "timeout",
                f"Eyes socket timed out after {self.timeout:.2f}s",
            ) from exc
        except OSError as exc:
            raise EyesUnavailableError(
                "socket_error",
                f"Eyes socket error at {sock_str}: {exc}",
            ) from exc

        raw_line = b"".join(chunks).decode("utf-8", "ignore").strip()
        if not raw_line:
            raise EyesUnavailableError(
                "bad_response", "Eyes helper returned an empty response"
            )
        try:
            resp = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise EyesUnavailableError(
                "bad_response", f"Eyes helper returned invalid JSON: {exc}"
            ) from exc
        if not isinstance(resp, dict):
            raise EyesUnavailableError(
                "bad_response", "Eyes helper response must be a JSON object"
            )
        if resp.get("ok") is False:
            code = str(resp.get("code") or "eyes_error")
            msg = str(resp.get("error") or "Eyes helper reported an error")
            raise EyesUnavailableError(code, msg)
        return resp

    def ping(self) -> dict[str, Any]:
        return self._request({"cmd": "ping"})

    def displays(self) -> dict[str, Any]:
        return self._request({"cmd": "displays"})

    def windows(self) -> dict[str, Any]:
        return self._request({"cmd": "windows"})

    def capture_frame(
        self,
        max_width: int = 1600,
        fmt: str = "jpeg",
        quality: float = 0.78,
        display: int = 0,
    ) -> dict[str, Any]:
        norm_fmt = str(fmt).strip().lower()
        if norm_fmt == "jpg":
            norm_fmt = "jpeg"
        if norm_fmt not in ("jpeg", "png"):
            raise ValueError(f"unsupported frame format {fmt!r}; expected 'jpeg' or 'png'")
        resp = self._request(
            {
                "cmd": "frame",
                "max_width": int(max_width),
                "format": norm_fmt,
                "quality": float(quality),
                "display": int(display),
            }
        )
        b64 = resp.get("data_b64")
        if not isinstance(b64, str) or not b64:
            raise EyesUnavailableError(
                "bad_response", "Eyes frame response missing data_b64"
            )
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise EyesUnavailableError(
                "bad_response", f"Eyes frame response had invalid base64: {exc}"
            ) from exc
        out = dict(resp)
        out["data"] = raw_bytes
        return out


class MockEyesClient:
    """Deterministic offline mock matching ``EyesClient``."""

    def __init__(
        self,
        *,
        available: bool = True,
        screen_recording: bool = True,
        fail_with: EyesUnavailableError | None = None,
        display_width: float = 2560.0,
        display_height: float = 1440.0,
    ) -> None:
        self.available = available
        self.screen_recording = screen_recording
        self.fail_with = fail_with
        self.display_width = float(display_width)
        self.display_height = float(display_height)
        self.calls: list[dict[str, Any]] = []

    def _check_ready(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        if not self.available:
            raise EyesUnavailableError("socket_missing", "mock Eyes unavailable")

    def ping(self) -> dict[str, Any]:
        self._check_ready()
        self.calls.append({"cmd": "ping"})
        return {
            "ok": True,
            "screen_recording": self.screen_recording,
            "version": "mock-1.0",
            "displays": 1,
        }

    def displays(self) -> dict[str, Any]:
        self._check_ready()
        self.calls.append({"cmd": "displays"})
        return {
            "ok": True,
            "displays": [
                {
                    "id": 0,
                    "x": 0.0,
                    "y": 0.0,
                    "width": self.display_width,
                    "height": self.display_height,
                    "scale": 2.0,
                    "main": True,
                }
            ],
        }

    def windows(self) -> dict[str, Any]:
        self._check_ready()
        self.calls.append({"cmd": "windows"})
        return {
            "ok": True,
            "windows": [
                {
                    "owner": "Finder",
                    "title": "Desktop",
                    "layer": 0,
                    "bounds": {"x": 0.0, "y": 25.0, "w": 1280.0, "h": 720.0},
                    "on_screen": True,
                }
            ],
        }

    def capture_frame(
        self,
        max_width: int = 1600,
        fmt: str = "jpeg",
        quality: float = 0.78,
        display: int = 0,
    ) -> dict[str, Any]:
        self._check_ready()
        norm_fmt = str(fmt).strip().lower()
        if norm_fmt == "jpg":
            norm_fmt = "jpeg"
        if norm_fmt not in ("jpeg", "png"):
            raise ValueError(f"unsupported frame format {fmt!r}; expected 'jpeg' or 'png'")
        if not self.screen_recording:
            raise EyesUnavailableError("no_permission", "Screen Recording not granted")
        self.calls.append(
            {
                "cmd": "frame",
                "max_width": int(max_width),
                "format": norm_fmt,
                "quality": float(quality),
                "display": int(display),
            }
        )
        raw = _FAKE_1X1_PNG if norm_fmt == "png" else _FAKE_1X1_JPEG
        mime = "image/png" if norm_fmt == "png" else "image/jpeg"
        return {
            "ok": True,
            "format": norm_fmt,
            "mime": mime,
            "width": 1,
            "height": 1,
            "display_width": self.display_width,
            "display_height": self.display_height,
            "ts": 1700000000.0,
            "data_b64": base64.b64encode(raw).decode("ascii"),
            "data": raw,
        }
