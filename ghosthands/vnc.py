"""Tart target (experimental): drive a Tart macOS VM over VNC with zero host-screen interaction.

    python3 run.py --target tart --goal-file <task>

Pure Python, stdlib only (Pillow is used for JPEG frames when installed; otherwise `sips`).
Pieces:

    RFBClient       minimal RFB 3.8 client: VNC auth (DES in _des.py) or None, Raw rects,
                    DesktopSize and LastRect pseudo-rects, pointer and key events
    VNCHands        Hands over one shared RFBClient; navigate() goes over guest SSH
    VNCEyes         Eyes over the same RFBClient (opens and keeps one if none is passed)
    make_tart()     (eyes, hands) sharing one session, with endpoint refresh on connect

One connection per run: tart's experimental VNC server (_VZVNCServer) has crashed the VM under
connection churn, so eyes, hands and navigation share a single session. See docs/tart-vm.md.

Coordinates: every Hands method takes fractions of the guest framebuffer (0..1), as the other
targets do. Scroll: positive = page down (set the guest to traditional scrolling).
"""
import os, re, shutil, socket, struct, subprocess, time, zlib
from .config import Config
from ._des import vnc_password_response
from .guest_reader import open_url as guest_open_url

ENC_RAW = 0
ENC_DESKTOP_SIZE = -223
ENC_LAST_RECT = -224
ENC_QEMU_EXT_KEY = -258


class RFBError(Exception):
    pass


class VNCKeyError(ValueError):
    """A key chord the guest would not receive as written (e.g. Command on Tart)."""


def _png_chunk(typ, data):
    body = typ + data
    return (struct.pack(">I", len(data)) + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))


# ---------------------------------------------------------------- endpoint ---------------------

def read_endpoint(path=None):
    """(host, port, password) for the tart VNC server. Read from the file bin/tart-vm-up writes,
    fresh on every call (the port and password change on every tart start); GH_VNC_HOST,
    GH_VNC_PORT and GH_VNC_PASSWORD override."""
    vals = {}
    try:
        with open(path or Config.vnc_endpoint_file) as f:
            for line in f:
                m = re.match(r"\s*(?:export\s+)?(VNC_HOST|VNC_PORT|VNC_PASSWORD)\s*=\s*(.*)", line)
                if m:
                    vals[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    host = os.environ.get("GH_VNC_HOST") or vals.get("VNC_HOST", "")
    port = int(os.environ.get("GH_VNC_PORT") or vals.get("VNC_PORT") or 5900)
    password = os.environ.get("GH_VNC_PASSWORD") or vals.get("VNC_PASSWORD") or None
    return host, port, password


def open_session(host=None, port=None, password=None, endpoint_file=None, timeout=10):
    """Open ONE RFB connection to share between VNCHands, VNCEyes and navigation."""
    fh, fp, fpw = read_endpoint(endpoint_file)
    host, port = host or fh, port or fp
    password = password if password is not None else fpw
    if not host:
        raise RFBError("no VNC endpoint: run bin/tart-vm-up or set GH_VNC_HOST")
    return RFBClient(host, port, password, timeout=timeout).connect()


def _run_tart_vm_up():
    path = Config.tart_vm_up
    if not os.path.exists(path):
        raise RFBError("cannot refresh the VNC endpoint: %s not found (set GH_TART_VM_UP)" % path)
    subprocess.run([path], capture_output=True, timeout=180)


def open_session_with_refresh(attempts=3, refresh=None, endpoint_file=None):
    """open_session(), and when it fails, refresh the endpoint (bin/tart-vm-up by default) and
    try again. The tart VNC server gets a new port and password when tart restarts, so the
    endpoint is read again, password included, before each attempt."""
    refresh = refresh or _run_tart_vm_up
    last = None
    for i in range(max(1, attempts)):
        try:
            return open_session(endpoint_file=endpoint_file)
        except (RFBError, OSError) as e:
            last = e
            if i + 1 < attempts:
                print("vnc connect failed (%s); refreshing the endpoint" % e, flush=True)
                refresh()
    raise RFBError("could not open a VNC session after %d attempts: %s" % (attempts, last))


# ---------------------------------------------------------------- RFB client -------------------

class RFBClient:
    """Minimal RFB 3.8 client. Serves Apple's native 32-bit little-endian XRGB as-is."""

    def __init__(self, host, port, password=None, timeout=10):
        self.host, self.port = host, port
        self.password = password
        self.timeout = timeout
        self.sock = None
        self.width = self.height = 0
        self.name = ""

    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise RFBError("connection closed by server")
            buf += chunk
        return bytes(buf)

    def _reason(self):
        ln = struct.unpack(">I", self._recv(4))[0]
        return self._recv(ln).decode("latin1", "replace")

    def connect(self):
        self.close()
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            self._handshake()
        except BaseException:
            self.close()
            raise
        return self

    def _handshake(self):
        ver = self._recv(12)
        if not ver.startswith(b"RFB 003."):
            raise RFBError("unexpected server version %r" % ver)
        self.sock.sendall(b"RFB 003.008\n")
        ntypes = self._recv(1)[0]
        if ntypes == 0:
            raise RFBError("server refused: %s" % self._reason())
        types = list(self._recv(ntypes))
        if 2 in types and self.password:
            chosen = 2
        elif 1 in types:
            chosen = 1
        elif 2 in types:
            raise RFBError("server requires a VNC password but none is configured")
        else:
            raise RFBError("no supported security type, server offers %r" % types)
        self.sock.sendall(bytes([chosen]))
        if chosen == 2:
            self.sock.sendall(vnc_password_response(self.password, self._recv(16)))
        # RFB 3.8 sends SecurityResult for every security type, None included, and a reason
        # string after a failure.
        if struct.unpack(">I", self._recv(4))[0] != 0:
            raise RFBError("VNC authentication failed: %s" % self._reason())
        self.sock.sendall(b"\x01")  # ClientInit: shared session
        si = self._recv(24)
        self.width, self.height = struct.unpack(">HH", si[:4])
        if self.width == 0 or self.height == 0:
            raise RFBError("server reported zero-size framebuffer")
        nlen = struct.unpack(">I", si[20:24])[0]
        self.name = self._recv(nlen).decode("latin1", "replace") if nlen else ""
        # No SetPixelFormat: Apple's VNC servers drop the connection when a client sends it.
        # The pseudo-encodings are required: tart's _VZVNCServer traps (killing the VM) when
        # SetEncodings omits one it expects. This list mirrors vncdotool's working default.
        # Extended key events are never sent; offering -258 only keeps the server alive.
        enc = [ENC_RAW, ENC_DESKTOP_SIZE, ENC_LAST_RECT, ENC_QEMU_EXT_KEY]
        self.sock.sendall(struct.pack(">BBH", 2, 0, len(enc))
                          + b"".join(struct.pack(">i", e) for e in enc))

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _skip_server_message(self, mtype):
        """Read past a server message that is not a FramebufferUpdate."""
        if mtype == 1:  # SetColourMapEntries
            _, _, n = struct.unpack(">BHH", self._recv(5))
            self._recv(6 * n)
        elif mtype == 2:  # Bell
            pass
        elif mtype == 3:  # ServerCutText
            self._recv(3)
            self._recv(struct.unpack(">I", self._recv(4))[0])
        else:
            raise RFBError("unexpected server message type %d" % mtype)

    def frame_bytes(self):
        """Full-screen update; returns (width, height, BGRX bytes)."""
        self.sock.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        while True:
            mtype = self._recv(1)[0]
            if mtype == 0:
                break
            self._skip_server_message(mtype)
        self._recv(1)  # padding
        nrects = struct.unpack(">H", self._recv(2))[0]
        buf = bytearray(self.width * self.height * 4)
        for _ in range(nrects):
            x, y, w, h, enc = struct.unpack(">HHHHi", self._recv(12))
            if enc == ENC_LAST_RECT:  # no more rects in this update
                break
            if enc == ENC_DESKTOP_SIZE:  # new size, no pixel data
                self.width, self.height = w, h
                buf = bytearray(w * h * 4)
                continue
            if enc != ENC_RAW:
                raise RFBError("server sent non-Raw encoding %d" % enc)
            data = self._recv(w * h * 4)
            if x + w > self.width or y + h > self.height:
                continue  # stale rect from before a resize
            if x == 0 and w == self.width:
                buf[y * w * 4:(y + h) * w * 4] = data
            else:
                for row in range(h):
                    o = ((y + row) * self.width + x) * 4
                    buf[o:o + w * 4] = data[row * w * 4:(row + 1) * w * 4]
        return self.width, self.height, bytes(buf)

    def frame_png_bytes(self):
        """Current framebuffer as PNG bytes. Stdlib only."""
        w, h, bgrx = self.frame_bytes()
        rgb = bytearray(w * h * 3)
        rgb[0::3] = bgrx[2::4]
        rgb[1::3] = bgrx[1::4]
        rgb[2::3] = bgrx[0::4]
        stride = w * 3
        raw = bytearray(h * (stride + 1))
        for y in range(h):
            o = y * (stride + 1)
            raw[o + 1:o + 1 + stride] = rgb[y * stride:(y + 1) * stride]
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + _png_chunk(b"IEND", b""))

    def save_screenshot(self, path):
        """Save the current framebuffer as a PNG file."""
        with open(path, "wb") as f:
            f.write(self.frame_png_bytes())
        return path

    def save_jpeg(self, path, quality=82):
        """Save the current framebuffer as JPEG (the planner sends image/jpeg)."""
        try:
            from PIL import Image
        except ImportError:
            Image = None
        if Image is not None:
            w, h, data = self.frame_bytes()
            Image.frombytes("RGB", (w, h), data, "raw", "BGRX").save(path, "JPEG", quality=quality)
            return path
        if not shutil.which("sips"):
            raise RFBError("JPEG frames need Pillow (pip install pillow) or macOS sips")
        png = path + ".png"
        self.save_screenshot(png)
        try:
            r = subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality),
                                png, "--out", path], capture_output=True, text=True, timeout=30)
        finally:
            os.unlink(png)
        if r.returncode != 0:
            raise RFBError("sips could not convert the frame: %s" % r.stderr.strip()[:200])
        return path

    def pointer(self, x, y, mask):
        x = max(0, min(self.width - 1, int(x)))
        y = max(0, min(self.height - 1, int(y)))
        self.sock.sendall(struct.pack(">BBHH", 5, mask & 0xFF, x, y))

    def key(self, keysym, down=True):
        self.sock.sendall(struct.pack(">BBxxI", 4, 1 if down else 0, keysym & 0xFFFFFFFF))

    def key_tap(self, keysym):
        self.key(keysym, True); self.key(keysym, False)


# ---------------------------------------------------------------- hands ------------------------

KS_SHIFT = 0xFFE1
KS_CTRL = 0xFFE3
KS_META = 0xFFE7   # Command under macOS Screen Sharing; Option under tart's VNC server
KS_ALT = 0xFFE9
_KS_NAMES = {
    "return": 0xFF0D, "enter": 0xFF0D, "tab": 0xFF09, "escape": 0xFF1B, "esc": 0xFF1B,
    "backspace": 0xFF08, "delete": 0xFF08, "fwd-delete": 0xFFFF, "space": 0x20,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "arrow-up": 0xFF52, "arrow-down": 0xFF54, "arrow-left": 0xFF51, "arrow-right": 0xFF53,
    "home": 0xFF50, "end": 0xFF57, "pageup": 0xFF55, "pagedown": 0xFF56,
    "pgup": 0xFF55, "pgdn": 0xFF56,
}
_CMD_NAMES = {"cmd", "command", "meta"}
_KS_MODS = {"shift": KS_SHIFT, "alt": KS_ALT, "option": KS_ALT, "ctrl": KS_CTRL, "control": KS_CTRL}
# characters typed with Shift -> the unshifted key they live on (US layout)
_SHIFTED = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
            "*": "8", "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]",
            "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/", "~": "`"}


def _parse_keysym(v):
    if v in (None, ""):
        return None
    return int(str(v), 0)


class VNCHands:
    """Hands over RFB, sharing the run's one session. Same fractional-coordinate contract as the
    other targets. Command chords raise VNCKeyError unless a Command keysym is configured
    (GH_VNC_CMD_KEYSYM), because tart's VNC server delivers Meta_L as Option, which would type a
    stray character instead (cmd+a -> "å")."""

    def __init__(self, rfb=None, cmd_keysym=None):
        self._owns_rfb = rfb is None
        self._rfb = rfb if rfb is not None else open_session_with_refresh()
        self.cmd_keysym = (cmd_keysym if cmd_keysym is not None
                           else _parse_keysym(Config.vnc_cmd_keysym))
        # The agent reads this: no Command key, so select-all is a triple click.
        self.no_cmd_modifiers = self.cmd_keysym is None
        self._pos = (0.5, 0.5)

    def close(self):
        if self._owns_rfb:
            self._rfb.close()

    @property
    def dims(self):
        return self._rfb.width, self._rfb.height

    def _xy(self):
        w, h = self.dims
        return (min(1.0, max(0.0, self._pos[0])) * (w - 1),
                min(1.0, max(0.0, self._pos[1])) * (h - 1))

    def move(self, x01, y01):
        self._pos = (float(x01), float(y01))
        self._rfb.pointer(*self._xy(), 0)
        return "ok"

    def click(self, button="left"):
        x, y = self._xy()
        mask = 4 if button == "right" else 1
        self._rfb.pointer(x, y, mask); time.sleep(0.07)
        self._rfb.pointer(x, y, 0)
        return "ok"

    def double_click(self):
        self.click(); time.sleep(0.09); self.click()
        return "ok"

    def _type_char(self, ch):
        if ch == "\n":
            self._rfb.key_tap(_KS_NAMES["return"]); return
        if ch == "\t":
            self._rfb.key_tap(_KS_NAMES["tab"]); return
        base, shift = ch, False
        if "A" <= ch <= "Z":
            base, shift = ch.lower(), True
        elif ch in _SHIFTED:
            base, shift = _SHIFTED[ch], True
        if not 0x20 <= ord(base) <= 0x7E:
            return  # outside printable ASCII: skip rather than mistype
        if shift:
            self._rfb.key(KS_SHIFT, True)
        self._rfb.key_tap(ord(base))
        if shift:
            self._rfb.key(KS_SHIFT, False)

    def type(self, text):
        for ch in text:
            self._type_char(ch)
            time.sleep(0.008)
        time.sleep(0.15)
        return "ok"

    def key(self, keys):
        """'return', 'shift+tab', 'cmd+l' ... (the CliclickHands grammar; a list works too)."""
        if isinstance(keys, (list, tuple)):
            keys = "+".join(keys)
        parts = [p.strip().lower() for p in str(keys).replace(",", "+").split("+") if p.strip()]
        mods = []
        for p in parts[:-1] if len(parts) > 1 else []:
            if p in _CMD_NAMES:
                if self.cmd_keysym is None:
                    raise VNCKeyError("Command chords do not reach a Tart guest over VNC (%r); "
                                      "use a click, or set GH_VNC_CMD_KEYSYM" % keys)
                mods.append(self.cmd_keysym)
            elif p in _KS_MODS:
                mods.append(_KS_MODS[p])
            else:
                raise VNCKeyError("unknown modifier %r in %r" % (p, keys))
        if not parts:
            return "ok"
        name = parts[-1]
        keysym = _KS_NAMES.get(name, ord(name) if len(name) == 1 else None)
        if keysym is None:
            raise VNCKeyError("unknown key %r" % name)
        for m in mods:
            self._rfb.key(m, True)
        if mods:
            time.sleep(0.03)
        self._rfb.key_tap(keysym)
        for m in reversed(mods):
            self._rfb.key(m, False)
        return "ok"

    def scroll(self, amount):
        # notches; positive = page DOWN (matches PicoHands/cliclick)
        amt = int(amount.get("amount", 0) if isinstance(amount, dict) else amount)
        n = min(abs(amt), 30)
        x, y = self._xy()
        btn = (1 << 3) if amt < 0 else (1 << 4)
        for _ in range(n):
            self._rfb.pointer(x, y, btn); time.sleep(0.025)
            self._rfb.pointer(x, y, 0); time.sleep(0.025)
        return "ok"

    def scroll_smooth(self, amount, steps_per_notch=None):
        return self.scroll(amount)

    def navigate(self, url):
        """Open `url` in the guest's Safari over guest SSH (`open -a Safari URL`). Typing into
        Spotlight and the address bar needs Command chords, which tart's VNC server drops."""
        guest_open_url(url)
        return "ok"

    def ping(self):
        return "vnc %dx%d %s" % (self._rfb.width, self._rfb.height, self._rfb.name)


# ---------------------------------------------------------------- eyes -------------------------

class VNCEyes:
    """Eyes over RFB: capture() saves the guest framebuffer as JPEG (the screenfeed Eyes
    contract). Pass the run's shared session as rfb=; without one, the eyes open a single
    session on first use and keep it until close()."""

    def __init__(self, host=None, port=None, password=None, frame=None, rfb=None):
        self._rfb = rfb
        self._owns_rfb = rfb is None
        self._endpoint = (host, port, password)
        self.frame = frame or Config.frame
        self._dims = None

    def _session(self):
        if self._rfb is None:
            host, port, password = self._endpoint
            self._rfb = open_session(host, port, password)
        return self._rfb

    def capture(self, timeout=20.0):
        rfb = self._session()
        rfb.save_jpeg(self.frame)
        self._dims = (rfb.width, rfb.height)
        return self.frame

    def dims(self, path=None):
        if self._dims is None:
            rfb = self._session()
            self._dims = (rfb.width, rfb.height)
        return self._dims

    def close(self):
        if self._owns_rfb and self._rfb is not None:
            self._rfb.close()
            self._rfb = None


def make_tart():
    """(eyes, hands) for --target tart, sharing one RFB session. hands.close() ends it."""
    rfb = open_session_with_refresh()
    hands = VNCHands(rfb=rfb)
    hands._owns_rfb = True
    return VNCEyes(rfb=rfb), hands
