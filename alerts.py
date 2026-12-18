"""
News alerts for short-term S&P 500 trades.

Three triggers:
  1. Earnings  - EPS beat, revenue beat, guidance raised
  2. Upgrade   - a fresh upgrade (or a 15%+ price-target raise) from a big bank
  3. News move - stock up 1-5% on 3x volume, beating the S&P and its sector,
                 with good news behind it (contract, partnership, approval, ...)
Earnings + upgrade on the same stock the same day = STRONG BUY.

Every alert also has to pass: overall market OK, stock up only 1-5%
(1-2% ideal), volume at least 2x normal for that time of day.

Usage:
  python alerts.py check      # normal run (every 5 minutes)
  python alerts.py test       # send a sample alert to your phone
  python alerts.py universe   # rebuild the company list now
  python alerts.py calendar   # send this week's earnings calendar now

Needs two secrets (environment variables): FINNHUB_KEY and NTFY_TOPIC.
"""

import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

# =====================================================================
#  YOUR RULES - change the numbers here
# =====================================================================
MIN_REVENUE = 10e9                # skip companies under $10B yearly revenue
EXCLUDED_SUB_INDUSTRIES = {        # banks, insurance, tobacco
    "Diversified Banks", "Regional Banks",
    "Insurance Brokers", "Life & Health Insurance", "Multi-line Insurance",
    "Property & Casualty Insurance", "Reinsurance",
    "Tobacco",
}
REVENUE_BEAT_PCT = 5.0            # revenue must beat the estimate by this %
MIN_UP_PCT = 1.0                  # stock must be up at least this much...
IDEAL_UP_PCT = 2.0                # ...ideally no more than this...
MAX_UP_PCT = 5.0                  # ...and never more than this
VOLUME_MULT = 2.0                 # volume vs normal for this time of day
MARKET_SKIP_PCT = -1.0            # skip everything if S&P (SPY) is down this much
STOP_LOSS_PCT = 2.0               # suggested stop loss below entry
ENTRY_WINDOW_MIN = 30             # keep checking a trigger this long after it appears
STALE_AFTER = {"bmo": (9, 0), "amc": (16, 30)}  # Central: ignore news first seen after this
BIG_BANKS = [                     # upgrades that count
    "JP Morgan", "JPMorgan", "Goldman Sachs", "Morgan Stanley",
    "Bank of America", "BofA", "Citigroup", "Citi", "Wells Fargo",
    "UBS", "Barclays", "Deutsche Bank",
]
ACTIVE_FROM, ACTIVE_TO = 5, 22    # checks every 5 min, 5am-10pm Central, weekdays
UPGRADE_SCANS = ["06:30", "08:15"]  # Central time; upgrades come out pre-market
TARGET_RAISE_PCT = 15.0           # a big-bank price-target raise counts if it's this big

# News moves (trigger 3): unusual move first, then the news behind it
NEWS_VOLUME_MULT = 3.0            # volume vs normal for this time of day
OUTPERFORM_PCT = 1.0              # must beat both the S&P and its own sector by this much
NEWS_LOOKBACK_HOURS = 6           # news must be this recent (16h before the open)
POSITIVE_NEWS = [
    r"\b(wins?|won|awarded|secures?|lands?)\b.{0,40}\b(contract|deal|order|award)",
    r"\b(contract|order)\b.{0,30}\b(worth|valued|billion|million)",
    r"\b(partner(s|ship)?|collaborat\w+|alliance|teams? up)\b",
    r"\b(agreement|deal) with\b", r"\bselected by\b",
    r"\b(fda|ema)\b.{0,30}\b(approv|clear|authoriz)", r"\bapproval\b",
    r"\b(buyback|repurchase)", r"\b(rais|increas|hik|boost)\w*\b.{0,15}\bdividend", r"\bspecial dividend",
    r"\bto acquire\b", r"\bacquires\b", r"\bstock split\b",
    r"\b(launch|unveil|introduc)\w*\b", r"\brecord (sales|revenue|orders|deliveries|quarter)",
    r"\bprice target\b.{0,30}\b(rais|lift|boost|hik)", r"\b(rais|lift|boost|hik)\w*\b.{0,30}\bprice target",
    r"\bupgrade[sd]?\b", r"\b(added|join\w*) (to )?the s&p", r"\binvest\w* \$?\d",
    r"\b(beats?|tops?|surpass\w*)\b.{0,20}\b(estimates|expectations)",
]
NEGATIVE_NEWS = [
    r"\bdowngrade", r"\b(cut|lower|slash|reduc)\w*\b.{0,30}\b(price target|guidance|outlook|forecast|dividend)",
    r"\b(miss|misses|missed)\b", r"\b(probe|investigation|subpoena|lawsuit|sued|fraud|indict)",
    r"\brecall", r"\b(resign|ousted|steps down)", r"\b(delay|halt|suspend)\w*\b",
    r"\bshort sell", r"\b(warn|warning)\b", r"\b(plunge|tumble|slump|sink)\w*\b", r"\bbankrupt",
]
# =====================================================================

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "data", "state.json")
UNIVERSE_FILE = os.path.join(HERE, "data", "universe.json")
LOG_FILE = os.path.join(HERE, "data", "alerts_log.csv")
FINNHUB = "https://finnhub.io/api/v1"
UA = {"User-Agent": "Mozilla/5.0 (news-alerts personal script)"}


# ---------------------------------------------------------------------
#  Small helpers
# ---------------------------------------------------------------------
def now_ct():
    return dt.datetime.now(CT)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)


def finnhub(path, **params):
    params["token"] = os.environ["FINNHUB_KEY"]
    for attempt in range(3):
        r = requests.get(f"{FINNHUB}/{path}", params=params, timeout=20)
        if r.status_code == 429:          # free plan: 60 calls/minute
            time.sleep(5)
            continue
        r.raise_for_status()
        return r.json()
    return {}


def notify(title, body, priority=3, tags=(), url=None):
    msg = {"topic": os.environ["NTFY_TOPIC"], "title": title, "message": body,
           "priority": priority, "tags": list(tags)}
    if url:
        msg["click"] = url
    r = requests.post("https://ntfy.sh/", json=msg, timeout=20)
    r.raise_for_status()


def session_now(t=None):
    """Which part of the trading day it is (Central time)."""
    t = t or now_ct()
    hm = t.hour * 60 + t.minute
    if hm < 8 * 60 + 30:
        return "pre"
    if hm < 15 * 60:
        return "regular"
    return "post"


SESSION_START = {"pre": (3, 0), "regular": (8, 30), "post": (15, 0)}  # Central


# ---------------------------------------------------------------------
#  Universe: S&P 500, $10B+ revenue, no banks / insurance / tobacco
# ---------------------------------------------------------------------
def build_universe():
    html = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                        headers=UA, timeout=30).text
    table = pd.read_html(io.StringIO(html))[0]
    out, dropped = {}, {"industry": 0, "revenue": 0, "no_data": 0}
    for _, row in table.iterrows():
        sym = str(row["Symbol"]).strip()
        sub = str(row["GICS Sub-Industry"]).strip()
        if sub in EXCLUDED_SUB_INDUSTRIES:
            dropped["industry"] += 1
            continue
        try:
            rev = yf.Ticker(sym.replace(".", "-")).info.get("totalRevenue")
        except Exception:
            rev = None
        if not rev:
            dropped["no_data"] += 1
            continue
        if rev < MIN_REVENUE:
            dropped["revenue"] += 1
            continue
        out[sym] = {"name": row["Security"], "sector": row["GICS Sector"],
                    "sub_industry": sub, "revenue": rev}
        time.sleep(0.2)
    data = {"built": now_ct().isoformat(), "companies": out, "dropped": dropped}
    save_json(UNIVERSE_FILE, data)
    print(f"Universe: {len(out)} companies kept, dropped {dropped}")
    return data


def get_universe():
    data = load_json(UNIVERSE_FILE, None)
    if data:
        age = now_ct() - dt.datetime.fromisoformat(data["built"])
        if age < dt.timedelta(days=7):
            return data["companies"]
    return build_universe()["companies"]


# ---------------------------------------------------------------------
#  Market data (Yahoo, free): price move and volume vs normal
# ---------------------------------------------------------------------
def price_move(sym):
    """Current price and % move vs the last regular-session close."""
    info = yf.Ticker(sym.replace(".", "-")).info
    sess = session_now()
    if sess == "regular":
        price = info.get("regularMarketPrice")
        ref = info.get("regularMarketPreviousClose") or info.get("previousClose")
    elif sess == "pre":
        price = info.get("preMarketPrice") or info.get("regularMarketPrice")
        ref = info.get("regularMarketPrice")       # = yesterday's close
    else:
        price = info.get("postMarketPrice") or info.get("regularMarketPrice")
        ref = info.get("regularMarketPrice")       # = today's close
    if not price or not ref:
        return None, None
    return price, (price / ref - 1) * 100


def volume_ratio(sym):
    """Volume so far in this session vs the same window on the previous days."""
    try:
        df = yf.Ticker(sym.replace(".", "-")).history(
            period="6d", interval="5m", prepost=True)
    except Exception:
        return None
    return volume_ratio_df(df)


def volume_ratio_df(df, t=None):
    if df is None or df.empty:
        return None
    df = df.copy()
    df.index = df.index.tz_convert(CT)
    t = t or now_ct()
    sh, sm = SESSION_START[session_now(t)]
    totals = {}
    for day, g in df.groupby(df.index.date):
        start = dt.datetime.combine(day, dt.time(sh, sm), CT)
        end = dt.datetime.combine(day, t.time(), CT)
        totals[day] = g[(g.index >= start) & (g.index <= end)]["Volume"].sum()
    today = t.date()
    if today not in totals:
        return None
    past = [v for d, v in totals.items() if d != today and v > 0]
    if not past:
        return None
    return float(totals[today] / (sum(past) / len(past)))


def market_change():
    _, pct = price_move("SPY")
    return pct


def move_from_bars(df, t=None):
    """Last price and % move vs the last regular close, from 5-minute bars."""
    df = df.dropna(subset=["Close"])
    if df.empty:
        return None, None
    df = df.copy()
    df.index = df.index.tz_convert(CT)
    t = t or now_ct()
    hm = df.index.hour * 60 + df.index.minute
    regular = df[(hm >= 8 * 60 + 30) & (hm < 15 * 60)]
    if session_now(t) == "post":
        ref_bars = regular[regular.index.date == t.date()]
    else:
        ref_bars = regular[regular.index.date < t.date()]
    if ref_bars.empty:
        return None, None
    ref = ref_bars["Close"].iloc[-1]
    price = df["Close"].iloc[-1]
    return float(price), float((price / ref - 1) * 100)


def scan_movers(universe, t=None):
    """Every stock up 1-5% on 3x volume and beating the S&P and its sector."""
    t = t or now_ct()
    yahoo = {sym.replace(".", "-"): sym for sym in universe}
    data = yf.download(list(yahoo) + ["SPY"], period="6d", interval="5m", prepost=True,
                       group_by="ticker", threads=True, progress=False, auto_adjust=False)
    moves = {}
    for ysym, sym in list(yahoo.items()) + [("SPY", "SPY")]:
        try:
            df = data[ysym]
        except KeyError:
            continue
        price, pct = move_from_bars(df, t)
        if pct is not None:
            moves[sym] = (price, pct, df)
    spy = moves.get("SPY", (None, None, None))[1]
    by_sector = {}
    for sym, (_, pct, _) in moves.items():
        if sym in universe:
            by_sector.setdefault(universe[sym].get("sector"), []).append((sym, pct))
    out = {}
    for sym, (price, pct, df) in moves.items():
        if sym == "SPY" or not (MIN_UP_PCT <= pct <= MAX_UP_PCT):
            continue
        others = [p for s2, p in by_sector.get(universe[sym].get("sector"), []) if s2 != sym]
        sector = float(pd.Series(others).median()) if others else 0.0
        if spy is None or pct - spy < OUTPERFORM_PCT or pct - sector < OUTPERFORM_PCT:
            continue
        vol = volume_ratio_df(df, t)
        if vol is None or vol < NEWS_VOLUME_MULT:
            continue
        out[sym] = {"price": price, "pct": pct, "volume": float(vol), "spy": spy, "sector": sector}
    return out, spy


def recent_news(sym, t=None):
    t = t or now_ct()
    hours = 16 if session_now(t) == "pre" else NEWS_LOOKBACK_HOURS
    since = t - dt.timedelta(hours=hours)
    news = finnhub("company-news", symbol=sym,
                   **{"from": since.strftime("%Y-%m-%d"), "to": t.strftime("%Y-%m-%d")}) or []
    return [n for n in news if n.get("datetime", 0) >= since.timestamp()]


def classify_news(items):
    """Returns ('positive'|'negative'|'none', best headlines)."""
    good, bad = [], []
    for n in items:
        text = f"{n.get('headline', '')}. {n.get('summary', '')}"
        if any(re.search(p, n.get("headline", ""), re.I) for p in NEGATIVE_NEWS):  # headline only
            bad.append(n)
        elif any(re.search(p, text, re.I) for p in POSITIVE_NEWS):
            good.append(n)
    if bad:
        return "negative", bad[:2]
    if good:
        return "positive", sorted(good, key=lambda n: -n.get("datetime", 0))[:2]
    return "none", []


# ---------------------------------------------------------------------
#  Guidance from today's news headlines
# ---------------------------------------------------------------------
GUIDE_UP = re.compile(
    r"(rais|lift|boost|hik|increas)\w*\s+([\w-]+\s+){0,4}(guidance|outlook|forecast)"
    r"|(guidance|outlook|forecast)\s+([\w-]+\s+){0,4}(above|tops|beats|ahead)", re.I)
GUIDE_DOWN = re.compile(
    r"(cut|lower|slash|reduc|trim)\w*\s+([\w-]+\s+){0,4}(guidance|outlook|forecast)"
    r"|(guidance|outlook|forecast)\s+([\w-]+\s+){0,4}(below|miss|disappoint|weak)"
    r"|(weak|soft|disappointing)\s+([\w-]+\s+){0,2}(guidance|outlook|forecast)", re.I)


def guidance_from_news(sym, day):
    news = finnhub("company-news", symbol=sym, **{"from": day, "to": day}) or []
    return classify_guidance([f"{n.get('headline', '')}. {n.get('summary', '')}"
                              for n in news])


def classify_guidance(texts):
    up = any(GUIDE_UP.search(t) for t in texts)
    down = any(GUIDE_DOWN.search(t) for t in texts)
    if down and not up:
        return "lowered"
    if up and not down:
        return "raised"
    if up and down:
        return "mixed"
    return "unknown"


# ---------------------------------------------------------------------
#  The decision: BUY / STRONG BUY / WATCH / SKIP
# ---------------------------------------------------------------------
def evaluate(trigger, facts):
    """facts: dict with the numbers. Returns (call, checklist, summary)."""
    # each check: (ok True/False/None, text, hard fail?, permanent fail?)
    checks = []

    if "earnings" in trigger:
        e = facts["earnings"]
        eps_ok = (e["eps"] is not None and e["eps_est"] is not None
                  and e["eps"] > e["eps_est"])
        checks.append((eps_ok, f"EPS {fmt(e['eps'])} vs {fmt(e['eps_est'])} est", True, True))
        if e["rev"] and e["rev_est"]:
            beat = (e["rev"] / e["rev_est"] - 1) * 100
            checks.append((beat >= REVENUE_BEAT_PCT,
                           f"Revenue {money(e['rev'])} vs {money(e['rev_est'])} ({beat:+.1f}%)",
                           beat < 0, beat < 0))
        else:
            checks.append((None, "Revenue estimate not available", False, False))
        g = facts["guidance"]
        checks.append({"raised": (True, "Guidance raised", False, False),
                       "lowered": (False, "Guidance LOWERED", True, True),
                       "mixed": (None, "Guidance unclear (mixed headlines)", False, False),
                       "unknown": (None, "Guidance not found in news yet", False, False)}[g])

    if "upgrade" in trigger:
        u = facts["upgrade"]
        if u.get("target_pct"):
            checks.append((True, f"Price target: {u['firm']} {u['from']} -> {u['to']} "
                                 f"(+{u['target_pct']:.0f}%)", False, False))
        else:
            checks.append((True, f"Upgrade: {u['firm']} {u['from'] or '?'} -> {u['to']}", False, False))

    if "news" in trigger:
        n = facts["news"]
        checks.append((True, "Good news: " + n["headlines"][0], False, False))
        out = n["pct"] - max(n["spy"], n["sector"])
        checks.append((out >= OUTPERFORM_PCT, f"Beating S&P and its sector by {out:.1f}%", False, False))

    pct = facts["pct"]
    if pct is None:
        checks.append((None, "Price not available", False, False))
    else:
        in_range = MIN_UP_PCT <= pct <= MAX_UP_PCT
        note = "ideal" if MIN_UP_PCT <= pct <= IDEAL_UP_PCT else f"range {MIN_UP_PCT:g}-{MAX_UP_PCT:g}%"
        checks.append((in_range, f"Up {pct:+.1f}% ({note})", pct > MAX_UP_PCT or pct < 0, False))

    vol = facts["volume"]
    if vol is None:
        checks.append((None, "Volume not available", False, False))
    else:
        need = NEWS_VOLUME_MULT if trigger == "news" else VOLUME_MULT
        checks.append((vol >= need, f"Volume {vol:.1f}x normal for this time", False, False))

    mkt = facts["market"]
    if mkt is None:
        checks.append((None, "Market check not available", False, False))
    else:
        checks.append((mkt > MARKET_SKIP_PCT, f"Market {'OK' if mkt > MARKET_SKIP_PCT else 'FALLING'} (S&P {mkt:+.1f}%)",
                       mkt <= MARKET_SKIP_PCT, False))

    checks = [(None if ok is None else bool(ok), text, hard, perm) for ok, text, hard, perm in checks]
    hard_fail = any(ok is False and hard for ok, _, hard, _ in checks)
    final = any(ok is False and perm for ok, _, _, perm in checks)
    not_met = sum(1 for ok, *_ in checks if ok is not True)

    if hard_fail:
        call = "SKIP"
    elif not_met == 0:
        call = "STRONG BUY" if trigger == "earnings+upgrade" else "BUY"
    elif not_met == 1:
        call = "WATCH"
    else:
        call = "SKIP"

    checklist = "\n".join(("✅ " if ok else "❌ " if ok is False else "❔ ") + text
                          for ok, text, *_ in checks)
    return call, checklist, summary_line(trigger, facts), final


def summary_line(trigger, facts):
    parts = []
    if "earnings" in trigger:
        e = facts["earnings"]
        if e["eps"] is not None and e["eps_est"] is not None:
            parts.append("beat earnings" if e["eps"] > e["eps_est"] else "missed earnings")
        if e["rev"] and e["rev_est"]:
            parts.append(f"revenue {(e['rev'] / e['rev_est'] - 1) * 100:+.0f}% vs estimate")
        parts.append({"raised": "raised guidance", "lowered": "lowered guidance",
                      "mixed": "guidance unclear", "unknown": "guidance not out yet"}[facts["guidance"]])
    if "upgrade" in trigger:
        u = facts["upgrade"]
        parts.append(f"price target raised {u['target_pct']:.0f}% by {u['firm']}" if u.get("target_pct")
                     else f"upgraded by {u['firm']}")
    if "news" in trigger:
        parts.append(f"good news ({facts['news']['kind']})")
    if facts["pct"] is not None:
        parts.append(f"up {facts['pct']:.1f}%" if facts["pct"] >= 0 else f"down {-facts['pct']:.1f}%")
    s = ", ".join(parts)
    return s[:1].upper() + s[1:] + "."


def fmt(x):
    return "n/a" if x is None else f"{x:.2f}"


def money(x):
    return f"${x / 1e9:.1f}B" if x >= 1e9 else f"${x / 1e6:.0f}M"


def build_message(sym, name, call, checklist, summary, price, sess):
    title = f"{call}: {sym}"
    lines = [f"{name}", summary, "", checklist]
    if price and call in ("BUY", "STRONG BUY", "WATCH", "NEWS MOVE"):
        stop = price * (1 - STOP_LOSS_PCT / 100)
        lines += ["", f"Price ${price:.2f} · stop ${stop:.2f} (-{STOP_LOSS_PCT:g}%)"]
    if sess != "regular":
        lines.append(f"⚠️ {'Pre-market' if sess == 'pre' else 'After-hours'}: thin trading, prices can jump")
    return title, "\n".join(lines)


# ---------------------------------------------------------------------
#  Collect triggers
# ---------------------------------------------------------------------
def earnings_today(universe, day):
    cal = finnhub("calendar/earnings", **{"from": day, "to": day}).get("earningsCalendar", [])
    out = {}
    for e in cal:
        sym = e.get("symbol")
        if sym in universe and e.get("epsActual") is not None:
            out[sym] = {"eps": e.get("epsActual"), "eps_est": e.get("epsEstimate"),
                        "rev": e.get("revenueActual"), "rev_est": e.get("revenueEstimate"),
                        "hour": e.get("hour")}
    return out


def scan_upgrades(universe, day):
    found = {}
    for sym in universe:
        try:
            df = yf.Ticker(sym.replace(".", "-")).upgrades_downgrades
        except Exception:
            continue
        if df is None or df.empty:
            continue
        df = df.reset_index()
        df["GradeDate"] = pd.to_datetime(df["GradeDate"])
        today = df[df["GradeDate"].dt.strftime("%Y-%m-%d") == day]
        for _, r in today.iterrows():
            if not any(b.lower() in str(r["Firm"]).lower() for b in BIG_BANKS):
                continue
            if str(r["Action"]).lower() == "up":
                found[sym] = {"firm": r["Firm"], "from": r.get("FromGrade"), "to": r.get("ToGrade")}
                break
            cur, prior = r.get("currentPriceTarget"), r.get("priorPriceTarget")
            if cur and prior and prior > 0 and (cur / prior - 1) * 100 >= TARGET_RAISE_PCT:
                found[sym] = {"firm": r["Firm"], "from": f"${prior:.0f}", "to": f"${cur:.0f}",
                              "target_pct": (cur / prior - 1) * 100}
                break
        time.sleep(0.1)
    return found


# ---------------------------------------------------------------------
#  Main run
# ---------------------------------------------------------------------
def log_alert(row):
    new = not os.path.exists(LOG_FILE)
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def run_check():
    t = now_ct()
    if t.weekday() >= 5 or not (ACTIVE_FROM <= t.hour < ACTIVE_TO):
        print("Outside alert hours, nothing to do.")
        return
    day = t.astimezone(ET).strftime("%Y-%m-%d")
    state = load_json(STATE_FILE, {})
    if state.get("day") != day:
        state = {"day": day, "triggers": {}, "scans_done": [], "calendar": state.get("calendar", {})}
    universe = get_universe()

    maybe_send_calendar(universe, state, t)

    # 1. Earnings that came out
    for sym, e in earnings_today(universe, day).items():
        trig = state["triggers"].setdefault(sym, {})
        if "earnings" not in trig:
            trig["earnings"] = {"first_seen": t.isoformat(), **e}
            cutoff = STALE_AFTER.get(e.get("hour"))
            if cutoff and (t.hour, t.minute) >= cutoff:
                trig["done"] = trig["stale"] = True   # old news: don't alert

    # 2. Big-bank upgrades (a couple of scans per morning)
    for hhmm in UPGRADE_SCANS:
        h, m = map(int, hhmm.split(":"))
        if hhmm not in state["scans_done"] and (t.hour, t.minute) >= (h, m):
            late = (t.hour * 60 + t.minute) - (h * 60 + m) > 60
            for sym, u in ({} if late else scan_upgrades(universe, day)).items():
                state["triggers"].setdefault(sym, {}).setdefault("upgrade", {"first_seen": t.isoformat(), **u})
            state["scans_done"].append(hhmm)

    # 3. Evaluate everything still inside its window
    mkt = None
    for sym, trig in state["triggers"].items():
        if trig.get("done"):
            continue
        if not any(k in trig for k in ("earnings", "upgrade")):
            continue
        first = min(dt.datetime.fromisoformat(v["first_seen"]) for k, v in trig.items()
                    if k in ("earnings", "upgrade"))
        window = dt.timedelta(minutes=ENTRY_WINDOW_MIN)
        if "upgrade" in trig and first.hour * 60 + first.minute < 8 * 60 + 30:
            window = dt.datetime.combine(first.date(), dt.time(9, 0), CT) - first  # pre-market upgrades: until 9:00
        expired = t - first > window

        kind = "+".join(k for k in ("earnings", "upgrade") if k in trig)
        if mkt is None:
            mkt = market_change()
        price, pct = price_move(sym)
        facts = {"pct": pct, "volume": volume_ratio(sym), "market": mkt}
        if "earnings" in trig:
            facts["earnings"] = trig["earnings"]
            facts["guidance"] = guidance_from_news(sym, day)
        if "upgrade" in trig:
            facts["upgrade"] = trig["upgrade"]
        call, checklist, summary, final = evaluate(kind, facts)
        sess = session_now(t)

        send = call in ("BUY", "STRONG BUY") or (call == "WATCH" and not trig.get("watch_sent"))
        if send:
            title, body = build_message(sym, universe[sym]["name"], call, checklist, summary, price, sess)
            notify(title, body,
                   priority=4 if call != "WATCH" else 3,
                   tags=["chart_with_upwards_trend"] if call != "WATCH" else ["eyes"],
                   url=f"https://finance.yahoo.com/quote/{sym.replace('.', '-')}")
            print(f"Sent: {title}")
        if call in ("BUY", "STRONG BUY") or expired or final:
            trig["done"] = True
        if call == "WATCH":
            trig["watch_sent"] = True
        if call in ("BUY", "STRONG BUY") or trig.get("done"):
            log_alert({"time_ct": t.strftime("%Y-%m-%d %H:%M"), "symbol": sym, "trigger": kind,
                       "call": call, "price": round(price, 2) if price else "",
                       "stop": round(price * (1 - STOP_LOSS_PCT / 100), 2) if price else "",
                       "summary": summary})

    # 4. News moves: unusual move first, then check the news behind it
    try:
        movers, spy = scan_movers(universe, t)
    except Exception as ex:
        print(f"Mover scan failed: {ex}")
        movers, spy = {}, None
    for sym, m in movers.items():
        trig = state["triggers"].setdefault(sym, {})
        if "earnings" in trig or "news" in trig:
            continue                      # earnings handled above; one news alert per day
        kind, items = classify_news(recent_news(sym, t))
        heads = [f"{n.get('headline', '').strip()} ({n.get('source', '')})" for n in items]
        trig["news"] = {"first_seen": t.isoformat(), "kind": kind, "headlines": heads,
                        "pct": round(m["pct"], 2)}
        if kind != "positive":
            log_alert({"time_ct": t.strftime("%Y-%m-%d %H:%M"), "symbol": sym, "trigger": "news",
                       "call": "SKIP", "price": round(m["price"], 2), "stop": "",
                       "summary": f"Up {m['pct']:.1f}% on {m['volume']:.1f}x volume, news: {kind}"
                                  + (f" - {heads[0]}" if heads else "")})
            continue
        facts = {"pct": m["pct"], "volume": m["volume"], "market": spy,
                 "news": {"headlines": heads, "kind": news_kind(items), "pct": m["pct"],
                          "spy": m["spy"], "sector": m["sector"]}}
        call, checklist, summary, _ = evaluate("news", facts)
        if call in ("BUY", "STRONG BUY"):
            call = "NEWS MOVE"
            title, body = build_message(sym, universe[sym]["name"], call, checklist, summary,
                                        m["price"], session_now(t))
            if len(heads) > 1:
                body += "\n\nAlso: " + heads[1]
            notify(title, body, priority=4, tags=["newspaper"],
                   url=f"https://finance.yahoo.com/quote/{sym.replace('.', '-')}")
            print(f"Sent: {title}")
        log_alert({"time_ct": t.strftime("%Y-%m-%d %H:%M"), "symbol": sym, "trigger": "news",
                   "call": call, "price": round(m["price"], 2),
                   "stop": round(m["price"] * (1 - STOP_LOSS_PCT / 100), 2), "summary": summary})
    save_json(STATE_FILE, state)


NEWS_KINDS = [("contract", r"contract|order|award|selected by"), ("partnership", r"partner|collaborat|alliance|agreement|deal with|teams? up"),
              ("approval", r"approv|clear|authoriz"), ("buyback", r"buyback|repurchase"), ("dividend", r"dividend"),
              ("acquisition", r"acquir"), ("analyst", r"price target|upgrade"), ("product", r"launch|unveil|introduc"),
              ("index", r"s&p"), ("stock split", r"split"), ("record results", r"record|beats?|tops?|surpass")]


def news_kind(items):
    text = " ".join(n.get("headline", "") for n in items).lower()
    for name, pat in NEWS_KINDS:
        if re.search(pat, text):
            return name
    return "news"


def maybe_send_calendar(universe, state, t):
    """Monday morning: this week's reporters. First weekday of the month: the month."""
    cal_state = state.setdefault("calendar", {})
    week = t.strftime("%G-W%V")
    month = t.strftime("%Y-%m")
    if t.weekday() == 0 and cal_state.get("week") != week:
        send_calendar(universe, t.date(), t.date() + dt.timedelta(days=4), "This week")
        cal_state["week"] = week
    if cal_state.get("month") != month:
        end = (t.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
        send_calendar(universe, t.date(), end.date(), t.strftime("%B"))
        cal_state["month"] = month


def send_calendar(universe, start, end, label):
    cal = finnhub("calendar/earnings", **{"from": str(start), "to": str(end)}).get("earningsCalendar", [])
    rows = sorted((e["date"], e["symbol"], e.get("hour") or "")
                  for e in cal if e.get("symbol") in universe)
    when = {"bmo": "before open", "amc": "after close", "dmh": "during day"}
    if not rows:
        notify(f"Earnings calendar: {label}", "None of your companies report in this period.", tags=["calendar"])
        return
    lines, last_date = [], None
    for d, sym, hour in rows:
        if d != last_date:
            lines.append(f"\n{dt.date.fromisoformat(d).strftime('%a %b %d')}")
            last_date = d
        lines.append(f"  {sym} - {universe[sym]['name']} ({when.get(hour, 'time n/a')})")
    text = "\n".join(lines).strip()
    chunks = [text[i:i + 3500] for i in range(0, len(text), 3500)]
    for i, c in enumerate(chunks):
        part = f" ({i + 1}/{len(chunks)})" if len(chunks) > 1 else ""
        notify(f"Earnings calendar: {label}{part} - {len(rows)} companies", c, tags=["calendar"])


def send_test():
    facts = {"earnings": {"eps": 1.42, "eps_est": 1.30, "rev": 41.2e9, "rev_est": 38.9e9},
             "guidance": "raised", "pct": 1.6, "volume": 2.7, "market": 0.3}
    call, checklist, summary, _ = evaluate("earnings", facts)
    title, body = build_message("TEST", "Sample Company (test alert)", call, checklist, summary, 100.0, "regular")
    notify(title, body, priority=4, tags=["chart_with_upwards_trend"])
    print("Test alert sent.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "test":
        send_test()
    elif cmd == "universe":
        build_universe()
    elif cmd == "calendar":
        t = now_ct()
        send_calendar(get_universe(), t.date(), t.date() + dt.timedelta(days=6), "Next 7 days")
    else:
        run_check()
