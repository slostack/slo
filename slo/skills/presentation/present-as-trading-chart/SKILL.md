---
name: present-as-trading-chart
description: 'Answer trading and market questions with a `slo-chart` fence that Slo Desktop draws as a TradingView Lightweight Chart: candles, volume, equity, P&L, payoff and yield curves.'
when_to_use: 'Use when the answer contains a series of prices, volumes, returns, positions, P&L, an option payoff or a yield curve that a reader would understand faster as a chart. Do not use for a single number, for non-financial charts (use mermaid) or for documents (use present-as-html).'
group: presentation
kind: skill
---

# Present as a trading chart

## Skill summary

Answer with a short prose summary that retains the numbers requested, plus a chart when it helps. Use supplied data; do not invent market data. Slo Desktop draws the chart; the TUI shows the JSON code.

## Guidance

Use the supplied financial data to write a short prose summary retaining the
requested numbers. Add a `slo-chart` fence when a chart helps; do not invent
data. Follow the v1 format, limits and type rules below. Slo Desktop draws the
chart, while the TUI shows the JSON code. If the desktop refuses it, fix the
named field and answer again.

## When to chart

| Question shape | `intent` | `axis` |
|---|---|---|
| Daily candles | `price` | `time` |
| Candles and volume | `price`, `volume` | `time` |
| Equity curve | `equity` | `time` |
| Strategy P&L | `pnl` | `time` |
| Option payoff | `payoff` | `price` |
| Yield curve | `yield` | `maturity` |

## Fence format

Write one chart per closed Markdown fence labelled `slo-chart`. The fence body must be JSON only and at most 256 KiB. The five complete examples below show the exact format.

## Spec v1

Unknown keys are refused. Do not specify colours; the theme owns them.

| Field | Type | Required | Meaning / constraint |
|---|---|---|---|
| `version` | `1` | yes | Spec version; anything else is refused |
| `title` | string | yes | 1–120 chars, shown above the chart |
| `axis` | `time`, `maturity`, or `price` | no | Horizontal axis; defaults to `time` |
| `panes` | array of panes | yes | 1–4; pane 0 is the main pane |
| `panes[].series` | array of series | yes | 1–6 per pane, 12 per chart |
| `series.name` | string | yes | 1–60 chars, legend label |
| `series.type` | `candlestick`, `bar`, `line`, `area`, `baseline`, or `histogram` | no | Absent: chosen below |
| `series.intent` | `price`, `volume`, `indicator`, `equity`, `pnl`, `payoff`, or `yield` | no | Drives the default type |
| `series.data` | array of OHLC points or value points | yes | 1–20,000 points per series; 50,000 per chart; one shape per series |
| `series.baseValue` | number | no | Baseline series only; default 0 |
| `series.unit` | string | no | 1–16 chars, such as `USD`, `%` |
| `series.markers` | array of markers | no | At most 500; time axis only |
| `series.priceLines` | array of price lines | no | At most 20 |

| Shape | Fields |
|---|---|
| OHLC point | `x`, `open`, `high`, `low`, `close`; OHLC values are finite numbers; `low ≤ min(open, close)`, `high ≥ max(open, close)` |
| Value point | `x`, `value`; `value` is a finite number |
| Marker | `x` equals a point's `x` in that series; `kind` is `buy`, `sell`, or `signal`; optional `text` is at most 20 chars |
| Price line | `price` is finite; `label` is 1–30 chars; `kind` is `entry`, `stop`, `target`, or `level` |

For `time`, `x` is an ISO date `YYYY-MM-DD` or whole UNIX seconds (UTC), using one format throughout the chart. For `maturity`, `x` is whole months ≥ 0; for `price`, it is a finite number. Within each series `x` must be strictly ascending.

**Limits:** 256 KiB per fence; 20,000 points per series, 50,000 per chart; 4 panes; 12 series; 500 markers and 20 price lines per series. Over a limit is a refusal, never a silent cut.

## What the desktop chooses

| Data shape and intent | Default type | Allowed types |
|---|---|---|
| OHLC, ≤ 2,000 points | `candlestick` | `candlestick`, `bar` |
| OHLC, > 2,000 points | `bar` | `candlestick`, `bar` |
| Value, `volume` | `histogram` | `histogram` |
| Value, `equity` | `area` | `line`, `area` |
| Value, `pnl` or `payoff` | `baseline` (baseValue 0) | `baseline`, `line`, `area` |
| Value, `price`, `indicator`, `yield` or no intent | `line` | `line`, `area`, `baseline`, `histogram` |

OHLC requires `time`. The `maturity` axis permits only value series of type `line` or `area`; `price` permits only value series of type `line`, `area`, or `baseline`. A named type outside the allowed types is refused, not changed. Put volume and indicators in their own pane: a pane containing OHLC cannot also contain a series with `volume` or `indicator` intent.

## If the desktop refuses

The code card remains visible with a reason line underneath. Fix the named field and answer again.

## Examples

Candles with volume in a separate pane, a buy marker and an entry price line.

```slo-chart
{"version":1,"title":"Candles and volume","panes":[{"series":[{"name":"Price","intent":"price","data":[{"x":"2026-01-01","open":10,"high":12,"low":9,"close":11},{"x":"2026-01-02","open":11,"high":13,"low":10,"close":12}],"markers":[{"x":"2026-01-01","kind":"buy","text":"Buy"}],"priceLines":[{"price":10,"label":"Entry","kind":"entry"}]}]},{"series":[{"name":"Volume","intent":"volume","data":[{"x":"2026-01-01","value":100},{"x":"2026-01-02","value":120}]}]}]}
```

An equity curve in USD.

```slo-chart
{"version":1,"title":"Equity curve","panes":[{"series":[{"name":"Equity","intent":"equity","unit":"USD","data":[{"x":"2026-01-01","value":1000},{"x":"2026-01-02","value":1100}]}]}]}
```

P&L over time with a zero baseline.

```slo-chart
{"version":1,"title":"Profit and loss","panes":[{"series":[{"name":"PnL","intent":"pnl","baseValue":0,"data":[{"x":1767225600,"value":-5},{"x":1767312000,"value":8}]}]}]}
```

Yield by months to maturity.

```slo-chart
{"version":1,"title":"Yield curve","axis":"maturity","panes":[{"series":[{"name":"Yield","intent":"yield","unit":"%","data":[{"x":0,"value":3},{"x":12,"value":4}]}]}]}
```

Option payoff against price.

```slo-chart
{"version":1,"title":"Option payoff","axis":"price","panes":[{"series":[{"name":"Payoff","intent":"payoff","data":[{"x":90,"value":-10},{"x":110,"value":10}]}]}]}
```
