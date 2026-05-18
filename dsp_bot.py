"""
DSP Global Equity Fund (GIFT City) — Investment Signal Bot
==========================================================
Final locked framework. Claude + ChatGPT. May 2026.

Output is binary:
  → BUY:       "Invest more" alert sent to Discord
  → RED FLAG:  Warning alert sent to Discord
  → Otherwise: Complete silence

Logic:
──────────────────────────────────────────────────────────
RED FLAG CHECK (runs first, always)
  If any of 6 red flags are active → fire warning, suppress all buy signals.

TIER 1 — WAIT
  DSP NAV drawdown < 5% → silence

TIER 2 — WATCH
  DSP NAV drawdown 5–8% → silence by default

  EXCEPTION (Early Buy-Check):
    ACWI down 7%+ AND VIX ≥ 26 AND USD/INR favourable → BUY

TIER 3 — BUY-ELIGIBLE
  DSP NAV drawdown 8–12%
  + ACWI down 7%+ + VIX ≥ 22
  + at least 1 of 2 soft conditions (RSI < 45, USD/INR within 3%) → BUY

TIER 4 — STRONG BUY
  DSP NAV drawdown 12–18%
  + ACWI down 10%+ + VIX ≥ 25 → BUY

TIER 5 — RARE BUY-ZONE
  DSP NAV drawdown 18%+ → BUY
──────────────────────────────────────────────────────────
"""

import os
import json
import time
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta
from bs4 import BeautifulSoup


# ──────────────────────────────────────────────────────────
# CONFIG — set DISCORD_WEBHOOK_URL as a GitHub secret
# ──────────────────────────────────────────────────────────
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
NAV_HISTORY_FILE    = "nav_history.csv"
NAV_STALE_DAYS      = 3      # red flag if NAV older than this many business days
LOOKBACK_DAYS       = 90     # 3-month window for highs and averages


# ──────────────────────────────────────────────────────────
# THRESHOLDS — locked framework
# ──────────────────────────────────────────────────────────
T = {
    # NAV drawdown tiers (negative = below 3-month high)
    "nav_watch":          -0.05,   # 5%  — WATCH starts
    "nav_buy_eligible":   -0.08,   # 8%  — BUY-ELIGIBLE starts
    "nav_strong":         -0.12,   # 12% — STRONG BUY starts
    "nav_rare":           -0.18,   # 18% — RARE BUY-ZONE

    # Hard gates per tier
    "acwi_dd_watch_exc":  -0.07,   # ACWI down 7%+ for Early Buy-Check
    "acwi_dd_buy":        -0.07,   # ACWI down 7%+ for BUY-ELIGIBLE
    "acwi_dd_strong":     -0.10,   # ACWI down 10%+ for STRONG BUY

    "vix_watch_exc":       26,     # VIX ≥ 26 for Early Buy-Check
    "vix_buy":             22,     # VIX ≥ 22 for BUY-ELIGIBLE
    "vix_strong":          25,     # VIX ≥ 25 for STRONG BUY

    # Soft conditions for BUY-ELIGIBLE
    "rsi_soft":            45,     # RSI < 45
    "usdinr_buffer":       0.03,   # USD/INR within 3% of 3-month average

    # Red flag: NAV underperformance vs ACWI
    "nav_underperf":      -0.05,   # NAV 5%+ worse than ACWI = red flag

    # Red flag: AUM drop
    "aum_drop":           -0.20,   # AUM down 20%+ after NAV adjustment = red flag
}


# ──────────────────────────────────────────────────────────
# MARKET DATA
# ──────────────────────────────────────────────────────────

def fetch(ticker: str, days: int = LOOKBACK_DAYS + 15) -> pd.Series:
    """Fetch daily closing prices for a ticker."""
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


def drawdown(series: pd.Series, lookback: int = LOOKBACK_DAYS) -> float:
    """Current price vs 3-month high. Negative = below high."""
    if series.empty:
        return 0.0
    window = series.tail(lookback)
    high   = float(window.max())
    now    = float(series.iloc[-1])
    return (now - high) / high if high > 0 else 0.0


def rsi(series: pd.Series, period: int = 14) -> float:
    """14-day Wilder RSI."""
    if len(series) < period + 1:
        return 50.0
    delta = series.diff()
    gain  = delta.clip(lower=0).ewm(com=period - 1, min_periods=period).mean()
    loss  = (-delta.clip(upper=0)).ewm(com=period - 1, min_periods=period).mean()
    rs    = gain / loss
    return float(100 - 100 / (1 + rs.iloc[-1]))


def usdinr_ok(series: pd.Series, buffer: float = T["usdinr_buffer"]) -> bool:
    """True if current USD/INR is within buffer% above 3-month average."""
    if series.empty:
        return True   # assume ok if data unavailable
    avg = float(series.tail(LOOKBACK_DAYS).mean())
    now = float(series.iloc[-1])
    return now <= avg * (1 + buffer)


def usdinr_favourable(series: pd.Series) -> bool:
    """True if current USD/INR is at or below 3-month average (stricter)."""
    if series.empty:
        return False
    avg = float(series.tail(LOOKBACK_DAYS).mean())
    now = float(series.iloc[-1])
    return now <= avg


# ──────────────────────────────────────────────────────────
# DSP NAV
# ──────────────────────────────────────────────────────────

def fetch_nav() -> tuple[float | None, str]:
    """
    Scrape DSP GIFT City NAV page.
    Returns (nav_value, date_string) or (None, reason).
    """
    url     = "https://giftcity.dspim.com/nav"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; DSP-Bot/3.0)"}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        for row in soup.find_all("tr"):
            if "global equity" in row.get_text(" ", strip=True).lower():
                cells = row.find_all("td")
                for cell in reversed(cells):
                    raw = cell.get_text(strip=True).replace("$","").replace(",","")
                    try:
                        val  = float(raw)
                        date = cells[0].get_text(strip=True)
                        return val, date
                    except ValueError:
                        continue
    except Exception as e:
        return None, f"scrape error: {e}"
    return None, "not found in page"


def load_nav_history() -> pd.DataFrame:
    """Load cached NAV history. Returns DataFrame with columns: date, nav."""
    if os.path.exists(NAV_HISTORY_FILE):
        df = pd.read_csv(NAV_HISTORY_FILE, parse_dates=["date"])
        return df.sort_values("date").reset_index(drop=True)
    return pd.DataFrame(columns=["date", "nav"])


def save_nav(nav: float) -> pd.DataFrame:
    """Append today's NAV to cache. Returns updated DataFrame."""
    df    = load_nav_history()
    today = pd.Timestamp(datetime.today().date())
    if today not in pd.to_datetime(df["date"]).values:
        new   = pd.DataFrame([{"date": today, "nav": nav}])
        df    = pd.concat([df, new], ignore_index=True)
        df.to_csv(NAV_HISTORY_FILE, index=False)
    return df


def nav_stale(history: pd.DataFrame) -> bool:
    """True if the most recent NAV entry is older than NAV_STALE_DAYS business days."""
    if history.empty:
        return True
    last_date = pd.to_datetime(history["date"].iloc[-1])
    today     = pd.Timestamp(datetime.today().date())
    # Count business days between last update and today
    bdays     = len(pd.bdate_range(last_date, today)) - 1
    return bdays > NAV_STALE_DAYS


def nav_series(history: pd.DataFrame) -> pd.Series:
    """Return NAV history as a float Series indexed by date."""
    if history.empty:
        return pd.Series(dtype=float)
    s       = pd.Series(history["nav"].values, index=pd.to_datetime(history["date"]))
    s.index.name = "date"
    return s.dropna().sort_index()


# ──────────────────────────────────────────────────────────
# NEWS SEARCH — for regulatory / manager / trustee red flags
# ──────────────────────────────────────────────────────────

def search_news(query: str) -> list[str]:
    """
    Search for recent news headlines using DuckDuckGo Lite (no API key needed).
    Returns a list of headline strings.
    """
    url     = "https://html.duckduckgo.com/html/"
    headers = {"User-Agent": "Mozilla/5.0"}
    params  = {"q": query, "df": "w"}   # last week
    try:
        r       = requests.post(url, data=params, headers=headers, timeout=10)
        soup    = BeautifulSoup(r.text, "html.parser")
        results = soup.find_all("a", class_="result__a", limit=5)
        return [a.get_text(strip=True) for a in results]
    except Exception:
        return []


REGULATORY_KEYWORDS = [
    "LRS restriction", "GIFT City ban", "IFSCA new rule",
    "remittance blocked", "overseas investment limit", "RBI LRS",
]

MANAGER_KEYWORDS = [
    "DSP Global Equity Fund manager", "DSP GIFT City fund manager change",
    "DSP IFSC strategy change", "DSP Global Equity mandate",
    "Orbis Trusteeship", "DSP GIFT City trustee",
]


def check_news_red_flags() -> list[str]:
    """
    Search for regulatory and manager/trustee change headlines.
    Returns list of flagged headlines (empty = no flags found).
    """
    flags = []

    reg_headlines = search_news("DSP GIFT City IFSCA LRS restriction 2026")
    for h in reg_headlines:
        h_lower = h.lower()
        if any(kw.lower() in h_lower for kw in REGULATORY_KEYWORDS):
            flags.append(f"Regulatory news: {h}")

    mgr_headlines = search_news("DSP Global Equity Fund manager change 2026")
    for h in mgr_headlines:
        h_lower = h.lower()
        if any(kw.lower() in h_lower for kw in MANAGER_KEYWORDS):
            flags.append(f"Manager/trustee news: {h}")

    return flags


# ──────────────────────────────────────────────────────────
# RED FLAG EVALUATION
# ──────────────────────────────────────────────────────────

def evaluate_red_flags(
    history:    pd.DataFrame,
    nav_val:    float | None,
    nav_err:    str,
    acwi_dd:    float,
    acwi_ret:   float,   # ACWI return over same period as NAV history
) -> list[str]:
    """
    Check all 6 red flags. Returns list of active flag descriptions.
    Empty list = no red flags.
    """
    flags = []

    # 1. NAV stale
    if nav_val is None:
        flags.append(f"⚠️ DSP NAV unavailable ({nav_err})")
    elif nav_stale(history):
        flags.append("⚠️ DSP NAV not updated for 3+ business days")

    # 2. NAV underperforming ACWI by 5%+
    if nav_val is not None and len(history) >= 10:
        nav_s  = nav_series(history)
        if len(nav_s) >= 2:
            nav_ret = (float(nav_s.iloc[-1]) - float(nav_s.iloc[0])) / float(nav_s.iloc[0])
            underperf = nav_ret - acwi_ret
            if underperf < T["nav_underperf"]:
                flags.append(
                    f"⚠️ DSP NAV underperforming ACWI by "
                    f"{abs(underperf)*100:.1f}% over same period"
                )

    # 3 & 5 & 6. Regulatory / manager / trustee (news search)
    news_flags = check_news_red_flags()
    flags.extend(news_flags)

    # 4. AUM drop (placeholder — DSP does not publish AUM daily)
    # When DSP publishes AUM data, add check here.
    # For now: noted in Discord message as manually verifiable monthly.

    return flags


# ──────────────────────────────────────────────────────────
# SIGNAL ENGINE
# ──────────────────────────────────────────────────────────

def evaluate() -> dict:
    """
    Run all checks. Return a result dict with signal and context.
    """
    print("Fetching market data...")

    # Market data
    acwi_p   = fetch("ACWI")
    vix_p    = fetch("^VIX")
    usdinr_p = fetch("USDINR=X")

    acwi_dd_val  = drawdown(acwi_p)
    acwi_rsi     = rsi(acwi_p)
    vix_now      = float(vix_p.iloc[-1]) if not vix_p.empty else 0.0
    usdinr_now   = float(usdinr_p.iloc[-1]) if not usdinr_p.empty else 0.0
    usdinr_avg   = float(usdinr_p.tail(LOOKBACK_DAYS).mean()) if not usdinr_p.empty else 0.0

    # ACWI return over NAV history window (for underperformance check)
    acwi_ret = (
        (float(acwi_p.iloc[-1]) - float(acwi_p.iloc[0])) / float(acwi_p.iloc[0])
        if len(acwi_p) >= 2 else 0.0
    )

    # DSP NAV
    nav_val, nav_info = fetch_nav()
    history = load_nav_history()
    if nav_val is not None:
        history = save_nav(nav_val)

    nav_s  = nav_series(history)
    nav_dd = drawdown(nav_s, lookback=len(nav_s)) if len(nav_s) >= 5 else None

    # Red flags
    red_flags = evaluate_red_flags(history, nav_val, nav_info, acwi_dd_val, acwi_ret)

    # ── Signal logic ────────────────────────────────────────

    signal     = "SILENCE"
    tier       = ""
    reasons    = []

    if red_flags:
        signal = "RED_FLAG"
        tier   = "RED FLAG ACTIVE"

    elif nav_dd is None:
        signal = "SILENCE"
        tier   = "WAIT — insufficient NAV history (building cache)"

    elif nav_dd > T["nav_watch"]:
        # < 5% drawdown
        signal = "SILENCE"
        tier   = "WAIT"

    elif nav_dd > T["nav_buy_eligible"]:
        # 5–8% drawdown — WATCH, check exception
        acwi_gate  = acwi_dd_val <= T["acwi_dd_watch_exc"]
        vix_gate   = vix_now >= T["vix_watch_exc"]
        fx_gate    = usdinr_favourable(usdinr_p)

        if acwi_gate and vix_gate and fx_gate:
            signal  = "BUY"
            tier    = "EARLY BUY-CHECK"
            reasons = [
                f"DSP NAV down {abs(nav_dd)*100:.1f}% from 3-month high",
                f"ACWI down {abs(acwi_dd_val)*100:.1f}%",
                f"VIX at {vix_now:.1f} (≥26 threshold met)",
                f"USD/INR at ₹{usdinr_now:.2f} — favourable",
            ]
        else:
            signal = "SILENCE"
            tier   = "WATCH"

    elif nav_dd > T["nav_strong"]:
        # 8–12% drawdown — BUY-ELIGIBLE
        acwi_gate = acwi_dd_val <= T["acwi_dd_buy"]
        vix_gate  = vix_now >= T["vix_buy"]

        soft_rsi    = acwi_rsi < T["rsi_soft"]
        soft_usdinr = usdinr_ok(usdinr_p)
        soft_count  = sum([soft_rsi, soft_usdinr])

        if acwi_gate and vix_gate and soft_count >= 1:
            signal  = "BUY"
            tier    = "BUY-ELIGIBLE" + (" (HIGHER)" if soft_count == 2 else " (LOWER)")
            reasons = [
                f"DSP NAV down {abs(nav_dd)*100:.1f}% from 3-month high",
                f"ACWI down {abs(acwi_dd_val)*100:.1f}% — hard gate met",
                f"VIX at {vix_now:.1f} — hard gate met",
                f"RSI at {acwi_rsi:.1f} {'✅' if soft_rsi else '❌'}  "
                f"| USD/INR ₹{usdinr_now:.2f} vs avg ₹{usdinr_avg:.2f} "
                f"{'✅' if soft_usdinr else '❌'}",
                f"Soft conditions met: {soft_count}/2",
            ]
        else:
            signal = "SILENCE"
            tier   = "WATCH — BUY-ELIGIBLE conditions not fully met"

    elif nav_dd > T["nav_rare"]:
        # 12–18% drawdown — STRONG BUY
        acwi_gate = acwi_dd_val <= T["acwi_dd_strong"]
        vix_gate  = vix_now >= T["vix_strong"]

        if acwi_gate and vix_gate:
            signal  = "BUY"
            tier    = "STRONG BUY"
            reasons = [
                f"DSP NAV down {abs(nav_dd)*100:.1f}% from 3-month high",
                f"ACWI down {abs(acwi_dd_val)*100:.1f}% — hard gate met",
                f"VIX at {vix_now:.1f} — hard gate met",
                f"RSI at {acwi_rsi:.1f} | USD/INR ₹{usdinr_now:.2f}",
            ]
        else:
            signal = "SILENCE"
            tier   = "WATCH — STRONG BUY conditions not fully met"

    else:
        # 18%+ drawdown — RARE BUY-ZONE
        signal  = "BUY"
        tier    = "RARE BUY-ZONE"
        reasons = [
            f"DSP NAV down {abs(nav_dd)*100:.1f}% from 3-month high — rare correction",
            f"ACWI down {abs(acwi_dd_val)*100:.1f}%",
            f"VIX at {vix_now:.1f} | RSI at {acwi_rsi:.1f}",
            f"USD/INR ₹{usdinr_now:.2f} vs avg ₹{usdinr_avg:.2f}",
            "Deploy in 2–3 tranches. Review red flags before each.",
        ]

    return {
        "signal":      signal,
        "tier":        tier,
        "reasons":     reasons,
        "red_flags":   red_flags,
        "nav_val":     nav_val,
        "nav_dd":      nav_dd,
        "nav_info":    nav_info,
        "acwi_dd":     acwi_dd_val,
        "vix":         vix_now,
        "rsi":         acwi_rsi,
        "usdinr_now":  usdinr_now,
        "usdinr_avg":  usdinr_avg,
        "timestamp":   datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    }


# ──────────────────────────────────────────────────────────
# DISCORD
# ──────────────────────────────────────────────────────────

def build_payload(result: dict) -> dict:
    """Build Discord embed. Two possible messages: BUY or RED FLAG."""

    if result["signal"] == "RED_FLAG":
        embed = {
            "title":       "🚨 DSP Global Equity Fund — RED FLAG ACTIVE",
            "description": (
                "**Do not invest until all red flags are resolved.**\n\n"
                "Active flags:\n" +
                "\n".join(f"• {f}" for f in result["red_flags"])
            ),
            "color": 0xFF0000,
            "fields": [
                {
                    "name":  "What to do",
                    "value": (
                        "No action required from you right now.\n"
                        "This bot will alert you again when flags are clear "
                        "and a genuine buy signal fires."
                    ),
                    "inline": False,
                },
                {
                    "name":  "Also verify monthly",
                    "value": (
                        "Fund AUM at giftcity.dspim.com — "
                        "check if AUM has dropped significantly beyond NAV movement."
                    ),
                    "inline": False,
                },
            ],
            "footer": {
                "text": f"DSP Signal Bot  •  {result['timestamp']}  •  Not financial advice"
            },
        }

    else:   # BUY
        nav_str = (
            f"${result['nav_val']:.4f}" if result["nav_val"]
            else "unavailable — using cached data"
        )
        tranche_note = (
            "\n\n⚠️ **Tranche discipline applies.** "
            "Review red flags before each tranche. "
            "Do not invest if USD/INR is in freefall or NAV data is stale."
            if result["tier"] == "RARE BUY-ZONE" else ""
        )

        embed = {
            "title":       f"✅ DSP Global Equity Fund — INVEST MORE",
            "description": (
                f"**Signal: {result['tier']}**\n\n"
                f"Log in to your investment account and invest more "
                f"into the DSP Global Equity Fund (GIFT City)."
                f"{tranche_note}"
            ),
            "color": (
                0x00C851 if "STRONG" in result["tier"] or "RARE" in result["tier"]
                else 0xFFBB33
            ),
            "fields": [
                {
                    "name":   "Why this signal fired",
                    "value":  "\n".join(f"• {r}" for r in result["reasons"]),
                    "inline": False,
                },
                {
                    "name":   "Fund NAV",
                    "value":  nav_str,
                    "inline": True,
                },
                {
                    "name":   "Where to invest",
                    "value":  "giftcity.dspim.com  or  Vested Finance → Global Funds",
                    "inline": False,
                },
            ],
            "footer": {
                "text": (
                    f"DSP Signal Bot  •  {result['timestamp']}  •  "
                    "Not financial advice  •  Verify NAV before investing"
                )
            },
        }

    return {"embeds": [embed]}


def send(payload: dict) -> bool:
    """POST embed to Discord webhook."""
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


# ──────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────

def main():
    print(f"\n{'─'*55}")
    print(f"  DSP Signal Bot  |  {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"{'─'*55}\n")

    result = evaluate()

    # Console log
    print(f"  Signal:    {result['signal']}")
    print(f"  Tier:      {result['tier']}")
    if result["nav_dd"] is not None:
        print(f"  NAV DD:    {result['nav_dd']*100:.2f}%")
    print(f"  ACWI DD:   {result['acwi_dd']*100:.2f}%")
    print(f"  VIX:       {result['vix']:.1f}")
    print(f"  RSI:       {result['rsi']:.1f}")
    print(f"  USD/INR:   ₹{result['usdinr_now']:.2f}  (avg ₹{result['usdinr_avg']:.2f})")
    if result["red_flags"]:
        print(f"  Red flags: {len(result['red_flags'])} active")
        for f in result["red_flags"]:
            print(f"    • {f}")

    # Only post to Discord on BUY or RED_FLAG — complete silence otherwise
    if result["signal"] in ("BUY", "RED_FLAG"):
        payload = build_payload(result)
        send(payload)
        print(f"\n  → Discord alert sent: {result['signal']}")
    else:
        print(f"\n  → Silence. No Discord message.")

    print(f"\n{'─'*55}\n")


if __name__ == "__main__":
    main()
