"""Unit and integration tests for Ghosthands KVM core modules."""

from __future__ import annotations

import json
import os
import socket
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ghosthands.kvm_audit import AuditLogger
from ghosthands.kvm_auth import LeaseManager, TokenStore
from ghosthands.kvm_eyes_client import EyesClient, EyesUnavailableError, MockEyesClient
from ghosthands.kvm_pico import (
    ABS_MAX,
    MockPicoController,
    PicoController,
    discover_pico_port,
    estimate_ack_timeout,
    normalize_button,
    normalize_coord,
    normalize_keys,
    parse_ioreg_usb_devices,
    select_pico_port,
)
from ghosthands.kvm_server import create_server


class FakeSerial:
    """In-memory serial stub matching pyserial's minimal interface."""

    def __init__(self, port: str, baudrate: int, timeout: float = 0.05, fail_write_once: bool = False):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.dtr = False
        self.closed = False
        self.writes: list[dict] = []
        self._buf = bytearray()
        self._fail_write_once = fail_write_once

    def reset_input_buffer(self) -> None:
        self._buf.clear()

    def write(self, data: bytes) -> int:
        if self._fail_write_once:
            self._fail_write_once = False
            raise OSError("simulated serial disconnect")
        for line in data.decode("utf-8").splitlines():
            if not line.strip():
                continue
            cmd = json.loads(line)
            self.writes.append(cmd)
            ack = {"ok": True, "cmd": next(iter(cmd.keys())), "echo": cmd}
            if "ping" in cmd:
                ack.update({"pong": True, "kbd": True, "abs_mouse": True})
            self._buf.extend((json.dumps(ack) + "\n").encode("utf-8"))
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, n: int = 256) -> bytes:
        if not self._buf:
            return b""
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        return chunk

    def readline(self) -> bytes:
        nl = self._buf.find(b"\n")
        if nl < 0:
            return b""
        line = bytes(self._buf[: nl + 1])
        del self._buf[: nl + 1]
        return line

    def close(self) -> None:
        self.closed = True


class TestPicoDiscoveryAndHelpers(unittest.TestCase):
    SAMPLE_IOREG = """
+-o USB Receiver@08334000  <class IOUSBHostDevice, id 0x100000c76>
  | "idVendor" = 1133
  | "idProduct" = 50475
  | "USB Serial Number" = "E66548545793382D"
  +-o IOSerialBSDClient@0  <class IOSerialBSDClient, id 0x100000c99>
      "IOCalloutDevice" = "/dev/cu.usbmodem833401"
+-o Other Device@08335000  <class IOUSBHostDevice, id 0x100000d00>
  | "idVendor" = 0x1234
  | "idProduct" = 0x5678
  | "USB Serial Number" = "OTHER123"
  +-o IOSerialBSDClient@0  <class IOSerialBSDClient, id 0x100000d01>
      "IOCalloutDevice" = "/dev/cu.usbmodem999901"
"""

    def test_parse_and_select_by_serial(self) -> None:
        devices = parse_ioreg_usb_devices(self.SAMPLE_IOREG)
        self.assertEqual(len(devices), 2)
        self.assertEqual(devices[0]["serial"], "E66548545793382D")
        self.assertEqual(devices[0]["vendor_id"], 0x046D)
        self.assertEqual(devices[0]["product_id"], 0xC52B)
        self.assertEqual(devices[0]["ports"], ["/dev/cu.usbmodem833401"])
        self.assertEqual(
            select_pico_port(devices, target_serial="e66548545793382d"),
            "/dev/cu.usbmodem833401",
        )

    def test_select_vid_pid_fallback_and_ambiguous_none(self) -> None:
        devices = [
            {"serial": "DIFF", "vendor_id": 0x046D, "product_id": 0xC52B, "ports": ["/dev/cu.usbmodem1001"]},
        ]
        self.assertEqual(select_pico_port(devices, target_serial="MISSING"), "/dev/cu.usbmodem1001")
        dup = devices + [
            {"serial": "DIFF2", "vendor_id": 0x046D, "product_id": 0xC52B, "ports": ["/dev/cu.usbmodem1002"]},
        ]
        self.assertIsNone(select_pico_port(dup, target_serial="MISSING"))

    def test_discover_prefers_env_if_present(self) -> None:
        port = discover_pico_port(
            env_port="/dev/cu.usbmodemENV",
            exists_fn=lambda p: p == "/dev/cu.usbmodemENV",
            ioreg_runner=lambda: self.SAMPLE_IOREG,
            glob_fn=lambda _: ["/dev/cu.usbmodem833401"],
        )
        self.assertEqual(port, "/dev/cu.usbmodemENV")

    def test_discover_falls_back_to_sole_modem(self) -> None:
        port = discover_pico_port(
            env_port="/dev/cu.missing",
            exists_fn=lambda _: False,
            ioreg_runner=lambda: "",
            glob_fn=lambda _: ["/dev/cu.usbmodem42"],
        )
        self.assertEqual(port, "/dev/cu.usbmodem42")
        self.assertIsNone(
            discover_pico_port(
                env_port="",
                ioreg_runner=lambda: "",
                glob_fn=lambda _: ["/dev/cu.usbmodem1", "/dev/cu.usbmodem2"],
            )
        )

    def test_helpers(self) -> None:
        self.assertEqual(normalize_coord(-0.5), 0)
        self.assertEqual(normalize_coord(0.5), round(0.5 * ABS_MAX))
        self.assertEqual(normalize_coord(2.0), ABS_MAX)
        with self.assertRaises(ValueError):
            normalize_coord(float("nan"))
        self.assertEqual(normalize_button(" RIGHT "), "right")
        with self.assertRaises(ValueError):
            normalize_button("side")
        self.assertEqual(normalize_keys("Cmd+Space"), ["cmd", "space"])
        self.assertEqual(normalize_keys("enter"), "enter")
        self.assertEqual(normalize_keys(["CTRL", "C"]), ["ctrl", "c"])
        self.assertGreater(estimate_ack_timeout({"type": "x" * 18}, 1.0), 1.0)
        self.assertGreater(estimate_ack_timeout({"scroll": {"amount": 20, "steps_per_notch": 4}}, 1.0), 1.0)


class TestPicoController(unittest.TestCase):
    def test_chunking_coords_keys_and_release_all(self) -> None:
        instances: list[FakeSerial] = []

        def factory(port: str, baud: int, timeout: float = 0.05) -> FakeSerial:
            fs = FakeSerial(port, baud, timeout=timeout)
            instances.append(fs)
            return fs

        ctrl = PicoController(port="/dev/cu.fake", serial_factory=factory)
        self.assertTrue(ctrl.ping()["pong"])
        ctrl.move(1.5, -0.2)
        self.assertEqual(instances[0].writes[-1], {"move": {"x": ABS_MAX, "y": 0}})
        ctrl.click("right", 0.25, 0.75)
        self.assertEqual(instances[0].writes[-2], {"move": {"x": round(0.25 * ABS_MAX), "y": round(0.75 * ABS_MAX)}})
        self.assertEqual(instances[0].writes[-1], {"click": "right"})
        ctrl.double_click()
        self.assertEqual(instances[0].writes[-1], {"click": "double"})
        long_text = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
        res = ctrl.type_text(long_text)
        type_cmds = [w["type"] for w in instances[0].writes if "type" in w]
        self.assertEqual("".join(type_cmds), long_text)
        self.assertTrue(all(len(c) <= 18 for c in type_cmds))
        self.assertEqual(res["chunks"], 3)
        ctrl.key("cmd+t")
        self.assertEqual(instances[0].writes[-1], {"key": ["cmd", "t"]})
        ctrl.scroll(-3, steps_per_notch=4, pace=1.5)
        self.assertEqual(instances[0].writes[-1], {"scroll": {"amount": -3, "steps_per_notch": 4, "pace": 1.5}})
        ctrl.release_all()
        self.assertEqual(instances[0].writes[-3:], [{"up": "left"}, {"up": "right"}, {"up": "middle"}])
        ctrl.close()
        self.assertTrue(instances[0].closed)

    def test_auto_reconnect_on_serial_error(self) -> None:
        calls = 0

        def factory(port: str, baud: int, timeout: float = 0.05) -> FakeSerial:
            nonlocal calls
            calls += 1
            return FakeSerial(port, baud, timeout=timeout, fail_write_once=(calls == 1))

        ctrl = PicoController(port="/dev/cu.fake", serial_factory=factory)
        ack = ctrl.ping()
        self.assertTrue(ack["ok"])
        self.assertEqual(calls, 2)
        ctrl.close()

    def test_mock_pico_records_history(self) -> None:
        mock = MockPicoController()
        self.assertTrue(mock.status()["connected"])
        mock.move(0.1, 0.2)
        mock.click("left", 0.5, 0.5)
        mock.type_text("hi")
        mock.key("cmd+space")
        mock.release_all()
        actions = [h["action"] for h in mock.history]
        self.assertEqual(actions, ["move", "move", "click", "type", "key", "release_all"])


class TestAuthAndLease(unittest.TestCase):
    def test_token_store_permissions_hash_and_revoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sec" / "tokens.json"
            store = TokenStore(path=path)
            tok = store.add_token("phone", ["read", "drive"], note="Eric phone")
            self.assertTrue(tok.startswith("ghk_"))
            mode_file = stat.S_IMODE(path.stat().st_mode)
            mode_dir = stat.S_IMODE(path.parent.stat().st_mode)
            self.assertEqual(mode_file, 0o600)
            self.assertEqual(mode_dir, 0o700)
            # Plaintext token must never appear on disk.
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn(tok, raw)
            # Verified cleanly.
            info = store.verify(tok)
            self.assertEqual(info["id"], "phone")
            self.assertEqual(info["scopes"], ["read", "drive"])
            self.assertIsNone(store.verify("ghk_wrong"))
            # Listing exposes no hash.
            listed = store.list_tokens()
            self.assertEqual(len(listed), 1)
            self.assertNotIn("hash", listed[0])
            self.assertTrue(listed[0]["active"])
            # Revocation rejects further verification.
            self.assertTrue(store.revoke("phone"))
            self.assertIsNone(store.verify(tok))
            self.assertFalse(store.revoke("phone"))

    def test_lease_manager_lifecycle(self) -> None:
        now = [1000.0]
        lm = LeaseManager(default_ttl_s=60.0, clock=lambda: now[0])
        ok, st = lm.acquire("alice")
        self.assertTrue(ok)
        self.assertEqual(st["holder"], "alice")
        self.assertEqual(st["remaining_s"], 60.0)
        ok, _ = lm.acquire("bob")
        self.assertFalse(ok)
        ok, _ = lm.release("bob")
        self.assertFalse(ok)
        ok, st = lm.renew("alice", ttl_s=120.0)
        self.assertTrue(ok)
        self.assertEqual(st["remaining_s"], 120.0)
        # Advance past expiry.
        now[0] += 121.0
        self.assertFalse(lm.check_owner("alice")[0])
        ok, _ = lm.acquire("bob")
        self.assertTrue(ok)
        # Force release by admin.
        ok, st = lm.release("admin-user", force=True)
        self.assertTrue(ok)
        self.assertIsNone(st["holder"])


class TestAuditLogger(unittest.TestCase):
    def test_redaction_permissions_and_frame_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audit_dir = Path(tmp) / "audit"
            logger = AuditLogger(audit_dir=audit_dir, max_events=5, max_frames=2)
            ev1 = logger.log(
                "alice",
                "type",
                {"text": "super-secret-password"},
                ok=True,
                sensitive=True,
                frame_bytes=b"\xff\xd8\xff\xe0frame1",
            )
            self.assertEqual(ev1["payload"]["text"], "[REDACTED len=21]")
            raw = (audit_dir / "events.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("super-secret-password", raw)
            self.assertEqual(stat.S_IMODE(audit_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((audit_dir / "events.jsonl").stat().st_mode), 0o600)
            for i in range(6):
                logger.log("alice", "move", {"x": i, "y": i}, ok=True, frame_bytes=b"\x89PNG\r\n\x1a\nx")
            recent = logger.recent(10)
            self.assertEqual(len(recent), 5)  # compacted to max_events=5
            frames = list((audit_dir / "frames").iterdir())
            self.assertEqual(len(frames), 2)  # pruned to max_frames=2


class TestEyesClient(unittest.TestCase):
    def test_unix_socket_roundtrip_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "eyes.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(4)
            stop = threading.Event()

            def serve() -> None:
                srv.settimeout(0.1)
                while not stop.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        req = json.loads(conn.recv(4096).decode("utf-8"))
                        cmd = req.get("cmd")
                        if cmd == "ping":
                            resp = {"ok": True, "screen_recording": True, "version": "1.0.0", "displays": 1}
                        elif cmd == "frame":
                            resp = {"ok": False, "code": "no_permission", "error": "grant Screen Recording"}
                        else:
                            resp = {"ok": False, "code": "bad_request", "error": "unknown"}
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            t = threading.Thread(target=serve, daemon=True)
            t.start()
            try:
                client = EyesClient(socket_path=sock_path, timeout=2.0)
                self.assertTrue(client.ping()["screen_recording"])
                with self.assertRaises(EyesUnavailableError) as ctx:
                    client.capture_frame()
                self.assertEqual(ctx.exception.code, "no_permission")
            finally:
                stop.set()
                t.join(timeout=2.0)
                srv.close()

        # Missing socket error.
        missing = EyesClient(socket_path="/tmp/definitely-missing-eyes-sock-12345.sock", timeout=0.5)
        with self.assertRaises(EyesUnavailableError) as ctx:
            missing.ping()
        self.assertEqual(ctx.exception.code, "socket_missing")

    def test_mock_eyes(self) -> None:
        mock = MockEyesClient(screen_recording=True)
        self.assertTrue(mock.ping()["ok"])
        self.assertEqual(len(mock.displays()["displays"]), 1)
        frame = mock.capture_frame(fmt="png")
        self.assertTrue(frame["data"].startswith(b"\x89PNG"))
        mock_no_tcc = MockEyesClient(screen_recording=False)
        with self.assertRaises(EyesUnavailableError) as ctx:
            mock_no_tcc.capture_frame()
        self.assertEqual(ctx.exception.code, "no_permission")


class TestFullStackIntegration(unittest.TestCase):
    """Wire all real core modules (with MockPico/MockEyes) into kvm_server."""

    def test_server_with_real_auth_lease_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tokens = TokenStore(path=Path(tmp) / "tokens.json")
            tok = tokens.add_token("integrator", ["read", "drive", "admin"])
            leases = LeaseManager(default_ttl_s=60.0)
            audit = AuditLogger(audit_dir=Path(tmp) / "audit")
            pico = MockPicoController()
            eyes = MockEyesClient()
            srv = create_server(
                host="127.0.0.1",
                port=0,
                pico=pico,
                eyes=eyes,
                tokens=tokens,
                leases=leases,
                audit=audit,
                prefix="/ghosthands",
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    r = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=data,
                        method=method,
                        headers={
                            "Authorization": f"Bearer {tok}",
                            "Content-Type": "application/json",
                        },
                    )
                    try:
                        with urllib.request.urlopen(r, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                st, data = req("GET", "/ghosthands/api/status")
                self.assertEqual(st, 200)
                self.assertTrue(data["pico"]["connected"])
                st, _ = req("POST", "/ghosthands/api/action", {"action": "click", "x": 0.5, "y": 0.5, "auto_lease": True})
                self.assertEqual(st, 200)
                st, _ = req("POST", "/ghosthands/api/action", {"action": "type", "text": "my-pw", "sensitive": True})
                self.assertEqual(st, 200)
                st, aud = req("GET", "/ghosthands/api/audit?limit=10")
                self.assertEqual(st, 200)
                self.assertNotIn("my-pw", json.dumps(aud))
                st, _ = req("POST", "/ghosthands/api/kill", {"engaged": True, "reason": "test"})
                self.assertEqual(st, 200)
                st, _ = req("POST", "/ghosthands/api/action", {"action": "move", "x": 0.2, "y": 0.2})
                self.assertEqual(st, 423)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
