# livechart

Live stock and crypto charts in your terminal, similar to TradingView. The newest candle sits at
the right edge and the chart shifts left as each new one starts, with candles from 1 second to 1 week.

```
 NVDA   AAPL   BTC-USD
 NVDA NVIDIA Corporation   134.84  -2.93 (-2.13%)  Pre-market  updated 1s ago
 High 135.83  Low 132.85  Last session's volume 382.04M

·   · ╷ ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   136.00
      ██ ██
╷  ▄▄ ██ ██                                                             │
██ ▀▀    ██ ╷                                         │  ╷           ▄▄ ▄▄ ▄▄ ▄▄ │  ▄▄
▀▀  ·   ·▀▀ ▀▀ ██ ▄▄·│  ·   ·   ·   ·   ·   ·   ·  ▄▄ ██·██ ▄▄ ▄▄ ▄▄·██ ▀▀ ▀▀ ▀▀·██ ██  135.00
╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌│╌ ██╌██ ██╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌██ │ ╌██ ██╌╵╌ │ ╌╵╌ ╌ ╌╵╌ ╌ ╌██ │ ╌ 134.84
                  ╵     ██                   ╷  ██ ██    ██ ██                   ▀▀
                        ▀▀ ██          │  ██ ▄▄ ██ ╵     ▀▀
                        │  ██ ▄▄    ██ ██ ██ ▀▀ ▀▀       │
·   ·   ·   ·   ·   ·   ·   · ██·▄▄ ██ │· │ ·╵  ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   134.00
                              ██ ██ │     ╵
                              ██ ██ ╵
·   ·   ·   ·   ·   ·   ·   · ╵ ·▀▀ ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   ·   133.00
04:15       04:35       04:55       05:15       05:35       05:55       06:15
  Live  1D  1W  1M  3M  6M  1Y  5Y    Candle  1s  5s  15s  30s  1m  5m  15m  30m  1h  1d  1w
```

(In the terminal, rising candles are green and falling ones red.)

## Features

- **Live prices** streamed from Yahoo Finance, including pre-market and after-hours
- **Candle sizes** 1s, 5s, 15s, 30s, 1m, 5m, 15m, 30m, 1h, 1d, 1w, and ranges from 1 day to 5 years
- **Chart types:** candles, line or Kagi, with optional volume
- **Several symbols:** a summary list, a grid of charts, or one chart comparing % change
- **Drawing:** trend lines and horizontal lines, by mouse or keyboard, saved per symbol
- **Option chains**, calls and puts for each expiry
- **Holdings:** profit and loss for the shares you own
- One Python file with no dependencies. It runs on the Python built into macOS.

## Install

You need Python 3.9 or newer, on macOS or Linux. Windows isn't supported, though WSL should work.

With [pipx](https://pipx.pypa.io) or [uv](https://docs.astral.sh/uv/):

```bash
pipx install git+https://github.com/pranav-singhal/livechart
```

```bash
uv tool install git+https://github.com/pranav-singhal/livechart
```

Or without installing anything, download the single file and run it:

```bash
curl -fsSLo livechart.py https://raw.githubusercontent.com/pranav-singhal/livechart/main/livechart.py
```

```bash
python3 livechart.py NVDA
```

## Usage

```bash
livechart NVDA AAPL BTC-USD
```

Symbols are Yahoo Finance tickers: `NVDA`, `BTC-USD`, `^GSPC` (S&P 500), `RELIANCE.NS` (NSE India),
`EURUSD=X`. With no symbols it opens the ones you saved, or NVDA.

| Option | |
|---|---|
| `-i 1m` | candle size for the Live view (default 1s) |
| `-t 1Y` | start on a range: Live, 1D, 1W, 1M, 3M, 6M, 1Y, 5Y |
| `-c line` | chart type: candle, line, kagi |
| `-v` | show volume under the price |
| `--view grid` | start in chart, summary, compare or grid view |
| `--regular-hours` | leave out pre-market and after-hours |

## Keys

| Key | |
|---|---|
| `←` `→` | range: Live, 1D … 5Y |
| `i` / `I` | next / previous candle size |
| `c` | candles, line, Kagi |
| `v` | price, price + volume, volume |
| `s` / `g` / `m` | summary, grid, compare |
| `o` | option chain |
| `d` | draw lines |
| `Tab` | next symbol |
| `/` / `k` | add / remove a symbol |
| `+` / `-` | wider / narrower candles |
| `<` / `>` / `0` | scroll back / forward / latest |
| `p` | pre-market and after-hours on / off |
| `w` | save settings |
| `?` | all keys |
| `q` | quit |

### Drawing lines

Press `d`, then click the two ends of a trend line, or press, drag and release. Lines continue to the
right as a dotted line, with their current price on the axis. You can also use the keyboard:

| Key | |
|---|---|
| arrows, `Enter` | move the crosshair, set a point |
| `t` / `h` | trend line / horizontal line |
| `p` | horizontal line at a price you type |
| `s` | snap to candle highs and lows, on / off |
| `Tab`, `x` | select a line, delete it |
| `e` | extend the selected line, on / off |
| `u` | undo |
| `Esc` | done |

Charts with candles under a minute pause while you draw. In the Mac's Terminal app, turn on
**View > Allow Mouse Reporting** for clicks to work.

## Settings

Press `w` to save your symbols and view to `~/.config/livechart/config.json`. You can also add
holdings, Kagi settings and colours there:

```json
{
  "symbols": ["NVDA", "BTC-USD"],
  "holdings": {"NVDA": {"quantity": 10, "average_price": 100}},
  "kagi": {"NVDA": {"1D": "2%", "*": "1.50 hl"}},
  "theme": {"up": "#26a69a", "down": "#ef5350", "drawing": "#2962ff"}
}
```

Drawn lines are saved to `~/.config/livechart/lines.json` as you draw them.

## About the data

livechart uses Yahoo Finance's public web endpoints, which aren't an official API, so they can
change or stop working. It isn't affiliated with Yahoo. Some things to know:

- Yahoo keeps no second-by-second history. On charts under 1 minute, earlier time is filled with
  1-minute candles, left of a dotted divider, and second candles build up while the app runs.
- Yahoo reports no volume for US stocks outside regular market hours.
- The live stream may not include every trade, so prices can differ slightly from your broker's.

This is for watching markets, not for trading decisions.

## Tests

```bash
python3 -m unittest
```

The tests use simulated market data and don't need a network connection.

## License

MIT
