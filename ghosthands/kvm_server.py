"""Ghosthands Tailnet KVM HTTP server (zero-dependency Python stdlib).

Serves a loopback-only JSON API and single-file web console behind
`tailscale serve` (e.g., `/ghosthands` -> `http://127.0.0.1:4420/ghosthands`).
"""

from __future__ import annotations

import base64
import hmac
import inspect
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

SERVICE_NAME = "ghosthands-kvm"
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 4420
MAX_BODY_BYTES = 256 * 1024
MAX_TYPE_LEN = 2000
MAX_WAIT_S = 5.0
MAX_LEASE_TTL_S = 3600.0
MAX_SCROLL_AMOUNT = 100
MAX_AUDIT_LIMIT = 500
VALID_BUTTONS = ("left", "right", "middle")
VALID_ACTIONS = (
    "move",
    "click",
    "double_click",
    "down",
    "up",
    "scroll",
    "type",
    "key",
    "wait",
)
VALID_LEASE_OPS = ("acquire", "renew", "release")
FORBIDDEN_QUERY_TOKEN_KEYS = frozenset(
    {"token", "access_token", "auth", "bearer", "api_key"}
)

WEB_INDEX_PATH = Path(__file__).resolve().parent / "kvm_web" / "index.html"
HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob: data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def normalize_prefix(raw: str | None) -> str:
    """Normalize an optional URL mount prefix (e.g., 'ghosthands/' -> '/ghosthands')."""
    if not raw:
        return ""
    stripped = raw.strip().strip("/")
    if not stripped:
        return ""
    return "/" + stripped


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _load_eyes_error_type() -> type[BaseException] | None:
    try:
        from ghosthands.kvm_eyes_client import EyesUnavailableError  # type: ignore

        return EyesUnavailableError
    except ImportError:
        return None


def _eyes_error_info(exc: BaseException) -> tuple[str, str]:
    code = getattr(exc, "code", None) or "eyes_unavailable"
    return str(code), str(exc) or str(code)


def _call_capture_frame(
    eyes: Any,
    *,
    max_width: int = 1600,
    fmt: str = "jpeg",
    quality: float = 0.78,
    display: int = 0,
) -> dict[str, Any]:
    """Call eyes.capture_frame regardless of whether the format arg is `fmt` or `format`."""
    fn = eyes.capture_frame
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        params = {}
        has_var_kw = True

    kwargs: dict[str, Any] = {}
    if "max_width" in params or has_var_kw:
        kwargs["max_width"] = max_width
    if "quality" in params or has_var_kw:
        kwargs["quality"] = quality
    if "display" in params or has_var_kw:
        kwargs["display"] = display
    if "format" in params:
        kwargs["format"] = fmt
    elif "fmt" in params or has_var_kw:
        kwargs["fmt"] = fmt
    return fn(**kwargs)


def _extract_frame_bytes(frame: dict[str, Any]) -> tuple[bytes, str]:
    """Extract raw image bytes and base64 string from a capture_frame result."""
    raw = frame.get("data")
    if isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
        b64 = frame.get("data_b64")
        if not isinstance(b64, str):
            b64 = base64.b64encode(raw_bytes).decode("ascii")
        return raw_bytes, b64
    raw = frame.get("bytes")
    if isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
        b64 = frame.get("data_b64")
        if not isinstance(b64, str):
            b64 = base64.b64encode(raw_bytes).decode("ascii")
        return raw_bytes, b64
    b64 = frame.get("data_b64")
    if isinstance(b64, str):
        return base64.b64decode(b64), b64
    raise ValueError("capture_frame returned no image bytes or data_b64")


class KVMState:
    """Shared runtime state injected into HTTP request handlers."""

    def __init__(
        self,
        *,
        pico: Any,
        eyes: Any,
        tokens: Any,
        leases: Any,
        audit: Any,
        prefix: str = "",
        web_index_path: Path | None = None,
        wake_runner: Any = None,
    ) -> None:
        self.pico = pico
        self.eyes = eyes
        self.tokens = tokens
        self.leases = leases
        self.audit = audit
        self.prefix = normalize_prefix(prefix)
        self.web_index_path = web_index_path or WEB_INDEX_PATH
        self._wake_runner = wake_runner or self._default_wake_runner
        self._kill_lock = threading.Lock()
        self._kill_engaged = False
        self._kill_reason = ""
        self._kill_by: str | None = None
        self._kill_at: float | None = None
        self._eyes_error_type = _load_eyes_error_type()

    @staticmethod
    def _default_wake_runner(duration_s: int) -> bool:
        try:
            subprocess.Popen(
                ["/usr/bin/caffeinate", "-u", "-t", str(duration_s)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except OSError:
            return False

    def is_eyes_error(self, exc: BaseException) -> bool:
        if self._eyes_error_type is not None and isinstance(exc, self._eyes_error_type):
            return True
        if exc.__class__.__name__ == "EyesUnavailableError":
            return True
        return False

    def kill_status(self) -> dict[str, Any]:
        with self._kill_lock:
            return {
                "engaged": self._kill_engaged,
                "reason": self._kill_reason,
                "by": self._kill_by,
                "at": self._kill_at,
            }

    def is_killed(self) -> bool:
        with self._kill_lock:
            return self._kill_engaged

    def set_kill(
        self, engaged: bool, reason: str, caller_id: str
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        release_result: dict[str, Any] | None = None
        with self._kill_lock:
            self._kill_engaged = bool(engaged)
            self._kill_reason = reason.strip()[:300]
            self._kill_by = caller_id
            self._kill_at = time.time()
            snapshot = {
                "engaged": self._kill_engaged,
                "reason": self._kill_reason,
                "by": self._kill_by,
                "at": self._kill_at,
            }
        if engaged:
            try:
                res = self.pico.release_all()
                release_result = res if isinstance(res, dict) else {"ok": True, "raw": res}
            except Exception as exc:  # pragma: no cover - defensive during emergency stop
                release_result = {"ok": False, "error": str(exc)}
        return snapshot, release_result

    def strip_prefix(self, path: str) -> tuple[str, str | None]:
        """Return (effective_path, redirect_location_if_exact_prefix)."""
        if self.prefix:
            if path == self.prefix:
                return "/", f"{self.prefix}/"
            if path.startswith(self.prefix + "/"):
                return path[len(self.prefix) :], None
        return path, None


class KVMRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Ghosthands KVM API and web UI."""

    protocol_version = "HTTP/1.1"
    server_version = "GhosthandsKVM/0.1"

    @property
    def state(self) -> KVMState:
        return self.server.kvm_state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("GH_KVM_QUIET", "").lower() in ("1", "true", "yes"):
            return
        sys.stderr.write(
            "[kvm] %s - %s\n" % (self.address_string(), format % args)
        )

    # ---- Response helpers ----

    def _add_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if is_html:
            self.send_header("Content-Security-Policy", HTML_CSP)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers(is_html=False)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        is_html: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers(is_html=is_html)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_json(self, status: int, code: str, message: str, **extra: Any) -> None:
        payload: dict[str, Any] = {"ok": False, "code": code, "error": message}
        payload.update(extra)
        self._send_json(status, payload)

    def _send_redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers(is_html=False)
        self.end_headers()

    # ---- Auth & input helpers ----

    def _reject_query_tokens(self, query: dict[str, list[str]]) -> bool:
        for key in query:
            if key.lower() in FORBIDDEN_QUERY_TOKEN_KEYS:
                self._send_error_json(
                    HTTPStatus.UNAUTHORIZED,
                    "query_token_forbidden",
                    "Query-string tokens are not allowed; use Authorization: Bearer <token>",
                )
                return True
        return False

    def _require_auth(self, required_scope: str) -> dict[str, Any] | None:
        auth_header = self.headers.get("Authorization", "")
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or not hmac.compare_digest(parts[0].lower(), "bearer"):
            self._send_error_json(
                HTTPStatus.UNAUTHORIZED,
                "missing_token",
                "Missing or malformed Authorization Bearer token",
            )
            return None
        token = parts[1].strip()
        if not token:
            self._send_error_json(
                HTTPStatus.UNAUTHORIZED,
                "missing_token",
                "Bearer token must not be empty",
            )
            return None
        caller = self.state.tokens.verify(token)
        if not caller:
            self._send_error_json(
                HTTPStatus.UNAUTHORIZED,
                "invalid_token",
                "Invalid or revoked bearer token",
            )
            return None
        scopes = caller.get("scopes") or []
        if required_scope not in scopes:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "insufficient_scope",
                f"Token lacks required scope '{required_scope}'",
            )
            return None
        return caller

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_content_length",
                "Invalid Content-Length header",
            )
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "body_too_large",
                f"Request body exceeds {MAX_BODY_BYTES} bytes",
            )
            return None
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_json",
                "Request body must be valid UTF-8 JSON",
            )
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_json",
                "Request body must be a JSON object",
            )
            return None
        return parsed

    # ---- HTTP verbs ----

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if self._reject_query_tokens(query):
            return

        path, redirect = self.state.strip_prefix(parsed.path or "/")
        if redirect is not None:
            self._send_redirect(redirect)
            return

        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": SERVICE_NAME})
            return

        if path in ("/", "/index.html"):
            self._handle_index()
            return

        if path == "/api/status":
            caller = self._require_auth("read")
            if caller is None:
                return
            self._handle_status()
            return

        if path == "/api/frame":
            caller = self._require_auth("read")
            if caller is None:
                return
            self._handle_frame(query)
            return

        if path == "/api/windows":
            caller = self._require_auth("read")
            if caller is None:
                return
            self._handle_windows()
            return

        if path == "/api/audit":
            caller = self._require_auth("read")
            if caller is None:
                return
            self._handle_audit(query)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Unknown path: {path}")

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if self._reject_query_tokens(query):
            return

        path, _ = self.state.strip_prefix(parsed.path or "/")

        if path == "/api/lease":
            caller = self._require_auth("drive")
            if caller is None:
                return
            body = self._read_json_body()
            if body is None:
                return
            self._handle_lease(caller, body)
            return

        if path == "/api/action":
            caller = self._require_auth("drive")
            if caller is None:
                return
            body = self._read_json_body()
            if body is None:
                return
            self._handle_action(caller, body)
            return

        if path == "/api/wake":
            caller = self._require_auth("drive")
            if caller is None:
                return
            body = self._read_json_body()
            if body is None:
                return
            self._handle_wake(caller, body)
            return

        if path == "/api/kill":
            caller = self._require_auth("admin")
            if caller is None:
                return
            body = self._read_json_body()
            if body is None:
                return
            self._handle_kill(caller, body)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Unknown path: {path}")

    # ---- Route handlers ----

    def _handle_index(self) -> None:
        index_path = self.state.web_index_path
        try:
            data = index_path.read_bytes()
        except OSError as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "web_ui_missing",
                f"Failed to read web UI: {exc}",
            )
            return
        self._send_bytes(HTTPStatus.OK, data, "text/html; charset=utf-8", is_html=True)

    def _handle_status(self) -> None:
        try:
            pico_status = self.state.pico.status()
        except Exception as exc:
            pico_status = {"connected": False, "port": None, "last_error": str(exc), "ping": None}

        displays: list[dict[str, Any]] = []
        try:
            eyes_ping = self.state.eyes.ping()
            eyes_status: dict[str, Any] = {
                "ok": bool(eyes_ping.get("ok", True)) if isinstance(eyes_ping, dict) else True,
                "connected": True,
                "screen_recording": bool(eyes_ping.get("screen_recording", False))
                if isinstance(eyes_ping, dict)
                else False,
                "version": eyes_ping.get("version") if isinstance(eyes_ping, dict) else None,
                "displays": eyes_ping.get("displays", 0) if isinstance(eyes_ping, dict) else 0,
            }
            try:
                disp_resp = self.state.eyes.displays()
                if isinstance(disp_resp, dict):
                    displays = list(disp_resp.get("displays") or [])
                elif isinstance(disp_resp, list):
                    displays = disp_resp
            except Exception:
                displays = []
        except Exception as exc:
            code, msg = _eyes_error_info(exc)
            eyes_status = {
                "ok": False,
                "connected": False,
                "screen_recording": False,
                "code": code,
                "error": msg,
            }

        lease_status = self.state.leases.status()
        try:
            recent_events = self.state.audit.recent(limit=MAX_AUDIT_LIMIT)
            audit_count = len(recent_events)
        except Exception:
            audit_count = 0

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "service": SERVICE_NAME,
                "prefix": self.state.prefix,
                "ts": time.time(),
                "pico": pico_status,
                "eyes": eyes_status,
                "displays": displays,
                "lease": lease_status,
                "kill_switch": self.state.kill_status(),
                "audit_count": audit_count,
            },
        )

    def _handle_frame(self, query: dict[str, list[str]]) -> None:
        raw_max_width = (query.get("max_width") or ["1600"])[0]
        raw_format = (query.get("format") or ["jpeg"])[0].lower()
        raw_quality = (query.get("quality") or ["0.78"])[0]
        raw_display = (query.get("display") or ["0"])[0]

        try:
            max_width = int(raw_max_width)
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "max_width must be an integer"
            )
            return
        max_width = max(160, min(4096, max_width))

        if raw_format not in ("jpeg", "png"):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "format must be 'jpeg' or 'png'"
            )
            return

        try:
            quality = float(raw_quality)
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "quality must be a number"
            )
            return
        if not math.isfinite(quality):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "quality must be finite"
            )
            return
        quality = max(0.1, min(1.0, quality))

        try:
            display = int(raw_display)
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "display must be an integer"
            )
            return
        if display < 0:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "display must be >= 0"
            )
            return

        try:
            frame = _call_capture_frame(
                self.state.eyes,
                max_width=max_width,
                fmt=raw_format,
                quality=quality,
                display=display,
            )
            raw_bytes, _ = _extract_frame_bytes(frame)
        except Exception as exc:
            if self.state.is_eyes_error(exc) or hasattr(exc, "code"):
                code, msg = _eyes_error_info(exc)
                self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, code, msg)
                return
            self._send_error_json(
                HTTPStatus.SERVICE_UNAVAILABLE, "capture_failed", str(exc)
            )
            return

        mime = frame.get("mime") or ("image/png" if raw_format == "png" else "image/jpeg")
        headers = {
            "X-Display-Width": str(frame.get("display_width", "")),
            "X-Display-Height": str(frame.get("display_height", "")),
            "X-Frame-Width": str(frame.get("width", "")),
            "X-Frame-Height": str(frame.get("height", "")),
            "X-Frame-Ts": str(frame.get("ts", "")),
        }
        self._send_bytes(HTTPStatus.OK, raw_bytes, mime, is_html=False, extra_headers=headers)

    def _handle_windows(self) -> None:
        try:
            resp = self.state.eyes.windows()
        except Exception as exc:
            code, msg = _eyes_error_info(exc)
            self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, code, msg)
            return
        if isinstance(resp, dict):
            windows = list(resp.get("windows") or [])
        elif isinstance(resp, list):
            windows = resp
        else:
            windows = []
        self._send_json(HTTPStatus.OK, {"ok": True, "windows": windows})

    def _handle_audit(self, query: dict[str, list[str]]) -> None:
        raw_limit = (query.get("limit") or ["50"])[0]
        try:
            limit = int(raw_limit)
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "bad_param", "limit must be an integer"
            )
            return
        limit = max(1, min(MAX_AUDIT_LIMIT, limit))
        events = self.state.audit.recent(limit=limit)
        self._send_json(HTTPStatus.OK, {"ok": True, "events": events})

    def _handle_lease(self, caller: dict[str, Any], body: dict[str, Any]) -> None:
        caller_id = str(caller.get("id", "unknown"))
        scopes = caller.get("scopes") or []
        op = body.get("op")
        if op not in VALID_LEASE_OPS:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_op",
                f"op must be one of {VALID_LEASE_OPS}",
            )
            return

        force = bool(body.get("force", False))
        if force and "admin" not in scopes:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "insufficient_scope",
                "force=true requires 'admin' scope",
            )
            return

        ttl_s: float | None = None
        if "ttl_s" in body and body["ttl_s"] is not None:
            raw_ttl = body["ttl_s"]
            if not _is_number(raw_ttl) or raw_ttl <= 0 or raw_ttl > MAX_LEASE_TTL_S:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_ttl",
                    f"ttl_s must be a finite number in (0, {MAX_LEASE_TTL_S}]",
                )
                return
            ttl_s = float(raw_ttl)

        if op == "acquire":
            if force:
                self.state.leases.release(caller_id, force=True)
            ok, info = self.state.leases.acquire(caller_id, ttl_s=ttl_s)
        elif op == "renew":
            ok, info = self.state.leases.renew(caller_id, ttl_s=ttl_s)
        else:
            ok, info = self.state.leases.release(caller_id, force=force)

        self.state.audit.log(
            caller_id,
            f"lease.{op}",
            {"op": op, "ttl_s": ttl_s, "force": force},
            ok,
            result=info,
        )
        status = HTTPStatus.OK if ok else HTTPStatus.CONFLICT
        self._send_json(
            status,
            {
                "ok": ok,
                "op": op,
                "lease": self.state.leases.status(),
                "detail": info,
            },
        )

    def _validate_action_body(
        self, action: str, body: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, tuple[int, str, str] | None]:
        """Validate and normalize action arguments."""
        if action not in VALID_ACTIONS:
            return None, (
                HTTPStatus.BAD_REQUEST,
                "invalid_action",
                f"action must be one of {VALID_ACTIONS}",
            )

        if action == "move":
            x, y = body.get("x"), body.get("y")
            if not (_is_number(x) and _is_number(y)):
                return None, (
                    HTTPStatus.BAD_REQUEST,
                    "invalid_coords",
                    "move requires finite numeric x and y",
                )
            return {"x": _clamp01(float(x)), "y": _clamp01(float(y))}, None

        if action in ("click", "double_click"):
            out: dict[str, Any] = {}
            x, y = body.get("x"), body.get("y")
            if x is not None or y is not None:
                if not (_is_number(x) and _is_number(y)):
                    return None, (
                        HTTPStatus.BAD_REQUEST,
                        "invalid_coords",
                        f"{action} requires both x and y as finite numbers when provided",
                    )
                out["x"] = _clamp01(float(x))
                out["y"] = _clamp01(float(y))
            if action == "click":
                button = body.get("button", "left")
                if button not in VALID_BUTTONS:
                    return None, (
                        HTTPStatus.BAD_REQUEST,
                        "invalid_button",
                        f"button must be one of {VALID_BUTTONS}",
                    )
                out["button"] = button
            return out, None

        if action in ("down", "up"):
            button = body.get("button", "left")
            if button not in VALID_BUTTONS:
                return None, (
                    HTTPStatus.BAD_REQUEST,
                    "invalid_button",
                    f"button must be one of {VALID_BUTTONS}",
                )
            return {"button": button}, None

        if action == "scroll":
            amount = body.get("amount")
            if not (isinstance(amount, int) and not isinstance(amount, bool)):
                if _is_number(amount) and float(amount).is_integer():
                    amount = int(amount)
                else:
                    return None, (
                        HTTPStatus.BAD_REQUEST,
                        "invalid_amount",
                        "scroll requires an integer amount",
                    )
            if abs(amount) > MAX_SCROLL_AMOUNT:
                return None, (
                    HTTPStatus.BAD_REQUEST,
                    "invalid_amount",
                    f"scroll amount must be within [-{MAX_SCROLL_AMOUNT}, {MAX_SCROLL_AMOUNT}]",
                )
            out = {"amount": amount}
            steps = body.get("steps_per_notch")
            if steps is not None:
                if not (isinstance(steps, int) and not isinstance(steps, bool)) or not (
                    1 <= steps <= 20
                ):
                    return None, (
                        HTTPStatus.BAD_REQUEST,
                        "invalid_param",
                        "steps_per_notch must be an integer in [1, 20]",
                    )
                out["steps_per_notch"] = steps
            pace = body.get("pace")
            if pace is not None:
                if not _is_number(pace) or not (0.0 <= float(pace) <= 1.0):
                    return None, (
                        HTTPStatus.BAD_REQUEST,
                        "invalid_param",
                        "pace must be a finite number in [0, 1]",
                    )
                out["pace"] = float(pace)
            return out, None

        if action == "type":
            text = body.get("text")
            if not isinstance(text, str) or len(text) == 0:
                return None, (
                    HTTPStatus.BAD_REQUEST,
                    "invalid_text",
                    "type requires a non-empty string 'text'",
                )
            if len(text) > MAX_TYPE_LEN:
                return None, (
                    HTTPStatus.BAD_REQUEST,
                    "invalid_text",
                    f"text length exceeds maximum of {MAX_TYPE_LEN}",
                )
            return {"text": text}, None

        if action == "key":
            raw_keys = body.get("keys") if "keys" in body else body.get("key")
            if isinstance(raw_keys, str):
                if not raw_keys.strip():
                    return None, (
                        HTTPStatus.BAD_REQUEST,
                        "invalid_key",
                        "key must be a non-empty string or list of non-empty strings",
                    )
                return {"keys": raw_keys.strip()}, None
            if isinstance(raw_keys, list) and len(raw_keys) > 0:
                if all(isinstance(k, str) and k.strip() for k in raw_keys):
                    return {"keys": [k.strip() for k in raw_keys]}, None
            return None, (
                HTTPStatus.BAD_REQUEST,
                "invalid_key",
                "key must be a non-empty string or list of non-empty strings",
            )

        # wait
        raw_s = body.get("seconds")
        if raw_s is None:
            raw_s = body.get("duration_s", body.get("duration"))
        if not _is_number(raw_s) or float(raw_s) < 0.0 or float(raw_s) > MAX_WAIT_S:
            return None, (
                HTTPStatus.BAD_REQUEST,
                "invalid_wait",
                f"wait requires finite seconds in [0, {MAX_WAIT_S}]",
            )
        return {"seconds": float(raw_s)}, None

    def _handle_action(self, caller: dict[str, Any], body: dict[str, Any]) -> None:
        caller_id = str(caller.get("id", "unknown"))
        action = body.get("action")
        sensitive = bool(body.get("sensitive", False))

        if self.state.is_killed():
            ks = self.state.kill_status()
            self.state.audit.log(
                caller_id,
                f"action.{action}.blocked_kill",
                {"action": action},
                False,
                result={"reason": "kill_switch_engaged"},
                sensitive=sensitive,
            )
            self._send_error_json(
                HTTPStatus.LOCKED,
                "kill_switch_engaged",
                "Emergency kill switch is engaged; drive actions are locked",
                kill_switch=ks,
            )
            return

        if not isinstance(action, str):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_action",
                f"action must be one of {VALID_ACTIONS}",
            )
            return

        params, err = self._validate_action_body(action, body)
        if err is not None:
            status, code, message = err
            self._send_error_json(status, code, message)
            return
        assert params is not None

        owned, lease_info = self.state.leases.check_owner(caller_id)
        if not owned:
            auto_lease = bool(body.get("auto_lease", False))
            current = self.state.leases.status()
            if auto_lease and current.get("holder") is None:
                acq_ok, acq_info = self.state.leases.acquire(caller_id)
                if not acq_ok:
                    self._send_error_json(
                        HTTPStatus.CONFLICT,
                        "lease_conflict",
                        "Lease was claimed by another caller",
                        lease=acq_info,
                    )
                    return
                lease_info = acq_info
            else:
                self._send_error_json(
                    HTTPStatus.CONFLICT,
                    "lease_required",
                    "Active lease required to execute drive actions",
                    lease=lease_info,
                )
                return

        audit_payload = dict(params)
        if sensitive:
            audit_payload["sensitive"] = True

        ok = False
        result: dict[str, Any] = {}
        try:
            if action == "move":
                result = self.state.pico.move(params["x"], params["y"])
            elif action == "click":
                result = self.state.pico.click(
                    button=params["button"],
                    x=params.get("x"),
                    y=params.get("y"),
                )
            elif action == "double_click":
                result = self.state.pico.double_click(
                    x=params.get("x"),
                    y=params.get("y"),
                )
            elif action == "down":
                result = self.state.pico.down(button=params["button"])
            elif action == "up":
                result = self.state.pico.up(button=params["button"])
            elif action == "scroll":
                result = self.state.pico.scroll(
                    params["amount"],
                    steps_per_notch=params.get("steps_per_notch"),
                    pace=params.get("pace"),
                )
            elif action == "type":
                result = self.state.pico.type_text(params["text"])
                if sensitive and isinstance(result, dict):
                    result = {k: v for k, v in result.items() if k != "text"}
            elif action == "key":
                result = self.state.pico.key(params["keys"])
            elif action == "wait":
                time.sleep(params["seconds"])
                result = {"ok": True, "slept_s": params["seconds"]}
            ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
        except Exception as exc:
            ok = False
            result = {"ok": False, "error": str(exc)}

        thumb_bytes: bytes | None = None
        after_frame: dict[str, Any] | None = None
        if bool(body.get("capture_after", False)):
            try:
                frame = _call_capture_frame(
                    self.state.eyes,
                    max_width=960,
                    fmt="jpeg",
                    quality=0.65,
                    display=0,
                )
                thumb_bytes, thumb_b64 = _extract_frame_bytes(frame)
                after_frame = {
                    "mime": frame.get("mime", "image/jpeg"),
                    "width": frame.get("width"),
                    "height": frame.get("height"),
                    "display_width": frame.get("display_width"),
                    "display_height": frame.get("display_height"),
                    "ts": frame.get("ts"),
                    "data_b64": thumb_b64,
                }
            except Exception:
                after_frame = None
                thumb_bytes = None

        self.state.audit.log(
            caller_id,
            action,
            audit_payload,
            ok,
            result=result if isinstance(result, dict) else {"raw": result},
            sensitive=sensitive,
            frame_bytes=thumb_bytes,
        )

        response: dict[str, Any] = {
            "ok": ok,
            "action": action,
            "result": result,
            "lease": self.state.leases.status(),
        }
        if after_frame is not None:
            response["after_frame"] = after_frame

        status = HTTPStatus.OK if ok else HTTPStatus.BAD_GATEWAY
        self._send_json(status, response)

    def _handle_wake(self, caller: dict[str, Any], body: dict[str, Any]) -> None:
        caller_id = str(caller.get("id", "unknown"))
        raw_dur = body.get("duration_s", 15)
        if not _is_number(raw_dur) or int(raw_dur) < 1 or int(raw_dur) > 300:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_duration",
                "duration_s must be an integer between 1 and 300",
            )
            return
        duration_s = int(raw_dur)

        raw_wait = body.get("wait_s", 4.0)
        if not _is_number(raw_wait) or float(raw_wait) < 0.0 or float(raw_wait) > 15.0:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_wait",
                "wait_s must be between 0 and 15",
            )
            return
        wait_s = float(raw_wait)
        pico_fallback = bool(body.get("pico_fallback", True))

        def _poll_displays() -> int:
            try:
                ping = self.state.eyes.ping()
                if isinstance(ping, dict):
                    return int(ping.get("displays", 0) or 0)
            except Exception:
                pass
            return 0

        t0 = time.monotonic()
        method = "caffeinate"
        sw_ok = bool(self.state._wake_runner(duration_s))
        displays = _poll_displays()

        deadline = t0 + wait_s
        while displays <= 0 and time.monotonic() < deadline:
            time.sleep(0.25)
            displays = _poll_displays()

        pico_used = False
        if displays <= 0 and pico_fallback and not self.state.is_killed():
            pico_used = True
            method = "caffeinate+pico" if sw_ok else "pico"
            try:
                self.state.pico.key("shift")
            except Exception:
                pass
            fallback_deadline = time.monotonic() + min(2.0, max(0.5, wait_s))
            while displays <= 0 and time.monotonic() < fallback_deadline:
                time.sleep(0.25)
                displays = _poll_displays()

        woke = displays > 0
        elapsed_s = round(time.monotonic() - t0, 3)
        result = {
            "ok": True,
            "woke": woke,
            "displays": displays,
            "method": method,
            "caffeinate_ok": sw_ok,
            "pico_fallback_used": pico_used,
            "elapsed_s": elapsed_s,
        }
        self.state.audit.log(
            caller_id,
            "wake",
            {
                "duration_s": duration_s,
                "wait_s": wait_s,
                "pico_fallback": pico_fallback,
            },
            woke,
            result=result,
        )
        self._send_json(HTTPStatus.OK, result)

    def _handle_kill(self, caller: dict[str, Any], body: dict[str, Any]) -> None:
        caller_id = str(caller.get("id", "unknown"))
        engaged = body.get("engaged")
        if not isinstance(engaged, bool):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "invalid_engaged",
                "engaged must be a boolean",
            )
            return
        reason = body.get("reason", "")
        if not isinstance(reason, str):
            reason = str(reason)

        ks, release_result = self.state.set_kill(engaged, reason, caller_id)
        self.state.audit.log(
            caller_id,
            "kill.engaged" if engaged else "kill.cleared",
            {"engaged": engaged, "reason": ks["reason"]},
            True,
            result={"kill_switch": ks, "release_result": release_result},
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "kill_switch": ks,
                "release_result": release_result,
            },
        )


class KVMHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying shared KVM state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], state: KVMState) -> None:
        self.kvm_state = state
        super().__init__(server_address, KVMRequestHandler)


def create_server(
    host: str | None = None,
    port: int | None = None,
    *,
    pico: Any = None,
    eyes: Any = None,
    tokens: Any = None,
    leases: Any = None,
    audit: Any = None,
    prefix: str | None = None,
    web_index_path: Path | None = None,
    wake_runner: Any = None,
) -> KVMHTTPServer:
    """Create a configured KVMHTTPServer with injectable dependencies."""
    bind_host = host if host is not None else os.environ.get("GH_KVM_BIND", DEFAULT_BIND)
    bind_port = (
        port if port is not None else int(os.environ.get("GH_KVM_PORT", str(DEFAULT_PORT)))
    )
    mount_prefix = prefix if prefix is not None else os.environ.get("GH_PREFIX", "")

    if pico is None:
        from ghosthands.kvm_pico import PicoController  # type: ignore

        pico = PicoController()
    if eyes is None:
        from ghosthands.kvm_eyes_client import EyesClient  # type: ignore

        eyes = EyesClient()
    if tokens is None:
        from ghosthands.kvm_auth import TokenStore  # type: ignore

        tokens = TokenStore()
    if leases is None:
        from ghosthands.kvm_auth import LeaseManager  # type: ignore

        leases = LeaseManager()
    if audit is None:
        from ghosthands.kvm_audit import AuditLogger  # type: ignore

        audit = AuditLogger()

    state = KVMState(
        pico=pico,
        eyes=eyes,
        tokens=tokens,
        leases=leases,
        audit=audit,
        prefix=mount_prefix,
        web_index_path=web_index_path,
        wake_runner=wake_runner,
    )
    return KVMHTTPServer((bind_host, bind_port), state)


def main() -> int:
    server = create_server()
    host, port = server.server_address[:2]
    prefix = server.kvm_state.prefix or "/"
    sys.stderr.write(
        f"[kvm] listening on http://{host}:{port}{prefix}\n"
    )

    def _shutdown(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"[kvm] received signal {signum}, shutting down\n")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        close_fn = getattr(server.kvm_state.pico, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
