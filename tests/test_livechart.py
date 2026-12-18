"""Offline tests: simulated market data, no network. Run with: python3 -m unittest"""
import math
import os
import random
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import livechart as lc  # noqa: E402

START = 1797498000.0 + 3600 * 4  # a pre-market morning in New York


class NoLoad:
    def request(self, *args):
        pass


class NoFeed:
    status = "live"

    def add(self, stock):
        pass

    def remove(self, stock):
        pass


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


def near(test, a, b):
    test.assertLess(abs(a - b), 0.02, (a, b))


class Simulated(unittest.TestCase):
    """Fakes the clock and the data source for one NVDA-like stock."""

    def setUp(self):
        self.clock = Clock()
        patch = mock.patch.object(lc.time, "time", self.clock)
        patch.start()
        self.addCleanup(patch.stop)
        s = lc.Stock("NVDA", NoLoad())
        s.regular, s.regular_base = 123.28, 119.22
        s.extended, s.extended_base = 129.0, 123.28
        s.volume = 304905155
        t0 = int(self.clock.now)
        s.series = {key: lc.Series([[t0 - 60, 128, 129, 127, 129.0, 5]], 60, -18000, key[2])
                    for key in (("1m", "5d", True), ("1m", "5d", False))}
        self.day = lc.Series([[1797431400, 120, 124, 118, 123.28, 300]], 86400, -18000, False)
        s.series[("1d", "2y", False)] = self.day
        self.stock, self.t0 = s, t0

    def tick(self, price, session, change, volume=None):
        tick = {1: b"NVDA", 2: price, 3: int(self.clock.now * 1000) << 1, 7: session, 12: change}
        if volume is not None:
            tick.update({9: volume << 1, 10: price + 1, 11: price - 1})
        self.stock.on_tick(tick)

    def seconds(self, n, *tick, volume_step=None):
        total = self.stock.volume
        for i in range(n):
            self.clock.now += 1
            self.stock.advance()
            if volume_step:
                total += volume_step
            self.tick(*tick, total if volume_step else None)


class TradingDay(Simulated):
    def test_sessions(self):
        s = self.stock
        s.volume = 1000
        self.seconds(60, 130, 0, 6.72)  # pre-market
        near(self, s.price(True), 130)
        near(self, s.price(False), 123.28)
        near(self, s.base(True), 123.28)
        near(self, s.base(False), 119.22)
        self.assertEqual(self.day.bars[0][lc.C], 123.28, "daily candles ignore pre-market")
        self.assertEqual(len(s.series[("1m", "5d", False)].bars), 1)

        total = 1000
        for i in range(180):  # market open
            self.clock.now += 1
            s.advance()
            total += 100
            self.tick(131 + i / 100, 1, 7.72 + i / 100, total)
        near(self, s.price(False), 132.79)
        self.assertEqual(len(self.day.bars), 2)
        minutes = s.series[("1m", "5d", True)].bars
        self.assertEqual(sum(b[lc.V] for b in minutes[1:]), 180 * 100)
        self.assertTrue(all(b[lc.T] % 60 == self.t0 % 60 for b in minutes))

        self.seconds(30, 140, 2, 7.21)  # after hours
        near(self, s.price(True), 140)
        near(self, s.price(False), 132.79)
        near(self, s.base(True), 132.79)
        near(self, self.day.bars[-1][lc.C], 132.79)

        self.clock.now += 3600  # laptop asleep: jump, don't fill an hour of candles
        n = len(s.seconds[True])
        s.advance()
        self.assertEqual(len(s.seconds[True]), n + 1)

    def test_every_view_fits_the_screen(self):
        self.seconds(90, 130, 0, 6.72)
        view = lc.View()
        for interval in lc.INTERVALS:
            view.interval = interval
            for chart in lc.CHARTS:
                view.chart = chart
                for pane in lc.PANES:
                    view.pane = pane
                    for w, h in ((150, 40), (60, 15), (30, 8), (5, 3)):
                        cv = lc.Canvas(w, h)
                        lc.draw_chart(cv, self.stock, view, 0, 0, w, h)
                        lc.draw_grid(cv, [self.stock] * 5, 3, view, 0, 0, w, h)
                        lc.draw_compare(cv, [self.stock] * 2, 0, view, 0, 0, w, h)
                        lc.draw_summary(cv, [self.stock] * 9, 8, view, 0, 0, w, h)
                        self.assertTrue(all(len(row) == w for row in cv.chars))


class Parsing(unittest.TestCase):
    def test_kagi(self):
        bars = [[i, p, p, p, p, 0] for i, p in enumerate([100, 110, 105, 104, 112])]
        lines = lc.kagi_lines(bars, 4, False, False)
        self.assertEqual([(a, b, up) for a, b, up, _, _ in lines],
                         [(100, 110, True), (110, 104, False), (104, 112, True)])
        self.assertEqual(lines[2][3], 110)  # turns thick above the old high
        self.assertEqual(lc.parse_kagi("2%"), (2, True, False))
        self.assertEqual(lc.parse_kagi("1.5 hl"), (1.5, False, True))
        self.assertIsNone(lc.parse_kagi("x"))

    def test_keys_and_mouse(self):
        self.assertEqual(list(lc.split_keys("\x1b[C\x1b[Zq\x1b")), ["right", "backtab", "q", "esc"])
        self.assertEqual(list(lc.split_keys("\x1b[<35;10;5M\x1b[<0;1;1mq\x1b[3~")),
                         [(35, 9, 4, True), (0, 0, 0, False), "q", "delete"])

    def test_clip(self):
        self.assertEqual(lc.clip((-10, -10), (20, 20), 10, 10)[0], (0, 0))
        self.assertIsNone(lc.clip((-5, 0), (0, -5), 10, 10))


def walk(n, step, end, gap=None):
    """Random candles ending at `end`, with overnight gaps every `gap` candles."""
    price, out = 130, []
    t = end - step * n - (60 * 3600 if gap else 0)
    for i in range(n):
        if gap and i and i % gap == 0:
            t += 15 * 3600
        o, price = price, price + random.uniform(-0.5, 0.5)
        out.append([t, o, max(o, price) + 0.1, min(o, price) - 0.1, price, 10])
        t += step
    return out


class Drawing(Simulated):
    def setUp(self):
        super().setUp()
        random.seed(1)
        s, now = self.stock, int(self.clock.now)
        for interval, (step, _, span) in lc.INTERVALS.items():
            if step >= 60:
                s.series[(interval, span, step < 86400)] = lc.Series(
                    walk(400, step, now - now % 60, 78 if step < 3600 else None), step, -18000, step < 86400)
        for span in lc.RANGES.values():
            if span:
                step = lc.INTERVALS[span[0]][0]
                s.series[(span[0], span[1], step < 86400)] = lc.Series(
                    walk(390, step, now - now % 60, 78 if step < 3600 else None), step, -18000, step < 86400)
        s.seconds[True] = walk(300, 1, now)
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = os.path.join(self.folder.name, "lines.json")
        with mock.patch.object(lc, "Loader", NoLoad), mock.patch.object(lc, "Feed", NoFeed):
            self.view = lc.View()
            self.app = lc.App(["NVDA"], self.view, os.path.join(self.folder.name, "config.json"))
        self.app.stocks[0] = s

    def start(self, w=120, h=36):
        self.app.key("d")
        self.app.draw(w, h)
        return self.app.pen, self.app.pen.plot

    def test_draw_in_every_view(self):
        app, view = self.app, self.view
        for w, h in ((120, 36), (70, 20)):
            for span in lc.RANGES:
                for interval in (lc.INTERVALS if span == "Live" else ["1m"]):
                    for chart in ("candle", "line"):
                        for width in (1, 3, 8):
                            with self.subTest(size=(w, h), range=span, interval=interval, chart=chart, width=width):
                                self.draw_once(w, h, span, interval, chart, width)
                                self.assertEqual(lc.load_lines(app.lines_path), view.lines)

    def draw_once(self, w, h, span, interval, chart, width):
        app, view = self.app, self.view
        view.range, view.interval, view.chart, view.width, view.anchor = span, interval, chart, width, None
        view.lines, app.pen = {}, None
        if os.path.exists(app.lines_path):
            os.remove(app.lines_path)
        pen, plot = self.start(w, h)

        # Times and positions convert back and forth, also for candles off screen.
        for i in list(range(plot.count)) + ([-5, -50] if plot.layout.first > 50 else []):
            if plot.layout.group == 1 or i < plot.count - 1:
                self.assertAlmostEqual(plot.position(plot.time(i)), i + 0.5)

        # A click lands on the candle under the mouse, snapped to its high or low.
        for _ in range(10):
            col = random.randrange(plot.x, plot.x + plot.w)
            row = random.randrange(plot.y, plot.y + plot.h)
            app.key((35, col, row, True))
            i = plot.candle_at(col - plot.x)
            self.assertEqual(int(plot.position(pen.at[0])), i)
            bar = plot.candle(i)
            self.assertIn(pen.at[1], (bar[lc.C],) if chart == "line" else (bar[lc.H], bar[lc.L]))

        a, b = (plot.x + plot.w // 2, plot.y + 3), (plot.x + plot.w - 3, plot.y + plot.h - 3)
        app.key((0, *a, True))
        app.key((0, *a, False))
        self.assertIsNotNone(pen.start)
        app.draw(w, h)
        app.key((0, *b, True))
        app.key((0, *b, False))
        app.draw(w, h)
        self.assertEqual(len(view.lines["NVDA"]), 1)
        self.assertIsNone(pen.start)

        app.key((0, *a, True))  # press, drag, release
        app.key((32, a[0] + 3, a[1], True))
        app.key((0, *b, False))
        self.assertEqual(len(view.lines["NVDA"]), 2)

        for key in ["left"] * 5 + ["<"] * 8 + ["right", "up", "down", "s", "up", "up", "left", "enter", ">",
                                                 "enter", "h", "enter", "tab", "e", "tab", "x", "u", "u",
                                                 "backtab", "?", "?"]:
            app.key(key)
            app.draw(w, h)
        app.key("p")
        for char in "131.5":
            app.key(char)
        app.key("enter")
        self.assertIn({"price": 131.5}, view.lines["NVDA"])
        app.key("esc")
        self.assertIsNone(app.pen)
        if span != "Live" or lc.INTERVALS[interval][0] < 60:
            self.assertIsNone(view.anchor)  # a paused chart goes back to live
        for other in lc.CHARTS:
            view.chart = other
            for mode in ("chart", "grid", "summary", "compare"):
                view.mode = mode
                app.draw(w, h)
        view.mode = "chart"

    def test_lines_stay_on_their_candles(self):
        view = self.view
        view.range, view.interval, view.chart = "Live", "1s", "candle"
        _, plot = self.start()
        t, start = plot.time(10), plot.candle(10)[lc.T]
        self.app.key("esc")
        for _ in range(20):
            self.clock.now += 1
            self.stock.advance()
        _, plot = self.start()
        position = plot.position(t)
        self.assertEqual(plot.candle(math.floor(position))[lc.T], start)
        self.assertLess(position, 10)
        line = {"from": [plot.time(5), 100], "to": [plot.time(15), 110]}
        self.assertAlmostEqual(lc.line_value(plot, line, 25.5), 120)

    def test_broken_lines_file_is_left_alone(self):
        self.start()
        with open(self.app.lines_path, "w") as f:
            f.write('{"NVDA": [{"x": 1}]}')
        for key in ["p", "9", "9", "enter"]:
            self.app.key(key)
        self.assertIn("Could not save", self.app.message)
        with open(self.app.lines_path) as f:
            self.assertEqual(f.read(), '{"NVDA": [{"x": 1}]}')


class CommandLine(unittest.TestCase):
    def run_cli(self, *args):
        script = os.path.join(os.path.dirname(__file__), "..", "livechart.py")
        return subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def test_version(self):
        self.assertIn(lc.__version__, self.run_cli("--version").stdout)

    def test_needs_a_terminal(self):
        result = self.run_cli("NVDA")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("terminal", result.stderr)


if __name__ == "__main__":
    unittest.main()
