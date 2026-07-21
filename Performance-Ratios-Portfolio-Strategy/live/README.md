# PRS Paper-Trading Bot → Quantonauts

Automates the **Performance Ratios Portfolio Strategy** on a **paper** account: every run it
computes today's target weights (equal-weight the assets whose rolling Sharpe **and** Sortino
**and** Omega all exceed their thresholds) and buys/sells to move current holdings toward them.

> ⚠️ **Paper trading only. Educational, not financial advice.** The bot defaults to **dry-run** —
> it prints the orders it *would* place. You must add `--live` to send anything.

---

## 0. Security first (do this before anything else)
- **Rotate your Quantonauts token.** If it has ever been pasted into a chat, screenshot, or commit,
  treat it as compromised: revoke it in the Quantonauts dashboard and issue a new one.
- The token lives **only** in `.env` (which is git-ignored). Never hard-code or commit it.

## 1. Install
```powershell
& "C:\Users\romeo\anaconda3\python.exe" -m pip install -r requirements.txt
```
(`alpaca` is not needed — this talks to Quantonauts over plain HTTP.)

## 2. Configure
```powershell
Copy-Item .env.example .env
```
Then edit `.env` and set your **new** paper token:
```
QUANTONAUTS_TOKEN=qn_your_new_paper_token_here
PORTFOLIO_VALUE=100000      # paper capital the weights are applied to
FRACTIONAL=false            # true if Quantonauts accepts fractional quantities
```

## 3. Run
```powershell
# See today's signal & target weights only (no account needed):
& "C:\Users\romeo\anaconda3\python.exe" prs_quantonauts_bot.py --show

# DRY-RUN the rebalance (prints intended buys/sells, sends nothing):
& "C:\Users\romeo\anaconda3\python.exe" prs_quantonauts_bot.py

# LIVE paper orders (actually POSTs to /api/bot/trade):
& "C:\Users\romeo\anaconda3\python.exe" prs_quantonauts_bot.py --live
```
Always eyeball the dry-run output before using `--live`.

## 4. Schedule it (daily, during US market hours)
Run once per trading day. It acts on the **last completed** daily bar (yesterday's close), so a
mid-morning ET slot is fine and lets equity orders fill.
```powershell
schtasks /Create /TN "PRS Paper Rebalance" /SC DAILY /ST 10:05 ^
  /TR "\"C:\Users\romeo\anaconda3\python.exe\" \"C:\Users\romeo\OneDrive\Desktop\Quantitative Research Projects\Indicators\Performance-Ratios-Portfolio-Strategy\live\prs_quantonauts_bot.py\" --live"
```
(`/ST` is your machine's local time — pick a time that falls inside US market hours.)

---

## How it works
1. **Signal** — download ~400d of prices (yfinance), compute rolling Sharpe/Sortino/Omega on the
   last completed bar, qualify assets where all three `> 1.0`, equal-weight the qualifiers.
2. **Size** — `target_qty = weight × PORTFOLIO_VALUE / price` (floored to whole shares unless
   `FRACTIONAL=true`).
3. **Reconcile** — `delta = target_qty − held_qty`; positive → `buy`, negative → `sell`.
4. **Execute** — POST each delta to `/api/bot/trade`; record the new position in
   `positions_state.json`.

## Logs & tracking
Every run writes files next to the bot:
- **`prs_bot.log`** — full output of every run (manual *and* scheduled), appended. This is how you see
  what the unattended daily runs did.
- **`trade_log.csv`** — one row per submitted order (timestamp, signal date, symbol, side, quantity,
  price, notional, HTTP status). Written on `--live` runs.
- **`equity_log.csv`** — one row per `--live` run (timestamp, equity, cash, holdings value, positions):
  a daily mark-to-market of the paper book you can plot against the backtest.
- **`positions_state.json`** — the bot's current cash + share holdings (its memory between runs).

> Equity is a **local estimate** (holdings × yfinance price + tracked cash). The Quantonauts dashboard
> is the source of truth; expect small differences from actual fill prices.

## Assumptions & limitations (read these)
- **Local position state.** Because only the *trade* endpoint is documented, the bot tracks what it
  holds in `positions_state.json`. This can drift from your real account (partial fills, manual
  trades, rejects). See below to fix.
- **Static capital.** `PORTFOLIO_VALUE` is a fixed config, not your live equity — so sizing won't
  compound with P&L until you wire an account endpoint.
- **Whole shares by default.** With integer quantities, a high-priced asset can floor to 0 shares
  (e.g. 1 BTC ≫ its weight budget). Set `FRACTIONAL=true` only if Quantonauts accepts fractions.
- **Crypto symbols unconfirmed.** `BTC`/`ETH` order symbols are guesses — verify Quantonauts'
  convention (maybe `BTCUSD`) and edit the 2nd field of `UNIVERSE` in the script.
- **Prices are yfinance**, not Quantonauts' fills — expect small differences vs the venue.

## Making it robust (next step)
If Quantonauts exposes these, swap them in as the source of truth (small, well-marked changes):
- **GET account / equity** → replace `PORTFOLIO_VALUE` with live equity (enables compounding).
- **GET positions** → replace `positions_state.json` with the real held quantities.
- **GET quote** → replace yfinance pricing with the venue's price for exact sizing.

Send me the docs for any of those endpoints and I'll wire them in.
