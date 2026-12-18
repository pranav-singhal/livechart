#!/usr/bin/env python3
"""Live charts for the terminal, using Yahoo Finance data.

Usage:  livechart NVDA AAPL BTC-USD

Live view: the newest candle sits at the right edge and the chart shifts left
as each new one starts. Range views (1D to 5Y) fit the whole period on screen.
Yahoo has no second-by-second history, so views below 1m are first filled with
1-minute candles, left of the dotted divider. Press ? in the app for all keys.

Press d to draw trend lines and horizontal lines. They save themselves to
lines.json, next to the settings file, and come back with their symbol.

Optional settings file: ~/.config/livechart/config.json ("w" saves one), e.g.
  {"symbols": ["NVDA", "BTC-USD"],
   "holdings": {"NVDA": {"quantity": 10, "average_price": 100}},
   "kagi": {"NVDA": {"1D": "2%", "*": "1.50 hl"}},
   "theme": {"up": "#26a69a", "down": "#ef5350"}}
"""
import argparse
import base64
import bisect
import http.cookiejar
import json
import math
import os
import queue
import re
import select
import signal
import socket
import ssl
import struct
import sys
import termios
import threading
import time
import tty
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.1.0"

API = "https://query1.finance.yahoo.com"
STREAM_HOST = "streamer.finance.yahoo.com"
UA = "Mozilla/5.0"
CONFIG = os.path.expanduser("~/.config/livechart/config.json")

# Candle size -> (seconds, Yahoo interval, history loaded for the Live view)
INTERVALS = {
    "1s": (1, "1m", "5d"), "5s": (5, "1m", "5d"), "15s": (15, "1m", "5d"), "30s": (30, "1m", "5d"),
    "1m": (60, "1m", "5d"), "5m": (300, "5m", "1mo"), "15m": (900, "15m", "1mo"),
    "30m": (1800, "30m", "1mo"), "1h": (3600, "60m", "6mo"),
    "1d": (86400, "1d", "2y"), "1w": (604800, "1wk", "10y"),
}
# Range -> (candle size, Yahoo range); None = the scrolling Live view
RANGES = {
    "Live": None, "1D": ("1m", "1d"), "1W": ("5m", "5d"), "1M": ("30m", "1mo"), "3M": ("1h", "3mo"),
    "6M": ("1h", "6mo"), "1Y": ("1d", "1y"), "5Y": ("1d", "5y"),
}
CHARTS = ["candle", "line", "kagi"]
PANES = ["price", "price+volume", "volume"]
SESSIONS = {0: "Pre-market", 1: "Market open", 2: "After hours", 3: "Closed", 4: "Open"}
THEME = {"up": 36, "down": 203, "flat": 245, "dim": 238, "text": 252, "accent": 214,
         "drawing": 75}
LINE_COLORS = [75, 214, 141, 43, 205, 227, 110, 173, 118, 252]
MAX_SECONDS = 4 * 3600

T, O, H, L, C, V = range(6)  # fields of a candle


# ---------- Yahoo ----------

_getaddrinfo = socket.getaddrinfo


def ipv4_first(*args, **kwargs):
    """Python tries IPv6 first and stalls for seconds where IPv6 is broken."""
    return sorted(_getaddrinfo(*args, **kwargs), key=lambda a: a[0] != socket.AF_INET)


socket.getaddrinfo = ipv4_first
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
opener.addheaders = [("User-Agent", UA)]
_crumb, _crumb_lock = None, threading.Lock()


def get_json(path, **params):
    with opener.open(f"{API}{path}?{urllib.parse.urlencode(params)}", timeout=15) as resp:
        return json.load(resp)


def fetch_bars(symbol, interval, span, extended):
    """Return (candles, metadata) from Yahoo's chart history."""
    path = "/v8/finance/chart/" + urllib.parse.quote(symbol, safe="")
    data = get_json(path, interval=INTERVALS[interval][1], range=span, includePrePost=str(extended).lower())
    result = data["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    step, meta, bars = INTERVALS[interval][0], result["meta"], []
    for i, t in enumerate(result.get("timestamp") or []):
        ohlc = [(quote.get(k) or [None] * (i + 1))[i] for k in ("open", "high", "low", "close")]
        if None in ohlc:
            continue
        bar = [t] + ohlc + [(quote.get("volume") or [0] * (i + 1))[i] or 0]
        # The newest point carries the trade's own time; fold it into its candle.
        start = bucket(bars[-1][T], t, step, meta.get("gmtoffset", 0)) if bars else t
        if bars and start == bars[-1][T]:
            volume = max(bars[-1][V], bar[V])
            merge(bars[-1], bar)
            bars[-1][V] = volume
        else:
            bar[T] = start
            bars.append(bar)
    return bars, meta


def fetch_options(symbol, date=None):
    """Return Yahoo's option chain; unlike the history it needs a session token."""
    global _crumb
    with _crumb_lock:
        if _crumb is None:
            try:
                opener.open("https://fc.yahoo.com", timeout=10).close()
            except urllib.error.HTTPError:
                pass  # always a 404, but it sets the cookie
            with opener.open(API + "/v1/test/getcrumb", timeout=10) as resp:
                _crumb = resp.read().decode()
    params = {"crumb": _crumb}
    if date:
        params["date"] = date
    try:
        data = get_json("/v7/finance/options/" + urllib.parse.quote(symbol, safe=""), **params)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            _crumb = None  # expired: ask for a new one next time
        raise
    result = data["optionChain"]["result"]
    return result[0] if result else {"expirationDates": [], "options": []}


def bucket(last, t, step, offset):
    """Start time of the candle that time t belongs to, given the last candle."""
    if step >= 86400:
        day, last_day = (t + offset) // 86400, (last + offset) // 86400
        if step == 604800:
            day, last_day = (day + 3) // 7, (last_day + 3) // 7  # weeks start on Monday
        return last if day <= last_day else t
    return last + max(0, t - last) // step * step


def merge(bar, other):
    bar[H] = max(bar[H], other[H])
    bar[L] = min(bar[L], other[L])
    bar[C] = other[C]
    bar[V] += other[V]


def decode_protobuf(data):
    """Decode a flat protobuf message into {field number: raw value}."""
    out, i = {}, 0

    def varint():
        nonlocal i
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value

    while i < len(data):
        tag = varint()
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            out[field] = varint()
        elif wire == 1:
            out[field] = struct.unpack("<d", data[i:i + 8])[0]
            i += 8
        elif wire == 2:
            size = varint()
            out[field] = data[i:i + size]
            i += size
        elif wire == 5:
            out[field] = struct.unpack("<f", data[i:i + 4])[0]
            i += 4
        else:
            raise ValueError("unexpected protobuf wire type")
    return out


class WebSocket:
    """Just enough of a WebSocket client to read Yahoo's stream."""

    def __init__(self, host, path):
        raw = socket.create_connection((host, 443), 10)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        self.lock = threading.Lock()
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\nOrigin: https://finance.yahoo.com\r\n"
            f"User-Agent: {UA}\r\n\r\n"
        ).encode())
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("stream refused the connection")
        self.sock.settimeout(20)

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("stream closed")
        self.buf += chunk

    def _take(self, n):
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, opcode, payload):
        mask, n = os.urandom(4), len(payload)
        size = bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n)
        body = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        with self.lock:
            self.sock.sendall(bytes([0x80 | opcode]) + size + mask + body)

    def recv(self):
        """Return the next text message, or None for anything else."""
        while not self.buf:  # wait here, so a quiet spell never splits a message
            self._fill()
        first, second = self._take(2)
        n = second & 127
        if n == 126:
            n = struct.unpack(">H", self._take(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._take(8))[0]
        data = self._take(n)
        opcode = first & 15
        if opcode == 8:
            raise ConnectionError("stream closed")
        if opcode == 9:
            self.send(10, data)
        return data if opcode == 1 else None

    def close(self):
        self.sock.close()


class Feed:
    """One live connection shared by every symbol."""

    def __init__(self):
        self.stocks, self.ws, self.status = {}, None, "connecting"
        threading.Thread(target=self._run, daemon=True).start()

    def _command(self, verb, symbols):
        ws = self.ws
        if ws and symbols:
            try:
                ws.send(1, json.dumps({verb: symbols}).encode())
            except OSError:
                pass  # the reader notices and reconnects with every symbol

    def add(self, stock):
        self.stocks[stock.symbol] = stock
        self._command("subscribe", [stock.symbol])

    def remove(self, stock):
        self.stocks.pop(stock.symbol, None)
        self._command("unsubscribe", [stock.symbol])

    def _run(self):
        delay = 1
        while True:
            try:
                self.ws = WebSocket(STREAM_HOST, "/?version=2")
                self._command("subscribe", list(self.stocks))
                self.status, delay, quiet = "live", 1, 0
                while True:
                    try:
                        data = self.ws.recv()
                        quiet = 0
                    except socket.timeout:
                        quiet += 1
                        if quiet > 3:
                            raise ConnectionError("stream went quiet")
                        self.ws.send(9, b"")
                        continue
                    message = json.loads(data).get("message") if data else None
                    if message:
                        tick = decode_protobuf(base64.b64decode(message))
                        stock = self.stocks.get(tick.get(1, b"").decode())
                        if stock:
                            stock.on_tick(tick)
            except Exception:  # any network or parse trouble: reconnect
                self.status = "reconnecting"
                ws, self.ws = self.ws, None
                if ws:
                    ws.close()
                time.sleep(delay)
                delay = min(delay * 2, 30)


class Loader:
    """Runs slow downloads in the background, each key at most once at a time."""

    def __init__(self):
        self.jobs, self.busy, self.failed = queue.Queue(), set(), {}
        for _ in range(4):
            threading.Thread(target=self._run, daemon=True).start()

    def request(self, key, job):
        if key not in self.busy and time.time() > self.failed.get(key, 0):
            self.busy.add(key)
            self.jobs.put((key, job))

    def _run(self):
        while True:
            key, job = self.jobs.get()
            try:
                job()
                self.failed.pop(key, None)
            except Exception:  # shown as "loading"; retried shortly
                self.failed[key] = time.time() + 10
            self.busy.discard(key)


# ---------- Market data for one symbol ----------

class Series:
    def __init__(self, bars, step, offset, extended):
        self.bars, self.step, self.offset, self.extended = bars, step, offset, extended
        self.loaded = time.time()


class Stock:
    def __init__(self, symbol, loader):
        self.symbol, self.loader = symbol, loader
        self.lock = threading.Lock()
        self.series = {}
        self.seconds = {True: [], False: []}  # with and without extended hours
        self.meta, self.error, self.name = None, None, ""
        self.hint = 2
        self.regular = self.regular_base = None    # regular session price
        self.extended = self.extended_base = None  # latest price in any session
        self.day_high = self.day_low = None
        self.volume = 0
        self.session, self.last_tick, self.last_stamp, self.ticks = None, None, 0, 0

    def get_series(self, interval, span, extended):
        """Return the series, or None while it loads. Refreshes itself when old."""
        step = INTERVALS[interval][0]
        extended = extended and step < 86400
        key = (interval if step >= 60 else "1m", span, extended)
        found = self.series.get(key)
        if found is None or time.time() - found.loaded > (60 if step <= 300 else 300):
            self.loader.request((self.symbol,) + key, lambda: self._load(key))
        return found

    def _load(self, key):
        interval, span, extended = key
        try:
            bars, meta = fetch_bars(self.symbol, interval, span, extended)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                self.error = f"Yahoo has no data for {self.symbol}"
            raise
        if not bars and key not in self.series:
            self.error = f"Yahoo has no recent prices for {self.symbol}"
            return
        with self.lock:
            self.series[key] = Series(bars, INTERVALS[interval][0], meta.get("gmtoffset", 0), extended)
            self.meta, self.error = meta, None
            self.name = clean(meta.get("longName") or meta.get("shortName") or "")
            self.hint = min(max(int(meta.get("priceHint") or 2), 2), 6)
            if self.last_tick is None:
                self._quote_from(meta, bars, extended)
            else:  # live prices are newer; only fill in what the stream left out
                self.regular = self.regular or meta.get("regularMarketPrice")
                self.regular_base = self.regular_base or meta.get("previousClose")
                self.day_high = self.day_high or meta.get("regularMarketDayHigh")
                self.day_low = self.day_low or meta.get("regularMarketDayLow")
                self.volume = self.volume or meta.get("regularMarketVolume") or 0

    def _quote_from(self, meta, bars, extended):
        self.regular = meta.get("regularMarketPrice") or bars[-1][C]
        if meta.get("previousClose"):  # only sent with intraday history
            self.regular_base = meta["previousClose"]
        self.day_high, self.day_low = meta.get("regularMarketDayHigh"), meta.get("regularMarketDayLow")
        self.volume = meta.get("regularMarketVolume") or 0
        hours = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
        in_hours = not hours or hours["start"] <= time.time() < hours["end"]
        self.extended = meta.get("fulldayPrice") or (bars[-1][C] if extended else self.regular)
        self.extended_base = self.regular_base if in_hours else self.regular

    def price(self, extended):
        return self.extended if extended and self.extended else self.regular

    def base(self, extended):
        return self.extended_base if extended and self.extended else self.regular_base

    def on_tick(self, tick):
        price, stamp = tick.get(2), tick.get(3, 0) >> 1  # zigzag-encoded milliseconds
        if not price or stamp < self.last_stamp:
            return
        price = float(f"{price:.7g}")  # prices arrive as 32-bit floats; trim the noise
        session = tick.get(7, 0)
        regular = session not in (0, 2)
        with self.lock:
            now = int(time.time())
            gap = now - self.last_tick if self.last_tick else float("inf")
            self.last_stamp, self.last_tick, self.session = stamp, time.time(), session
            self.ticks += 1
            base = price - tick[12] if 12 in tick else None
            self.extended, self.extended_base = price, base or self.extended_base
            traded = 0
            if regular:
                self.regular, self.regular_base = price, base or self.regular_base
                self.day_high, self.day_low = tick.get(10, self.day_high), tick.get(11, self.day_low)
                if 9 in tick:  # running total for the day
                    total = tick[9] >> 1
                    # After a break (e.g. laptop sleep) the jump isn't one candle's volume.
                    traded = max(0, total - self.volume) if gap < 120 else 0
                    self.volume = total
            for extended in (True, False):
                if regular or extended:
                    self._add(self.seconds[extended], now, price, traded, 1, 0)
            for s in self.series.values():
                if s.bars and (regular or s.extended):
                    self._add(s.bars, now, price, traded, s.step, s.offset)

    @staticmethod
    def _add(bars, now, price, traded, step, offset):
        start = bucket(bars[-1][T], now, step, offset) if bars else now
        if bars and start <= bars[-1][T]:
            merge(bars[-1], [start, price, price, price, price, traded])
        else:
            prev = bars[-1][C] if bars and step == 1 else price
            bars.append([start, prev, max(prev, price), min(prev, price), price, traded])

    def advance(self):
        """Start a new one-second candle even when nothing traded."""
        now = int(time.time())
        with self.lock:
            for extended, bars in self.seconds.items():
                price = self.price(extended)
                if price is None:
                    continue
                # After a long pause (e.g. laptop sleep) jump instead of filling in.
                start = bars[-1][T] + 1 if bars else now
                for t in range(start if now - start < 10 else now, now + 1):
                    self._add(bars, t, price, 0, 1, 0)
                del bars[:-MAX_SECONDS]

    def history(self, view):
        """All candles for a view, as (candles, how many are 1-minute filler)."""
        if view.range != "Live":
            interval, span = RANGES[view.range]
        else:
            interval, span = view.interval, INTERVALS[view.interval][2]
        series = self.get_series(interval, span, view.extended)
        if series is None:
            return None, 0
        step = INTERVALS[interval][0]
        with self.lock:
            if step >= 60:
                return [b[:] for b in series.bars], 0
            live = []
            for b in self.seconds[view.extended]:
                start = b[T] - b[T] % step
                if live and live[-1][T] == start:
                    merge(live[-1], b)
                else:
                    live.append([start] + b[1:])
            began = live[0][T] if live else float("inf")
            old = [b[:] for b in series.bars if b[T] < began - began % 60] if live else []
            return old + live, len(old)


# ---------- Settings ----------

class View:
    """Everything the user can switch while the app runs."""

    def __init__(self):
        self.mode, self.range, self.interval = "chart", "Live", "1s"
        self.chart, self.pane, self.extended = "candle", "price", True
        self.width, self.labels, self.close_line, self.hints = 3, True, True, True
        self.anchor = None   # time of the right-most candle when scrolled back
        self.kagi = {}       # symbol -> {range or candle size: "2% hl"}
        self.holdings = {}
        self.lines = {}      # symbol -> drawn lines, see load_lines

    def label(self):
        return self.interval if self.range == "Live" else self.range

    def kagi_rule(self, symbol):
        """Return (amount, is_percent, use high/low, text)."""
        rules = self.kagi.get(symbol, {})
        step = INTERVALS[self.interval][0]
        if self.range == "Live":
            default = "0.05%" if step < 60 else "1%" if step < 3600 else "4%"
        else:
            default = "1%" if self.range == "1D" else "4%"
        text = rules.get(self.label()) or rules.get("*") or default
        amount, percent, high_low = parse_kagi(text) or parse_kagi(default)
        return amount, percent, high_low, text


def parse_kagi(text):
    match = re.fullmatch(r"\s*(\d*\.?\d+)\s*(%?)\s*(hl|close)?\s*", text.lower())
    if not match or float(match[1]) <= 0:
        return None
    return float(match[1]), bool(match[2]), match[3] == "hl"


# ---------- Drawing ----------

def sgr(color, extra=""):
    if isinstance(color, str):
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
        return f"38;2;{r};{g};{b}{extra}"
    return f"38;5;{color}{extra}"


def paint(name, extra=""):
    return sgr(THEME[name], extra)


def clean(text):
    """Keep only plain single-width characters, so text can't break the layout."""
    return "".join(c for c in text if c.isprintable() and unicodedata.east_asian_width(c) not in "WF"
                   and not unicodedata.combining(c))


def human(n):
    for limit, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= limit:
            return f"{n / limit:.2f}{unit}"
    return f"{n:.0f}"


class Canvas:
    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.chars = [[" "] * cols for _ in range(rows)]
        self.styles = [[""] * cols for _ in range(rows)]

    def put(self, x, y, text, style="", limit=None):
        """Write text, cut off at the screen edge or at column `limit`."""
        if not 0 <= y < self.rows:
            return x
        end = min(self.cols, self.cols if limit is None else limit)
        for char in text:
            if x >= end:
                break
            if x >= 0:
                self.chars[y][x], self.styles[y][x] = char, style
            x += 1
        return x

    def spans(self, x, y, parts, limit=None):
        for text, style in parts:
            x = self.put(x, y, text, style, limit)
        return x

    def lines(self):
        for chars, styles in zip(self.chars, self.styles):
            out, current = [], ""
            for char, style in zip(chars, styles):
                if style != current:
                    out.append(f"\x1b[0;{style}m" if style else "\x1b[0m")
                    current = style
                out.append(char)
            yield "".join(out) + "\x1b[0m"


class Braille:
    """Line drawing with 2x4 dots per character."""

    BITS = ((1, 8), (2, 16), (4, 32), (64, 128))

    def __init__(self, w, h):
        self.w, self.h, self.cells = w, h, {}

    def dot(self, x, y, style):
        if 0 <= x < self.w * 2 and 0 <= y < self.h * 4:
            key = (x // 2, y // 4)
            self.cells[key] = (self.cells.get(key, (0,))[0] | self.BITS[y % 4][x % 2], style)

    def line(self, points, style):
        prev = None
        for point in points:
            if point and prev:
                (x0, y0), (x1, y1) = prev, point
                steps = max(abs(x1 - x0), abs(y1 - y0), 1)
                for i in range(steps + 1):
                    self.dot(x0 + round((x1 - x0) * i / steps), y0 + round((y1 - y0) * i / steps), style)
            elif point:
                self.dot(*point, style)
            prev = point

    def draw(self, canvas, x, y):
        for (cx, cy), (bits, style) in self.cells.items():
            canvas.put(x + cx, y + cy, chr(0x2800 + bits), style)


def nice_step(span, lines):
    raw = span / max(lines, 1)
    mag = 10 ** math.floor(math.log10(raw))
    return next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw * 0.999)


def time_format(step, span):
    if step < 60:
        return "%H:%M:%S"
    if span <= 1.2 * 86400:
        return "%H:%M"
    if span <= 10 * 86400 and step < 86400:
        return "%a %H:%M"
    return "%d %b" if span <= 400 * 86400 else "%b %Y"


class Layout:
    """Which candles are visible, and the column each one starts at."""

    def __init__(self, bars, old, view, w, dense=False):
        self.old, self.w = 0, w
        self.all, self.filler, self.first = bars, old, 0
        if view.range == "Live":
            if view.anchor:
                end = bisect.bisect_right([b[T] for b in bars], view.anchor)
                bars, old = bars[:max(end, 1)], min(old, end)
            count = max(1, w // view.width)
            self.old = max(0, old - max(0, len(bars) - count))
            self.bars, self.group, self.size = bars[-count:], 1, view.width
            self.first = len(bars) - len(self.bars)
        else:
            self.group = max(1, math.ceil(len(bars) / (w * 2 if dense else max(1, w // 2))))
            self.bars = []
            for i, b in enumerate(bars):
                if i % self.group:
                    merge(self.bars[-1], b)
                else:
                    self.bars.append(b[:])
            self.size = min(8, w / len(self.bars))
        self.left = w - self.size * len(self.bars)

    def x(self, i):
        return int(self.left + i * self.size + 1e-6)

    def body(self, i):
        size = self.x(i + 1) - self.x(i)
        return max(1, size - 1)

    def dot_x(self, i):
        return int((self.left + (i + 0.5) * self.size) * 2)


class Scale:
    def __init__(self, lo, hi, rows, floor=0.0):
        pad = max((hi - lo) * 0.06, floor)
        self.lo, self.hi, self.rows = lo - pad, hi + pad, rows

    def at(self, value, per_row=1):
        n = self.rows * per_row
        return min(n - 1, max(0, int((self.hi - value) / (self.hi - self.lo) * n)))

    def ticks(self, spacing):
        step = nice_step(self.hi - self.lo, self.rows / spacing)
        value = math.ceil(self.lo / step) * step
        while value < self.hi:
            yield value
            value += step


def draw_axis(cv, x, y, w, scale, fmt, spacing):
    for value in scale.ticks(spacing):
        row = y + scale.at(value)
        for i in range(0, w, 4):
            cv.put(x + i, row, "·", paint("dim"))
        cv.put(x + w + 1, row, fmt(value), paint("flat"))


def draw_dashes(cv, x, y, w, style, char="╌"):
    for i in range(0, w, 2):
        cv.put(x + i, y, char, style)


def draw_times(cv, x, y, w, stamps, step):
    """stamps: list of (column, time, time format or None)."""
    if not stamps:
        return
    default, free = time_format(step, stamps[-1][1] - stamps[0][1]), 0
    for col, t, pattern in stamps:
        text = time.strftime(pattern or default, time.localtime(t))
        if col >= free and col + len(text) <= w:
            cv.put(x + col, y, text, paint("flat"))
            free = col + len(text) + 6


def tone(a, b):
    return "up" if b > a else "down" if b < a else "flat"


def draw_candles(cv, x, y, layout, scale):
    for i, bar in enumerate(layout.bars):
        style = paint(tone(bar[O], bar[C]))
        col, body_w = x + layout.x(i), layout.body(i)
        wick = range(scale.at(bar[H], 2), scale.at(bar[L], 2) + 1)
        body = range(scale.at(max(bar[O], bar[C]), 2), scale.at(min(bar[O], bar[C]), 2) + 1)
        for r in range(wick[0] // 2, wick[-1] // 2 + 1):
            top, bottom = r * 2, r * 2 + 1
            if top in body or bottom in body:
                char = "█" if top in body and bottom in body else "▀" if top in body else "▄"
                cv.put(col, y + r, char * body_w, style)
            else:
                char = "│" if top in wick and bottom in wick else "╵" if top in wick else "╷"
                cv.put(col + (body_w - 1) // 2, y + r, char, style)


def draw_volume(cv, x, y, h, layout, extended):
    top = max(b[V] for b in layout.bars)
    if not top:
        note = "No volume to show" + (" (Yahoo reports none outside market hours)" if extended else "")
        cv.put(x + 1, y + h - 1, note, paint("dim"), x + layout.w)
        return
    for i, bar in enumerate(layout.bars):
        eighths = round(bar[V] / top * h * 8)
        style = paint(tone(bar[O], bar[C]))
        for r in range(math.ceil(eighths / 8)):
            char = " ▁▂▃▄▅▆▇█"[min(8, eighths - r * 8)]
            cv.put(x + layout.x(i), y + h - 1 - r, char * layout.body(i), style)
    cv.put(x + layout.w + 1, y, human(top), paint("flat"))


def kagi_lines(bars, amount, percent, high_low):
    """Return lines as [start, end, rising, price where the thickness flips, time]."""
    hi, lo = (H, L) if high_low else (C, C)
    lines, start, end, rising = [], bars[0][C], bars[0][C], None
    stamp = bars[0][T]
    for bar in bars[1:]:
        limit = end * amount / 100 if percent else amount
        if rising is None:
            if bar[hi] > end or bar[lo] < end:
                rising = bar[hi] > end
                end, stamp = bar[hi] if rising else bar[lo], bar[T]
            continue
        back = bar[lo] if rising else bar[hi]
        if (end - back if rising else back - end) > limit:
            lines.append([start, end, rising, None, stamp])
            start, end, rising, stamp = end, back, not rising, bar[T]
        elif (bar[hi] > end) if rising else (bar[lo] < end):
            end, stamp = bar[hi] if rising else bar[lo], bar[T]
    lines.append([start, end, bool(rising), None, stamp])
    # A line turns thick above the previous high and thin below the previous low.
    for prev, line in zip(lines, lines[1:]):
        if (line[1] > prev[0]) if line[2] else (line[1] < prev[0]):
            line[3] = prev[0]
    return lines


def draw_kagi(cv, x, y, w, h, lines, scale):
    size, thick = 3, lines[0][2] if lines else True
    shown = lines[-max(1, w // size):]
    for line in lines[:len(lines) - len(shown)]:
        thick = line[2] if line[3] is not None else thick
    left = x + w - size * len(shown)
    for i, (start, end, rising, flip, _) in enumerate(shown):
        col, a, b = left + i * size, scale.at(start), scale.at(end)
        for r in range(min(a, b), max(a, b) + 1):
            passed = flip is not None and (r <= scale.at(flip) if rising else r >= scale.at(flip))
            bold = rising if passed else thick
            cv.put(col, y + r, "┃" if bold else "│", paint("up" if bold else "down"))
        thick = rising if flip is not None else thick
        if i + 1 < len(shown):
            cv.put(col + 1, y + b, "─" * (size - 1), paint("up" if thick else "down"))
    return [(left - x + i * size, line[4], None) for i, line in enumerate(shown)]


# ---------- Drawn lines ----------

class Plot:
    """Converts between places on one chart and times and prices.

    Candles are numbered from 0 at the left edge; a position of 2.5 is the
    middle of candle 2. Lines are straight in candle numbers, so nights and
    weekends take no room, as on the chart itself.
    """

    def __init__(self, x, y, h, layout, scale, view):
        self.x, self.y, self.w, self.h = x, y, layout.w, h
        self.layout, self.scale, self.count = layout, scale, len(layout.bars)
        self.times = [b[T] for b in layout.all]
        self.step = INTERVALS[RANGES[view.range][0] if RANGES[view.range] else view.interval][0]
        self.closes = view.chart == "line"
        body = max(1, int(layout.size) - 1)  # wicks are not quite central; aim at them
        self.nudge = 0 if self.closes else (body - 1) // 2 + 0.5 - layout.size / 2
        known = (layout.filler or len(self.times)) - 1
        self.early = max(1, (self.times[known] - self.times[0]) / known) if known > 0 else self.step

    def _length(self, k):
        """Seconds covered by candle k of the full list."""
        usual = max(60, self.step) if k < self.layout.filler else self.step
        return max(1, min(usual, self.times[k + 1] - self.times[k])) if k + 1 < len(self.times) else usual

    def position(self, t):
        k = bisect.bisect_right(self.times, t) - 1
        if k < 0:  # older than the loaded history: estimate
            full = (t - self.times[0]) / self.early
        else:
            part = (t - self.times[k]) / self._length(k)
            full = k + (part if k + 1 == len(self.times) else min(1, part))
        return full / self.layout.group - self.layout.first

    def time(self, i):
        """The time in the middle of candle i."""
        full = (i + 0.5 + self.layout.first) * self.layout.group
        k = max(0, min(len(self.times) - 1, int(full)))
        return self.times[k] + (full - k) * self._length(k)

    def candle(self, i):
        return self.layout.bars[i] if 0 <= i < self.count else self.layout.all[self.layout.first + i]

    def candle_at(self, col):
        i = math.ceil((col + 1 - self.layout.left) / self.layout.size - 1e-6) - 1
        return max(0, min(self.count - 1, i))

    def price_at(self, row):
        return self.scale.hi - (row + 0.5) / self.h * (self.scale.hi - self.scale.lo)

    def dot(self, position, price):
        """Braille dot coordinates, not limited to the visible area."""
        return ((self.layout.left + position * self.layout.size + self.nudge) * 2,
                (self.scale.hi - price) / (self.scale.hi - self.scale.lo) * self.h * 4)


def clip(a, b, w, h):
    """Cut the line a-b to the area 0..w by 0..h; None if it lies outside."""
    start, end = 0.0, 1.0
    for p, d, limit in ((a[0], b[0] - a[0], w), (a[1], b[1] - a[1], h)):
        if d == 0:
            if not 0 <= p < limit:
                return None
            continue
        near, far = sorted((-p / d, (limit - 1e-6 - p) / d))
        start, end = max(start, near), min(end, far)
    if start > end:
        return None
    return [tuple(p + (q - p) * f for p, q in zip(a, b)) for f in (start, end)]


def draw_stroke(cv, plot, a, b, style, dotted=False, front=False):
    """Draw a line between two dots, behind the candles. Returns False if out of view."""
    ends = clip(a, b, plot.w * 2, plot.h * 4)
    if not ends:
        return False
    (x0, y0), (x1, y1) = ends
    braille, steps = Braille(plot.w, plot.h), max(1, math.ceil(max(abs(x1 - x0), abs(y1 - y0))))
    for i in range(steps + 1):
        if not dotted or i % 5 < 2:
            braille.dot(int(x0 + (x1 - x0) * i / steps), int(y0 + (y1 - y0) * i / steps), style)
    for (cx, cy), (bits, _) in braille.cells.items():
        under = cv.chars[plot.y + cy][plot.x + cx]
        if under in "█▀▄" and not front:
            continue
        if 0x2800 <= ord(under) < 0x2900:
            bits |= ord(under) - 0x2800
        cv.put(plot.x + cx, plot.y + cy, chr(0x2800 + bits), style)
    return True


def line_value(plot, line, position):
    """The price of a trend line at a position, or None if it is vertical."""
    (t0, p0), (t1, p1) = line["from"], line["to"]
    i0, i1 = plot.position(t0), plot.position(t1)
    return p0 + (p1 - p0) * (position - i0) / (i1 - i0) if i1 > i0 else None


def draw_line(cv, plot, line, fmt, chosen=False, levels_only=False):
    """Draw one trend line or horizontal line. Returns False if out of view."""
    style, label = paint("text" if chosen else "drawing", ";1" if chosen else ""), None
    if "price" in line:
        label, y = line["price"], plot.dot(0, line["price"])[1]
        seen = draw_stroke(cv, plot, (0, y), (plot.w * 2 - 1, y), style, front=chosen)
    elif levels_only:
        return False
    else:
        a, b = (plot.dot(plot.position(t), price) for t, price in (line["from"], line["to"]))
        seen = draw_stroke(cv, plot, a, b, style, front=chosen)
        if line["extend"] and b[0] > a[0]:
            label = line_value(plot, line, plot.count - 0.5)  # where the line is now
            if b[0] < plot.w * 2:
                far = plot.w * 2, a[1] + (b[1] - a[1]) * (plot.w * 2 - a[0]) / (b[0] - a[0])
                seen = draw_stroke(cv, plot, b, far, style, dotted=True, front=chosen) or seen
        for dot_x, dot_y in (a, b) if chosen else ():
            if 0 <= dot_x < plot.w * 2 and 0 <= dot_y < plot.h * 4:
                cv.put(plot.x + int(dot_x / 2), plot.y + int(dot_y / 4), "●", style)
    if label is not None and plot.scale.lo < label < plot.scale.hi:
        cv.put(plot.x + plot.w + 1, plot.y + plot.scale.at(label), fmt(label), style)
    return seen


class Pen:
    """Drawing mode: the crosshair, and the line being drawn or selected."""

    def __init__(self):
        self.tool, self.snap, self.side = "trend", True, max
        self.at = self.start = None  # (time, price) of the crosshair and the first point
        self.cell = None             # where the mouse is; None once the arrow keys are used
        self.pressed = None          # where a mouse press set the first point
        self.chosen = None           # number of the selected line
        self.held = False            # the chart was paused to make aiming easier
        self.plot = None

    def follow(self, plot):
        """Keep the crosshair in place on a freshly drawn chart."""
        self.plot = plot
        if self.cell and self.point(*self.cell):
            return
        self.cell = None
        i = math.floor(plot.position(self.at[0])) if self.at else plot.count - 1
        self.aim(max(0, min(plot.count - 1, i)))

    def aim(self, i, price=None):
        """Put the crosshair on candle i, at a price or at its high or low."""
        candle = self.plot.candle(i)
        if self.snap:
            levels = [candle[C]] if self.plot.closes else [candle[L], candle[H]]
            if price is not None and len(levels) > 1:
                self.side = max if price > sum(levels) / 2 else min
            price = self.side(levels)
        elif price is None:
            price = self.at[1] if self.at else candle[C]
        self.at = self.plot.time(i), price

    def point(self, col, row):
        """Aim at a screen position. Returns False if it is outside the chart."""
        plot = self.plot
        if not plot or not (0 <= col - plot.x < plot.w and 0 <= row - plot.y < plot.h):
            return False
        self.cell = col, row
        self.aim(plot.candle_at(col - plot.x), plot.price_at(row - plot.y))
        return True

    def step(self, across, up, view):
        """Move with the arrow keys, scrolling the Live view when needed."""
        plot, self.cell = self.plot, None
        i = math.floor(plot.position(self.at[0])) + across
        first, total = plot.layout.first, len(plot.times)
        if view.range == "Live":
            i = max(-first, min(total - first - 1, i))
            shift = min(i, 0) or max(i - plot.count + 1, 0)
            if shift:
                last = first + plot.count - 1 + shift
                view.anchor = plot.times[last] if self.held or last < total - 1 else None
        else:
            i = max(0, min(plot.count - 1, i))
        price = None
        if up and self.snap:
            self.side = max if up > 0 else min
        elif up:
            row = (plot.scale.hi - plot.scale.lo) / plot.h
            price = min(plot.scale.hi, max(plot.scale.lo, self.at[1] + up * row))
        self.aim(i, price)

    def draw(self, cv, fmt, time_row):
        plot, style = self.plot, paint("flat")
        if self.start and self.tool == "trend":
            ends = sorted((self.start, self.at))
            draw_line(cv, plot, {"from": ends[0], "to": ends[1], "extend": False}, fmt, chosen=True)
        dot_x, dot_y = plot.dot(plot.position(self.at[0]), self.at[1])
        col, row = max(0, min(plot.w - 1, int(dot_x / 2))), max(0, min(plot.h - 1, int(dot_y / 4)))
        for r in range(plot.h):
            if cv.chars[plot.y + r][plot.x + col] in " ·╌-":
                cv.put(plot.x + col, plot.y + r, "│", style)
        for c in range(plot.w):
            if cv.chars[plot.y + row][plot.x + c] in " ·╌-":
                cv.put(plot.x + c, plot.y + row, "─", style)
        cv.put(plot.x + col, plot.y + row, "┼", paint("accent", ";1"))
        cv.put(plot.x + plot.w, plot.y + row, f" {fmt(self.at[1])} ", paint("accent", ";7"))
        if time_row is not None:
            stamp = time.localtime(plot.candle(math.floor(plot.position(self.at[0])))[T])
            text = time.strftime(" %d %b %Y " if plot.step >= 86400 else " %d %b %H:%M:%S " if plot.step < 60
                                 else " %d %b %H:%M ", stamp)
            left = plot.x + max(0, min(plot.w - len(text), col - len(text) // 2))
            for at, way in ((left - 1, -1), (left + len(text), 1)):  # remove half-covered labels
                while 0 <= at < cv.cols and cv.chars[time_row][at] != " ":
                    cv.chars[time_row][at] = " "
                    at += way
            cv.put(left, time_row, text, paint("accent", ";7"))

    def hint(self, lines, fmt):
        """The help text for the bottom row."""
        if self.start:
            return "Second point: click or Enter   ←→↑↓ aim   Esc cancel"
        if self.chosen is not None and self.chosen < len(lines):
            line = lines[self.chosen]
            where = fmt(line["price"]) if "price" in line else f"{fmt(line['from'][1])} → {fmt(line['to'][1])}"
            extend = "" if "price" in line else f"   e extend {'off' if line['extend'] else 'on'}"
            return (f"Line {self.chosen + 1} of {len(lines)} selected, {where}:   Esc done   x delete{extend}   "
                    "Tab next   u undo   (click to draw another)")
        tool = "Trend line, first point" if self.tool == "trend" else "Horizontal line"
        other = "h horizontal" if self.tool == "trend" else "t trend line"
        return (f"{tool}: click or Enter   ←→↑↓ aim   Esc done   {other}   p type a price   s snap {'off' if self.snap else 'on'}"
                "   Tab select   ? help")


def load_lines(path):
    """Read {symbol: [{"price": p} or {"from": [time, price], "to": ..., "extend": true}]}."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    try:
        result = {}
        for symbol, lines in data.items():
            result[symbol] = []
            for line in lines:
                if "price" in line:
                    line = {"price": float(line["price"])}
                    numbers = [line["price"]]
                else:
                    (t0, p0), (t1, p1) = sorted((line["from"], line["to"]))
                    numbers = [float(n) for n in (t0, p0, t1, p1)]
                    line = {"from": numbers[:2], "to": numbers[2:], "extend": bool(line.get("extend", True))}
                if not all(math.isfinite(n) for n in numbers):
                    raise ValueError("not a number")
                result[symbol].append(line)
        return result
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise ValueError(f"not a valid list of lines ({e})")


def store_lines(path, symbol, lines):
    """Save one symbol's lines, keeping what other windows saved for the rest."""
    data = load_lines(path)
    data[symbol] = lines
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".new", "w") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".new", path)


# ---------- Screens ----------

def price_format(stock):
    return f"{{:,.{stock.hint}f}}".format


def change_text(stock, extended):
    """Return (text, colour name) for the day's change."""
    price, base = stock.price(extended), stock.base(extended)
    if not price or not base:
        return "", "flat"
    diff = price - base
    return f"{diff:+,.{stock.hint}f} ({diff / base:+.2%})", "up" if diff >= 0 else "down"


def draw_chart(cv, stock, view, x, y, w, h, compact=False, active=False, status="", pen=None):
    """Draw one symbol's chart in a rectangle."""
    fmt, price = price_format(stock), stock.price(view.extended)
    change, color = change_text(stock, view.extended)
    title = [(f" {stock.symbol} ", "1;7" if active and compact else "1")]
    if stock.name and not compact:
        title.append((stock.name + "  ", paint("flat")))
    if price:
        title.append((f" {fmt(price)}  {change}", paint(color, ";1")))
    if not compact:
        title += [("  " + SESSIONS.get(stock.session, ""), paint("accent")), ("  " + status, paint("flat"))]
    cv.spans(x, y, title, x + w)

    bars, old = stock.history(view)
    if not bars or price is None:
        text = stock.error or "Loading…"
        cv.put(x + max(0, (w - len(text)) // 2), y + h // 2, text, paint("flat"), x + w)
        return
    axis_w = max(len(fmt(price)), len(fmt(max(b[H] for b in bars[-500:])))) + 3
    plot_w, top = w - axis_w, y + (1 if compact else 3)
    plot_h = h - (top - y) - (1 if view.labels else 0)
    if plot_w < 16 or plot_h < 4:
        cv.put(x, y + 1, "Too small", paint("flat"), x + w)
        return

    layout = Layout(bars, old, view, plot_w, dense=view.chart == "line")
    kagi = view.chart == "kagi"
    rule = view.kagi_rule(stock.symbol)
    if kagi:
        source = bars
        if view.anchor and view.range == "Live":
            source = [b for b in bars if b[T] <= view.anchor] or bars[:1]
        lines = kagi_lines(source, *rule[:3])
        ends = [p for line in lines[-max(1, plot_w // 3):] for p in line[:2]]
        hi, lo = max(ends), min(ends)
    else:
        hi, lo = max(b[H] for b in layout.bars), min(b[L] for b in layout.bars)

    info_x = x
    if not compact:
        info = [(f" High {fmt(hi)}  Low {fmt(lo)}", paint("flat"))]
        if stock.volume:
            label = "Last session's volume" if stock.session == 0 else "Day volume"
            info.append((f"  {label} {human(stock.volume)}", paint("flat")))
        if view.range not in ("Live", "1D"):
            first = bars[0][O]
            info.append((f"  {view.range} {price / first - 1:+.2%}", paint(tone(first, price))))
        held = view.holdings.get(stock.symbol)
        if held:
            quantity, average = held["quantity"], held["average_price"]
            gain = (price - average) * quantity
            info.append((f"  Holding {quantity:g} at {fmt(average)}", paint("flat")))
            info.append((f"  {gain:+,.2f} ({price / average - 1:+.2%})", paint(tone(0, gain))))
        if kagi:
            info.append((f"  Kagi reversal {rule[3]}", paint("accent")))
        info_x = cv.spans(x, y + 1, info, x + w)

    pane = "price" if kagi else view.pane
    volume_h = plot_h if pane == "volume" else max(2, plot_h // 5) if pane == "price+volume" else 0
    price_h = plot_h - volume_h
    stamps = [(layout.x(i), b[T], "%H:%M" if i < layout.old else None) for i, b in enumerate(layout.bars)]

    if price_h:
        live_edge = not (view.anchor and view.range == "Live")
        if live_edge:
            hi, lo = max(hi, price), min(lo, price)
        base = stock.base(view.extended) if view.close_line and not kagi else None
        if base and view.range == "1D":
            hi, lo = max(hi, base), min(lo, base)
        scale = Scale(lo, hi, price_h, abs(price) * 0.00005)
        draw_axis(cv, x, top, plot_w, scale, fmt, 4)
        if base and view.range in ("Live", "1D") and scale.lo < base < scale.hi:
            draw_dashes(cv, x, top + scale.at(base), plot_w, paint("flat"), "-")
            cv.put(x + plot_w + 1, top + scale.at(base), fmt(base), paint("text"))
        if live_edge:
            draw_dashes(cv, x, top + scale.at(price), plot_w, paint("accent"))
        if layout.old and layout.old < len(layout.bars):
            for r in range(price_h):
                cv.put(x + max(0, layout.x(layout.old) - 1), top + r, "┊", paint("flat"))
        if kagi:
            stamps = draw_kagi(cv, x, top, plot_w, price_h, lines, scale)
        elif view.chart == "line":
            braille = Braille(plot_w, price_h)
            start = base if base and view.range in ("Live", "1D") else layout.bars[0][O]
            braille.line([(layout.dot_x(i), scale.at(b[C], 4)) for i, b in enumerate(layout.bars)],
                         paint("up" if layout.bars[-1][C] >= start else "down"))
            braille.draw(cv, x, top)
        else:
            draw_candles(cv, x, top, layout, scale)
        drawn = view.lines.get(stock.symbol, [])
        if drawn or pen:
            plot = Plot(x, top, price_h, layout, scale, view)
            chosen = pen.chosen if pen else None
            order = sorted(range(len(drawn)), key=lambda i: i == chosen)  # the selected one on top
            hidden = sum(not draw_line(cv, plot, drawn[i], fmt, i == chosen, kagi) for i in order)
            if drawn and not compact:
                text = f"  {len(drawn)} line{'s' if len(drawn) > 1 else ''} drawn"
                cv.put(info_x, y + 1, text + (f", {hidden} out of view" if hidden else ""), paint("drawing"), x + w)
        if live_edge:
            cv.put(x + plot_w, top + scale.at(price), f" {fmt(price)} ", paint(color, ";7"))
    if volume_h:
        draw_volume(cv, x, top + price_h, volume_h, layout, view.extended)
    if view.labels:
        step = INTERVALS[view.interval][0] if view.range == "Live" else 60
        draw_times(cv, x, top + plot_h, plot_w, stamps, step)
    if pen and price_h:
        pen.follow(plot)
        pen.draw(cv, fmt, top + plot_h if view.labels else None)


def draw_compare(cv, stocks, current, view, x, y, w, h):
    """All symbols as % change lines on the current symbol's time axis."""
    bars, old = stocks[current].history(view)
    if not bars:
        cv.put(x + 2, y + h // 2, stocks[current].error or "Loading…", paint("flat"))
        return
    axis_w, top = 18, y + 2
    plot_w, plot_h = w - axis_w, h - 2 - (1 if view.labels else 0)
    if plot_w < 16 or plot_h < 4:
        cv.put(x, y, "Window too small", paint("flat"))
        return
    layout = Layout(bars, old, view, plot_w, dense=True)
    # Each point is priced at the end of its candle: just before the next starts.
    ends = [b[T] - 1 for b in layout.bars[1:]] + [float("inf")]
    if view.anchor and view.range == "Live":
        ends[-1] = layout.bars[-1][T]
    lines = []
    for i, stock in enumerate(stocks):
        own, _ = stock.history(view)
        if not own:
            continue
        times = [b[T] for b in own]
        values = []
        for end in ends:
            at = bisect.bisect_right(times, end) - 1
            values.append(own[at][C] if at >= 0 else None)
        first = next((v for v in values if v), None)
        if first:
            lines.append((stock, sgr(LINE_COLORS[i % len(LINE_COLORS)]),
                          [v and (v / first - 1) * 100 for v in values]))
    if not lines:
        return
    flat = [v for _, _, values in lines for v in values if v is not None]
    scale = Scale(min(flat), max(flat), plot_h, 0.002)
    digits = 2 if scale.hi - scale.lo > 0.1 else 3
    draw_axis(cv, x, top, plot_w, scale, lambda v: f"{v:+.{digits}f}%", 4)
    if scale.lo < 0 < scale.hi:
        draw_dashes(cv, x, top + scale.at(0), plot_w, paint("flat"), "-")
    braille = Braille(plot_w, plot_h)
    for _, style, values in lines:
        braille.line([None if v is None else (layout.dot_x(i), scale.at(v, 4))
                      for i, v in enumerate(values)], style)
    braille.draw(cv, x, top)
    taken = set()
    for stock, style, values in sorted(lines, key=lambda item: -item[2][-1]):
        row = scale.at(values[-1])
        row = next((r for d in range(plot_h) for r in (row + d, row - d)
                    if 0 <= r < plot_h and r not in taken), row)
        taken.add(row)
        cv.put(x + plot_w, top + row, f" {stock.symbol[:8]} {values[-1]:+.{digits}f}% ".ljust(axis_w), style + ";1")
    step = INTERVALS[view.interval if view.range == "Live" else RANGES[view.range][0]][0]
    start = time.strftime("%d %b %Y" if step >= 86400 else "%d %b %H:%M:%S", time.localtime(layout.bars[0][T]))
    cv.put(x, y, f" Compare: % change since {start}, using {stocks[current].symbol}'s trading hours",
           paint("flat"), x + w)
    if view.labels:
        stamps = [(layout.x(i), b[T], "%H:%M" if i < layout.old else None) for i, b in enumerate(layout.bars)]
        draw_times(cv, x, top + plot_h, plot_w, stamps,
                   INTERVALS[view.interval][0] if view.range == "Live" else 60)


def draw_grid(cv, stocks, current, view, x, y, w, h):
    """Several charts side by side, as many as fit legibly."""
    best = 1, 1
    for cols in range(1, max(1, w // 38) + 1):
        for rows in range(1, max(1, h // 9) + 1):
            fits, best_fits = min(cols * rows, len(stocks)), min(best[0] * best[1], len(stocks))
            # Prefer more charts, then fewer empty slots, then roughly even shapes.
            if (fits, -cols * rows, -abs(w / cols - 2.5 * h / rows)) > \
                    (best_fits, -best[0] * best[1], -abs(w / best[0] - 2.5 * h / best[1])):
                best = cols, rows
    cols, rows = best
    first = current // (cols * rows) * (cols * rows)
    for i, stock in enumerate(stocks[first:first + cols * rows]):
        left, right = i % cols * w // cols, (i % cols + 1) * w // cols
        top, bottom = i // cols * h // rows, (i // cols + 1) * h // rows
        draw_chart(cv, stock, view, x + left, y + top, right - left - 1, bottom - top,
                   compact=True, active=first + i == current)


def draw_summary(cv, stocks, current, view, x, y, w, h):
    """A list of every symbol with its numbers and a small chart."""
    block, text_w = 4, 48
    visible = max(1, h // block)
    first = max(0, min(current - visible // 2, len(stocks) - visible))
    for i, stock in enumerate(stocks[first:first + visible]):
        top, fmt = y + i * block, price_format(stock)
        chosen, price = first + i == current, stock.price(view.extended)
        change, color = change_text(stock, view.extended)
        cv.put(x, top, "▌" if chosen else " ", paint("accent"))
        cv.put(x, top + 1, "▌" if chosen else " ", paint("accent"))
        cv.spans(x + 2, top, [(stock.symbol + "  ", "1"), (stock.name, paint("flat"))], x + text_w - 2)
        if price is None:
            cv.put(x + 2, top + 1, stock.error or "Loading…", paint("flat"), x + w)
            continue
        cv.put(x + 2, top + 1, f"{fmt(price)}  {change}", paint(color, ";1"), x + text_w - 2)
        day = f"H {fmt(stock.day_high)}  L {fmt(stock.day_low)}  " if stock.day_high and stock.day_low else ""
        prev = "Prev day  " if stock.session == 0 else ""
        cv.put(x + 2, top + 2, f"{prev}{day}Vol {human(stock.volume)}", paint("flat"), x + text_w - 2)
        bars, old = stock.history(view)
        plot_w = w - text_w - 1
        if bars and plot_w >= 12:
            layout = Layout(bars, old, view, plot_w, dense=True)
            closes = [b[C] for b in layout.bars]
            scale = Scale(min(closes), max(closes), 3, price * 0.00005)
            braille = Braille(plot_w, 3)
            braille.line([(layout.dot_x(n), scale.at(c, 4)) for n, c in enumerate(closes)],
                         paint("up" if closes[-1] >= closes[0] else "down"))
            braille.draw(cv, x + text_w, top)
        elif plot_w >= 12:
            cv.put(x + text_w, top + 1, "Loading…", paint("dim"))


class Options:
    """The option chain screen for one symbol."""

    def __init__(self, stock, loader):
        self.stock, self.loader = stock, loader
        self.dates, self.date, self.chains, self.side, self.row = None, 0, {}, "calls", None

    def current(self):
        """Return (contracts, loaded) for the chosen date and side."""
        date = self.dates[self.date] if self.dates else None
        found = self.chains.get(date)
        if self.dates != [] and (not found or time.time() - found[0] > 30):
            self.loader.request((self.stock.symbol, "options", date), lambda: self._load(date))
        return (found[1].get(self.side) or [], True) if found else ([], False)

    def _load(self, date):
        data = fetch_options(self.stock.symbol, date)
        chain = data["options"][0] if data["options"] else {}
        if date is None and data["expirationDates"]:
            date = data["expirationDates"][0]
        self.chains[date] = (time.time(), chain)
        if self.dates is None:
            self.dates = data["expirationDates"]

    def key(self, key):
        count = len(self.current()[0])
        if key == "tab":
            self.side, self.row = "puts" if self.side == "calls" else "calls", None
        elif key in ("left", "right") and self.dates:
            self.date = (self.date + (1 if key == "right" else -1)) % len(self.dates)
            self.row = None
        elif key in ("up", "down") and count:
            self.row = min(count - 1, max(0, (self.row or 0) + (1 if key == "down" else -1)))

    def draw(self, cv, view, x, y, w, h):
        rows, loaded = self.current()
        stock, price = self.stock, self.stock.price(view.extended)
        fmt = price_format(stock)
        parts = [(f" {stock.symbol} options  ", "1")]
        if price:
            parts.append((f"{fmt(price)}   ", paint("flat")))
        for side in ("calls", "puts"):
            parts += [(f" {side} ", "1;7" if side == self.side else paint("flat")), (" ", "")]
        cv.spans(x, y, parts, x + w)
        if self.dates == []:
            cv.put(x + 1, y + 2, f"Yahoo lists no options for {stock.symbol}", paint("flat"))
            return
        if not self.dates or not loaded:
            cv.put(x + 1, y + 2, "Loading…", paint("flat"))
            return
        first = max(0, min(self.date - (h - 2) // 2, len(self.dates) - (h - 2)))
        for i, date in enumerate(self.dates[first:first + h - 2]):
            text = time.strftime(" %d %b %Y ", time.gmtime(date))
            cv.put(x, y + 2 + i, text, "7" if first + i == self.date else paint("flat"))
        head = f"{'Strike':>10}{'Last':>10}{'Change':>10}{'Bid':>10}{'Ask':>10}{'Volume':>9}{'Open int':>10}{'Impl vol':>10}"
        cv.put(x + 15, y + 2, head, paint("accent"), x + w)
        if not rows:
            cv.put(x + 16, y + 4, f"No {self.side} for this date", paint("flat"))
            return
        if self.row is None:
            self.row = min(range(len(rows)), key=lambda i: abs(rows[i]["strike"] - (price or 0)))
        self.row = min(self.row, len(rows) - 1)
        space = h - 3
        first = max(0, min(self.row - space // 2, len(rows) - space))
        for i, r in enumerate(rows[first:first + space]):
            change = r.get("percentChange") or 0
            text = (f"{r['strike']:>10,.2f}{r.get('lastPrice') or 0:>10,.2f}{change:>+9.1f}%"
                    f"{r.get('bid') or 0:>10,.2f}{r.get('ask') or 0:>10,.2f}{human(r.get('volume') or 0):>9}"
                    f"{human(r.get('openInterest') or 0):>10}{r.get('impliedVolatility') or 0:>10.1%}")
            style = paint(tone(0, change), ";1" if r.get("inTheMoney") else "")
            cv.put(x + 15, y + 3 + i, text, style + (";7" if first + i == self.row else ""), x + w)


HELP = """
 Views                                    Chart
   s       summary of all symbols           c       candles / line / Kagi
   m       compare: % change together       v       price / price + volume / volume
   g       grid: charts side by side        p       pre-market and after-hours on / off
   o       option chain                     l       previous close line on / off
   Esc     back to the chart                x       time labels on / off
   d       draw lines on the chart          e       Kagi reversal amount

 Symbols
   Tab     next   (Shift+Tab: previous)   Time
   /       add a symbol                     i / I   next / previous candle size (Live)
   k       remove this symbol               ← / →   range: Live, 1D ... 5Y
   { / }   move this symbol left / right    + / -   wider / narrower candles (Live)
                                            < / >   scroll back / forward (Live)
 App                                        0       jump to the latest price
   w       save settings
   h       key hints on / off             In the option chain
   ?       this help                        Tab     calls / puts
   q       quit                             ← / →   expiry date     ↑ / ↓   scroll
""".strip("\n").split("\n")

DRAW_HELP = """
 Drawing lines (d or Esc leaves this mode)

   Mouse       click both ends of a trend line, or press, drag and release
   ← → ↑ ↓     move the crosshair      < / >  ten candles at a time
   Enter       set a point             Esc    cancel the line you started

   t           trend line              h      horizontal line
   p           type the price for a horizontal line
   s           snap to each candle's high or low, on / off

   Tab         select a line           x      delete the selected line
   e           extend it to the right, on / off
   u           undo the last change

   i / I  candle size     + / -  zoom     scroll wheel or < / >  move in time
   0      latest price

 Charts with candles under 1 minute pause while you draw.
 Lines save themselves. If clicks do nothing in the Mac's Terminal app,
 turn on View > Allow Mouse Reporting.
""".strip("\n").split("\n")


# ---------- App ----------

KEYS = {
    "\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left",
    "\x1bOA": "up", "\x1bOB": "down", "\x1bOC": "right", "\x1bOD": "left",
    "\x1b[3~": "delete", "\x1b[Z": "backtab", "\x1b[1;2D": "<", "\x1b[1;2C": ">", "\x1b[1;5D": "{", "\x1b[1;5C": "}",
    "\t": "tab", "\r": "enter", "\n": "enter", "\x7f": "backspace", "\x08": "backspace", "\x1b": "esc",
}


# Clicks, drags, movement; with positions as plain numbers
MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[?1006l"


def split_keys(text):
    """Turn raw terminal input into key names, and mouse reports into tuples."""
    for part in re.findall(r"\x1b\[<?[0-9;]*[A-Za-z~]|\x1bO[A-Z]|.", text, re.S):
        mouse = re.fullmatch(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])", part)
        if mouse:  # (button, column, row, pressed)
            yield int(mouse[1]), int(mouse[2]) - 1, int(mouse[3]) - 1, mouse[4] == "M"
        else:
            yield KEYS.get(part, part if len(part) == 1 else "")


class App:
    def __init__(self, symbols, view, config_path):
        self.view, self.config_path = view, config_path
        self.loader, self.feed = Loader(), Feed()
        self.stocks, self.current = [], 0
        self.options, self.before_help = None, "chart"
        self.lines_path = os.path.join(os.path.dirname(config_path), "lines.json")
        self.pen, self.undo = None, []  # drawing mode; (symbol, its lines before a change)
        self.prompt = None  # (label, text so far, function to call with the text)
        self.message, self.message_until = "", 0
        self.pending = set()  # added by hand: dropped again if Yahoo doesn't know them
        for symbol in symbols:
            self.add(symbol)
        self.current = 0

    @property
    def stock(self):
        return self.stocks[self.current] if self.stocks else None

    def say(self, text):
        self.message, self.message_until = text, time.time() + 5

    def add(self, symbol):
        symbol = clean(symbol).strip().upper()
        if not symbol:
            return
        for i, stock in enumerate(self.stocks):
            if stock.symbol == symbol:
                self.current = i
                return
        self.stocks.append(Stock(symbol, self.loader))
        self.current = len(self.stocks) - 1
        self.feed.add(self.stock)

    def add_many(self, text):
        for symbol in re.split(r"[\s,]+", text):
            if symbol:
                self.add(symbol)
                self.pending.add(self.stock.symbol)

    def remove(self, stock):
        if self.pen:
            self.stop_drawing()
        self.stocks.remove(stock)
        self.feed.remove(stock)
        self.current = max(0, min(self.current, len(self.stocks) - 1))

    def move(self, step):
        to = self.current + step
        if 0 <= to < len(self.stocks):
            s = self.stocks
            s[self.current], s[to] = s[to], s[self.current]
            self.current = to

    def set_kagi(self, text):
        if parse_kagi(text):
            self.view.kagi.setdefault(self.stock.symbol, {})[self.view.label()] = text.strip()
        elif text.strip():
            self.say('Use a percentage or a price, like "2%" or "1.50 hl"')

    # Drawing lines

    def start_drawing(self):
        view, self.pen = self.view, Pen()
        view.mode = "chart"
        if view.chart == "kagi":
            view.chart = "candle"
            self.say("Switched to candles: Kagi charts have no even time axis to draw on")
        if view.pane == "volume":
            view.pane = "price+volume"
        try:
            view.lines.update(load_lines(self.lines_path))  # another window may have changed them
        except (OSError, ValueError) as e:
            self.say(f"Could not read {self.lines_path}: {e}")

    def stop_drawing(self):
        if self.pen.held:
            self.view.anchor = None
        self.pen = None

    def change_lines(self, lines):
        symbol = self.stock.symbol
        self.undo.append((symbol, self.view.lines.get(symbol, [])))
        self.set_lines(symbol, lines)

    def set_lines(self, symbol, lines):
        self.view.lines[symbol] = lines
        try:
            store_lines(self.lines_path, symbol, lines)
        except (OSError, ValueError) as e:
            self.say(f"Could not save the lines: {e}")

    def add_line(self, line):
        lines = self.view.lines.get(self.stock.symbol, []) + [line]
        self.change_lines(lines)
        self.pen.chosen, self.pen.start = len(lines) - 1, None

    def add_level(self, text):
        try:
            price = float(text.replace(",", "").strip(" $"))
        except ValueError:
            price = 0
        if 0 < price < float("inf"):
            self.add_line({"price": price})
        elif text.strip():
            self.say("Type a price, like 125.50")

    def set_point(self):
        """Enter or a click: use the crosshair's position."""
        pen = self.pen
        t, price = pen.at[0], round(pen.at[1], 6)
        if pen.tool == "level":
            self.add_line({"price": price})
        elif pen.start is None:
            pen.start, pen.chosen = (t, price), None
        elif pen.start == (t, price):
            self.say("Choose a different place for the second point")
        else:
            first, second = sorted((pen.start, (t, price)))
            self.add_line({"from": list(first), "to": list(second), "extend": True})

    def draw_key(self, key):
        """Handle a key in drawing mode. Returns False for keys it doesn't use."""
        pen, view = self.pen, self.view
        lines = view.lines.get(self.stock.symbol, [])
        chosen = pen.chosen if pen.chosen is not None and pen.chosen < len(lines) else None
        moves = {"left": (-1, 0), "right": (1, 0), "up": (0, 1), "down": (0, -1), "<": (-10, 0), ">": (10, 0)}
        if key == "esc" and pen.start:
            pen.start = None
        elif key in ("esc", "d", "q"):
            self.stop_drawing()
        elif key in moves:
            if pen.plot:
                pen.step(*moves[key], view)
        elif key in ("enter", " "):
            if pen.plot:
                self.set_point()
        elif key in ("t", "h"):
            pen.tool, pen.start, pen.chosen = "trend" if key == "t" else "level", None, None
        elif key == "s":
            pen.snap = not pen.snap
        elif key == "p":
            self.prompt = (f"Horizontal line on {self.stock.symbol} at price", "", self.add_level)
        elif key in ("tab", "backtab"):
            pen.start = None
            if not lines:
                self.say(f"No lines drawn on {self.stock.symbol} yet")
            elif chosen is None:
                pen.chosen = len(lines) - 1 if key == "tab" else 0
            else:
                pen.chosen = (chosen + (-1 if key == "tab" else 1)) % len(lines)
        elif key in ("x", "backspace", "delete", "e"):
            if chosen is None:
                self.say("Press Tab to select a line first")
            elif key != "e":
                self.change_lines(lines[:chosen] + lines[chosen + 1:])
                pen.chosen = None
            elif "extend" in lines[chosen]:
                changed = dict(lines[chosen], extend=not lines[chosen]["extend"])
                self.change_lines(lines[:chosen] + [changed] + lines[chosen + 1:])
        elif key == "u":
            if self.undo:
                symbol, before = self.undo.pop()
                self.set_lines(symbol, before)
                pen.chosen = None
                if symbol != self.stock.symbol:
                    self.say(f"Undid the last change on {symbol}")
            else:
                self.say("Nothing to undo")
        else:
            return key not in ("i", "I", "+", "=", "-", "0", "l", "w", "?")
        return True

    def mouse(self, button, col, row, pressed):
        pen = self.pen
        if button & 64:
            if self.view.range == "Live" and button & 3 < 2:
                self.scroll(-1 if button & 3 == 0 else 1, 2)
        elif not pen.point(col, row) or button & 32 or button & 3:
            return  # outside the chart, only moving, or not the left button
        elif pressed:
            started = pen.start is None and pen.tool == "trend"
            self.set_point()
            pen.pressed = (col, row) if started else None
        elif pen.pressed and pen.start and pen.pressed != (col, row):
            self.set_point()  # released after dragging
            pen.pressed = None

    def scroll(self, direction, candles=None):
        view = self.view
        if view.range != "Live":
            self.say("Scrolling works in the Live view")
            return
        bars, _ = self.stock.history(view)
        if not bars:
            return
        times = [b[T] for b in bars]
        at = bisect.bisect_right(times, view.anchor) - 1 if view.anchor else len(bars) - 1
        at += direction * (candles or max(1, 30 // view.width))
        view.anchor = times[max(0, at)] if at < len(bars) - 1 else None

    def save(self):
        view = self.view
        config = load_config(self.config_path)
        config.update(symbols=[s.symbol for s in self.stocks], range=view.range, interval=view.interval,
                      chart=view.chart, pane=view.pane, extended=view.extended, width=view.width,
                      labels=view.labels, close_line=view.close_line, hints=view.hints, kagi=view.kagi)
        try:
            os.makedirs(os.path.dirname(self.config_path) or ".", exist_ok=True)
            with open(self.config_path, "w") as f:
                json.dump(config, f, indent=2)
            self.say(f"Saved to {self.config_path}")
        except OSError as e:
            self.say(f"Could not save: {e}")

    def key(self, key):
        """Handle one key press or mouse report. Returns False to quit."""
        view = self.view
        if isinstance(key, tuple):
            if self.pen and view.mode == "chart" and not self.prompt:
                self.mouse(*key)
            return True
        if self.prompt:
            label, text, done = self.prompt
            if key == "enter":
                self.prompt = None
                done(text)
            elif key == "esc":
                self.prompt = None
            elif key == "backspace":
                self.prompt = (label, text[:-1], done)
            elif len(key) == 1 and key.isprintable():
                self.prompt = (label, text + key, done)
            return True
        if view.mode == "help":
            view.mode = self.before_help
            return True
        if self.pen and self.draw_key(key):
            return True
        if key == "q":
            if view.mode == "options":
                view.mode = "chart"
                return True
            return False
        if key == "/":
            self.prompt = ("Add symbols (e.g. AAPL BTC-USD)", "", self.add_many)
            return True
        if key == "?":
            self.before_help, view.mode = view.mode, "help"
            return True
        if not self.stocks:
            return True
        if view.mode == "options" and key in ("tab", "left", "right", "up", "down"):
            self.options.key(key)
            return True

        toggles = {"p": "extended", "l": "close_line", "x": "labels", "h": "hints"}
        modes = {"s": "summary", "m": "compare", "g": "grid"}
        if key in toggles:
            setattr(view, toggles[key], not getattr(view, toggles[key]))
            if key == "p":
                self.say("Pre-market and after-hours " + ("on" if view.extended else "off"))
        elif key in modes:
            view.mode = "chart" if view.mode == modes[key] else modes[key]
        elif key == "o":
            if view.mode == "options":
                view.mode = "chart"
            else:
                view.mode, self.options = "options", Options(self.stock, self.loader)
        elif key in ("esc", "enter"):
            view.mode = "chart"
        elif key in ("tab", "down") or key in ("backtab", "up"):
            self.current = (self.current + (1 if key in ("tab", "down") else -1)) % len(self.stocks)
            if view.mode == "options":
                self.options = Options(self.stock, self.loader)
        elif key == "k":
            self.remove(self.stock)
            if view.mode == "options":
                view.mode = "chart"
        elif key in "{}":
            self.move(1 if key == "}" else -1)
        elif key in ("left", "right"):
            names = list(RANGES)
            view.range = names[(names.index(view.range) + (1 if key == "right" else -1)) % len(names)]
            view.anchor = None
        elif key in "iI":
            names = list(INTERVALS)
            if view.range == "Live":
                view.interval = names[(names.index(view.interval) + (1 if key == "i" else -1)) % len(names)]
            view.range, view.anchor = "Live", None
        elif key == "d":
            self.start_drawing()
        elif key == "c":
            view.chart = CHARTS[(CHARTS.index(view.chart) + 1) % len(CHARTS)]
        elif key == "v":
            view.pane = PANES[(PANES.index(view.pane) + 1) % len(PANES)]
            if view.chart == "kagi":
                self.say("Kagi charts have no volume; press c for candles or a line")
        elif key == "e":
            view.chart = "kagi"
            rule = view.kagi_rule(self.stock.symbol)[3]
            self.prompt = (f"Kagi reversal for {self.stock.symbol} at {view.label()}, now {rule} "
                           '(e.g. 2% or 1.50; add "hl" to use highs and lows)', "", self.set_kagi)
        elif key in "+=":
            view.width = min(view.width + 1, 8)
        elif key == "-":
            view.width = max(view.width - 1, 1)
        elif key in "<,":
            self.scroll(-1)
        elif key in ">.":
            self.scroll(1)
        elif key == "0":
            view.anchor = None
        elif key == "w":
            self.save()
        return True

    def status(self):
        if self.pen:
            return "paused while drawing" if self.pen.held else "drawing"
        if self.view.anchor and self.view.range == "Live":
            return "scrolled back, 0 = latest"
        if self.feed.status != "live":
            return self.feed.status + "…"
        if self.stock.last_tick is None:
            return "waiting for a trade"
        return f"updated {int(time.time() - self.stock.last_tick)}s ago"

    def draw(self, cols, rows):
        cv, view = Canvas(cols, rows), self.view
        for stock in list(self.stocks):
            if stock.meta is None and not stock.error:
                stock.get_series("1m", "5d", view.extended)
            stock.advance()
            if stock.symbol in self.pending:
                if stock.error:
                    self.say(stock.error)
                    self.remove(stock)
                if stock.error or stock.meta:
                    self.pending.discard(stock.symbol)

        pen = self.pen if self.stocks else None
        if pen and view.range == "Live" and view.anchor is None and INTERVALS[view.interval][0] < 60:
            bars, _ = self.stock.history(view)  # a chart that shifts every second is hard to aim at
            if bars:
                view.anchor, pen.held = bars[-1][T], True

        # Slide the tabs left when the current one would fall off the screen
        x = min(0, cols - sum(len(s.symbol) + 3 for s in self.stocks[:self.current + 1]))
        for i, stock in enumerate(self.stocks):
            _, color = change_text(stock, view.extended)
            x = cv.put(x, 0, f" {stock.symbol} ", "1;7" if i == self.current else paint(color))
            x = cv.put(x, 0, " ")
        bottom = rows - (2 if view.hints or pen or self.prompt or time.time() < self.message_until else 1)
        area = (0, 1, cols, bottom - 1)
        if view.mode == "help":
            for i, line in enumerate((DRAW_HELP if pen else HELP)[:bottom - 2]):
                cv.put(0, 2 + i, line)
        elif not self.stocks:
            cv.put(2, 2, "No symbols. Press / to add one.")
        elif view.mode == "summary":
            draw_summary(cv, self.stocks, self.current, view, *area)
        elif view.mode == "compare":
            draw_compare(cv, self.stocks, self.current, view, *area)
        elif view.mode == "grid":
            draw_grid(cv, self.stocks, self.current, view, *area)
        elif view.mode == "options":
            self.options.draw(cv, view, *area)
        else:
            if pen:
                pen.plot = None
            draw_chart(cv, self.stock, view, *area, status=self.status(), pen=pen)

        # Range and candle size bar
        x = cv.put(0, bottom, " ")
        for name in RANGES:
            x = cv.put(x, bottom, f" {name} ", "1;7" if name == view.range else paint("flat"))
        if view.range == "Live":
            x = cv.put(x, bottom, "   Candle ", paint("dim"))
            for name in INTERVALS:
                x = cv.put(x, bottom, f" {name} ", "1;7" if name == view.interval else paint("flat"))
        cv.put(x, bottom, f"   {view.chart} · {view.pane} · extended hours {'on' if view.extended else 'off'}",
               paint("dim"))
        if self.prompt:
            x = cv.put(0, rows - 1, f" {self.prompt[0]}: ", paint("accent"))
            x = cv.put(x, rows - 1, self.prompt[1], "1")
            cv.put(x, rows - 1, " ", "7")
        elif time.time() < self.message_until:
            cv.put(0, rows - 1, " " + self.message, paint("accent"))
        elif pen:
            text = pen.hint(view.lines.get(self.stock.symbol, []), price_format(self.stock))
            cv.put(0, rows - 1, " " + text, paint("accent"))
        elif view.hints:
            cv.put(0, rows - 1, " ? help  / add  tab next  ←→ range  i candle  c type  v volume  "
                                "d draw  s summary  m compare  g grid  o options  q quit", paint("flat"))
        return list(cv.lines())

    def run(self):
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        shown, size, mouse, rest = [], None, False, ""
        try:
            tty.setcbreak(fd)
            sys.stdout.write("\x1b[?1049h\x1b[?25l")
            while True:
                if size != os.get_terminal_size():
                    size, shown = os.get_terminal_size(), []
                    sys.stdout.write("\x1b[2J")
                lines = self.draw(size.columns, size.lines)
                # Send only the rows that changed, as one synchronized update.
                changed = [f"\x1b[{i + 1};1H{line}" for i, line in enumerate(lines)
                           if i >= len(shown) or shown[i] != line]
                sys.stdout.write("\x1b[?2026h" + "".join(changed) + "\x1b[?2026l")
                if mouse != bool(self.pen):
                    # Only while drawing: it stops the terminal from selecting text.
                    mouse = bool(self.pen)
                    sys.stdout.write(MOUSE_ON if mouse else MOUSE_OFF)
                sys.stdout.flush()
                shown = lines
                if select.select([fd], [], [], 0.2)[0]:
                    data = os.read(fd, 1024)
                    text = rest + data.decode(errors="ignore")
                    # Fast mouse movement can be cut off mid-report; keep that part for later.
                    cut = r"\x1b(\[<?[0-9;]*)?\Z" if len(data) == 1024 else r"\x1b\[<?[0-9;]*\Z"
                    found = re.search(cut, text)
                    rest = found[0] if found else ""
                    for key in split_keys(text[:len(text) - len(rest)]):
                        if key and not self.key(key):
                            return
        except KeyboardInterrupt:
            pass
        finally:
            sys.stdout.write(MOUSE_OFF + "\x1b[0m\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def load_config(path):
    try:
        with open(path) as f:
            config = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        sys.exit(f"Could not read {path}: {e}")
    if not isinstance(config, dict):
        sys.exit(f"{path} should contain a JSON object")
    return config


def apply_config(view, config, path):
    choices = {"range": RANGES, "interval": INTERVALS, "chart": CHARTS, "pane": PANES}
    for name in ("range", "interval", "chart", "pane", "extended", "width", "labels", "close_line", "hints"):
        if name in config:
            if name in choices and config[name] not in choices[name]:
                sys.exit(f"{path}: {name} should be one of {', '.join(choices[name])}")
            setattr(view, name, config[name])
    try:
        view.width = min(8, max(1, int(view.width)))
        view.kagi = {s.upper(): dict(rules) for s, rules in config.get("kagi", {}).items()}
        view.holdings = {
            s.upper(): {k: float(h[k]) for k in ("quantity", "average_price")}
            for s, h in config.get("holdings", {}).items()
        }
        for name, color in config.get("theme", {}).items():
            if name not in THEME:
                raise ValueError(f"unknown theme colour {name!r}; use {', '.join(THEME)}")
            sgr(color)
            THEME[name] = color
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        sys.exit(f"{path}: problem in kagi, holdings, theme or width: {e}")


def main():
    parser = argparse.ArgumentParser(
        description="Live charts for the terminal, using Yahoo Finance data. Press ? in the app for all keys.")
    parser.add_argument("symbols", nargs="*", help="Yahoo symbols, e.g. NVDA AAPL BTC-USD")
    parser.add_argument("-i", "--interval", choices=INTERVALS, help="candle size for the Live view (default 1s)")
    parser.add_argument("-t", "--range", choices=RANGES, help="start on this range (default Live)")
    parser.add_argument("-c", "--chart", choices=CHARTS, help="chart type (default candle)")
    parser.add_argument("-v", "--volume", action="store_true", help="show volume under the price")
    parser.add_argument("--regular-hours", action="store_true", help="leave out pre-market and after-hours")
    parser.add_argument("--view", choices=["chart", "summary", "compare", "grid"], help="start in this view")
    parser.add_argument("--config", default=CONFIG, help="settings file (default %(default)s)")
    parser.add_argument("--version", action="version", version=f"livechart {__version__}")
    args = parser.parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("Run this directly in a terminal.")

    config, view = load_config(args.config), View()
    apply_config(view, config, args.config)
    if args.interval:
        view.range, view.interval = "Live", args.interval
    view.range = args.range or view.range
    view.chart = args.chart or view.chart
    view.mode = args.view or view.mode
    if args.volume:
        view.pane = "price+volume"
    if args.regular_hours:
        view.extended = False
    symbols = [s for arg in args.symbols for s in arg.split(",")] or config.get("symbols") or ["NVDA"]
    app = App(symbols, view, args.config)
    try:
        view.lines = load_lines(app.lines_path)
    except (OSError, ValueError) as e:
        sys.exit(f"Could not read {app.lines_path}: {e}")
    app.run()


if __name__ == "__main__":
    main()
