# News alerts (mock-trading test)

Phone alerts for short-term S&P 500 trades, sent through the ntfy app.

## The rules
**Companies:** S&P 500, $10B+ yearly revenue, no banks, insurance or tobacco.

**Trigger 1 – Earnings:** EPS beats estimate, revenue beats by 5%+, guidance raised. Lowered guidance = automatic skip.
**Trigger 2 – Upgrade:** fresh upgrade from a big bank (JPMorgan, Goldman, Morgan Stanley, BofA, Citi, Wells Fargo, UBS, Barclays, Deutsche).
A big-bank **price-target raise of 15%+** also counts as trigger 2.
**Trigger 3 – News move:** stock up 1–5% on 3x normal volume, beating both the S&P and its own sector by 1%+, with good news in the last few hours (contract, partnership, approval, buyback, dividend raise, acquisition, product launch, analyst upgrade...). Any negative headline or no news at all = skipped (logged only). Alert title: **NEWS MOVE**.
Earnings + upgrade on the same stock the same day = **STRONG BUY**.

**Every alert must also pass:**
- Stock up 1–5% (1–2% ideal); more than 5% = skip
- Volume at least 2x normal for that time of day
- Overall market OK (skip everything if the S&P is down 1%+)
- Suggested stop loss: 2% below entry

**Calls:** BUY / STRONG BUY = all boxes ticked. WATCH = one box not ticked yet (sent once). SKIP = not sent, only logged.

## When it runs
Weekdays, every 5 minutes, 5am–10pm Central. Big-bank upgrade scans at about 6:30 and 8:15am.
Monday morning: this week's earnings calendar. First weekday of the month: the month's calendar.

## Where things are
- `alerts.py` – the script; the rule numbers are at the top, easy to change
- `data/alerts_log.csv` – every BUY and every expired trigger, for checking mock trades
- Secrets (Settings → Secrets and variables → Actions): `FINNHUB_KEY`, `NTFY_TOPIC`

## Data sources (all free)
Finnhub (earnings results, estimates, company news), Yahoo Finance (prices, volume, upgrades, revenue), Wikipedia (S&P 500 list).
