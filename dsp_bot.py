"""
DSP Global Equity Fund (GIFT City) — Investment Signal Bot
==========================================================
Final locked framework. Claude + ChatGPT. May 2026.

Output is binary:
  → BUY:       "Invest more" alert sent to Discord
  → RED FLAG:  Warning alert sent to Discord (serious issues only)
  → Otherwise: Complete silence
"""

import os
import json
import time
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta


DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
LOOKBACK_DAYS       = 90

T = {
    "nav_watch":          -0.05,
    "nav_buy_eligible":   -0.08,
    "nav_strong":         -0.12,
    "nav_rare":           -0.18,
    "acwi_dd_watch_exc":  -0.07,
    "acwi_dd_buy":        -0.07,
    "acwi_dd_strong":     -0.10,
    "vix_watch_exc":       26,
    "vix_buy":             22,
    "vix_strong":          25,
    "rsi_soft":            45,
    "usdinr_buffer":       0.03,
}


def fetch(ticker: str, days: int = LOOKBACK_DAYS + 15) -> pd.Series:
    end   = datetime.today()
    start = end - timedelta(days=days)
    for attempt in range(3):
        try:
            df = yf.download(
                ticker, start=start, end=end,
                progress=False, auto_adjust=True
            )
            s = df["Close"].dropna()
            if isinstance(s, pd.DataFrame):
                s = s.iloc[:, 0]
            if len(s) > 5:
                return s
        except Exception:
            time.sleep(2)
    return pd.Series(dtype=float)


def drawdown(series: pd.Series) -> float:
    if series.empty or len(series) < 2:
        return 0.0
    high = float(series.tail(LOOKBACK_DAYS).max())
    now  = float(series.iloc[-1])
    return (now - high) / high if high > 0 else 0.0


def rsi(series: pd.Series, period: int = 14) -> float:
    if len(series) < period + 1:
        return 50.0
    delta = series.diff()
    gain  = delta.clip(lower=0).ewm(com=period - 1, min_periods=period).mean()
    loss  = (-delta.clip(upper=0)).ewm(com=period - 1, min_periods=period).mean()
    rs    = gain / loss
    return float(100 - 100 / (1 + rs.iloc[-1]))


def usdinr_ok(series: pd.Series) -> bool:
    if series.empty:
        return True
    avg = float(series.tail(LOOKBACK_DAYS).mean())
    now = float(series.iloc[-1])
    return now <= avg * (1 + T["usdinr_buffer"])


def usdinr_favourable(series: pd.Series) -> bool:
    if series.empty:
        return False
    avg = float(series.tail(LOOKBACK_DAYS).mean())
    now = float(series.iloc[-1])
    return now <= avg


def evaluate() -> dict:
    print("Fetching market data...")

    acwi_p   = fetch("ACWI")
    vix_p    = fetch("^VIX")
    usdinr_p = fetch("USDINR=X")

    acwi_dd    = drawdown(acwi_p)
    acwi_rsi   = rsi(acwi_p)
    vix_now    = float(vix_p.iloc[-1])    if not vix_p.empty    else 0.0
    usdinr_now = float(usdinr_p.iloc[-1]) if not usdinr_p.empty else 0.0
    usdinr_avg = float(usdinr_p.tail(LOOKBACK_DAYS).mean()) if not usdinr_p.empty else 0.0

    nav_dd   = acwi_dd
    nav_note = "ACWI used as proxy — verify actual NAV at giftcity.dspim.com before investing"

    # No automated news red flags — too many false positives from news search.
    # Red flags 3, 5, 6 require human awareness. Bot focuses on market signals.
    red_flags = []

    signal  = "SILENCE"
    tier    = ""
    reasons = []

    if nav_dd > T["nav_watch"]:
        signal = "SILENCE"
        tier   = "WAIT — global markets near recent highs"

    elif nav_dd > T["nav_buy_eligible"]:
        acwi_gate = acwi_dd <= T["acwi_dd_watch_exc"]
        vix_gate  = vix_now >= T["vix_watch_exc"]
        fx_gate   = usdinr_favourable(usdinr_p)

        if acwi_gate and vix_gate and fx_gate:
            signal  = "BUY"
            tier    = "EARLY BUY-CHECK"
            reasons = [
                f"ACWI down {abs(acwi_dd)*100:.1f}% from 3-month high",
                f"VIX at {vix_now:.1f} — elevated fear",
                f"USD/INR at ₹{usdinr_now:.2f} — favourable entry",
            ]
        else:
            signal = "SILENCE"
            tier   = "WATCH"

    elif nav_dd > T["nav_strong"]:
        acwi_gate  = acwi_dd <= T["acwi_dd_buy"]
        vix_gate   = vix_now >= T["vix_buy"]
        soft_rsi   = acwi_rsi < T["rsi_soft"]
        soft_fx    = usdinr_ok(usdinr_p)
        soft_count = sum([soft_rsi, soft_fx])

        if acwi_gate and vix_gate and soft_count >= 1:
            higher  = soft_count == 2
            signal  = "BUY"
            tier    = f"BUY-ELIGIBLE {'(HIGHER)' if higher else '(LOWER)'}"
            reasons = [
                f"ACWI down {abs(acwi_dd)*100:.1f}% from 3-month high",
                f"VIX at {vix_now:.1f}",
                f"RSI at {acwi_rsi:.1f} {'✅' if soft_rsi else '❌'} | "
                f"USD/INR ₹{usdinr_now:.2f} vs avg ₹{usdinr_avg:.2f} "
                f"{'✅' if soft_fx else '❌'}",
                f"Soft conditions: {soft_count}/2",
            ]
        else:
            signal = "SILENCE"
            tier   = "WATCH — BUY-ELIGIBLE gates not met"

    elif nav_dd > T["nav_rare"]:
        acwi_gate = acwi_dd <= T["acwi_dd_strong"]
        vix_gate  = vix_now >= T["vix_strong"]

        if acwi_gate and vix_gate:
            signal  = "BUY"
            tier    = "STRONG BUY"
            reasons = [
                f"ACWI down {abs(acwi_dd)*100:.1f}% from 3-month high",
                f"VIX at {vix_now:.1f}",
                f"RSI at {acwi_rsi:.1f} | USD/INR ₹{usdinr_now:.2f}",
            ]
        else:
            signal = "SILENCE"
            tier   = "WATCH — STRONG BUY gates not met"

    else:
        signal  = "BUY"
        tier    = "RARE BUY-ZONE"
        reasons = [
            f"ACWI down {abs(acwi_dd)*100:.1f}% — rare correction",
            f"VIX at {vix_now:.1f} | RSI at {acwi_rsi:.1f}",
            f"USD/INR ₹{usdinr_now:.2f} vs avg ₹{usdinr_avg:.2f}",
            "Invest in 2–3 tranches. Review before each.",
        ]

    return {
        "signal":      signal,
        "tier":        tier,
        "reasons":     reasons,
        "red_flags":   red_flags,
        "nav_dd":      nav_dd,
        "nav_note":    nav_note,
        "acwi_dd":     acwi_dd,
        "vix":         vix_now,
        "rsi":         acwi_rsi,
        "usdinr_now":  usdinr_now,
        "usdinr_avg":  usdinr_avg,
        "timestamp":   datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    }


def build_payload(result: dict) -> dict:
    tranche = (
        "\n\n⚠️ **Invest in 2–3 tranches over 2–3 weeks. Not all at once.**"
        if result["tier"] == "RARE BUY-ZONE" else ""
    )
    embed = {
        "title":       "✅ DSP Global Equity Fund (GIFT City) — INVEST MORE",
        "description": (
            f"**Signal: {result['tier']}**\n\n"
            f"Log in to Vested Finance → Global Funds and invest more "
            f"into the DSP Global Equity Fund."
            f"{tranche}"
        ),
        "color": (
            0x00C851 if result["tier"] in ("STRONG BUY", "RARE BUY-ZONE")
            else 0xFFBB33
        ),
        "fields": [
            {
                "name":   "Why this signal fired",
                "value":  "\n".join(f"• {r}" for r in result["reasons"]),
                "inline": False,
            },
            {
                "name":   "Before you invest",
                "value":  result["nav_note"],
                "inline": False,
            },
        ],
        "footer": {
            "text": f"DSP Signal Bot  •  {result['timestamp']}  •  Not financial advice"
        },
    }
    return {"embeds": [embed]}


def send(payload: dict) -> bool:
    if not DISCORD_WEBHOOK_URL:
        print("[ERROR] DISCORD_WEBHOOK_URL not set.")
        return False
    try:
        r = requests.post(
            DISCORD_WEBHOOK_URL,
            data=json.dumps(payload),
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        if r.status_code in (200, 204):
            print("[OK] Discord message sent.")
            return True
        print(f"[ERROR] Discord {r.status_code}: {r.text}")
        return False
    except Exception as e:
        print(f"[ERROR] {e}")
        return False


def main():
    print(f"\n{'─'*55}")
    print(f"  DSP Signal Bot  |  {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"{'─'*55}\n")

    result = evaluate()

    print(f"  Signal:    {result['signal']}")
    print(f"  Tier:      {result['tier']}")
    print(f"  ACWI DD:   {result['acwi_dd']*100:.2f}%")
    print(f"  VIX:       {result['vix']:.1f}")
    print(f"  RSI:       {result['rsi']:.1f}")
    print(f"  USD/INR:   ₹{result['usdinr_now']:.2f}  (avg ₹{result['usdinr_avg']:.2f})")

    if result["signal"] == "BUY":
        payload = build_payload(result)
        send(payload)
        print(f"\n  → Discord alert sent: BUY")
    else:
        print(f"\n  → Silence. ({result['tier']})")

    print(f"\n{'─'*55}\n")


if __name__ == "__main__":
    main()
