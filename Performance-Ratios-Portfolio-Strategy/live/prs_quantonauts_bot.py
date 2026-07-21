"""
PRS Paper-Trading Bot  ->  Quantonauts
=====================================================================================
Rebalances a PAPER portfolio into the Performance Ratios Portfolio Strategy (PRS):
hold an equal-weight basket of the assets whose rolling Sharpe AND Sortino AND Omega
all exceed their thresholds; cash otherwise. Buys/sells to move current holdings
toward the target weights.

SAFETY / SCOPE
  * PAPER trading only. The API token is read from the environment (.env, git-ignored).
    Never hard-code it, never commit it. If a token is ever exposed, rotate it.
  * DRY-RUN by default: it prints the orders it *would* send. Add --live to actually POST.
  * The only Quantonauts endpoint wired up is the one you documented:
        POST /api/bot/trade   body {"symbol","side","quantity"}
    Prices come from yfinance (same source as the backtest). Account capital is the config
    value PORTFOLIO_VALUE. Positions are tracked in a local JSON state file. If Quantonauts
    exposes account / positions / quote endpoints, wire those in as the source of truth
    (see README -> "Making it robust").

Decisions use the LAST COMPLETED daily bar (yesterday's close) -> no look-ahead, matching
the backtest's 1-bar lag.
"""
from __future__ import annotations
import os, sys, csv, json, math, argparse, logging
from pathlib import Path
from datetime import datetime

import numpy as np
import pandas as pd
import yfinance as yf
import requests
from dotenv import load_dotenv

# --------------------------------- CONFIG ---------------------------------
load_dotenv(dotenv_path=Path(__file__).with_name(".env"))   # always load .env next to this script
API_BASE  = os.environ.get("QUANTONAUTS_API_BASE", "https://www.quantonauts.com")
API_TOKEN = os.environ.get("QUANTONAUTS_TOKEN")

PORTFOLIO_VALUE = float(os.environ.get("PORTFOLIO_VALUE", "100000"))   # paper capital to allocate
FRACTIONAL      = os.environ.get("FRACTIONAL", "false").lower() == "true"  # whole shares unless True

# display name -> (yfinance ticker for signals+price, Quantonauts order symbol)
# NOTE: confirm Quantonauts' symbol convention, ESPECIALLY for crypto (BTC/ETH may be
# unsupported or use a different ticker like "BTCUSD"). Adjust the 2nd field as needed.
UNIVERSE = {
    "BTC":   ("BTC-USD", "BTC"),
    "ETH":   ("ETH-USD", "ETH"),
    "META":  ("META",    "META"),
    "NVDA":  ("NVDA",    "NVDA"),
    "PLTR":  ("PLTR",    "PLTR"),
    "MSFT":  ("MSFT",    "MSFT"),
    "GOOGL": ("GOOGL",   "GOOGL"),
}
WINDOW, SHARPE_TH, SORTINO_TH, OMEGA_TH = 90, 1.0, 1.0, 1.0
LOOKBACK_DAYS = 400
STATE_FILE = Path(__file__).with_name("positions_state.json")
LOG_FILE   = Path(__file__).with_name("prs_bot.log")
TRADE_LOG  = Path(__file__).with_name("trade_log.csv")
EQUITY_LOG = Path(__file__).with_name("equity_log.csv")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(LOG_FILE, encoding="utf-8")],
)
log = logging.getLogger("prs-bot")


# --------------------------------- SIGNAL ---------------------------------
def rolling_ratios(rets, window):
    """Rolling Sharpe / Sortino / Omega — identical definitions to the backtest notebook."""
    r = rets
    mean = r.rolling(window).mean(); std = r.rolling(window).std(ddof=0)
    sharpe = mean / std * np.sqrt(window)
    neg = (r < 0).astype(float); n = neg.rolling(window).sum()
    s1 = (r * neg).rolling(window).sum(); s2 = ((r * r) * neg).rolling(window).sum()
    down = np.sqrt(((s2 / n) - (s1 / n) ** 2).clip(lower=0))
    sortino = mean / down * np.sqrt(window)
    pos = r.clip(lower=0).rolling(window).sum(); ng = r.clip(upper=0).rolling(window).sum()
    omega = (pos / (-ng)).replace([np.inf, -np.inf], np.nan)
    return sharpe, sortino, omega


def compute_signal():
    """Return (weights{name:w}, prices{name:px}, signal_date). Uses the last COMPLETED bar."""
    yf_map = {name: v[0] for name, v in UNIVERSE.items()}
    end = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    start = (end - pd.Timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")

    raw = yf.download(list(yf_map.values()), start=start, auto_adjust=True, progress=False)["Close"]
    px = raw.rename(columns={v: k for k, v in yf_map.items()}).reindex(columns=list(UNIVERSE))
    if px.index.tz is not None:
        px.index = px.index.tz_localize(None)
    px = px.reindex(pd.bdate_range(px.index.min(), px.index.max())).ffill()
    px = px[px.index < end]                       # completed bars only -> no look-ahead

    rets = px.pct_change()
    sh, so, om = rolling_ratios(rets, WINDOW)
    sh, so, om = sh.round(2), so.round(2), om.round(2)
    holding = ((sh > SHARPE_TH) & (so > SORTINO_TH) & (om > OMEGA_TH)).fillna(False)

    latest = holding.iloc[-1]
    qualifiers = [a for a in UNIVERSE if bool(latest[a])]
    n = len(qualifiers)
    weights = {a: (1.0 / n if a in qualifiers else 0.0) for a in UNIVERSE}
    prices  = {a: float(px[a].iloc[-1]) for a in UNIVERSE}
    sig_date = holding.index[-1].date()
    log.info("Signal %s | qualifiers=%s | weights=%s", sig_date, qualifiers,
             {k: round(v, 3) for k, v in weights.items() if v > 0})
    return weights, prices, sig_date


# --------------------------------- STATE ---------------------------------
def load_state():
    """Return {"cash": float|None, "positions": {name: qty}}. Migrates the old flat format."""
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text())
        if isinstance(data, dict) and "positions" in data and "cash" in data:
            return data
        # old flat {name: qty} -> cash unknown (reconstructed on the next rebalance)
        return {"cash": None, "positions": {k: float(v) for k, v in data.items()}}
    return {"cash": float(PORTFOLIO_VALUE), "positions": {name: 0.0 for name in UNIVERSE}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def append_csv(path, header, row):
    """Append one row to a CSV, writing the header first if the file is new."""
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


# --------------------------------- BROKER ---------------------------------
def send_trade(symbol, side, quantity):
    """POST one order to Quantonauts. Returns the HTTP status code (0 on network error)."""
    url = f"{API_BASE}/api/bot/trade"
    headers = {"Authorization": f"Bearer {API_TOKEN}", "Content-Type": "application/json"}
    payload = {"symbol": symbol, "side": side, "quantity": quantity}
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
    except requests.RequestException as e:
        log.error("Network error on %s %s x%s: %s", side, symbol, quantity, e)
        return 0
    ok = resp.status_code // 100 == 2
    log.info("%s %s x%s -> HTTP %s %s", side.upper(), symbol, quantity,
             resp.status_code, "" if ok else resp.text[:200])
    return resp.status_code


# --------------------------------- REBALANCE ---------------------------------
def round_qty(q):
    return round(q, 6) if FRACTIONAL else math.floor(q)


def rebalance(live=False):
    if live and not API_TOKEN:
        log.error("QUANTONAUTS_TOKEN missing from environment (.env). Cannot place --live orders.")
        sys.exit(1)

    weights, prices, sig_date = compute_signal()

    def pxval(n):
        p = prices[n]
        return 0.0 if p is None or p != p else float(p)   # guard NaN/None

    state = load_state()
    positions = state["positions"]
    for name in UNIVERSE:
        positions.setdefault(name, 0.0)

    cash = state.get("cash")
    if cash is None:                                       # migrated from the old flat state format
        invested = sum(positions[n] * pxval(n) for n in UNIVERSE)
        cash = round(float(PORTFOLIO_VALUE) - invested, 2)
        save_state({"cash": cash, "positions": positions})
        log.info("Migrated state to new format | reconstructed cash=$%.2f", cash)

    ts = datetime.now().isoformat(timespec="seconds")
    log.info("=== PRS rebalance | mode=%s | signal=%s | capital=$%.0f | fractional=%s ===",
             "LIVE" if live else "DRY-RUN", sig_date, PORTFOLIO_VALUE, FRACTIONAL)

    plan = []
    for name, (yf_t, sym) in UNIVERSE.items():
        price = prices[name]
        target_qty = round_qty(weights[name] * PORTFOLIO_VALUE / price) if price and price > 0 else 0
        held_qty = positions[name]
        delta = target_qty - held_qty
        delta = round(delta, 6) if FRACTIONAL else int(delta)
        if delta == 0:
            continue
        side = "buy" if delta > 0 else "sell"
        plan.append((name, sym, side, abs(delta), held_qty, target_qty, pxval(name)))

    if not plan:
        log.info("Already balanced - no orders needed.")
    for name, sym, side, qty, held, target, price in plan:
        log.info("PLAN  %-5s %-4s %-6s x%-10s  @ $%-10.2f  (held %s -> target %s)",
                 name, side.upper(), sym, qty, price, held, target)

    if live:
        for name, sym, side, qty, held, target, price in plan:
            status = send_trade(sym, side, qty)
            append_csv(TRADE_LOG,
                       ["timestamp", "signal_date", "symbol", "side", "quantity", "price", "notional", "http"],
                       [ts, sig_date, sym, side, qty, round(price, 2), round(qty * price, 2), status])
            if status // 100 == 2:
                positions[name] = target                   # update belief only on a filled order
                cash += (qty * price) if side == "sell" else -(qty * price)
                save_state({"cash": round(cash, 2), "positions": positions})
            else:
                log.error("Order failed for %s (HTTP %s) - position/cash unchanged.", name, status)
        if plan:
            log.info("Positions recorded in %s", STATE_FILE.name)
    else:
        log.info("DRY-RUN: nothing sent. Re-run with --live to submit to the PAPER account.")

    # --- equity snapshot (local mark-to-market estimate; the Quantonauts dashboard is the truth) ---
    holdings_val = sum(positions[n] * pxval(n) for n in UNIVERSE)
    equity = round(cash + holdings_val, 2)
    held_list = [f"{n}:{positions[n]}" for n in UNIVERSE if positions[n] > 0]
    log.info("Equity est. $%.2f = cash $%.2f + holdings $%.2f | held=%s",
             equity, cash, holdings_val, held_list or "none")
    if live:
        append_csv(EQUITY_LOG,
                   ["timestamp", "signal_date", "equity", "cash", "holdings_value", "positions"],
                   [ts, sig_date, equity, round(cash, 2), round(holdings_val, 2), ";".join(held_list)])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="PRS -> Quantonauts paper rebalancer")
    ap.add_argument("--live", action="store_true", help="actually POST orders (default: dry-run)")
    ap.add_argument("--show", action="store_true", help="print today's signal & weights, then exit")
    args = ap.parse_args()
    if args.show:
        compute_signal()
    else:
        rebalance(live=args.live)
