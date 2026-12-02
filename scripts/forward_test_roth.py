#!/usr/bin/env python3
"""
forward_test_roth.py

Paper forward test of the Roth/HSA strategy (rules in config/roth_strategy.json).
Run after the close each trading day. It:
  1. computes today's target weights from closing prices,
  2. marks the paper portfolio to market using the weights decided at the last logged close,
  3. appends (or overwrites, if re-run the same day) one row in docs/data/forward_test_roth.csv,
  4. writes docs/data/forward_test_roth.json with the latest signal and forward-test stats.

Rules (signal at today's close, trade at the next session):
  - Risk-on when SPY and QQQ both close above their N-day SMA (x (1+buffer)); risk-off when either is below.
  - Risk-on weight in TQQQ = min(max_weight, vol_target / (leverage * QQQ 20-day realised vol)).
    Only rebalance when the target moves more than rebalance_tolerance, or on a risk-on/off flip.
  - The rest: IEF if IEF > 200d SMA, else SGOV; if GLD > 200d SMA, half of the rest goes to GLD.

This file does not touch the existing v10 / V2 runners.
"""
from __future__ import annotations
import json, sys, warnings
from pathlib import Path
warnings.filterwarnings("ignore")
import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config" / "roth_strategy.json").read_text())
LOG = ROOT / "docs" / "data" / "forward_test_roth.csv"
OUT = ROOT / "docs" / "data" / "forward_test_roth.json"
LEV, BOND, CASH, GOLD = CFG["leveraged_ticker"], CFG["bond_ticker"], CFG["cash_ticker"], CFG["gold_ticker"]
ASSETS = [LEV, BOND, CASH, GOLD]
COLS = ["date", "risk_on", "target_lev", "w_" + LEV, "w_" + BOND, "w_" + CASH, "w_" + GOLD, "nav", "spy_nav", "qqq_nav"]


def download() -> pd.DataFrame:
    raw = yf.download(["SPY", "QQQ"] + ASSETS, period="2y", auto_adjust=True, progress=False)
    c = raw["Close"].copy()
    c.index = pd.to_datetime(c.index).tz_localize(None)
    c = c.dropna(how="all").ffill()
    if c[["SPY", "QQQ"]].iloc[-1].isna().any():
        sys.exit("Missing SPY/QQQ data")
    return c


def signal(c: pd.DataFrame) -> dict:
    n, buf = CFG["trend_sma_days"], CFG["trend_buffer"]
    spy, qqq = c["SPY"], c["QQQ"]
    sma_s, sma_q = spy.rolling(n).mean().iloc[-1], qqq.rolling(n).mean().iloc[-1]
    on = spy.iloc[-1] > sma_s * (1 + buf) and qqq.iloc[-1] > sma_q * (1 + buf)
    off = spy.iloc[-1] < sma_s * (1 - buf) or qqq.iloc[-1] < sma_q * (1 - buf)
    vol = qqq.pct_change().iloc[-CFG["vol_lookback_days"]:].std() * np.sqrt(252) * CFG["leverage"]
    target = min(CFG.get("max_weight", 1.0), CFG["vol_target"] / vol)
    m = CFG["defense_trend_sma_days"]
    bond_up = c[BOND].iloc[-1] > c[BOND].rolling(m).mean().iloc[-1]
    gold_up = c[GOLD].iloc[-1] > c[GOLD].rolling(m).mean().iloc[-1]
    return dict(on=bool(on), off=bool(off), target=float(target), bond_up=bool(bond_up), gold_up=bool(gold_up),
                spy=float(spy.iloc[-1]), qqq=float(qqq.iloc[-1]), spy_sma=float(sma_s), qqq_sma=float(sma_q), vol=float(vol))


def main() -> None:
    c = download()
    today = c.index[-1].strftime("%Y-%m-%d")
    log = pd.read_csv(LOG) if LOG.exists() else pd.DataFrame(columns=COLS)
    log = log[log["date"] != today]  # re-running on the same day replaces that day's row
    sig = signal(c)

    prev = log.iloc[-1] if len(log) else None
    was_on = bool(prev["risk_on"]) if prev is not None else False
    cur_lev = float(prev["w_" + LEV]) if prev is not None else 0.0
    risk_on = (not was_on and sig["on"]) or (was_on and not sig["off"])
    if not risk_on:
        lev_w = 0.0
    elif not was_on or abs(sig["target"] - cur_lev) > CFG["rebalance_tolerance"]:
        lev_w = sig["target"]
    else:
        lev_w = cur_lev
    rest = 1 - lev_w
    g = CFG["gold_share_of_defense"] if sig["gold_up"] else 0.0
    w = {LEV: lev_w, GOLD: rest * g, BOND: rest * (1 - g) if sig["bond_up"] else 0.0, CASH: 0.0 if sig["bond_up"] else rest * (1 - g)}

    if prev is None:
        nav = spy_nav = qqq_nav = 100.0
    else:
        p0 = c.loc[pd.Timestamp(prev["date"])]; p1 = c.iloc[-1]
        r = (p1 / p0 - 1).fillna(0)
        nav = float(prev["nav"]) * (1 + sum(float(prev["w_" + a]) * r[a] for a in ASSETS))
        spy_nav = float(prev["spy_nav"]) * (1 + r["SPY"]); qqq_nav = float(prev["qqq_nav"]) * (1 + r["QQQ"])

    row = {"date": today, "risk_on": int(risk_on), "target_lev": round(sig["target"], 4),
           **{"w_" + a: round(w[a], 4) for a in ASSETS}, "nav": round(nav, 4), "spy_nav": round(spy_nav, 4), "qqq_nav": round(qqq_nav, 4)}
    log = pd.concat([log, pd.DataFrame([row])], ignore_index=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log.to_csv(LOG, index=False)

    def dd(s): s = s.astype(float); return float((s / s.cummax() - 1).min())
    summary = {
        "as_of_date": today, "config": CFG, "signal": sig,
        "risk_on": risk_on, "weights": {a: round(w[a], 4) for a in ASSETS},
        "changed": prev is None or any(abs(w[a] - float(prev["w_" + a])) > 1e-6 for a in ASSETS),
        "forward_test": {"start": log["date"].iloc[0], "days": len(log),
                          "return": nav / 100 - 1, "spy_return": spy_nav / 100 - 1, "qqq_return": qqq_nav / 100 - 1,
                          "max_drawdown": dd(log["nav"]), "spy_max_drawdown": dd(log["spy_nav"]), "qqq_max_drawdown": dd(log["qqq_nav"])},
    }
    OUT.write_text(json.dumps(summary, indent=2))
    print(f"{today}: {'RISK-ON' if risk_on else 'RISK-OFF'}  weights " + ", ".join(f"{a} {w[a]:.0%}" for a in ASSETS))
    print(f"Forward test since {summary['forward_test']['start']}: strategy {nav/100-1:+.2%}, SPY {spy_nav/100-1:+.2%}, QQQ {qqq_nav/100-1:+.2%}")


if __name__ == "__main__":
    main()
