"""Raspberry Pi Pico USB-HID serial controller for Ghosthands KVM.

Owns USB serial discovery (via ``ioreg`` matching USB serial number or
Logitech ``0x046D:0xC52B`` fallback), a mutex-guarded persistent serial
connection with automatic reconnect, normalized ``0..1`` coordinate mapping,
action-scaled ack timeouts, and ``MockPicoController`` for offline tests.
"""

from __future__ import annotations

import glob as _glob
import json
import math
import os
import re
import subprocess
import threading
import time
from typing import Any, Callable

try:
    import serial  # type: ignore
except ImportError:  # pragma: no cover - optional in pure unit tests
    serial = None  # type: ignore

DEFAULT_PICO_SERIAL = "E66548545793382D"
LOGITECH_VID = 0x046D  # 1133
LOGITECH_PID = 0xC52B  # 50475
ABS_MAX = 32767
TYPE_CHUNK_SIZE = 18
SCROLL_SPN_DEFAULT = 2
VALID_BUTTONS = ("left", "right", "middle")

_NODE_RE = re.compile(r"^([ |]*)\+-o\s+([^<]+?)\s+<class\s+([^,>]+)")
_STR_PROP_RE = re.compile(r'"([^"]+)"\s*=\s*"([^"]*)"')
_INT_PROP_RE = re.compile(r'"([^"]+)"\s*=\s*(0x[0-9a-fA-F]+|\d+)\b')
_SERIAL_KEYS = ("USB Serial Number", "kUSBSerialNumberString")


def _parse_int(raw: str) -> int:
    return int(raw, 16) if raw.lower().startswith("0x") else int(raw, 10)


def parse_ioreg_usb_devices(ioreg_text: str) -> list[dict[str, Any]]:
    """Parse ``ioreg -r -c IOUSBHostDevice -l -w 0`` (or ``-p IOUSB -l``) output.

    Returns a list of dicts, one per ``IOUSBHostDevice`` node:
    ``{"name": str, "serial": str | None, "vendor_id": int | None,
       "product_id": int | None, "ports": list[str]}``.
    """
    devices: list[dict[str, Any]] = []
    # Track active IOUSBHostDevice frames as (indent_len, device_dict).
    stack: list[tuple[int, dict[str, Any]]] = []

    for line in ioreg_text.splitlines():
        node_match = _NODE_RE.match(line)
        if node_match:
            indent = len(node_match.group(1))
            name = node_match.group(2).strip()
            cls = node_match.group(3).strip()
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if cls == "IOUSBHostDevice":
                dev: dict[str, Any] = {
                    "name": name,
                    "serial": None,
                    "vendor_id": None,
                    "product_id": None,
                    "ports": [],
                }
                devices.append(dev)
                stack.append((indent, dev))
            continue

        if not stack:
            continue

        current = stack[-1][1]
        str_match = _STR_PROP_RE.search(line)
        if str_match:
            key, val = str_match.group(1), str_match.group(2)
            if key in _SERIAL_KEYS and val and current["serial"] is None:
                current["serial"] = val
            elif key == "IOCalloutDevice" and val.startswith("/dev/cu.usbmodem"):
                if val not in current["ports"]:
                    current["ports"].append(val)
            continue

        int_match = _INT_PROP_RE.search(line)
        if int_match:
            key, raw_val = int_match.group(1), int_match.group(2)
            if key == "idVendor" and current["vendor_id"] is None:
                current["vendor_id"] = _parse_int(raw_val)
            elif key == "idProduct" and current["product_id"] is None:
                current["product_id"] = _parse_int(raw_val)

    return devices


def _pick_device_port(
    ports: list[str], available_ports: set[str] | None = None
) -> str | None:
    """Pick the CDC callout port for a single matched USB device."""
    candidates = list(ports)
    if available_ports is not None:
        existing = [p for p in candidates if p in available_ports]
        if existing:
            candidates = existing
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    # CircuitPython composite CDC exposes console first, usb_cdc.data second.
    return sorted(candidates)[-1]


def select_pico_port(
    devices: list[dict[str, Any]],
    target_serial: str = DEFAULT_PICO_SERIAL,
    fallback_ports: list[str] | None = None,
) -> str | None:
    """Select the best ``/dev/cu.usbmodem*`` port from parsed USB devices."""
    available_set = set(fallback_ports) if fallback_ports is not None else None
    target_norm = (target_serial or "").strip().lower()

    if target_norm:
        serial_matches = [
            d
            for d in devices
            if (d.get("serial") or "").strip().lower() == target_norm
            and d.get("ports")
        ]
        if len(serial_matches) == 1:
            return _pick_device_port(serial_matches[0]["ports"], available_set)
        if len(serial_matches) > 1:
            return None

    vid_pid_matches = [
        d
        for d in devices
        if d.get("vendor_id") == LOGITECH_VID
        and d.get("product_id") == LOGITECH_PID
        and d.get("ports")
    ]
    if len(vid_pid_matches) == 1:
        return _pick_device_port(vid_pid_matches[0]["ports"], available_set)
    if len(vid_pid_matches) > 1:
        return None

    if fallback_ports and len(fallback_ports) == 1:
        return fallback_ports[0]
    return None


def _default_ioreg_runner() -> str:
    proc = subprocess.run(
        ["ioreg", "-r", "-c", "IOUSBHostDevice", "-l", "-w", "0"],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def discover_pico_port(
    target_serial: str = DEFAULT_PICO_SERIAL,
    env_port: str | None = None,
    *,
    ioreg_runner: Callable[[], str] | None = None,
    glob_fn: Callable[[str], list[str]] | None = None,
    exists_fn: Callable[[str], bool] | None = None,
) -> str | None:
    """Discover the Pico ``/dev/cu.usbmodem*`` serial port.

    Precedence:
    1. Explicit ``env_port`` (or ``GH_PICO_PORT`` env var) if present on disk.
    2. ``ioreg`` match on ``target_serial``.
    3. Sole ``ioreg`` match on Logitech ``0x046D:0xC52B`` (``1133:50475``).
    4. Sole ``/dev/cu.usbmodem*`` device only if unambiguous.
    """
    exists = exists_fn or os.path.exists
    candidate_env = env_port if env_port is not None else os.environ.get("GH_PICO_PORT")
    if candidate_env:
        candidate_env = candidate_env.strip()
        if candidate_env and exists(candidate_env):
            return candidate_env

    run_ioreg = ioreg_runner or _default_ioreg_runner
    ioreg_text = ""
    try:
        ioreg_text = run_ioreg()
    except (OSError, subprocess.SubprocessError):
        ioreg_text = ""

    do_glob = glob_fn or _glob.glob
    fallback_ports = sorted(do_glob("/dev/cu.usbmodem*"))
    devices = parse_ioreg_usb_devices(ioreg_text) if ioreg_text else []
    return select_pico_port(
        devices,
        target_serial=target_serial,
        fallback_ports=fallback_ports,
    )


def normalize_coord(value: float) -> int:
    """Clamp a normalized ``0..1`` coordinate and map it to ``0..32767``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"coordinate must be numeric, got {type(value).__name__}")
    if not math.isfinite(value):
        raise ValueError(f"coordinate must be finite, got {value!r}")
    clamped = max(0.0, min(1.0, float(value)))
    return round(clamped * ABS_MAX)


def normalize_button(button: str) -> str:
    """Validate and normalize a mouse button name."""
    if not isinstance(button, str):
        raise ValueError(f"button must be a string, got {type(button).__name__}")
    norm = button.strip().lower()
    if norm not in VALID_BUTTONS:
        raise ValueError(f"invalid button {button!r}; expected one of {VALID_BUTTONS}")
    return norm


def normalize_keys(keys: str | list[str] | tuple[str, ...]) -> str | list[str]:
    """Normalize key spec to firmware format (``str`` or ``list[str]``)."""
    if isinstance(keys, str):
        raw_parts = re.split(r"[+,]", keys)
        parts = [p.strip().lower() for p in raw_parts if p.strip()]
        if not parts:
            raise ValueError("key spec must not be empty")
        return parts[0] if len(parts) == 1 else parts
    if isinstance(keys, (list, tuple)):
        parts = []
        for item in keys:
            if not isinstance(item, str):
                raise ValueError(f"key name must be str, got {type(item).__name__}")
            stripped = item.strip().lower()
            if stripped:
                parts.append(stripped)
        if not parts:
            raise ValueError("key list must not be empty")
        return parts[0] if len(parts) == 1 else parts
    raise ValueError(f"keys must be str or list[str], got {type(keys).__name__}")


def estimate_ack_timeout(cmd: dict[str, Any], base_timeout: float = 3.0) -> float:
    """Estimate firmware ack timeout mirroring ``hands.py`` and ``code.py``.

    The firmware writes its JSON ack only after completing the action, so
    typing and smooth scrolling require scaled windows.
    """
    base = max(0.2, float(base_timeout))
    if "type" in cmd:
        text_len = len(str(cmd.get("type", "")))
        # Firmware TYPE_DELAY max is 0.14s + occasional word pauses & typo fix.
        return min(15.0, max(base, 0.8 + 0.22 * text_len))
    if "scroll" in cmd:
        s = cmd["scroll"]
        if isinstance(s, dict):
            amt = abs(int(s.get("amount", 0)))
            spn = max(1, int(s.get("steps_per_notch", SCROLL_SPN_DEFAULT)))
            pace = max(0.2, float(s.get("pace", 1.0)))
        else:
            amt = abs(int(s))
            spn = SCROLL_SPN_DEFAULT
            pace = 1.0
        # ~amt*spn eased unit-reports (~33ms avg, up to 50ms end-ramp) * pace + margin.
        return min(30.0, max(base, 0.6 + amt * spn * 0.055 * pace))
    return base


def _validate_optional_xy(
    x: float | None, y: float | None
) -> tuple[float | None, float | None]:
    if (x is None) != (y is None):
        raise ValueError("x and y must both be provided or both be None")
    return x, y


class PicoController:
    """Thread-safe persistent serial owner for the Ghosthands Pico HID device."""

    def __init__(
        self,
        port: str | None = None,
        target_serial: str = DEFAULT_PICO_SERIAL,
        timeout: float = 3.0,
        serial_factory: Callable[..., Any] | None = None,
        port_discoverer: Callable[[], str | None] | None = None,
        settle_s: float | None = None,
    ) -> None:
        self._configured_port = port
        self.target_serial = target_serial
        self.timeout = max(0.2, float(timeout))
        self._serial_factory = serial_factory
        self._port_discoverer = port_discoverer
        if settle_s is None:
            self._settle_s = 0.08 if serial_factory is None else 0.0
        else:
            self._settle_s = max(0.0, float(settle_s))

        self._lock = threading.Lock()
        self._ser: Any = None
        self._port: str | None = port
        self._last_error: str | None = None

    def _resolve_port_locked(self) -> str | None:
        if self._configured_port:
            return self._configured_port
        if self._port_discoverer is not None:
            return self._port_discoverer()
        return discover_pico_port(target_serial=self.target_serial)

    def _open_serial_locked(self) -> Any:
        port = self._resolve_port_locked()
        if not port:
            raise RuntimeError("Pico serial port not found")
        factory = self._serial_factory
        if factory is None:
            if serial is None:
                raise RuntimeError("pyserial is not installed")
            factory = serial.Serial
        ser = factory(port, 115200, timeout=min(0.4, self.timeout))
        try:
            ser.dtr = True
        except Exception:
            pass
        if self._settle_s > 0:
            time.sleep(self._settle_s)
        reset_in = getattr(ser, "reset_input_buffer", None)
        if callable(reset_in):
            try:
                reset_in()
            except Exception:
                pass
        self._ser = ser
        self._port = port
        return ser

    def _close_locked(self) -> None:
        ser = self._ser
        self._ser = None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def _read_ack_locked(self, ser: Any, wait_s: float) -> dict[str, Any]:
        deadline = time.monotonic() + wait_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for Pico ack after {wait_s:.2f}s")
            try:
                ser.timeout = min(0.4, remaining)
            except Exception:
                pass
            raw = ser.readline()
            if not raw:
                continue
            if isinstance(raw, bytes):
                line = raw.decode("utf-8", "ignore").strip()
            else:
                line = str(raw).strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed

    def _send_once_locked(self, cmd: dict[str, Any]) -> dict[str, Any]:
        ser = self._ser
        if ser is None or getattr(ser, "is_open", True) is False:
            ser = self._open_serial_locked()
        payload = (json.dumps(cmd) + "\n").encode("utf-8")
        ser.write(payload)
        flush = getattr(ser, "flush", None)
        if callable(flush):
            flush()
        wait_s = estimate_ack_timeout(cmd, base_timeout=self.timeout)
        ack = self._read_ack_locked(ser, wait_s)
        self._last_error = None
        return ack

    def _send_locked(self, cmd: dict[str, Any]) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                return self._send_once_locked(cmd)
            except (OSError, TimeoutError, RuntimeError) as exc:
                last_exc = exc
                self._last_error = str(exc)
                self._close_locked()
                if attempt == 0:
                    continue
                raise
            except Exception as exc:
                # Handle pyserial's SerialException without hard-importing serial.
                if type(exc).__name__ in ("SerialException", "SerialTimeoutException"):
                    last_exc = exc
                    self._last_error = str(exc)
                    self._close_locked()
                    if attempt == 0:
                        continue
                raise
        raise last_exc or RuntimeError("Pico send failed")

    def _send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._send_locked(cmd)

    def _move_locked(self, x: float, y: float) -> dict[str, Any]:
        px = normalize_coord(x)
        py = normalize_coord(y)
        return self._send_locked({"move": {"x": px, "y": py}})

    def status(self) -> dict[str, Any]:
        with self._lock:
            try:
                pong = self._send_locked({"ping": 1})
                connected = bool(pong.get("ok", True))
                return {
                    "connected": connected,
                    "port": self._port,
                    "last_error": self._last_error,
                    "ping": pong,
                }
            except Exception as exc:
                self._last_error = str(exc)
                return {
                    "connected": False,
                    "port": self._port or self._configured_port,
                    "last_error": self._last_error,
                    "ping": None,
                }

    def ping(self) -> dict[str, Any]:
        return self._send({"ping": 1})

    def move(self, x: float, y: float) -> dict[str, Any]:
        with self._lock:
            return self._move_locked(x, y)

    def click(
        self,
        button: str = "left",
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        btn = normalize_button(button)
        x, y = _validate_optional_xy(x, y)
        with self._lock:
            if x is not None and y is not None:
                self._move_locked(x, y)
            return self._send_locked({"click": btn})

    def double_click(
        self,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        x, y = _validate_optional_xy(x, y)
        with self._lock:
            if x is not None and y is not None:
                self._move_locked(x, y)
            return self._send_locked({"click": "double"})

    def down(self, button: str = "left") -> dict[str, Any]:
        btn = normalize_button(button)
        return self._send({"down": btn})

    def up(self, button: str = "left") -> dict[str, Any]:
        btn = normalize_button(button)
        return self._send({"up": btn})

    def release_all(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        all_ok = True
        with self._lock:
            for btn in VALID_BUTTONS:
                try:
                    ack = self._send_locked({"up": btn})
                    results[btn] = ack
                    if not ack.get("ok", True):
                        all_ok = False
                except Exception as exc:
                    all_ok = False
                    results[btn] = {"ok": False, "err": str(exc)}
        return {"ok": all_ok, "cmd": "release_all", "released": results}

    def scroll(
        self,
        amount: int,
        steps_per_notch: int | None = None,
        pace: float | None = None,
    ) -> dict[str, Any]:
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError("scroll amount must be an int")
        if steps_per_notch is None and pace is None:
            return self._send({"scroll": amount})
        spec: dict[str, Any] = {"amount": amount}
        if steps_per_notch is not None:
            if isinstance(steps_per_notch, bool) or not isinstance(steps_per_notch, int):
                raise ValueError("steps_per_notch must be an int")
            spec["steps_per_notch"] = steps_per_notch
        if pace is not None:
            if isinstance(pace, bool) or not isinstance(pace, (int, float)) or not math.isfinite(pace):
                raise ValueError("pace must be a finite number")
            spec["pace"] = float(pace)
        return self._send({"scroll": spec})

    def type_text(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str):
            raise ValueError("text must be a str")
        if not text:
            return {"ok": True, "cmd": "type", "chars": 0, "chunks": 0}
        total_chars = 0
        chunks = 0
        last_ack: dict[str, Any] = {"ok": True, "cmd": "type"}
        with self._lock:
            for i in range(0, len(text), TYPE_CHUNK_SIZE):
                chunk = text[i : i + TYPE_CHUNK_SIZE]
                last_ack = self._send_locked({"type": chunk})
                chunks += 1
                total_chars += int(last_ack.get("chars", len(chunk)))
                if not last_ack.get("ok", True):
                    return {
                        **last_ack,
                        "chars": total_chars,
                        "chunks": chunks,
                    }
        return {
            "ok": bool(last_ack.get("ok", True)),
            "cmd": "type",
            "chars": total_chars,
            "chunks": chunks,
        }

    def key(self, keys: str | list[str]) -> dict[str, Any]:
        spec = normalize_keys(keys)
        return self._send({"key": spec})

    def close(self) -> None:
        with self._lock:
            self._close_locked()


class MockPicoController:
    """Offline mock matching ``PicoController`` for tests and dry runs."""

    def __init__(
        self,
        *,
        port: str | None = "/dev/cu.usbmodem-mock",
        connected: bool = True,
        fail_with: Exception | None = None,
    ) -> None:
        self.port = port
        self.connected = connected
        self.fail_with = fail_with
        self.last_error: str | None = None
        self.history: list[dict[str, Any]] = []
        self._x = ABS_MAX // 2
        self._y = ABS_MAX // 2
        self._lock = threading.Lock()

    def _check_ready(self) -> None:
        if self.fail_with is not None:
            self.last_error = str(self.fail_with)
            raise self.fail_with
        if not self.connected:
            err = RuntimeError("mock pico disconnected")
            self.last_error = str(err)
            raise err
        self.last_error = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            try:
                self._check_ready()
            except Exception as exc:
                return {
                    "connected": False,
                    "port": self.port,
                    "last_error": str(exc),
                    "ping": None,
                }
            pong = {
                "ok": True,
                "cmd": "ping",
                "pong": True,
                "kbd": True,
                "abs_mouse": True,
                "setup_err": None,
                "ndev": 2,
            }
            return {
                "connected": True,
                "port": self.port,
                "last_error": None,
                "ping": pong,
            }

    def ping(self) -> dict[str, Any]:
        with self._lock:
            self._check_ready()
            self.history.append({"action": "ping"})
            return {
                "ok": True,
                "cmd": "ping",
                "pong": True,
                "kbd": True,
                "abs_mouse": True,
                "setup_err": None,
                "ndev": 2,
            }

    def move(self, x: float, y: float) -> dict[str, Any]:
        px = normalize_coord(x)
        py = normalize_coord(y)
        with self._lock:
            self._check_ready()
            self._x, self._y = px, py
            self.history.append({"action": "move", "x": px, "y": py})
            return {"ok": True, "cmd": "move", "x": px, "y": py}

    def click(
        self,
        button: str = "left",
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        btn = normalize_button(button)
        x, y = _validate_optional_xy(x, y)
        with self._lock:
            self._check_ready()
            if x is not None and y is not None:
                self._x = normalize_coord(x)
                self._y = normalize_coord(y)
                self.history.append({"action": "move", "x": self._x, "y": self._y})
            self.history.append({"action": "click", "button": btn, "x": self._x, "y": self._y})
            return {"ok": True, "cmd": "click", "which": btn, "x": self._x, "y": self._y}

    def double_click(
        self,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        x, y = _validate_optional_xy(x, y)
        with self._lock:
            self._check_ready()
            if x is not None and y is not None:
                self._x = normalize_coord(x)
                self._y = normalize_coord(y)
                self.history.append({"action": "move", "x": self._x, "y": self._y})
            self.history.append({"action": "double_click", "x": self._x, "y": self._y})
            return {"ok": True, "cmd": "click", "which": "double", "x": self._x, "y": self._y}

    def down(self, button: str = "left") -> dict[str, Any]:
        btn = normalize_button(button)
        with self._lock:
            self._check_ready()
            self.history.append({"action": "down", "button": btn})
            return {"ok": True, "cmd": "down", "which": btn}

    def up(self, button: str = "left") -> dict[str, Any]:
        btn = normalize_button(button)
        with self._lock:
            self._check_ready()
            self.history.append({"action": "up", "button": btn})
            return {"ok": True, "cmd": "up", "which": btn}

    def release_all(self) -> dict[str, Any]:
        with self._lock:
            self._check_ready()
            self.history.append({"action": "release_all"})
            released = {btn: {"ok": True, "cmd": "up", "which": btn} for btn in VALID_BUTTONS}
            return {"ok": True, "cmd": "release_all", "released": released}

    def scroll(
        self,
        amount: int,
        steps_per_notch: int | None = None,
        pace: float | None = None,
    ) -> dict[str, Any]:
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError("scroll amount must be an int")
        with self._lock:
            self._check_ready()
            entry: dict[str, Any] = {"action": "scroll", "amount": amount}
            if steps_per_notch is not None:
                entry["steps_per_notch"] = int(steps_per_notch)
            if pace is not None:
                entry["pace"] = float(pace)
            self.history.append(entry)
            spn = int(steps_per_notch) if steps_per_notch is not None else SCROLL_SPN_DEFAULT
            return {"ok": True, "cmd": "scroll", "amount": amount, "reports": abs(amount) * spn}

    def type_text(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str):
            raise ValueError("text must be a str")
        with self._lock:
            self._check_ready()
            chunks = [text[i : i + TYPE_CHUNK_SIZE] for i in range(0, len(text), TYPE_CHUNK_SIZE)]
            self.history.append({"action": "type", "text": text, "chunks": chunks})
            return {"ok": True, "cmd": "type", "chars": len(text), "chunks": len(chunks)}

    def key(self, keys: str | list[str]) -> dict[str, Any]:
        spec = normalize_keys(keys)
        with self._lock:
            self._check_ready()
            self.history.append({"action": "key", "keys": spec})
            count = len(spec) if isinstance(spec, list) else 1
            return {"ok": True, "cmd": "key", "keys": count}

    def close(self) -> None:
        with self._lock:
            self.history.append({"action": "close"})
