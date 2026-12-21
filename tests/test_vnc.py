"""Offline tests for the Tart VNC target: DES, the RFB client against a fake server, VNC hands and
eyes, endpoint refresh, and navigation over guest SSH. No VM, no network beyond 127.0.0.1."""
import os
import shlex
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("OPENROUTER_API_KEY", "test")

from ghosthands import _des  # noqa: E402
from ghosthands import vnc  # noqa: E402
from ghosthands import guest_reader  # noqa: E402
from ghosthands.agent import Agent  # noqa: E402
from ghosthands.vnc import RFBClient, RFBError, VNCEyes, VNCHands  # noqa: E402


def raw_rect(x, y, w, h, bgrx=b"\x10\x20\x30\x00"):
    return struct.pack(">HHHHi", x, y, w, h, 0) + bgrx * (w * h)


def update(rects, nrects=None):
    n = len(rects) if nrects is None else nrects
    return struct.pack(">BxH", 0, n) + b"".join(rects)


class FakeRFBServer:
    """A scripted RFB 3.8 server on 127.0.0.1. Records every client message it reads."""

    def __init__(self, password="secret12", sec_types=(2,), width=4, height=3, name=b"fake-vm",
                 updates=None, drop_on_set_pixel_format=True):
        self.password = password
        self.sec_types = list(sec_types)
        self.width, self.height, self.name = width, height, name
        self.updates = list(updates or [])
        self.drop_on_set_pixel_format = drop_on_set_pixel_format
        self.events = []
        self.connections = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass

    def wait_for(self, pred, timeout=2.0):
        end = time.time() + timeout
        while time.time() < end:
            if pred(self.events):
                return True
            time.sleep(0.01)
        return False

    def _serve(self):
        while not self._stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    @staticmethod
    def _recv(c, n):
        buf = b""
        while len(buf) < n:
            chunk = c.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def _client(self, c):
        try:
            c.sendall(b"RFB 003.008\n")
            self.events.append(("version", self._recv(c, 12)))
            c.sendall(bytes([len(self.sec_types)]) + bytes(self.sec_types))
            chosen = self._recv(c, 1)[0]
            self.events.append(("security", chosen))
            if chosen == 2:
                challenge = bytes(range(16))
                c.sendall(challenge)
                resp = self._recv(c, 16)
                if resp != _des.vnc_password_response(self.password, challenge):
                    reason = b"Authentication failed"
                    c.sendall(struct.pack(">II", 1, len(reason)) + reason)
                    return
            c.sendall(struct.pack(">I", 0))  # SecurityResult: RFB 3.8 sends it for None too
            self.events.append(("client_init", self._recv(c, 1)[0]))
            pf = struct.pack(">BBBBHHHBBBxxx", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
            c.sendall(struct.pack(">HH", self.width, self.height) + pf
                      + struct.pack(">I", len(self.name)) + self.name)
            while True:
                t = self._recv(c, 1)[0]
                if t == 0:
                    self._recv(c, 19)
                    self.events.append(("set_pixel_format",))
                    if self.drop_on_set_pixel_format:
                        return
                elif t == 2:
                    _, n = struct.unpack(">BH", self._recv(c, 3))
                    encs = list(struct.unpack(">%di" % n, self._recv(c, 4 * n)))
                    self.events.append(("set_encodings", encs))
                elif t == 3:
                    inc, x, y, w, h = struct.unpack(">BHHHH", self._recv(c, 9))
                    self.events.append(("update_request", inc, x, y, w, h))
                    if self.updates:
                        c.sendall(self.updates.pop(0))
                    else:
                        c.sendall(update([raw_rect(0, 0, self.width, self.height)]))
                elif t == 4:
                    down, key = struct.unpack(">BxxI", self._recv(c, 7))
                    self.events.append(("key", down, key))
                elif t == 5:
                    mask, x, y = struct.unpack(">BHH", self._recv(c, 5))
                    self.events.append(("pointer", mask, x, y))
                else:
                    self.events.append(("unknown", t))
                    return
        except (EOFError, OSError):
            pass
        finally:
            c.close()


class ServerCase(unittest.TestCase):
    server_kwargs = {}

    def setUp(self):
        self.server = FakeRFBServer(**self.server_kwargs)
        self.addCleanup(self.server.close)

    def client(self, password="secret12"):
        rfb = RFBClient("127.0.0.1", self.server.port, password, timeout=2).connect()
        self.addCleanup(rfb.close)
        return rfb


class TestDES(unittest.TestCase):
    def test_fips_46_vector(self):
        key = bytes.fromhex("133457799BBCDFF1")
        self.assertEqual(_des.encrypt_block(key, bytes.fromhex("0123456789ABCDEF")).hex(),
                         "85e813540f0ab405")

    def test_vnc_password_response_vectors(self):
        # Reference values from an independent DES (cryptography's TripleDES with K1=K2=K3)
        # over the bit-mirrored password key.
        self.assertEqual(_des.vnc_password_response("secret12", bytes(range(16))).hex(),
                         "adcd997f8e16fee575e973f93c2b62b4")
        self.assertEqual(_des.vnc_password_response(
            "ab", bytes.fromhex("00112233445566778899aabbccddeeff")).hex(),
            "0cfd685c305ae51e45fd92f615454860")

    def test_password_is_truncated_to_eight_bytes(self):
        chal = bytes(range(16))
        self.assertEqual(_des.vnc_password_response("secret12-and-more", chal),
                         _des.vnc_password_response("secret12", chal))


class TestHandshake(ServerCase):
    def test_vnc_auth_reaches_server_init(self):
        rfb = self.client()
        self.assertEqual((rfb.width, rfb.height, rfb.name), (4, 3, "fake-vm"))
        self.assertTrue(self.server.wait_for(lambda ev: any(e[0] == "set_encodings" for e in ev)))
        self.assertIn(("security", 2), self.server.events)
        self.assertIn(("client_init", 1), self.server.events)  # shared session

    def test_offers_the_pseudo_encodings_tart_needs_and_no_pixel_format(self):
        self.client()
        self.assertTrue(self.server.wait_for(lambda ev: any(e[0] == "set_encodings" for e in ev)))
        encs = [e[1] for e in self.server.events if e[0] == "set_encodings"][0]
        for needed in (0, -223, -224, -258):
            self.assertIn(needed, encs)
        self.assertNotIn(("set_pixel_format",), self.server.events)

    def test_wrong_password_raises_with_server_reason(self):
        with self.assertRaises(RFBError) as e:
            self.client(password="nope")
        self.assertIn("Authentication failed", str(e.exception))

    def test_password_required_but_missing(self):
        with self.assertRaises(RFBError) as e:
            self.client(password=None)
        self.assertIn("password", str(e.exception))


class TestNoAuthHandshake(ServerCase):
    server_kwargs = {"sec_types": (1,)}

    def test_reads_security_result_for_none_auth(self):
        rfb = self.client(password=None)
        self.assertEqual((rfb.width, rfb.height, rfb.name), (4, 3, "fake-vm"))


class TestRefusedConnection(unittest.TestCase):
    def test_zero_security_types_reports_reason(self):
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        self.addCleanup(srv.close)

        def serve():
            c, _ = srv.accept()
            c.sendall(b"RFB 003.008\n"); c.recv(12)
            reason = b"Too many security failures"
            c.sendall(b"\x00" + struct.pack(">I", len(reason)) + reason)
            time.sleep(0.2); c.close()
        threading.Thread(target=serve, daemon=True).start()
        with self.assertRaises(RFBError) as e:
            RFBClient("127.0.0.1", srv.getsockname()[1], "x", timeout=2).connect()
        self.assertIn("Too many security failures", str(e.exception))


class TestFramebuffer(ServerCase):
    def test_full_raw_frame(self):
        w, h, data = self.client().frame_bytes()
        self.assertEqual((w, h, len(data)), (4, 3, 48))
        self.assertEqual(data[:4], b"\x10\x20\x30\x00")

    def test_last_rect_ends_the_update(self):
        # LastRect servers send nrects = 0xFFFF and end the list with a -224 pseudo-rect.
        self.server.updates = [update([raw_rect(0, 0, 4, 3, b"\x01\x02\x03\x00"),
                                       struct.pack(">HHHHi", 0, 0, 0, 0, -224)], nrects=0xFFFF)]
        w, h, data = self.client().frame_bytes()
        self.assertEqual(data[:4], b"\x01\x02\x03\x00")
        self.assertEqual(data[-4:], b"\x01\x02\x03\x00")

    def test_partial_rect_lands_at_its_offset(self):
        self.server.updates = [update([raw_rect(0, 0, 4, 3, b"\x00\x00\x00\x00"),
                                       raw_rect(1, 2, 2, 1, b"\xff\xff\xff\x00")])]
        _, _, data = self.client().frame_bytes()
        px = [data[i:i + 4] for i in range(0, len(data), 4)]
        self.assertEqual(px[2 * 4 + 1], b"\xff\xff\xff\x00")
        self.assertEqual(px[2 * 4 + 2], b"\xff\xff\xff\x00")
        self.assertEqual(px[2 * 4 + 0], b"\x00\x00\x00\x00")
        self.assertEqual(px[2 * 4 + 3], b"\x00\x00\x00\x00")

    def test_desktop_size_resizes_the_buffer(self):
        self.server.updates = [update([struct.pack(">HHHHi", 0, 0, 2, 2, -223),
                                       raw_rect(0, 0, 2, 2)])]
        w, h, data = self.client().frame_bytes()
        self.assertEqual((w, h, len(data)), (2, 2, 16))

    def test_bell_and_cut_text_before_the_update_are_skipped(self):
        cut = b"hello"
        self.server.updates = [b"\x02" + struct.pack(">BxxxI", 3, len(cut)) + cut
                               + update([raw_rect(0, 0, 4, 3)])]
        w, h, data = self.client().frame_bytes()
        self.assertEqual((w, h), (4, 3))

    def test_png_is_valid(self):
        png = self.client().frame_png_bytes()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b"IEND", png)


class TestHands(ServerCase):
    server_kwargs = {"width": 101, "height": 51}

    def hands(self, **kw):
        return VNCHands(rfb=self.client(), **kw)

    def pointer_events(self):
        return [e[1:] for e in self.server.events if e[0] == "pointer"]

    def key_events(self):
        return [e[1:] for e in self.server.events if e[0] == "key"]

    def test_move_and_click_map_fractions_to_pixels(self):
        h = self.hands()
        h.move(0.5, 1.0); h.click()
        self.assertTrue(self.server.wait_for(lambda ev: sum(e[0] == "pointer" for e in ev) >= 3))
        self.assertEqual(self.pointer_events(), [(0, 50, 50), (1, 50, 50), (0, 50, 50)])

    def test_double_click_sends_two_presses(self):
        h = self.hands()
        h.move(0.0, 0.0); h.double_click()
        self.assertTrue(self.server.wait_for(lambda ev: sum(e[0] == "pointer" for e in ev) >= 5))
        self.assertEqual([m for m, _, _ in self.pointer_events()], [0, 1, 0, 1, 0])

    def test_type_holds_shift_for_capitals_and_symbols(self):
        h = self.hands()
        h.type("Hi!")
        self.assertTrue(self.server.wait_for(lambda ev: sum(e[0] == "key" for e in ev) >= 8))
        shift = vnc.KS_SHIFT
        self.assertEqual(self.key_events(), [
            (1, shift), (1, ord("h")), (0, ord("h")), (0, shift),
            (1, ord("i")), (0, ord("i")),
            (1, shift), (1, ord("1")), (0, ord("1")), (0, shift)])

    def test_scroll_positive_is_page_down(self):
        h = self.hands()
        h.move(0.5, 0.5); h.scroll(2); h.scroll(-1)
        self.assertTrue(self.server.wait_for(lambda ev: sum(e[0] == "pointer" for e in ev) >= 7))
        masks = [m for m, _, _ in self.pointer_events()][1:]
        self.assertEqual(masks, [16, 0, 16, 0, 8, 0])

    def test_command_chord_fails_loudly_without_a_command_keysym(self):
        h = self.hands()
        with self.assertRaises(vnc.VNCKeyError) as e:
            h.key("cmd+a")
        self.assertIn("Command", str(e.exception))
        time.sleep(0.05)
        self.assertEqual(self.key_events(), [])  # nothing half-typed into the guest

    def test_command_chord_uses_the_configured_keysym(self):
        h = self.hands(cmd_keysym=0xFFEB)
        self.assertFalse(h.no_cmd_modifiers)
        h.key("cmd+a")
        self.assertTrue(self.server.wait_for(lambda ev: sum(e[0] == "key" for e in ev) >= 4))
        self.assertEqual(self.key_events(), [(1, 0xFFEB), (1, ord("a")), (0, ord("a")), (0, 0xFFEB)])

    def test_plain_keys_and_shift_chords(self):
        h = self.hands()
        h.key("return"); h.key("shift+tab")
        self.assertTrue(self.server.wait_for(lambda ev: sum(e[0] == "key" for e in ev) >= 6))
        self.assertEqual(self.key_events(), [(1, 0xFF0D), (0, 0xFF0D),
                                             (1, vnc.KS_SHIFT), (1, 0xFF09), (0, 0xFF09),
                                             (0, vnc.KS_SHIFT)])


class TestEyes(ServerCase):
    def test_capture_reuses_one_connection(self):
        d = tempfile.mkdtemp()
        eyes = VNCEyes("127.0.0.1", self.server.port, password="secret12",
                       frame=os.path.join(d, "f.jpg"))
        self.addCleanup(eyes.close)
        for _ in range(3):
            path = eyes.capture()
        self.assertEqual(open(path, "rb").read(3), b"\xff\xd8\xff")
        self.assertEqual(eyes.dims(path), (4, 3))
        self.assertEqual(self.server.connections, 1)

    def test_shared_session_is_not_closed_by_eyes(self):
        rfb = self.client()
        eyes = VNCEyes(rfb=rfb, frame=os.path.join(tempfile.mkdtemp(), "f.jpg"))
        eyes.capture(); eyes.close()
        self.assertIsNotNone(rfb.sock)


class TestEndpoint(unittest.TestCase):
    def setUp(self):
        for k in ("GH_VNC_HOST", "GH_VNC_PORT", "GH_VNC_PASSWORD"):
            self.addCleanup(os.environ.pop, k, None)
            os.environ.pop(k, None)
        self.path = os.path.join(tempfile.mkdtemp(), "tart-vnc-current.env")

    def write(self, port, pw):
        with open(self.path, "w") as f:
            f.write("# Generated by bin/tart-vm-up. Do not commit.\n# TART_PID=1\n"
                    "VNC_HOST=127.0.0.1\nVNC_PORT=%d\nVNC_PASSWORD=%s\n" % (port, pw))

    def test_reads_the_file_each_call_and_env_overrides(self):
        self.write(5901, "aaa")
        self.assertEqual(vnc.read_endpoint(self.path), ("127.0.0.1", 5901, "aaa"))
        self.write(5902, "bbb")
        self.assertEqual(vnc.read_endpoint(self.path), ("127.0.0.1", 5902, "bbb"))
        os.environ["GH_VNC_PORT"] = "6000"
        self.assertEqual(vnc.read_endpoint(self.path), ("127.0.0.1", 6000, "bbb"))

    def test_refresh_picks_up_the_new_port_and_password(self):
        server = FakeRFBServer(password="fresh-pw")
        self.addCleanup(server.close)
        dead = socket.socket(); dead.bind(("127.0.0.1", 0)); dead_port = dead.getsockname()[1]
        dead.close()
        self.write(dead_port, "stale-pw")
        calls = []

        def refresh():
            calls.append(1)
            self.write(server.port, "fresh-pw")
        rfb = vnc.open_session_with_refresh(attempts=3, refresh=refresh, endpoint_file=self.path)
        self.addCleanup(rfb.close)
        self.assertEqual(len(calls), 1)
        self.assertEqual((rfb.port, rfb.width), (server.port, 4))

    def test_gives_up_after_the_last_attempt(self):
        dead = socket.socket(); dead.bind(("127.0.0.1", 0)); port = dead.getsockname()[1]
        dead.close()
        self.write(port, "x")
        calls = []
        with self.assertRaises(RFBError):
            vnc.open_session_with_refresh(attempts=2, refresh=lambda: calls.append(1),
                                          endpoint_file=self.path)
        self.assertEqual(len(calls), 1)  # refresh between attempts, not after the last


class TestGuestNavigate(unittest.TestCase):
    def test_opens_the_url_in_guest_safari_over_ssh_with_quoting(self):
        url = "https://shop.test/a b?c=1&d=$(whoami)'"
        with mock.patch.object(guest_reader.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            guest_reader.open_url(url)
        argv = run.call_args[0][0]
        self.assertEqual(argv[0], "ssh")
        remote = argv[argv.index(guest_reader._guest()) + 1:]
        self.assertEqual(shlex.split(" ".join(remote)), ["open", "-a", "Safari", url])

    def test_ssh_failure_raises(self):
        with mock.patch.object(guest_reader.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=255, stdout="", stderr="no route to host")
            with self.assertRaises(guest_reader.SafariReaderError) as e:
                guest_reader.open_url("https://x.test")
        self.assertIn("no route to host", str(e.exception))

    def test_hands_navigate_goes_over_ssh_not_keys(self):
        server = FakeRFBServer()
        self.addCleanup(server.close)
        rfb = RFBClient("127.0.0.1", server.port, "secret12", timeout=2).connect()
        self.addCleanup(rfb.close)
        h = VNCHands(rfb=rfb)
        with mock.patch.object(vnc, "guest_open_url") as op:
            h.navigate("https://x.test")
        op.assert_called_once_with("https://x.test")
        time.sleep(0.05)
        self.assertFalse(any(e[0] == "key" for e in server.events))


class RecordingHands:
    no_cmd_modifiers = True

    def __init__(self):
        self.calls = []

    def move(self, x, y): self.calls.append(("move",))
    def click(self, button="left"): self.calls.append(("click",))
    def key(self, k): self.calls.append(("key", k))
    def type(self, t): self.calls.append(("type", t))


class TestAgentWiring(unittest.TestCase):
    def test_select_all_without_command_triple_clicks(self):
        h = RecordingHands()
        a = Agent(planner=None, grounder=None, hands=h, eyes=object(), run_dir=tempfile.mkdtemp())
        a._execute({"action": "type", "point": [0.5, 0.5], "select_all": True, "text": "hi"},
                   (100, 100), None)
        self.assertEqual(h.calls, [("move",), ("click",), ("click",), ("click",), ("type", "hi")])

    def test_make_tart_shares_one_session_and_navigates_through_hands(self):
        server = FakeRFBServer()
        self.addCleanup(server.close)
        rfb = RFBClient("127.0.0.1", server.port, "secret12", timeout=2).connect()
        with mock.patch.object(vnc, "open_session_with_refresh", return_value=rfb):
            eyes, hands = vnc.make_tart()
        self.assertIs(eyes._rfb, hands._rfb)
        a = Agent(planner=None, grounder=None, hands=hands, eyes=eyes, run_dir=tempfile.mkdtemp())
        self.assertEqual(a.navigate_fn, hands.navigate)
        hands.close()
        self.assertIsNone(rfb.sock)
        self.assertEqual(server.connections, 1)


if __name__ == "__main__":
    unittest.main()
