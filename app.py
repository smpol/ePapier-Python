import base64
import glob
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event, Lock, Thread

import numpy as np
import psutil
import requests
import urllib3
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from PIL import Image
from waitress import serve

from lib.waveshare_epd import epd7in5_V2

# Disable SSL warnings for localhost self-signed HTTPS
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Load environment variables
load_dotenv()

# Logging configuration (concise INFO logs to avoid SD card wear)
LOG_LEVEL = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
log_file_handler = logging.handlers.RotatingFileHandler(
    "app.log", maxBytes=5 * 1024 * 1024, backupCount=3
)
log_file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[log_file_handler, logging.StreamHandler(sys.stdout)],
)

# Configuration (tunable via environment variables)
SCREEN_BASE_URL = os.getenv("SCREEN_BASE_URL", "https://localhost/screen")
CHECK_INTERVAL_SECONDS = float(os.getenv("CHECK_INTERVAL_SECONDS", "2.0"))
FAST_COUNTDOWN_INTERVAL_SECONDS = float(os.getenv("FAST_COUNTDOWN_INTERVAL_SECONDS", "10.0"))
FULL_UPDATE_INTERVAL_SECONDS = float(os.getenv("FULL_UPDATE_INTERVAL_SECONDS", str(60 * 60)))
SECOND_SCREEN_INTERVAL_SECONDS = float(os.getenv("SECOND_SCREEN_INTERVAL_SECONDS", "300"))
MAX_PARTIAL_BEFORE_FULL = int(os.getenv("MAX_PARTIAL_BEFORE_FULL", "30"))
FULL_REFRESH_DIFF_THRESHOLD = float(os.getenv("FULL_REFRESH_DIFF_THRESHOLD", "0.35"))
SCREEN_CAPTURE_FORMAT = os.getenv("SCREEN_CAPTURE_FORMAT", "png").lower()
SCREEN_JPEG_QUALITY = int(os.getenv("SCREEN_JPEG_QUALITY", "95"))
BROWSER_MAX_RENDERS = int(os.getenv("BROWSER_MAX_RENDERS", "500"))
BROWSER_MAX_AGE_SECONDS = float(os.getenv("BROWSER_MAX_AGE_SECONDS", str(6 * 3600)))
BROWSER_MAX_RSS_MB = float(os.getenv("BROWSER_MAX_RSS_MB", "300"))
CDP_TIMEOUT_SECONDS = float(os.getenv("CDP_TIMEOUT_SECONDS", "15.0"))
HTTP_PORT = int(os.getenv("EPAPIER_HTTP_PORT", "5002"))

# Cloudflare API credentials
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
CLOUDFLARE_ZONE_ID = os.getenv("CLOUDFLARE_ZONE_ID")
CLOUDFLARE_RECORD_ID = os.getenv("CLOUDFLARE_RECORD_ID")
CLOUDFLARE_DOMAIN = os.getenv("CLOUDFLARE_DOMAIN")

# Precomputed 8-bit popcount lookup table for sub-millisecond pixel diff calculation
_POPCOUNT_LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
_SHORT_COUNTDOWN_RE = re.compile(rb'js-countdown[^>]*>[^<]*\bs\b')

app = Flask(__name__)
shutdown_event = Event()
wake_event = Event()
update_lock = Lock()
epd_lock = Lock()
sync_wait_lock = Lock()

# Dedicated HTTP sessions (keep-alive connection pooling)
local_session = requests.Session()
local_session.verify = False
local_adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4)
local_session.mount("https://", local_adapter)
local_session.mount("http://", local_adapter)

cf_session = requests.Session()
if CLOUDFLARE_API_TOKEN:
    cf_session.headers.update(
        {
            "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
            "Content-Type": "application/json",
        }
    )

# Single-worker pool for overlapping EPD wake with browser rendering
epd_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="epd-wake")

# Cached local IP
_ip_cache_lock = Lock()
_cached_local_ip = "127.0.0.1"
_cached_local_ip_ts = 0.0

# Runtime state & metrics
_state_lock = Lock()
pending_refresh_mode = None  # "fast" | "full" | None
refresh_generation = 0
sync_completion_events = []

start_monotonic = time.monotonic()
metrics = {
    "refreshes_total": 0,
    "refreshes_partial": 0,
    "refreshes_fast": 0,
    "refreshes_full": 0,
    "polls_total": 0,
    "polls_skipped_html": 0,
    "polls_skipped_pixels": 0,
    "errors_total": 0,
    "browser_launches": 0,
    "browser_recycles": 0,
    "last_mode": None,
    "last_fetch_ms": 0.0,
    "last_render_ms": 0.0,
    "last_conv_ms": 0.0,
    "last_epd_ms": 0.0,
    "last_total_ms": 0.0,
    "last_changed_pct": 0.0,
    "last_update_ts": None,
}


def find_chromium_binary():
    """Find the fastest available headless Chromium binary (preferring Playwright headless_shell)."""
    env_bin = os.getenv("CHROME_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    patterns = [
        "/root/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux/headless_shell",
        os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux/headless_shell"),
        "/home/*/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux/headless_shell",
        "/root/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux/chrome"),
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern), reverse=True)
        for path in matches:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path

    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return found

    raise FileNotFoundError("No Chromium / headless_shell binary found")


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CDPWebSocket:
    """Minimal, zero-dependency stdlib WebSocket client for localhost Chrome DevTools Protocol."""

    def __init__(self, ws_url, timeout=15.0):
        rest = ws_url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port_s = hostport.split(":")
        self.timeout = timeout
        self.sock = socket.create_connection((host, int(port_s)), timeout=timeout)
        try:
            self.sock.settimeout(timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET /{path} HTTP/1.1\r\n"
                f"Host: {hostport}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self.sock.sendall(handshake.encode("ascii"))

            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ConnectionError("CDP WebSocket closed during handshake")
                buf += chunk
            header, rest_buf = buf.split(b"\r\n\r\n", 1)
            if b"101" not in header.split(b"\r\n", 1)[0]:
                raise ConnectionError(f"CDP WebSocket handshake failed: {header[:120]!r}")
            self._buf = bytearray(rest_buf)
            self._msg_id = 0
        except Exception:
            try:
                self.sock.close()
            except Exception:
                pass
            raise

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        ln = len(payload)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        if ln:
            # Fast XOR masking via numpy when payload is large, pure bytes for small frames
            if ln >= 256:
                arr = np.frombuffer(payload, dtype=np.uint8)
                m = np.frombuffer(mask, dtype=np.uint8)
                masked = (arr ^ m[np.arange(ln) & 3]).tobytes()
            else:
                masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        else:
            masked = b""
        self.sock.sendall(bytes(header) + mask + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_json(self, timeout=None):
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            chunks = []
            while True:
                b1, b2 = self._recv_exact(2)
                fin = (b1 & 0x80) != 0
                opcode = b1 & 0x0F
                masked = (b2 & 0x80) != 0
                ln = b2 & 0x7F
                if ln == 126:
                    ln = struct.unpack("!H", self._recv_exact(2))[0]
                elif ln == 127:
                    ln = struct.unpack("!Q", self._recv_exact(8))[0]
                mask_key = self._recv_exact(4) if masked else None
                payload = self._recv_exact(ln)
                if mask_key:
                    payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                if opcode == 0x8:  # close
                    raise EOFError("CDP WebSocket received close frame")
                if opcode == 0x9:  # ping -> pong
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue

                chunks.append(payload)
                if fin:
                    return json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        finally:
            if timeout is not None:
                self.sock.settimeout(self.timeout)

    def drain_events(self):
        """Discard any pending buffered/queued CDP events without blocking."""
        self.sock.setblocking(False)
        try:
            while True:
                try:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        break
                    self._buf.extend(chunk)
                except BlockingIOError:
                    break
        finally:
            self.sock.setblocking(True)
            self.sock.settimeout(self.timeout)

        # Parse & discard complete frames already in _buf
        while len(self._buf) >= 2:
            b1, b2 = self._buf[0], self._buf[1]
            ln = b2 & 0x7F
            hdr = 2
            if ln == 126:
                if len(self._buf) < 4:
                    break
                ln = struct.unpack("!H", self._buf[2:4])[0]
                hdr = 4
            elif ln == 127:
                if len(self._buf) < 10:
                    break
                ln = struct.unpack("!Q", self._buf[2:10])[0]
                hdr = 10
            if b2 & 0x80:
                hdr += 4
            if len(self._buf) < hdr + ln:
                break
            del self._buf[: hdr + ln]

    def call(self, method, params=None, watch_event=None, timeout=None):
        """Send a CDP command and wait for its matching response, optionally tracking an event."""
        self._msg_id += 1
        mid = self._msg_id
        self.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.monotonic() + (timeout or self.timeout)
        saw_event = False
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP call {method} timed out")
            msg = self.recv_json(timeout=rem)
            if watch_event and msg.get("method") == watch_event:
                saw_event = True
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {}), saw_event

    def wait_for_event(self, event_name, timeout=None):
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP event {event_name} timed out")
            msg = self.recv_json(timeout=rem)
            if msg.get("method") == event_name:
                return msg.get("params", {})

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


_WAIT_READY_JS = """
(async () => {
    if (document.fonts && document.fonts.ready) {
        await Promise.race([document.fonts.ready, new Promise(r => setTimeout(r, 1500))]);
    }
    const pendingImgs = Array.from(document.images || []).filter(i => !i.complete);
    if (pendingImgs.length > 0) {
        await Promise.race([
            Promise.all(pendingImgs.map(i => new Promise(r => { i.onload = r; i.onerror = r; }))),
            new Promise(r => setTimeout(r, 2500))
        ]);
    }
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
})()
"""

_STOP_TIMERS_JS = """
(() => {
    const maxId = setTimeout(() => {}, 0);
    const start = Math.max(1, maxId - 200);
    for (let i = start; i <= maxId; i++) {
        clearTimeout(i);
        clearInterval(i);
    }
})()
"""


class DirectCDPRenderer:
    """
    Lightweight persistent headless Chromium renderer controlled directly via CDP.
    Eliminates Node.js Playwright driver (~110 MB RAM), launches in ~300 ms,
    and runs in stable multi-process mode (eliminating --single-process deadlocks).
    """

    def __init__(self, width=800, height=480, capture_format="png", jpeg_quality=95):
        self.width = width
        self.height = height
        self.capture_format = capture_format if capture_format in ("png", "jpeg") else "png"
        self.jpeg_quality = jpeg_quality
        self.binary = find_chromium_binary()
        self._lock = Lock()
        self._proc = None
        self._ws = None
        self._profile_dir = None
        self._port = None
        self._render_count = 0
        self._started_at = 0.0

    def _is_alive(self):
        return self._proc is not None and self._proc.poll() is None and self._ws is not None

    def _get_tree_rss_mb(self):
        if self._proc is None or self._proc.poll() is not None:
            return 0.0
        try:
            root = psutil.Process(self._proc.pid)
            procs = [root] + root.children(recursive=True)
            total_bytes = 0
            for p in procs:
                try:
                    mi = p.memory_full_info()
                    total_bytes += getattr(mi, "pss", mi.rss)
                except Exception:
                    try:
                        total_bytes += p.memory_info().rss
                    except Exception:
                        pass
            return total_bytes / (1024 * 1024)
        except Exception:
            return 0.0

    def _get_tree_fds(self):
        if self._proc is None or self._proc.poll() is not None:
            return 0
        try:
            root = psutil.Process(self._proc.pid)
            procs = [root] + root.children(recursive=True)
            total = 0
            for p in procs:
                try:
                    total += p.num_fds()
                except Exception:
                    pass
            return total
        except Exception:
            return 0

    def _needs_recycle(self):
        if not self._is_alive():
            return True
        if self._render_count >= BROWSER_MAX_RENDERS:
            logging.info("Recycling browser after %d renders", self._render_count)
            return True
        if (time.monotonic() - self._started_at) >= BROWSER_MAX_AGE_SECONDS:
            logging.info("Recycling browser after %.0fs uptime", time.monotonic() - self._started_at)
            return True
        if self._render_count > 0 and self._render_count % 25 == 0:
            mem_mb = self._get_tree_rss_mb()
            if mem_mb > BROWSER_MAX_RSS_MB:
                logging.info("Recycling browser due to memory usage (%.1f MB > %.1f MB)", mem_mb, BROWSER_MAX_RSS_MB)
                return True
            fds = self._get_tree_fds()
            if fds > 400:
                logging.warning("Recycling browser due to high FD count (%d > 400)", fds)
                return True
        return False

    def start(self):
        self.close()
        t0 = time.monotonic()
        self._port = _find_free_port()
        self._profile_dir = tempfile.mkdtemp(prefix="epapier_cdp_")

        cmd = [
            self.binary,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--no-first-run",
            "--mute-audio",
            "--ignore-certificate-errors",
            "--hide-scrollbars",
            "--disable-breakpad",
            "--disable-crash-reporter",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-logging",
            "--log-level=3",
            f"--window-size={self.width},{self.height}",
            f"--remote-debugging-port={self._port}",
            f"--user-data-dir={self._profile_dir}",
            "about:blank",
        ]

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        try:
            # Wait for DevTools HTTP endpoint to expose a page target
            ws_url = None
            deadline = time.monotonic() + 15.0
            list_url = f"http://127.0.0.1:{self._port}/json"
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    raise RuntimeError(f"Chromium exited early with code {self._proc.returncode}")
                try:
                    with urllib.request.urlopen(list_url, timeout=1.0) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                    if ws_url:
                        break
                except Exception:
                    time.sleep(0.03)

            if not ws_url:
                raise TimeoutError("Timed out waiting for headless Chromium CDP endpoint")

            self._ws = _CDPWebSocket(ws_url, timeout=CDP_TIMEOUT_SECONDS)
            self._ws.call("Page.enable")
            self._ws.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": self.width,
                    "height": self.height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
        except Exception:
            self.close()
            raise
        self._started_at = time.monotonic()
        self._render_count = 0
        metrics["browser_launches"] += 1
        logging.info(
            "Direct CDP browser started (%s) in %.0fms on port %d",
            os.path.basename(self.binary),
            (time.monotonic() - t0) * 1000.0,
            self._port,
        )

    def close(self):
        if self._ws is not None:
            self._ws.close()
            self._ws = None

        if self._proc is not None:
            pid = self._proc.pid
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
            try:
                self._proc.wait(timeout=3.0)
            except Exception:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                try:
                    self._proc.wait(timeout=2.0)
                except Exception:
                    pass
            self._proc = None

        if self._profile_dir:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None

    def capture(self, url):
        """Navigate to url on the persistent page and return encoded screenshot bytes."""
        with self._lock:
            if self._needs_recycle():
                if self._proc is not None:
                    metrics["browser_recycles"] += 1
                self.start()

            try:
                return self._capture_once(url)
            except Exception as e:
                logging.warning("CDP capture error (%s); restarting browser and retrying once", e)
                metrics["browser_recycles"] += 1
                self.start()
                return self._capture_once(url)

    def _capture_once(self, url):
        self._ws.drain_events()
        res, already_loaded = self._ws.call(
            "Page.navigate",
            {"url": url},
            watch_event="Page.loadEventFired",
            timeout=CDP_TIMEOUT_SECONDS,
        )
        if res.get("errorText"):
            raise RuntimeError(f"Page navigation failed: {res['errorText']}")
        if not already_loaded:
            self._ws.wait_for_event("Page.loadEventFired", timeout=CDP_TIMEOUT_SECONDS)

        # Wait for webfonts, images (e.g. Spotify album art), and 2x rAF paint commit
        self._ws.call(
            "Runtime.evaluate",
            {"expression": _WAIT_READY_JS, "awaitPromise": True, "returnByValue": True},
            timeout=6.0,
        )

        shot_params = {"format": self.capture_format}
        if self.capture_format == "jpeg":
            shot_params["quality"] = self.jpeg_quality
        shot = self._ws.call("Page.captureScreenshot", shot_params, timeout=CDP_TIMEOUT_SECONDS)[0]
        raw_image = base64.b64decode(shot["data"])

        # Stop client-side setInterval/setTimeout so idle Chromium burns 0% CPU
        try:
            self._ws.call("Runtime.evaluate", {"expression": _STOP_TIMERS_JS}, timeout=2.0)
        except Exception:
            pass

        self._render_count += 1
        return raw_image


# Hardware & renderer handles (initialized in init_runtime() on startup)
epd = None
renderer = None


def init_runtime():
    """Initialize EPD driver handle and Direct CDP renderer."""
    global epd, renderer
    if epd is None:
        epd = epd7in5_V2.EPD()
        logging.info("E-paper display driver object created (%dx%d)", epd.width, epd.height)
    if renderer is None:
        renderer = DirectCDPRenderer(
            width=epd.width,
            height=epd.height,
            capture_format=SCREEN_CAPTURE_FORMAT,
            jpeg_quality=SCREEN_JPEG_QUALITY,
        )


def screenshot_to_raw_1bit(image_bytes, width=epd7in5_V2.EPD_WIDTH, height=epd7in5_V2.EPD_HEIGHT):
    """Decode screenshot bytes and convert to PIL 1-bit raw bytes (1=white, 0=black)."""
    with BytesIO(image_bytes) as bio:
        with Image.open(bio) as img:
            if img.size != (width, height):
                img = img.resize((width, height), Image.Resampling.BILINEAR)
            if img.mode != "L":
                img = img.convert("L")
            img_1bit = img.convert("1")  # Floyd-Steinberg dithering in C
            return img_1bit.tobytes("raw")


def calc_changed_ratio(prev_raw, curr_raw, width=epd7in5_V2.EPD_WIDTH, height=epd7in5_V2.EPD_HEIGHT):
    """Compute fraction of pixels that changed between two 48,000-byte 1-bit buffers (~0.3ms)."""
    if prev_raw is None or len(prev_raw) != len(curr_raw):
        return 1.0
    if prev_raw == curr_raw:
        return 0.0
    a = np.frombuffer(prev_raw, dtype=np.uint8)
    b = np.frombuffer(curr_raw, dtype=np.uint8)
    diff_bits = int(_POPCOUNT_LUT[a ^ b].sum())
    return diff_bits / (width * height)


_epd_awake = False


def clear_screen():
    """Clear the e-paper display and put it safely into deep sleep."""
    global _epd_awake
    logging.info("Clearing e-paper screen")
    with epd_lock:
        try:
            epd.init_fast()
            _epd_awake = True
            epd.Clear()
            epd.sleep()
            _epd_awake = False
        except Exception as e:
            logging.error("Error clearing screen: %s", e)


def _wake_epd(mode):
    """Initialize EPD hardware in the requested refresh mode ('full', 'fast', 'partial')."""
    global _epd_awake
    if mode == "full":
        epd.init()
    elif mode == "fast":
        epd.init_fast()
    else:
        epd.init_part()
    _epd_awake = True
    return mode


def _sleep_epd(delay_ms=20):
    """Safely power off and deep-sleep the EPD panel."""
    global _epd_awake
    epd.sleep(delay_ms=delay_ms)
    _epd_awake = False


def get_local_ip(force=False):
    """Return cached local IPv4 address (refreshed every 60s)."""
    global _cached_local_ip, _cached_local_ip_ts
    now = time.monotonic()
    with _ip_cache_lock:
        if not force and (now - _cached_local_ip_ts) < 60.0 and _cached_local_ip != "127.0.0.1":
            return _cached_local_ip

    ip = "127.0.0.1"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception as e:
        logging.debug("Error getting local IP: %s", e)
    finally:
        s.close()

    with _ip_cache_lock:
        _cached_local_ip = ip
        _cached_local_ip_ts = now
    return ip


def get_cloudflare_ip():
    """Retrieve current IP address from Cloudflare DNS record."""
    if not (CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID and CLOUDFLARE_RECORD_ID):
        return None
    url = f"https://api.cloudflare.com/client/v4/zones/{CLOUDFLARE_ZONE_ID}/dns_records/{CLOUDFLARE_RECORD_ID}"
    try:
        with cf_session.get(url, timeout=10) as response:
            response.raise_for_status()
            return response.json().get("result", {}).get("content")
    except requests.RequestException as e:
        logging.error("Cloudflare GET error: %s", e)
        return None


def update_cloudflare_dns(ip):
    """Update Cloudflare DNS A record with the local IP address."""
    if ip == "127.0.0.1" or not (
        CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID and CLOUDFLARE_RECORD_ID and CLOUDFLARE_DOMAIN
    ):
        return

    url = f"https://api.cloudflare.com/client/v4/zones/{CLOUDFLARE_ZONE_ID}/dns_records/{CLOUDFLARE_RECORD_ID}"
    data = {
        "type": "A",
        "name": CLOUDFLARE_DOMAIN,
        "content": ip,
        "ttl": 120,
        "comment": f"Updated by Python script on {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "proxied": False,
    }
    try:
        with cf_session.put(url, json=data, timeout=10) as response:
            response.raise_for_status()
            logging.info("Cloudflare DNS record updated with IP: %s", ip)
    except requests.RequestException as e:
        logging.error("Cloudflare PUT error: %s", e)


def periodic_cloudflare_update():
    """Periodically check and update Cloudflare DNS record if IP changes."""
    if not (CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID and CLOUDFLARE_RECORD_ID and CLOUDFLARE_DOMAIN):
        logging.info("Cloudflare credentials not configured; DNS updater disabled")
        return

    logging.info("Starting periodic Cloudflare DNS updater")
    while not shutdown_event.is_set():
        local_ip = get_local_ip(force=True)
        cloudflare_ip = get_cloudflare_ip()
        if local_ip != "127.0.0.1" and cloudflare_ip is not None and local_ip != cloudflare_ip:
            logging.info("IP mismatch (local=%s, cf=%s); updating Cloudflare", local_ip, cloudflare_ip)
            update_cloudflare_dns(local_ip)
        shutdown_event.wait(600.0)


def _fetch_screen_html(url):
    """Fetch screen HTML over keep-alive HTTPS session (~15ms)."""
    t0 = time.monotonic()
    try:
        with local_session.get(url, timeout=10) as resp:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if resp.status_code != 200:
                return None, elapsed_ms, resp.status_code
            return resp.content, elapsed_ms, 200
    except requests.RequestException as e:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        logging.debug("Screen fetch failed: %s", e)
        return None, elapsed_ms, 0


def _take_sync_waiters():
    with sync_wait_lock:
        waiters = list(sync_completion_events)
        sync_completion_events.clear()
        return waiters


def _signal_sync_waiters(waiters=None):
    global refresh_generation
    with sync_wait_lock:
        refresh_generation += 1
        if waiters is None:
            waiters = list(sync_completion_events)
            sync_completion_events.clear()
    for evt in waiters:
        evt.set()


def _wait_next_cycle(timeout_s, align_minute=True, align_second=False):
    """
    Wait until timeout_s elapses, the next wall-clock minute/second boundary arrives,
    or a /updatescreen / shutdown signal fires.
    Aligning to the wall-clock boundary (+40ms margin) ensures clock updates appear
    on the e-paper within <1.0s of XX:YY:00.000 instead of drifting by up to CHECK_INTERVAL.
    """
    if shutdown_event.is_set():
        return
    with _state_lock:
        if pending_refresh_mode is not None:
            return

    now_wall = time.time()
    if align_second:
        to_boundary = (1.0 - (now_wall % 1.0)) + 0.04
        timeout_s = min(timeout_s, to_boundary)
    elif align_minute:
        to_minute = (60.0 - (now_wall % 60.0)) + 0.04
        timeout_s = min(timeout_s, to_minute)

    wake_event.wait(timeout=max(0.01, timeout_s))


@app.route("/updatescreen", methods=["GET"])
def update_screen():
    """
    Trigger an immediate fast full refresh.
    Returns 200 immediately by default (<5ms) so PHP's 0.8s client never times out.
    Pass ?sync=1 to block until the refresh finishes.
    """
    global pending_refresh_mode
    mode = "full" if request.args.get("full") == "1" else "fast"
    want_sync = request.args.get("sync") == "1"

    done_evt = None
    if want_sync:
        done_evt = Event()
        with sync_wait_lock:
            sync_completion_events.append(done_evt)

    with _state_lock:
        # Never downgrade a pending "full" request to "fast"
        if pending_refresh_mode != "full":
            pending_refresh_mode = mode
    wake_event.set()
    logging.info("Received /updatescreen trigger (mode=%s, sync=%s)", mode, want_sync)

    if done_evt is not None:
        done_evt.wait(timeout=30.0)
        return jsonify({"status": "updated", "metrics": metrics}), 200
    return "Screen updated successfully", 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "uptime_s": round(time.monotonic() - start_monotonic, 1)}), 200


@app.route("/metrics", methods=["GET"])
def get_metrics():
    snap = dict(metrics)
    snap["uptime_s"] = round(time.monotonic() - start_monotonic, 1)
    snap["browser_pss_mb"] = round(renderer._get_tree_rss_mb(), 1) if renderer is not None else 0.0
    snap["browser_fds"] = renderer._get_tree_fds() if renderer is not None else 0
    try:
        proc = psutil.Process(os.getpid())
        snap["python_rss_mb"] = round(proc.memory_info().rss / (1024 * 1024), 1)
        if hasattr(proc, "num_fds"):
            snap["python_fds"] = proc.num_fds()
    except Exception:
        pass
    return jsonify(snap), 200


def main_loop():
    """Event-driven main loop: 15ms HTML hash polling, overlapped CDP+EPD refresh."""
    global pending_refresh_mode

    logging.info(
        "Entering main loop (check=%.1fs, full=%.0fs, second=%.0fs, fmt=%s)",
        CHECK_INTERVAL_SECONDS,
        FULL_UPDATE_INTERVAL_SECONDS,
        SECOND_SCREEN_INTERVAL_SECONDS,
        SCREEN_CAPTURE_FORMAT,
    )

    last_full_ts = 0.0  # Force a clean full refresh on first render
    second_toggle_ts = time.monotonic()
    use_second_flag = False
    cleared_screen = False
    last_html_hash = None
    last_raw_bytes = None
    partial_count = 0

    try:
        while not shutdown_event.is_set():
            active_waiters = []
            try:
                wake_event.clear()
                now = time.monotonic()

                # Toggle &second=true every SECOND_SCREEN_INTERVAL_SECONDS (5 min)
                if (now - second_toggle_ts) >= SECOND_SCREEN_INTERVAL_SECONDS:
                    second_toggle_ts = now
                    use_second_flag = not use_second_flag

                current_ip = get_local_ip()
                url = f"{SCREEN_BASE_URL}?ip={current_ip}"
                if use_second_flag:
                    url += "&second=true"

                # Atomically consume any external /updatescreen request and its sync waiters
                with _state_lock:
                    requested_mode = pending_refresh_mode
                    pending_refresh_mode = None
                active_waiters = _take_sync_waiters()

                t_cycle0 = time.monotonic()
                html_bytes, fetch_ms, status_code = _fetch_screen_html(url)
                metrics["polls_total"] += 1
                metrics["last_fetch_ms"] = round(fetch_ms, 1)

                if html_bytes is None:
                    logging.warning("Website unreachable (status=%s), waiting 10s", status_code)
                    if not cleared_screen:
                        clear_screen()
                        cleared_screen = True
                        last_html_hash = None
                        last_raw_bytes = None
                    _signal_sync_waiters(active_waiters)
                    _wait_next_cycle(10.0)
                    continue

                cleared_screen = False
                html_hash = hashlib.blake2b(html_bytes, digest_size=16).digest()
                has_fast_countdown = _SHORT_COUNTDOWN_RE.search(html_bytes) is not None

                # Decide whether we need to render & refresh
                need_full_periodic = (
                    last_raw_bytes is None
                    or (now - last_full_ts) >= FULL_UPDATE_INTERVAL_SECONDS
                    or partial_count >= MAX_PARTIAL_BEFORE_FULL
                )

                if requested_mode == "full" or need_full_periodic:
                    target_mode = "full"
                elif requested_mode == "fast":
                    target_mode = "fast"
                elif html_hash != last_html_hash:
                    target_mode = "partial"
                else:
                    # Nothing changed on screen: 0ms Chromium, 0ms EPD!
                    metrics["polls_skipped_html"] += 1
                    _signal_sync_waiters(active_waiters)
                    sleep_for = FAST_COUNTDOWN_INTERVAL_SECONDS if has_fast_countdown else CHECK_INTERVAL_SECONDS
                    _wait_next_cycle(
                        sleep_for,
                        align_minute=True,
                        align_second=(has_fast_countdown and FAST_COUNTDOWN_INTERVAL_SECONDS <= 2.0),
                    )
                    continue

                # Content changed or forced refresh -> render + overlap EPD wake!
                skipped_identical_pixels = False
                with update_lock:
                    # Start waking the e-Paper hardware IN PARALLEL with Chromium render
                    with epd_lock:
                        wake_future = epd_executor.submit(_wake_epd, target_mode)
                        try:
                            t_render0 = time.monotonic()
                            img_bytes = renderer.capture(url)
                            render_ms = (time.monotonic() - t_render0) * 1000.0

                            t_conv0 = time.monotonic()
                            raw_bytes = screenshot_to_raw_1bit(img_bytes)
                            changed_ratio = calc_changed_ratio(last_raw_bytes, raw_bytes)
                            conv_ms = (time.monotonic() - t_conv0) * 1000.0

                            # Wait for parallel EPD wake to complete
                            t_epd0 = time.monotonic()
                            woke_mode = wake_future.result(timeout=15.0)

                            # Skip physical refresh if pixels are 100% identical on an automatic partial check
                            if target_mode == "partial" and changed_ratio == 0.0:
                                _sleep_epd()
                                last_html_hash = html_hash
                                metrics["polls_skipped_pixels"] += 1
                                logging.debug(
                                    "HTML changed but pixels identical (render=%.0fms conv=%.0fms); skipped EPD",
                                    render_ms,
                                    conv_ms,
                                )
                                skipped_identical_pixels = True
                            else:
                                # Promote large layout changes (e.g. Spotify fullscreen toggle) to fast full refresh
                                actual_mode = target_mode
                                if actual_mode == "partial" and changed_ratio > FULL_REFRESH_DIFF_THRESHOLD:
                                    actual_mode = "fast"
                                    if woke_mode != "fast":
                                        epd.init_fast()

                                if actual_mode in ("full", "fast"):
                                    epd.display_raw(raw_bytes)
                                else:
                                    epd.display_partial_raw(raw_bytes)

                                _sleep_epd()
                                epd_ms = (time.monotonic() - t_epd0) * 1000.0
                        finally:
                            # Guarantee EPD is always powered off & SPI FD closed even on unexpected error
                            if not wake_future.done():
                                try:
                                    wake_future.result(timeout=10.0)
                                except Exception:
                                    pass
                            if _epd_awake:
                                try:
                                    _sleep_epd()
                                except Exception:
                                    pass

                    if skipped_identical_pixels:
                        _signal_sync_waiters(active_waiters)
                    else:
                        total_ms = (time.monotonic() - t_cycle0) * 1000.0
                        last_html_hash = html_hash
                        last_raw_bytes = raw_bytes

                        if actual_mode == "full":
                            last_full_ts = time.monotonic()
                            partial_count = 0
                            metrics["refreshes_full"] += 1
                        elif actual_mode == "fast":
                            # Fast LUT (~1.6s) is not a full anti-ghosting refresh; keep full timer intact
                            partial_count += 1
                            metrics["refreshes_fast"] += 1
                        else:
                            partial_count += 1
                            metrics["refreshes_partial"] += 1

                        metrics["refreshes_total"] += 1
                        metrics["last_mode"] = actual_mode
                        metrics["last_render_ms"] = round(render_ms, 1)
                        metrics["last_conv_ms"] = round(conv_ms, 1)
                        metrics["last_epd_ms"] = round(epd_ms, 1)
                        metrics["last_total_ms"] = round(total_ms, 1)
                        metrics["last_changed_pct"] = round(changed_ratio * 100.0, 2)
                        metrics["last_update_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")

                        logging.info(
                            "Refresh [%s] total=%.0fms (fetch=%.0fms render=%.0fms conv=%.0fms epd_tail=%.0fms changed=%.1f%%)",
                            actual_mode,
                            total_ms,
                            fetch_ms,
                            render_ms,
                            conv_ms,
                            epd_ms,
                            changed_ratio * 100.0,
                        )
                        _signal_sync_waiters(active_waiters)

                # Wait for next poll or immediate /updatescreen wakeup
                sleep_for = FAST_COUNTDOWN_INTERVAL_SECONDS if has_fast_countdown else CHECK_INTERVAL_SECONDS
                _wait_next_cycle(
                    sleep_for,
                    align_minute=True,
                    align_second=(has_fast_countdown and FAST_COUNTDOWN_INTERVAL_SECONDS <= 2.0),
                )

            except Exception as e:
                metrics["errors_total"] += 1
                logging.error("Error in main loop: %s", e, exc_info=True)
                _signal_sync_waiters(active_waiters)
                _wait_next_cycle(3.0)
    finally:
        cleanup()


def cleanup():
    """Cleanly shut down Chromium, EPD hardware, and HTTP sessions."""
    logging.info("Performing cleanup")
    if renderer is not None:
        try:
            renderer.close()
        except Exception as e:
            logging.warning("Error closing renderer: %s", e)

    try:
        epd_executor.shutdown(wait=False)
    except Exception:
        pass

    if epd is not None:
        try:
            with epd_lock:
                if _epd_awake:
                    _sleep_epd(delay_ms=10)
                epd7in5_V2.epdconfig.module_exit(cleanup=True)
        except Exception as e:
            logging.warning("Error during EPD cleanup: %s", e)

    for sess in (local_session, cf_session):
        try:
            sess.close()
        except Exception:
            pass


def start_flask_server():
    """Start Flask HTTP server with Waitress in a daemon thread."""
    logging.info("Starting HTTP server on 0.0.0.0:%d", HTTP_PORT)
    server = Thread(
        target=lambda: serve(app, host="0.0.0.0", port=HTTP_PORT, threads=4),
        name="waitress-http",
        daemon=True,
    )
    server.start()
    return server


if __name__ == "__main__":
    def _signal_handler(sig, _frame):
        logging.info("Received signal %s, shutting down cleanly...", sig)
        shutdown_event.set()
        wake_event.set()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    try:
        init_runtime()
    except Exception as e:
        logging.error("Failed to initialize runtime: %s", e, exc_info=True)
        sys.exit(1)

    start_flask_server()

    cloudflare_thread = Thread(
        target=periodic_cloudflare_update, name="cloudflare-ddns", daemon=True
    )
    cloudflare_thread.start()

    main_loop()
