"""Daily paper trading of the NSE dividend run-up strategy (no real orders).

Runs once per trading day after the close. For day D it:
  1. sells open positions whose last cum day is D (at the close) or whose price hit the 10% stop-loss,
  2. buys dividends whose buy day is D, at the average price of D's calm 1-minute candles,
  3. records everything in state/ and rebuilds the dashboard (README.md, charts/, dashboard.html),
  4. on the last trading day of a week writes reports/weekly_pending.md (the workflow turns it into an issue = email).
Rules are the ones chosen in the 5-year backtest (see RULES below). Data: NSE public files/APIs and Upstox public candles.
Usage: python paper/engine.py [--date YYYY-MM-DD] [--state DIR]
"""
import argparse, gzip, hashlib, http.cookiejar, io, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request, zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import numpy as np
import pandas as pd
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nse_feeds as F            # NSE's official RSS news feeds (dividend news since NSE's website refuses scripts)

RULES = dict(START_CAPITAL=500000.0, START_DATE="2026-11-23", MIN_MCAP=500, MAX_MCAP=2500, MIN_YIELD=0.005, BIG_YIELD=0.015,
             MIN_VALUE_CR=0.2, MIN_PRICE=10.0, MAX_LOCKED=3, BUY_WINDOW=10, SPIKE_K=4.0, ORDERS=5, STOP=0.10,
             LIMIT_FRAC=0.10, PARTICIPATION=0.10, IMPACT_Y=0.5, MAX_LEVERAGE=3.0)
if os.environ.get("PAPER_MIN_YIELD"):          # tests of other dividend cuts only
    RULES["MIN_YIELD"] = float(os.environ["PAPER_MIN_YIELD"])
ROOT = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
LOG = []


def log(m):
    print(m, flush=True); LOG.append(m)


def alert(sd, text):
    """A problem the owner should hear about: the workflow turns state/alerts_pending.md into a GitHub issue (= email)."""
    f = Path(sd) / "alerts_pending.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a", encoding="utf-8") as h:
        h.write(f"- {datetime.now(IST):%d %b %Y %H:%M}: {text}" + chr(10))
    log("ALERT " + text)


# ---------------------------------------------------------------- data access
_op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
_op.addheaders = [("User-Agent", UA), ("Accept", "application/json,text/csv,*/*"), ("Accept-Language", "en-US,en;q=0.9"), ("Referer", "https://www.nseindia.com/")]
_warm = False
# Since 3 Dec 2026 NSE's website (moved from nseindia.com to nseindia.in) answers "403 Access Denied" to automated downloads.
# Its file archive (nsearchives.nseindia.com: daily prices, the PR bundle) still works. When the website refuses, the bot uses
# the lists it saved before plus the archive (see holidays, corp_actions, announcements) and nse_report() tells the owner.
NSE_BLOCKED = False      # the website refused once in this run: don't ask again (each refusal would otherwise cost ~30 s of retries)
NSE_OK = False           # a website download worked in this run
NSE_FALLBACK = []        # what was used instead, for the owner's note


def fetch(url, tries=4, binary=True):
    global _warm, NSE_BLOCKED, NSE_OK
    site = "www.nseindia." in url
    if site and NSE_BLOCKED:
        raise RuntimeError(f"NSE's website refuses automated downloads: {url}")
    if site and "/api/" in url and not _warm:
        try:
            _op.open("https://www.nseindia.com/", timeout=30).read()
        except Exception:
            pass
        _warm = True
    for k in range(tries):
        try:
            b = _op.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60).read()
            NSE_OK = NSE_OK or site
            return b if binary else b.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 403 and site:
                NSE_BLOCKED = True
                raise RuntimeError(f"NSE's website refused the download (403 Access Denied): {url}")
            time.sleep(2 + 3 * k)
        except Exception:
            time.sleep(2 + 3 * k)
    raise RuntimeError(f"could not download {url}")


CACHE = ROOT / ".cache"


def cached(name, maker, max_age_h=None):
    p = CACHE / name
    if p.exists() and (max_age_h is None or (time.time() - p.stat().st_mtime) < max_age_h * 3600):
        return p.read_bytes()
    b = maker()
    if b is not None:
        p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b)
    return b


def holidays():
    try:
        b = cached("holidays.json", lambda: fetch("https://www.nseindia.com/api/holiday-master?type=trading"), max_age_h=24 * 7)
    except RuntimeError:
        b = None
    failed, days = b is None, set()
    if failed and (CACHE / "holidays.json").exists():
        b = (CACHE / "holidays.json").read_bytes()           # NSE's list as saved before (older years, and this year)
    if b is not None:
        days = {datetime.strptime(h["tradingDate"], "%d-%b-%Y").date() for h in json.loads(b).get("CM", [])}
    if failed:                                                # plus Upstox's public holiday list, which is current
        try:
            u = json.loads(cached("holidays_upstox.json", lambda: fetch("https://api.upstox.com/v2/market/holidays"), max_age_h=24))
            days |= {date.fromisoformat(h["date"]) for h in u.get("data", [])
                     if h.get("holiday_type") == "TRADING_HOLIDAY" and "NSE" in (h.get("closed_exchanges") or [])}
            NSE_FALLBACK.append("Upstox's holiday list")
        except Exception as ex:
            log(f"Upstox holiday list not available either ({ex}); using NSE's saved list")
            NSE_FALLBACK.append("NSE's saved holiday list")
    if not days:
        raise RuntimeError("no trading-holiday list available (NSE refused and nothing was saved)")
    return days


HOL = None


def is_trading(d):
    return d.weekday() < 5 and d not in HOL


def tdays(start, n):
    """n-th trading day after start (n>0) or before (n<0); start itself counts as 0."""
    d, k, step = start, 0, (1 if n > 0 else -1)
    while k != n:
        d += timedelta(days=step)
        if is_trading(d):
            k += step
    return d


def bhav(d):
    """NSE full bhavcopy for trading day d (EQ/BE/BZ only), or None."""
    def make():
        b = fetch(f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv")
        if b is None:
            return None
        x = pd.read_csv(io.BytesIO(b), skipinitialspace=True); x.columns = [c.strip() for c in x.columns]
        if pd.to_datetime(x.DATE1.iloc[0].strip(), format="%d-%b-%Y").date() != d:          # holiday copy of an older file
            return None
        x = x[x.SERIES.str.strip().isin(["EQ", "BE", "BZ"])]
        num = lambda c: pd.to_numeric(x[c], errors="coerce")
        out = pd.DataFrame(dict(symbol=x.SYMBOL.str.strip(), series=x.SERIES.str.strip(), prev_close=num("PREV_CLOSE"), open=num("OPEN_PRICE"),
                                high=num("HIGH_PRICE"), low=num("LOW_PRICE"), close=num("CLOSE_PRICE"), vwap=num("AVG_PRICE"),
                                value_cr=num("TURNOVER_LACS") / 100, trades=num("NO_OF_TRADES")))
        return out.to_csv(index=False).encode()
    b = cached(f"bhav/{d.isoformat()}.csv", make)
    return None if b is None else pd.read_csv(io.BytesIO(b))


def history(d, n=90):
    days, x = [], d
    while len(days) < n:
        if is_trading(x):
            days.append(x)
        x -= timedelta(days=1)
    frames = []
    for t in reversed(days):
        b = bhav(t)
        if b is not None:
            b["date"] = t.isoformat(); frames.append(b)
    return pd.concat(frames, ignore_index=True)


REAL_TODAY = datetime.now(IST).date()
TEST_RUN = False    # set by tests of past data (--start), which keep the quarterly 10% limit
FRESH_H = 3        # today's dividend lists are downloaded again when older than this (hours); the live trader lowers it before the open


def candles(isin, d, today):
    key = urllib.parse.quote(f"NSE_EQ|{isin}", safe="")
    if d == REAL_TODAY:
        b = fetch(f"https://api.upstox.com/v3/historical-candle/intraday/{key}/minutes/1")
        if not json.loads(b or b"{}").get("data", {}).get("candles"):
            b = fetch(f"https://api.upstox.com/v3/historical-candle/{key}/minutes/1/{d}/{d}")
    else:
        b = cached(f"candles/{isin}_{d:%Y%m%d}.json", lambda: fetch(f"https://api.upstox.com/v3/historical-candle/{key}/minutes/1/{d}/{d}"))
    c = json.loads(b or b"{}").get("data", {}).get("candles", [])
    m = pd.DataFrame(c, columns=["t", "o", "h", "l", "c", "v", "oi"])
    if len(m):
        m = m[pd.to_datetime(m.t).dt.date == d]
    return m


def calm_average(isin, d, prev_d, today, day_vwap):
    m, p = candles(isin, d, today), candles(isin, prev_d, today)
    if not len(m) or m.v.sum() <= 0:
        return np.nan
    cv = float((((m.h + m.l + m.c) / 3) * m.v).sum() / m.v.sum())
    if np.isfinite(day_vwap) and abs(day_vwap / cv - 1) > 0.03:       # adjusted candles: rescale to NSE's VWAP
        m[["o", "h", "l", "c"]] *= day_vwap / cv
    base = p.v[p.v > 0].median() if len(p) else np.nan
    if not np.isfinite(base) or base <= 0:
        base = m.v[m.v > 0].median()
    k = m[(m.v > 0) & (m.v <= RULES["SPIKE_K"] * base)]
    return float(((k.h + k.l + k.c) / 3).mean()) if len(k) else np.nan


def corp_actions(d):
    def make():
        f, t = d - timedelta(days=130), d + timedelta(days=45)
        return fetch(f"https://www.nseindia.com/api/corporates-corporateActions?index=equities&from_date={f:%d-%m-%Y}&to_date={t:%d-%m-%Y}")
    try:
        ca = pd.DataFrame(json.loads(cached(f"ca/{d.isoformat()}.json", make, max_age_h=None if d < REAL_TODAY else FRESH_H)))   # today: refresh, new dividends appear all day
    except RuntimeError:
        ca = corp_actions_fallback(d)
    if not len(ca):
        return ca
    ca["ex"] = pd.to_datetime(ca.exDate, format="%d-%b-%Y", errors="coerce").dt.date

    def amount(s):
        tot = 0.0
        for seg in re.split(r"/|\band\b", str(s)):
            if "ivid" in seg.lower():
                m = re.findall(r"(?:Rs|Re|INR)\.?\s*([\d]+(?:\.\d+)?)", seg)
                if m:
                    tot += float(m[0])
        return tot
    ca["div"] = ca.subject.map(amount)
    return ca


def archive_record_dates(x):
    """Record dates and ex-dates from NSE's daily archive bundle PRddmmyy.zip (file bcddmmyyyy.csv), in the website list's format.
    The archive still downloads when the website refuses; it lists record dates only about a week ahead."""
    b = cached(f"pr/{x.isoformat()}.zip", lambda: fetch(f"https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{x:%d%m%y}.zip"))
    if b is None:
        return []
    z = zipfile.ZipFile(io.BytesIO(b))
    name = next((n for n in z.namelist() if n.lower().startswith("bc") and n.lower().endswith(".csv")), None)
    if not name:
        return []
    bc = pd.read_csv(io.BytesIO(z.read(name)), dtype=str).fillna("")
    bc.columns = [c.strip() for c in bc.columns]
    bc = bc[bc.SERIES.str.strip().isin(["EQ", "BE", "BZ"])].drop_duplicates(["SYMBOL", "EX_DT", "PURPOSE"])   # one row per stock, not per series
    out = []
    for r in bc.itertuples():
        ex = pd.to_datetime(r.EX_DT.strip(), errors="coerce")
        if pd.isna(ex):
            continue
        subject = re.sub(r"\bDIV\b", "Dividend", r.PURPOSE.strip(), flags=re.I)          # "INT DIV - RS 1.25 PER SH" -> "INT Dividend - Rs 1.25 PER SH"
        subject = re.sub(r"\bR[SE]\.?(?=\s*\d)", "Rs", subject, flags=re.I)
        out.append(dict(symbol=r.SYMBOL.strip(), series=r.SERIES.strip(), subject=subject, exDate=ex.strftime("%d-%b-%Y"),
                        recDate=r.RECORD_DT.strip(), comp=r.SECURITY.strip(), source=f"NSE archive {x.isoformat()}"))
    return out


BLOCK_START = date(2026, 12, 3)     # the first day NSE's website refused; news from then on comes from the feeds and the archive


def archive_news(x):
    """Day x's dividend-related announcements from the archive bundle (file anddmmyyyy.txt), in the news-feed format. The file
    has no times, so each item is dated 23:59 (news day = the next trading day, as for news after the close). It fills gaps
    in the saved feed: 3 Dec 2026 (before the feed was saved) and any half hour the collector missed."""
    b = cached(f"pr/{x.isoformat()}.zip", lambda: fetch(f"https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{x:%d%m%y}.zip"))
    if b is None:
        return []
    z = zipfile.ZipFile(io.BytesIO(b))
    name = next((n for n in z.namelist() if n.lower().startswith("an") and n.lower().endswith(".txt")), None)
    if not name:
        return []
    out = []
    for line in z.read(name).decode("latin1").splitlines()[1:]:
        m = re.match(r"(.*?)\s([A-Z0-9&\-]+)\s+:\s*(.*)", line)
        if not m or not F.relevant(m.group(3), ""):
            continue
        out.append(F.enrich(dict(symbol=m.group(2), company=m.group(1).strip(), t=f"{x:%d-%b-%Y} 23:59:00", desc="", text=m.group(3), file="",
                                 key=f"archive|{x}|{m.group(2)}|{m.group(3)[:80]}")))
    return out


_FEED = dict(at=None, news=[])
_WEB = {}
FEED_CHECK = dict(found=set(), missed=set())     # "SYMBOL ex-date" keys, set by corp_actions_fallback, kept by nse_report
LETTERS_OK = False                               # read companies' letters for missing amounts (the evening run; main() sets it)


def website_news(d):
    """Dividend-related announcements saved from NSE's website before it refused (.cache/ann weekly copies, newest copy of
    each week), in the news-feed format: amounts the boards recommended or declared before 3 Dec 2026 count for record dates
    announced later."""
    lo = min(d, BLOCK_START) - timedelta(days=200)
    key = (lo, min(d, BLOCK_START))
    if key not in _WEB:
        newest = {}
        for p in sorted((CACHE / "ann").glob("*.json")):
            newest[p.stem.split("_")[0]] = p                 # several copies of a week: the last (newest) one
        out, seen = [], set()
        for wk, p in sorted(newest.items()):
            if not (lo - timedelta(days=7)).isoformat() <= wk <= min(d, BLOCK_START).isoformat():
                continue
            try:
                raw = json.loads(p.read_bytes() or b"[]")
            except ValueError:
                continue
            for x in raw:
                txt, desc = x.get("attchmntText") or "", x.get("desc") or ""
                t = pd.to_datetime(x.get("exchdisstime") or x.get("an_dt"), format="%d-%b-%Y %H:%M:%S", errors="coerce")
                if pd.isna(t) or not F.relevant(txt, desc) or not (lo <= t.date() < BLOCK_START) or t.date() > d:
                    continue
                k = (x.get("symbol"), x.get("seq_id") or (t, txt[:80]))
                if k in seen:
                    continue
                seen.add(k)
                out.append(F.enrich(dict(symbol=x.get("symbol"), company=x.get("sm_name") or "", t=t.strftime("%d-%b-%Y %H:%M:%S"),
                                         desc=desc, text=txt, file=x.get("attchmntFile") or "", key=f"web|{k}")))
        _WEB[key] = out
    return _WEB[key]


def feed_news(d):
    """Dividend-related announcements: the copies of NSE's RSS feed saved by feeds.yml (state/feeds), the feed as it is right
    now (runs about today; read again after FRESH_H hours, so the live trader's 9:05 look sees news from before the open), the
    archive's daily announcement files from 3 Dec 2026 on, and the announcements saved from NSE's website before that."""
    items = [F.enrich(dict(x)) for x in F.load("news")]      # read again with today's rules (letters' facts are kept)
    try:
        items = items + website_news(d)
    except Exception as ex:
        log(f"saved website announcements not readable ({type(ex).__name__}: {ex})")
    if not TEST_RUN and d >= REAL_TODAY - timedelta(days=1):
        if _FEED["at"] is None or time.time() - _FEED["at"] > FRESH_H * 3600:
            _FEED["at"] = time.time()
            try:
                _FEED["news"] = F.news_now(read_pdfs=False)
            except Exception as ex:
                log(f"NSE's news feed not readable just now ({type(ex).__name__}: {ex}); using the saved copies")
        items = items + _FEED["news"]
    x = max(BLOCK_START, d - timedelta(days=75))
    while x <= d:
        if is_trading(x):
            try:
                items = items + archive_news(x)
            except Exception as ex:
                log(f"NSE archive announcements for {x} not readable ({type(ex).__name__}: {ex})")
        x += timedelta(days=1)
    seen, out = set(), []
    for it in items:
        k = (it.get("symbol"), it.get("t"), (it.get("text") or "")[:80])
        if k not in seen:
            seen.add(k); out.append(it)
    return out


def letters_for_missing_amounts(items, d, limit=12):
    """Record dates in the news whose dividend amount is still unknown (ex-date ahead): read that company's recent letters that
    mention a dividend but state no amount (newest first, at most `limit` per run, each letter read once and kept in
    .cache/letters), and add what they say to the items. Run by the evening job only (letters download slowly)."""
    pending = []
    F.dividends_from_news(items, is_trading, pending=pending)
    pending = {s for s, X in pending if X > d}
    if not pending:
        return items
    todo = [it for it in items if it.get("symbol") in pending and it.get("amt") is None and it.get("pdf_amt") is None
            and str(it.get("file") or "").lower().endswith(".pdf") and "dividend" in f"{it.get('text')} {it.get('desc')}".lower()]
    todo.sort(key=lambda it: datetime.strptime(it["t"], "%d-%b-%Y %H:%M:%S"), reverse=True)
    n = 0
    for it in todo:
        url = it["file"].replace("nsearchives.nseindia.in/", "nsearchives.nseindia.com/")
        name = f"letters/{hashlib.md5(url.encode()).hexdigest()}.json"
        if not (CACHE / name).exists():
            if n >= limit:
                continue
            n += 1
        try:
            facts = json.loads(cached(name, lambda: json.dumps(F.letter_facts(F.letter_text(F.get(url, tries=2)), F.face_value(it["symbol"])),
                                                                   default=str).encode()))
        except Exception as ex:
            log(f"letter of {it['symbol']} not readable ({type(ex).__name__})"); continue
        it.update(pdf_rd=facts[0], pdf_amt=facts[1], pdf_rec=facts[2])
    if n:
        log(f"read {n} companies' letters for dividends whose amount was not in NSE's short texts ({', '.join(sorted(pending))})")
    return items


def corp_actions_fallback(d):
    """NSE's website refused: the newest corporate-action list saved before d, plus the dividends whose record date and amount
    are in NSE's news (feed + archive, see nse_feeds.dividends_from_news), plus record dates from the archive bundles of the
    last 5 trading days (those come only about 2 trading days before the ex-date)."""
    files = sorted(p for p in (CACHE / "ca").glob("*.json") if p.stem <= d.isoformat())
    rows = json.loads(files[-1].read_bytes()) if files else []
    known = {(r.get("symbol"), r.get("exDate")) for r in rows}
    added, x = 0, d
    for k in range(5):
        if is_trading(x):
            try:
                for r in archive_record_dates(x):
                    if (r["symbol"], r["exDate"]) not in known:
                        rows.append(r); known.add((r["symbol"], r["exDate"])); added += 1
            except Exception as ex:
                log(f"NSE archive bundle for {x} not readable ({type(ex).__name__}: {ex})")
        x -= timedelta(days=1)
        while not is_trading(x):
            x -= timedelta(days=1)
    try:                                         # NSE's corporate-action RSS feed (saved by feeds.yml): actions about to go ex
        for r in F.load("actions", 3):
            if r.get("symbol") and r.get("exDate") and (r["symbol"], r["exDate"]) not in known:
                rows.append(dict(symbol=r["symbol"], series=r.get("series") or "EQ", exDate=r["exDate"], recDate=r.get("recDate", ""),
                                 subject=re.sub(r"\bR[SE]\.?(?=\s*\d)", "Rs", r.get("subject", ""), flags=re.I),
                                 comp=r.get("comp", ""), source="NSE corporate-action feed"))
                known.add((r["symbol"], r["exDate"])); added += 1
    except Exception as ex:
        log(f"saved corporate-action feed not readable ({type(ex).__name__}: {ex})")
    known_ex = {}
    for r in rows:
        if "ivid" in str(r.get("subject", "")).lower():
            ex = pd.to_datetime(r.get("exDate"), format="%d-%b-%Y", errors="coerce")
            if pd.notna(ex):
                known_ex.setdefault(r.get("symbol"), []).append(ex.date())
    upto = None if d >= REAL_TODAY else datetime.combine(d, datetime.max.time())     # tests of past days: news published by then
    from_news, news_rows = 0, []
    try:
        items = feed_news(d)
        if LETTERS_OK and d >= REAL_TODAY:
            items = letters_for_missing_amounts(items, d)
        news_rows = F.dividends_from_news(items, is_trading, upto=upto)
        for r in news_rows:
            ex = datetime.strptime(r["exDate"], "%d-%b-%Y").date()
            if not any(abs((ex - k).days) <= 3 for k in known_ex.get(r["symbol"], [])):    # not already listed (holiday shifts allowed)
                rows.append(r); known_ex.setdefault(r["symbol"], []).append(ex); from_news += 1
        have = {(r.get("symbol"), r.get("exDate"), str(r.get("subject", ""))[:12]) for r in rows}
        for r in F.other_actions_from_news(items, is_trading):         # bonus / split / rights record dates, for the 'nearby' rule
            if (r["symbol"], r["exDate"], r["subject"][:12]) not in have:
                rows.append(r)
    except Exception as ex:
        log(f"NSE news feeds not usable ({type(ex).__name__}: {ex})")
    # self-check: dividends in the archive's record-date file (official, ~2 days before ex) that the news feeds never showed.
    # Only ex-dates from 15 Dec 2026 on count (their record dates were announced after the feeds began to be saved on 4 Dec).
    got = {(r["symbol"], datetime.strptime(r["exDate"], "%d-%b-%Y").date()) for r in news_rows}
    for r in rows:
        if str(r.get("source", "")).startswith("NSE archive") and "ivid" in str(r.get("subject", "")).lower():
            ex = datetime.strptime(r["exDate"], "%d-%b-%Y").date()
            if ex >= date(2026, 12, 15):
                hit = any(s == r["symbol"] and abs((ex - e).days) <= 3 for s, e in got)
                FEED_CHECK["found" if hit else "missed"].add(f"{r['symbol']} {ex}")
    if FEED_CHECK["found"] or FEED_CHECK["missed"]:
        log(f"news-feed check: the feeds had {len(FEED_CHECK['found'])} of the {len(FEED_CHECK['found'] | FEED_CHECK['missed'])} "
            "dividends in the archive's record-date file beforehand")
    saved = files[-1].stem if files else "none"
    NSE_FALLBACK.append(f"the dividend list saved on {saved}, {from_news} dividends from NSE's news feeds and {added} record dates from NSE's archive")
    log(f"corporate actions: NSE's website refused; using the list saved on {saved} + {from_news} dividends from NSE's news feeds "
        f"+ {added} record dates from NSE's archive")
    return pd.DataFrame(rows)


def news_day_of(t):
    """First trading day an order can go in after news at time t (IST, naive): the same day before 9:15, else the next."""
    d = t.date()
    if (t.hour, t.minute) < (9, 15) and is_trading(d):
        return d
    return tdays(d if is_trading(d) else tdays(d, -1), 1)


def first_seen_load():
    """When this bot first saw each dividend ('SYMBOL|ex-date' -> 'YYYY-MM-DD HH:MM' IST), kept in the state folder: a dividend
    can only be bought from the first trading day after the bot knew of it. A missing file means the first run with this rule:
    every dividend listed then counts as seen at its own news (so nothing already planned moves)."""
    f = STATE_DIR / "first_seen.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {"_seeding": True}


def first_seen_save(seen, today):
    keep = {k: v for k, v in seen.items() if not k.startswith("_") and k.split("|")[-1] >= (today - timedelta(days=60)).isoformat()}
    (STATE_DIR / "first_seen.json").write_text(json.dumps(keep, indent=0, sort_keys=True))


def announcements(d, symbols):
    """Dividend / record-date news per symbol in the last 150 days (the research's window; time as IST datetime;
    rec = a record-date announcement)."""
    rows, start, fell_back = [], d - timedelta(days=150), False
    a = start - timedelta(days=start.weekday())          # Monday-to-Sunday weeks, so past weeks are downloaded once and reused
    old = d < REAL_TODAY - timedelta(days=7)            # a test of a past day: whole weeks (downloaded once), later news dropped below
    while a <= d:
        b = a + timedelta(days=6) if old else min(d, a + timedelta(days=6))
        name = f"ann/{a.isoformat()}_{b.isoformat()}.json"
        maker = lambda a=a, b=b: fetch(f"https://www.nseindia.com/api/corporate-announcements?index=equities&from_date={a:%d-%m-%Y}&to_date={b:%d-%m-%Y}")
        try:
            raw = cached(name, maker, max_age_h=None if (old or b < d - timedelta(days=2)) else FRESH_H)
        except RuntimeError:                         # NSE's website refused: the newest saved copy of this week, if any
            saved = sorted((CACHE / "ann").glob(f"{a.isoformat()}_*.json"))
            raw = saved[-1].read_bytes() if saved else b"[]"
            fell_back = True
        for x in json.loads(raw or b"[]"):
            if x.get("symbol") not in symbols:
                continue
            txt = (x.get("desc") or "") + " " + (x.get("attchmntText") or "")
            if "dividend" in txt.lower() or "record date" in txt.lower():
                t = pd.to_datetime(x.get("exchdisstime") or x.get("an_dt"), format="%d-%b-%Y %H:%M:%S", errors="coerce")
                if pd.notna(t) and (not old or t.date() <= d):      # never news from after the day being run
                    rows.append((x["symbol"], t, "record date" in txt.lower()))
        a = b + timedelta(days=1)
    if fell_back:                                    # plus NSE's news feeds (saved every 30 minutes) and the archive's daily files
        try:
            for x in feed_news(d):
                if x.get("symbol") in symbols:
                    t = pd.to_datetime(x["t"], format="%d-%b-%Y %H:%M:%S", errors="coerce")
                    if pd.notna(t) and t.date() >= start and (not old or t.date() <= d):
                        rows.append((x["symbol"], t, "record date" in f"{x.get('desc') or ''} {x.get('text') or ''}".lower()))
            note = "saved announcements plus NSE's news feeds"
        except Exception as ex:
            log(f"NSE news feeds not usable ({type(ex).__name__}: {ex})")
            note = "saved announcements (news after the last saved copy is missing)"
        if note not in NSE_FALLBACK:
            NSE_FALLBACK.append(note)
    return pd.DataFrame(rows, columns=["symbol", "t", "rec"])


def mtf_lists(d):
    """Brokers publish only their current lists, so every run (also a test of a past day) uses today's lists, downloaded once a day."""
    k = REAL_TODAY.isoformat()
    kite = pd.DataFrame(json.loads(cached(f"lists/kite_{k}.json", lambda: fetch("https://public.zrd.sh/crux/approved-mtf-securities.json"))))
    kite = dict(zip(kite.tradingsymbol, kite.margin / 100))
    up = json.loads(gzip.decompress(cached(f"lists/upstox_{k}.json.gz", lambda: fetch("https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"))))
    isin = {x["trading_symbol"]: x["isin"] for x in up if x.get("segment") == "NSE_EQ"}
    ups = {x["trading_symbol"]: (x.get("mtf_bracket") or 33.3) / 100 for x in up if x.get("segment") == "NSE_EQ" and x.get("mtf_enabled")}
    gw = pd.read_csv(ROOT / "paper/lists/groww_mtf_list.csv")
    groww = dict(zip(gw.symbol, gw.req))
    return kite, ups, groww, isin


def broker_for(sym, kite, ups, groww):
    if sym in kite:
        return "Kite MTF", max(kite[sym], 1 / RULES["MAX_LEVERAGE"])
    if sym in ups:
        return "Upstox MTF", max(ups[sym], 1 / RULES["MAX_LEVERAGE"])
    if sym in groww:
        return "Groww MTF", max(groww[sym], 1 / RULES["MAX_LEVERAGE"])
    return "Cash", 1.0


# ---------------------------------------------------------------- money
def charges(broker, buy_val, sell_val, n_buy_orders, n_sell_orders, n_buy_days):
    stt, stamp = 0.001 * (buy_val + sell_val), 0.00015 * buy_val
    exch = (0.0000307 if broker == "Groww MTF" else 0.0000297) * (buy_val + sell_val); sebi = 0.000001 * (buy_val + sell_val)
    if broker == "Kite MTF":
        brok = n_buy_orders * min(20, 0.003 * buy_val / n_buy_orders) + n_sell_orders * min(20, 0.003 * sell_val / n_sell_orders)
        other = 15.34 + 15 * 1.18 * (n_buy_days + 1)
    elif broker == "Upstox MTF":
        brok = n_buy_orders * min(20, 0.025 * buy_val / n_buy_orders) + n_sell_orders * min(20, 0.025 * sell_val / n_sell_orders)
        other = 23.6 + 20 * 1.18 * (n_buy_days + 1)
    elif broker == "Groww MTF":
        brok = 0.001 * (buy_val + sell_val); other = 23.6 + 20 * 1.18 * (n_buy_days + 1)
    else:
        brok = 0.0; other = 15.34
    return stt + stamp + exch + sebi + brok + 0.18 * (brok + exch + sebi) + other


def interest(broker, funded, days):
    if broker == "Kite MTF":
        return 0.0004 * days * funded
    if broker == "Upstox MTF":
        return 20 * math.ceil(funded / 40000) * days
    if broker == "Groww MTF":
        return 0.1495 / 365 * days * funded
    return 0.0


# ---------------------------------------------------------------- state
STATE_DIR = None


def load_state(sd, start=None):
    global STATE_DIR
    STATE_DIR = Path(sd)
    sd.mkdir(parents=True, exist_ok=True)
    meta = json.loads((sd / "meta.json").read_text()) if (sd / "meta.json").exists() else \
        dict(start_capital=RULES["START_CAPITAL"], start_date=start or RULES["START_DATE"], cash=RULES["START_CAPITAL"], quarter=None, limit=None, last_run=None)
    pos = json.loads((sd / "positions.json").read_text()) if (sd / "positions.json").exists() else []
    readable = lambda f: (sd / f).exists() and (sd / f).stat().st_size > 5
    trades = pd.read_csv(sd / "trades.csv") if readable("trades.csv") else pd.DataFrame()
    eq = pd.read_csv(sd / "equity.csv") if readable("equity.csv") else pd.DataFrame()
    return meta, pos, trades, eq


def save_state(sd, meta, pos, trades, eq, signals):
    (sd / "meta.json").write_text(json.dumps(meta, indent=1, default=str))
    (sd / "positions.json").write_text(json.dumps(pos, indent=1, default=str))
    trades.to_csv(sd / "trades.csv", index=False); eq.to_csv(sd / "equity.csv", index=False); signals.to_csv(sd / "signals.csv", index=False)
    (sd / "last_run_log.txt").write_text("\n".join(LOG))


# ---------------------------------------------------------------- shared steps (used by the end-of-day run and the live trader)
_SET = None


def SET():
    """paper/settings.json (read once)."""
    global _SET
    if _SET is None:
        f = ROOT / "paper/settings.json"
        _SET = json.loads(f.read_text()) if f.exists() else {}
    return _SET


# ---------------------------------------------------------------- track record: stop buying a stock that lost money every year
_BT = None


def track_record(sd, meta=None):
    """Every past result per stock, in % of the position: the 2015-2026 test (paper/lists/track_record.csv; only results before
    this account's start date, so a test of past days never counts a trade twice), the paper trades (trades.csv) and the
    'would have' trades (would_have.csv: qualifying dividends the bot did not buy, followed on paper). Year = year of the sale."""
    global _BT
    if _BT is None:
        f = ROOT / "paper/lists/track_record.csv"
        _BT = pd.read_csv(f, dtype={"year": str, "exit_day": str}) if f.exists() else pd.DataFrame(columns=["symbol", "exit_day", "year", "pct"])
    start = (meta or {}).get("start_date") or "9999"
    parts = [_BT[_BT.exit_day < start][["symbol", "exit_day", "year", "pct"]].assign(src="2015-2026 test")]
    for name, src in (("trades.csv", "paper trade"), ("would_have.csv", "would have")):
        f = Path(sd) / name if sd else None
        if f is not None and f.exists() and f.stat().st_size > 5:
            x = pd.read_csv(f)
            if len(x):
                d = x.sell_date.astype(str)
                parts.append(pd.DataFrame(dict(symbol=x.symbol, exit_day=d, year=d.str[:4], pct=x.pnl_pct_position.astype(float), src=src)))
    return pd.concat(parts, ignore_index=True)


def block_check(rec, symbol, day, n_years=None):
    """(blocked, why). Blocked = traded in at least n_years different years (settings block_losing_years, 3) and lost money in
    every one of them, counting only results known before `day`. One profitable year (a paper trade, or a 'would have' trade
    while blocked) lifts the block. Tested on 2015-2026 with only the past known at each trade: the 84 trades it blocked lost
    Rs 1.13 lakh in total (38% won), and Rs 5 lakh did better with it in 10 of 12 starting years."""
    n_years = n_years or SET().get("block_losing_years") or 3
    g = rec[(rec.symbol == symbol) & (rec.exit_day < day)]
    if not len(g):
        return False, ""
    yr = g.groupby("year").pct.sum()
    if len(yr) >= n_years and bool((yr < 0).all()):
        return True, (f"lost money in every year it was traded ({len(yr)} years: " + ", ".join(f"{y} {v:+.1f}%" for y, v in yr.items())
                      + "); followed on paper, and one profitable year lifts the block")
    return False, ""


def block_list(rec, day, n_years=None):
    """All stocks blocked as of `day` (for the dashboard)."""
    out = []
    for sym, g in rec[rec.exit_day < day].groupby("symbol"):
        if block_check(g, sym, day, n_years)[0]:
            yr = g.groupby("year").pct.sum()
            out.append(dict(symbol=sym, years=len(yr), trades=len(g), total_pct=round(float(g.pct.sum()), 1), last_year=str(yr.index.max()),
                            by_year=", ".join(f"{y}: {v:+.1f}%" for y, v in yr.items())))
    return sorted(out, key=lambda r: (-r["years"], r["total_pct"]))


def update_quarter(today, meta, pos):
    """Per-share limit = 10% of capital at the start of each quarter (Jan/Apr/Jul/Oct), unless paper/settings.json sets
    "fixed_limit" (the live paper test keeps Rs 50,000 throughout). Tests of past data pass --start and ignore the fixed limit."""
    q = f"{today.year}Q{(today.month - 1) // 3 + 1}"
    st = ROOT / "paper/settings.json"
    fixed = json.loads(st.read_text()).get("fixed_limit") if st.exists() and not TEST_RUN else None
    if fixed:
        if meta.get("limit") != float(fixed) or meta.get("quarter") != q:
            meta["quarter"], meta["limit"] = q, float(fixed)
            log(f"Per-share limit Rs {meta['limit']:,.0f} (fixed for the paper test)")
        return
    if meta.get("quarter") != q:
        eq = meta["cash"] + sum(p["margin"] for p in pos)
        meta["quarter"], meta["limit"] = q, RULES["LIMIT_FRAC"] * eq
        log(f"New quarter {q}: per-share limit Rs {meta['limit']:,.0f} (10% of Rs {eq:,.0f})")


def evaluate_signals(today, H, T, meta, pos, kite, ups, groww, ISIN):
    """Check every dividend with an ex-date in the next 25 trading days against all the rules.
    H = daily history up to the reference day, T = the reference day's prices: today after the close (end-of-day run)
    or yesterday before the open (live trader's morning plan). New dividends are picked up because the NSE corporate-action
    and announcement lists are downloaded fresh each run.
    Returns (one row per dividend for the dashboard, the buys due today with their planned position size)."""
    CA = corp_actions(today)
    divs = CA[(CA["div"] > 0) & (CA.ex > today) & (CA.ex <= tdays(today, 25))].copy() if len(CA) else pd.DataFrame()
    if not len(divs):
        return [], [], []
    rec = track_record(STATE_DIR, meta) if SET().get("block_losing_years") else None
    follow = []                                  # qualifying dividends not bought today: followed on paper ('would have')
    other = CA[~CA.subject.str.contains("ivid", case=False, na=False)]
    ann = announcements(today, set(divs.symbol))
    shares = pd.read_csv(ROOT / "paper/lists/shares.csv").set_index("symbol").shares
    held = {p["symbol"] for p in pos}
    rows, due = [], []
    for col in ("known", "source"):
        if col not in divs.columns:
            divs[col] = None
    live_day = not TEST_RUN and today >= REAL_TODAY and STATE_DIR is not None
    seen = first_seen_load() if live_day else {}
    now = datetime.now(IST).replace(tzinfo=None)
    for e in divs.groupby(["symbol", "ex"], as_index=False).agg(div=("div", "sum"), subject=("subject", " | ".join),
                                                                 known=("known", "max"), source=("source", "first")).itertuples():
        s, X = e.symbol, e.ex
        C = tdays(X, -1)
        # news day = the research's rule: the first record-date announcement since the stock's previous dividend (else its
        # first dividend news since then; else the legal minimum notice, X-4); never before the dividend's amount and record
        # date were both in NSE's news ('known', news-feed rows) nor before this bot first saw the dividend (live days).
        prev = CA[(CA.symbol == s) & (CA["div"] > 0) & (CA.ex < X)].ex.max() if len(CA) else None
        g = ann[ann.symbol == s]
        if prev is not None and pd.notna(prev):
            g = g[g.t.dt.date > prev]
        if len(g):
            gr = g[g.rec.astype(bool)]
            news_t = (gr if len(gr) else g).t.min().to_pydatetime()
            news_day = news_day_of(news_t)
        else:
            news_t, news_day = None, tdays(X, -4)
        if isinstance(e.known, str) and e.known:
            news_day = max(news_day, news_day_of(datetime.strptime(e.known, "%d-%b-%Y %H:%M:%S")))
        if live_day:
            key = f"{s}|{X}"
            if key not in seen:                      # the first run with this file treats every listed dividend as seen at its news
                first = (news_t or datetime.combine(news_day, datetime.min.time())) if seen.get("_seeding") else now
                seen[key] = first.strftime("%Y-%m-%d %H:%M")
            news_day = max(news_day, news_day_of(datetime.strptime(seen[key], "%Y-%m-%d %H:%M")))
        buy_day = max(tdays(X, -RULES["BUY_WINDOW"]), news_day)
        div = e.div
        st = dict(symbol=s, ex_date=X.isoformat(), last_cum_day=C.isoformat(), dividend=div, buy_day=buy_day.isoformat(), status="", reason="")
        h = H[H.symbol == s].sort_values("date")
        win = h[h.date <= tdays(X, -21).isoformat()].tail(60)
        c21 = win.close.iloc[-1] if len(win) else (h.close.iloc[-1] if len(h) else np.nan)
        reasons = []
        if str(e.source or "").startswith("NSE news feed") and np.isfinite(c21) and c21 > 0 and div / c21 > 0.2:
            fv = F.face_value(s)                 # NSE's text sometimes gives a percentage as rupees ('Rs. 125' for 125% of Rs 1)
            if fv and 0 < div * fv / 100 / c21 <= 0.2:
                log(f"{s}: dividend Rs {div:g} read from the news is {100 * div / c21:.0f}% of the price; taken as {div:g}% of the "
                    f"Rs {fv:g} face value = Rs {div * fv / 100:g}")
                div = round(div * fv / 100, 4); st["dividend"] = div
            else:
                reasons.append(f"dividend Rs {div:g} read from the news is {100 * div / c21:.0f}% of the price: looks wrong")
        y = div / c21 if np.isfinite(c21) and c21 > 0 else np.nan
        mc = shares.get(s, np.nan) * c21
        st.update(dividend_pct=round(100 * y, 2) if np.isfinite(y) else None, mcap_cr=round(mc) if np.isfinite(mc) else None)
        if not len(h) or s not in T.index:
            reasons.append("no recent price")
        else:
            top = SET().get("tier2_max_mcap") or RULES["MAX_MCAP"]
            if not np.isfinite(mc):
                reasons.append("market cap unknown (not in the NSE/AMFI share list)")
            elif not (RULES["MIN_MCAP"] <= mc <= top):
                reasons.append(f"market cap Rs {mc:,.0f} cr, outside 500-{top:,.0f} cr")
            if not (np.isfinite(y) and y >= RULES["MIN_YIELD"]):
                reasons.append(f"dividend {100 * y:.3f}% is below 0.5%" if np.isfinite(y) else "dividend % unknown (no price 21 days before)")
            if (h.series != "EQ").any():
                reasons.append("not normal EQ series")
            if not len(win) or win.value_cr.median() < RULES["MIN_VALUE_CR"]:
                reasons.append("too little trading")
            ret = win.close / win.prev_close - 1
            locked = int(((win.high == win.low) | ((ret > 0.0485) & (win.close >= win.high)) | ((ret < -0.0485) & (win.close <= win.low))).sum())
            if locked > RULES["MAX_LOCKED"]:
                reasons.append("circuit-locked days")
            if T.loc[s].close < RULES["MIN_PRICE"]:
                reasons.append("price below Rs 10")
            o = other[(other.symbol == s) & (other.ex >= tdays(X, -80)) & (other.ex <= tdays(X, 20))]
            if len(o):
                reasons.append("bonus/split/rights nearby")
        if buy_day > tdays(X, -2):
            reasons.append("record date announced too late")
        st["reason"] = "; ".join(reasons)
        blocked, why_blocked = block_check(rec, s, today.isoformat()) if (rec is not None and not reasons and s not in held) else (False, "")
        entry = lambda: dict(symbol=s, isin=ISIN.get(s), y=y, med_value=float(win.value_cr.median()) * 1e7,
                             sigma=float(np.nanstd((win.close / win.prev_close - 1).tail(20))) or 0.03, ex=X.isoformat(), cum=C.isoformat(),
                             dividend_pct=st["dividend_pct"], mcap_cr=st["mcap_cr"], signal=st, tier=1 if mc <= RULES["MAX_MCAP"] else 2)
        if reasons:
            st["status"] = "skip"
        elif s in held:
            st["status"] = "holding"
        elif blocked:                            # lost money in every year traded: not bought, but followed on paper
            st["status"], st["reason"] = "blocked", why_blocked
            if buy_day == today:
                follow.append(dict(entry(), why="blocked (lost money in every year traded)"))
        elif buy_day > today:
            st["status"] = "waiting for buy day"
        elif buy_day < today:
            st["status"] = "buy day passed"
        else:
            st["status"] = "buy today"
            due.append(entry())
        if np.isfinite(mc):
            top_cap = SET().get("tier2_max_mcap") or RULES["MAX_MCAP"]
            st["range"] = ("below 500 cr" if mc < RULES["MIN_MCAP"] else "500-2,500 cr (priority)" if mc <= RULES["MAX_MCAP"] else
                           f"2,500-{top_cap:,.0f} cr (idle money)" if mc <= top_cap else f"above {top_cap:,.0f} cr")
        rows.append(st)
    if live_day:
        first_seen_save(seen, today)
    # same-day signals: Rs 500-2,500 cr first, then bigger dividend first. A Rs 2,500-8,000 cr stock is bought only with idle
    # money: after paying for it, at least tier2_reserve_frac (20%) of the account must stay free for Rs 500-2,500 cr dividends.
    buys, cash_left = [], meta["cash"]
    account = meta["cash"] + sum(p["margin"] for p in pos)
    reserve = (SET().get("tier2_reserve_frac") or 0.0) * account
    cap_x = SET().get("max_exposure_x")                       # all open positions together <= cap_x x the account
    exposure = sum(p["position"] for p in pos)
    for b in sorted(due, key=lambda b: (b["tier"], -b["y"])):
        broker, mfrac = broker_for(b["symbol"], kite, ups, groww)
        limit = meta["limit"] * (2 if (broker == "Cash" and b["y"] >= RULES["BIG_YIELD"]) else 1)
        V = min(limit / mfrac, RULES["PARTICIPATION"] * b["med_value"])
        if V < 10000:
            b["signal"].update(status="skip", reason="too small"); continue
        b.update(broker=broker, mfrac=mfrac, target=V)
        no_room = ("capital busy" if V * mfrac > cash_left else
                   f"keeping 20% of the account (Rs {reserve:,.0f}) free for Rs 500-2,500 cr dividends" if b["tier"] == 2 and V * mfrac + reserve > cash_left else
                   f"all positions would exceed {cap_x:g}x the account (Rs {cap_x * account:,.0f})" if cap_x and exposure + V > cap_x * account else None)
        if no_room:
            b["signal"].update(status="skip", reason=no_room)
            follow.append(dict(b, why=f"no room: {no_room}")); continue
        cash_left -= V * mfrac
        exposure += V
        buys.append(b)
    for b in follow:                             # size a blocked stock's paper trade the same way as a real one
        if "broker" not in b:
            broker, mfrac = broker_for(b["symbol"], kite, ups, groww)
            limit = meta["limit"] * (2 if (broker == "Cash" and b["y"] >= RULES["BIG_YIELD"]) else 1)
            b.update(broker=broker, mfrac=mfrac, target=min(limit / mfrac, RULES["PARTICIPATION"] * b["med_value"]))
    return rows, buys, follow


def open_position(b, avg_px, qty, today, meta, buy_impact=0.0, mode="1-minute candles", quiet=False):
    V = qty * avg_px
    margin = V * b["mfrac"]
    meta["cash"] -= margin
    p = dict(symbol=b["symbol"], isin=b.get("isin"), broker=b["broker"], margin_frac=b["mfrac"], buy_date=today.isoformat(), sell_date=b["cum"], ex_date=b["ex"],
             avg_cost=round(avg_px, 2), qty=qty, position=V, margin=margin, sigma=b["sigma"], buy_impact=buy_impact, dividend_pct=b["dividend_pct"],
             mcap_cr=b["mcap_cr"], stop=round(avg_px * (1 - RULES["STOP"]), 2), buy_mode=mode, buy_orders=RULES["ORDERS"], tier=b.get("tier", 1),
             dividend_rs=b.get("dividend") or (b.get("signal") or {}).get("dividend"))
    if not quiet:
        log(f"BUY {p['symbol']} ({p['broker']}) at {avg_px:.2f}, position Rs {V:,.0f}, margin Rs {margin:,.0f}, sell on {p['sell_date']}, stop {p['stop']} [{mode}]")
    return p


def add_to_position(p, qty, px, meta):
    """Another slice bought for an open position (live trader)."""
    v = qty * px
    meta["cash"] -= v * p["margin_frac"]
    p["qty"] += qty; p["position"] += v; p["margin"] += v * p["margin_frac"]
    p["avg_cost"] = round(p["position"] / p["qty"], 2); p["stop"] = round(p["avg_cost"] * (1 - RULES["STOP"]), 2)


def close_position(p, exit_px, how, today, meta, trades, n_sell_orders=2, day_value=None, mode="1-minute candles", quiet=False):
    """Sell the whole position at exit_px (average if sold in slices). day_value given = add the modelled price impact (no live order book)."""
    sell_val = p["qty"] * exit_px
    days = (today - date.fromisoformat(p["buy_date"])).days
    imp = RULES["IMPACT_Y"] * p["sigma"] * math.sqrt(p["position"] / max(day_value, 1)) if day_value is not None else 0.0
    ch = charges(p["broker"], p["position"], sell_val, p.get("buy_orders", RULES["ORDERS"]), max(n_sell_orders, 1), 1)
    intr = interest(p["broker"], p["position"] * (1 - p["margin_frac"]), days)
    pnl = sell_val - p["position"] - ch - intr - (p.get("buy_impact", 0.0) + imp) * p["position"]
    div_rcv = 0.0
    if today.isoformat() >= p["ex_date"] and p.get("dividend_rs"):  # still held on the ex-date: the dividend is ours
        div_rcv = float(p["dividend_rs"]) * p["qty"]; pnl += div_rcv
    meta["cash"] += p["margin"] + pnl
    row = dict(symbol=p["symbol"], broker=p["broker"], dividend_pct=p["dividend_pct"], mcap_cr=p["mcap_cr"], buy_date=p["buy_date"],
               avg_cost=p["avg_cost"], sell_date=today.isoformat(), exit_price=round(exit_px, 2), exit_reason=how, position=round(p["position"]),
               margin=round(p["margin"]), charges=round(ch + intr), impact=round((p.get("buy_impact", 0.0) + imp) * p["position"]), pnl=round(pnl),
               pnl_pct_position=round(100 * pnl / p["position"], 2), pnl_pct_margin=round(100 * pnl / p["margin"], 2), days=days, ex_date=p["ex_date"],
               buy_mode=p.get("buy_mode", "1-minute candles"), sell_mode=mode, tier=p.get("tier", 1), dividend_received=round(div_rcv))
    if not quiet:
        log(f"SELL {p['symbol']} at {exit_px:.2f} ({how}): P&L Rs {pnl:,.0f} ({row['pnl_pct_margin']:+.1f}% on margin) [{mode}]")
    return pd.concat([trades, pd.DataFrame([row])], ignore_index=True)


def daily_exit(p, r, day):
    """Exit on the day's prices (9 pm backup, and 'would have' trades): (price or None, reason, kept at the upper circuit)."""
    exit_px, how = None, None
    stop = p["avg_cost"] * (1 - RULES["STOP"])
    if day > p["buy_date"]:
        if r.open <= stop:
            exit_px, how = r.open * 0.998, "10% stop (gap)"
        elif r.low <= stop:
            exit_px, how = stop * 0.998, "10% stop"
    if day == p["sell_date"]:                              # last cum day: closed at the upper circuit -> keep it
        upper = r.close >= r.high * 0.999 and r.close >= r.prev_close * 1.049
    else:                                                  # later days: keep it only if locked up all day again
        upper = day > p["sell_date"] and bool(p.get("upper_hold")) and r.high <= r.low * 1.001 and r.close > r.prev_close * 1.01
    if exit_px is None and upper:
        p["upper_hold"] = day
        return None, None, True
    if exit_px is None and day >= p["sell_date"]:
        if day == p["sell_date"]:
            exit_px, how = r.close * 0.9995, "last cum day close"
        else:                                              # sold at the start of the morning, like the live bot (9:20 am)
            exit_px, how = r.open * 0.998, ("morning after an upper circuit (with dividend)" if p.get("upper_hold") else "late sale (missed last cum day)")
    return exit_px, how, False


# ---------------------------------------------------------------- the day, after the close
def run(today, sd, start=None):
    """End-of-day run (9 pm). If the live trader already handled today's buys and sells on real-time ticks, this only marks the
    positions at NSE's official close and refreshes the dividend list. Otherwise (live trader off or failed, and in tests)
    it trades the day on 1-minute candles as a backup."""
    global HOL
    HOL = holidays()
    meta, pos, trades, eqdf = load_state(sd, start)
    if not is_trading(today):
        log(f"{today}: not a trading day, nothing to do."); return None
    if meta.get("last_run") == today.isoformat():
        log(f"{today}: already processed."); return None
    H = history(today)
    if today.isoformat() not in set(H.date):
        raise RuntimeError(f"NSE bhavcopy for {today} is not published yet; try again later")
    T = H[H.date == today.isoformat()].set_index("symbol")
    prev_day = tdays(today, -1)
    kite, ups, groww, ISIN = mtf_lists(today)
    started = today.isoformat() >= meta["start_date"]
    MODE = "1-minute candles (backup)"
    recent = started and today >= REAL_TODAY - timedelta(days=4)          # alerts only for live paper trading, not for tests of the past
    st_file = ROOT / "paper/settings.json"
    watch_all = bool(json.loads(st_file.read_text()).get("watch_holding_days")) if st_file.exists() else False
    update_quarter(today, meta, pos)
    lp = sd / "live" / f"{today}_plan.json"
    live_plan = {b["symbol"]: b for b in json.loads(lp.read_text())["buys"]} if lp.exists() else {}

    # ---- 1. exits. A position the live trader watched for the whole session is left alone (it already applied the stop and
    #         the last-cum-day sale on real-time ticks). Otherwise use the day's prices: stop on the day's low, else the close.
    keep = []
    for p in pos:
        if p["symbol"] not in T.index or not started:
            keep.append(p); continue
        w = p.get("watched") or {}
        if w.get("date") == today.isoformat() and w.get("minutes", 0) >= 360:
            keep.append(p); continue
        r = T.loc[p["symbol"]]
        day = today.isoformat()
        exit_px, how, held_up = daily_exit(p, r, day)
        if held_up:
            log(f"{p['symbol']}: {'closed at the upper circuit on its last cum day' if day == p['sell_date'] else 'locked at the upper circuit again'}; held one more day (dividend will be received)")
        if exit_px is None:
            keep.append(p); continue
        sold = p.get("selling") or {}
        if sold.get("sold_qty", 0) > 0:                       # part already sold live before the live job stopped
            exit_px = (sold["sold_value"] + (p["qty"] - sold["sold_qty"]) * exit_px) / p["qty"]
        trades = close_position(p, exit_px, how, today, meta, trades, n_sell_orders=1 if "stop" in how else 2, day_value=r.value_cr * 1e7, mode=MODE)
        if recent and ("stop" not in how or watch_all):
            alert(sd, f"{p['symbol']}: the live trader did not {'sell' if 'stop' not in how else 'apply the stop to'} it today, so the 9 pm backup sold it on daily prices ({how}, {exit_px:.2f}).")
    pos = keep

    # ---- 1b. 'would have' trades: followed on paper only, never in the account; same exits as real positions
    wf, wc = sd / "would_have_open.json", sd / "would_have.csv"
    wh = json.loads(wf.read_text()) if wf.exists() and wf.stat().st_size > 2 else []
    whc = pd.read_csv(wc) if wc.exists() and wc.stat().st_size > 5 else pd.DataFrame()
    still = []
    for w in wh:
        if w["symbol"] not in T.index:
            still.append(w); continue
        r = T.loc[w["symbol"]]
        exit_px, how, _ = daily_exit(w, r, today.isoformat())
        if exit_px is None:
            still.append(w); continue
        whc = close_position(w, exit_px, how, today, dict(cash=0.0), whc, n_sell_orders=1 if "stop" in how else 2, day_value=r.value_cr * 1e7,
                             mode="would have (1-minute candles)", quiet=True)
        whc.loc[whc.index[-1], "why_not_bought"] = w.get("why_not_bought")
        log(f"WOULD HAVE: {w['symbol']} sold at {exit_px:.2f} ({how}), {whc.iloc[-1].pnl_pct_position:+.2f}% on the position (paper only, not in the account)")
    wh = still

    # ---- 2. signals and buys (a dividend the live trader already tried today is not bought again here)
    sig_rows, buys, follow = evaluate_signals(today, H, T, meta, pos, kite, ups, groww, ISIN)
    for b in buys:
        st = b["signal"]
        lb = live_plan.get(b["symbol"])
        if lb and lb["status"] != "open":
            st.update(status="skip", reason=f"live trader: {lb.get('note') or lb['status']}")
            follow.append(dict(b, why=f"live trader could not buy it ({lb.get('note') or lb['status']})")); continue
        if not started:
            continue
        r = T.loc[b["symbol"]]
        px = calm_average(b["isin"], today, prev_day, today, r.vwap) if b["isin"] else np.nan
        V = min(b["target"], RULES["PARTICIPATION"] * r.value_cr * 1e7)
        if not np.isfinite(px):
            st.update(status="skip", reason="no 1-minute candles"); continue
        if V < 10000:
            st.update(status="skip", reason="too small"); continue
        buy_imp = RULES["IMPACT_Y"] * b["sigma"] * math.sqrt(V / max(r.value_cr * 1e7, 1))
        pos.append(open_position(b, px, V / px, today, meta, buy_impact=buy_imp, mode=MODE))
        if recent:
            alert(sd, f"{b['symbol']}: the live trader did not buy it today, so the 9 pm backup bought it on 1-minute candles at {px:.2f}.")
        st["status"] = "bought"

    # ---- 2b. follow every qualifying dividend that was not bought (blocked stock, no room, live trader could not fill) on paper,
    #          with the same buying and selling rules, so each stock's track record stays complete. Never touches the account.
    have = {w["symbol"] for w in wh} | {p["symbol"] for p in pos}
    for b in follow:
        if not started or b["symbol"] in have or not b.get("isin") or b["symbol"] not in T.index:
            continue
        r = T.loc[b["symbol"]]
        px = calm_average(b["isin"], today, prev_day, today, r.vwap)
        V = min(b["target"], RULES["PARTICIPATION"] * r.value_cr * 1e7)
        if not np.isfinite(px) or V < 10000:
            continue
        w = open_position(b, px, V / px, today, dict(cash=0.0), buy_impact=RULES["IMPACT_Y"] * b["sigma"] * math.sqrt(V / max(r.value_cr * 1e7, 1)),
                          mode="would have (1-minute candles)", quiet=True)
        w["why_not_bought"] = b.get("why")
        wh.append(w); have.add(b["symbol"])
        log(f"WOULD HAVE: {b['symbol']} followed on paper from {px:.2f} ({b.get('why')}); it is not in the account")
    for w in wh:                                           # mark at today's close for the dashboard
        if w["symbol"] in T.index:
            w["last_close"] = float(T.loc[w["symbol"]].close); w["unrealized"] = round(w["qty"] * w["last_close"] - w["position"], 0)
    wf.write_text(json.dumps(wh, indent=1, default=str)); whc.to_csv(wc, index=False)
    if SET().get("block_losing_years"):
        (sd / "blocked.json").write_text(json.dumps(block_list(track_record(sd, meta), (today + timedelta(days=1)).isoformat()), indent=1))
    signals = pd.DataFrame(sig_rows)

    # ---- 3. equity (open positions marked at today's official close)
    open_val = 0.0
    for p in pos:
        c = T.loc[p["symbol"]].close if p["symbol"] in T.index else p["avg_cost"]
        p["last_close"] = float(c)
        p["unrealized"] = round(p["qty"] * c - p["position"], 0)
        open_val += p["margin"] + p["unrealized"]
    equity = meta["cash"] + open_val
    idx = index_close(today)
    eqdf = pd.concat([eqdf, pd.DataFrame([dict(date=today.isoformat(), equity=round(equity), cash=round(meta["cash"]), open_positions=len(pos),
                                               invested=round(sum(p["margin"] for p in pos)), smallcap250=idx)])], ignore_index=True)
    meta["last_run"] = today.isoformat()
    save_state(sd, meta, pos, trades, eqdf, signals)
    log(f"{today}: equity Rs {equity:,.0f}, cash Rs {meta['cash']:,.0f}, {len(pos)} open, {len(trades)} closed trades so far")
    return meta, pos, trades, eqdf, signals


def refresh_signals(today, sd):
    """Weekend or holiday: check the coming dividends again for the next trading day (the newest NSE lists, today's rules and
    block list, the last trading day's prices), exactly as the morning plan will, so the dashboard never shows an old check.
    Only signals.csv and blocked.json change; the account, positions and trades are not touched."""
    global HOL
    HOL = holidays()
    meta, pos, _, _ = load_state(sd)
    nxt = tdays(today, 1)
    prev = tdays(nxt, -1)
    H = history(prev)
    if prev.isoformat() not in set(H.date):
        log(f"{today}: prices for {prev} not available; dividend list not refreshed"); return
    T = H[H.date == prev.isoformat()].set_index("symbol")
    kite, ups, groww, ISIN = mtf_lists(nxt)
    update_quarter(nxt, meta, pos)                          # in memory only (sizes the 'would have' notes); meta is not saved
    rows, _, _ = evaluate_signals(nxt, H, T, meta, pos, kite, ups, groww, ISIN)
    pd.DataFrame(rows).to_csv(sd / "signals.csv", index=False)
    if SET().get("block_losing_years"):
        (sd / "blocked.json").write_text(json.dumps(block_list(track_record(sd, meta), nxt.isoformat()), indent=1))
    log(f"{today}: not a trading day; dividends checked again for {nxt}: {len(rows)} coming up, "
        f"{sum(r['status'] not in ('skip', 'blocked') for r in rows)} passing the rules")


def nse_report(sd):
    """Tell the owner (GitHub issue = email) when NSE's website refused and saved lists were used: the first time, then at most
    once a week while it lasts, and once when downloads work again. Kept in state/nse_status.json."""
    if sd is None:
        return
    f = Path(sd) / "nse_status.json"
    st = json.loads(f.read_text()) if f.exists() else {}
    now = datetime.now(IST).date()
    if NSE_FALLBACK:
        st.setdefault("blocked_since", now.isoformat())
        if not st.get("last_alert") or (now - date.fromisoformat(st["last_alert"])).days >= 7:
            alert(sd, f"NSE's website (moved to nseindia.in) has refused automated downloads since {st['blocked_since']}, so the bot is using "
                      + "; ".join(dict.fromkeys(NSE_FALLBACK)) + ". Prices, sales and stop-losses are not affected. New dividends come from "
                      "NSE's official news feeds and the companies' letters (saved every 30 minutes by feeds.yml): tested on Sep-Nov "
                      "2026, all 81 qualifying dividends were found with the right amount, 75 on the research's buy day and 6 a few "
                      "days later (their amount was not yet announced on that day). Next reminder in 7 days if it continues.")
            st["last_alert"] = now.isoformat()
        hb = F.FEEDS / "status.json"                   # the news-feed collector's heartbeat (changed once a day when it works)
        last_ok = json.loads(hb.read_text()).get("last_ok_day") if hb.exists() else None
        if (not last_ok or (now - date.fromisoformat(last_ok)).days >= 2) and st.get("feed_alert") != now.isoformat():
            alert(sd, f"NSE's news feeds have not been saved since {last_ok or 'the start'} (feeds.yml, started by cron-job.org every "
                      "30 minutes). Without them new dividends are missed. Check the cron-job.org job 'Paper bot - news feeds' and "
                      "the feeds.yml runs on GitHub.")
            st["feed_alert"] = now.isoformat()
        fc = st.get("feed_check", {})
        found = set(fc.get("found", [])) | FEED_CHECK["found"]
        missed = (set(fc.get("missed", [])) | FEED_CHECK["missed"]) - found
        st["feed_check"] = dict(found=sorted(found), missed=sorted(missed))
        if len(missed) >= 3 and not found and not st.get("feed_check_alert"):
            alert(sd, f"Check needed: {len(missed)} dividends ({', '.join(sorted(missed)[:5])}) reached NSE's archive record-date list "
                      "without the news feeds showing them first. NSE's feed may not carry the record-date notices, so new dividends "
                      "would be missed. Ask Claude to look.")
            st["feed_check_alert"] = now.isoformat()
        f.write_text(json.dumps(st, indent=1))
    elif NSE_OK and st:
        alert(sd, f"NSE's website downloads work again (they had failed since {st.get('blocked_since')}); dividend lists are fresh again.")
        f.unlink()


def index_close(d):
    b = cached(f"index/{d.isoformat()}.csv", lambda: fetch(f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"))
    if b is None:
        return None
    x = pd.read_csv(io.BytesIO(b)); x.columns = [c.strip() for c in x.columns]
    v = x[x["Index Name"] == "Nifty Smallcap 250"]["Closing Index Value"]
    return float(v.iloc[0]) if len(v) else None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date"); ap.add_argument("--state", default=str(ROOT / "state")); ap.add_argument("--start"); ap.add_argument("--out", default=str(ROOT)); ap.add_argument("--no-report", action="store_true")
    a = ap.parse_args()
    TEST_RUN = bool(a.start)
    LETTERS_OK = not TEST_RUN                   # the evening run may read companies' letters for missing dividend amounts
    _n = datetime.now(IST)
    if not a.date and os.environ.get("GITHUB_EVENT_NAME") == "schedule" and _n.weekday() < 5 and "08:15" <= _n.strftime("%H:%M") < "15:45":
        print(f"{_n:%H:%M}: GitHub started this evening run late, in market hours; skipped so it does not clash with the live trader. "
              "The next run catches the day up.")
        sys.exit(0)
    today = date.fromisoformat(a.date) if a.date else datetime.now(IST).date()
    sd = Path(a.state)
    HOL = holidays()
    days = [today]
    if not a.date:                           # catch up on any trading day a skipped or failed run left out (oldest first, at most 10)
        last = json.loads((sd / "meta.json").read_text()).get("last_run") if (sd / "meta.json").exists() else None
        if last:
            x, missed = date.fromisoformat(last) + timedelta(days=1), []
            while x < today:
                if is_trading(x):
                    missed.append(x)
                x += timedelta(days=1)
            days = missed[-10:] + [today]
            if missed:
                alert(sd, f"The end-of-day run had not run for {', '.join(str(m) for m in missed[-10:])} (GitHub skipped or delayed it); caught up now.")
    weekly = False
    for d in days:
        out = None
        for k in range(4):                   # NSE publishes the bhavcopy in the evening; wait for it if needed
            try:
                out = run(d, sd, a.start); break
            except RuntimeError as ex:
                if "not published" in str(ex) and d == today and not a.date and datetime.now(IST).hour < 17:
                    log(f"{d}: the day's NSE prices are not out yet (morning start); the evening run will do {d}."); break
                if "not published" in str(ex) and k < 3 and d == today:
                    log(str(ex) + "; waiting 15 minutes"); time.sleep(900)
                else:
                    raise
        if out is None and d == today and not a.date and not a.start and not is_trading(d):
            try:                             # weekend / holiday: keep the dashboard's dividend list current
                refresh_signals(d, sd)
            except Exception as ex:          # display only: never fail the run for it
                log(f"{d}: could not refresh the dividend list ({type(ex).__name__}: {ex})")
        if out is not None and is_trading(d) and tdays(d, 1).isocalendar()[1] != d.isocalendar()[1]:
            weekly = True                    # a processed day that ends its week: send that week's report (once)
        LOG.clear() if d != today else None
    if not a.start:
        nse_report(sd)
    if HOL is not None and not a.no_report:
        sys.path.insert(0, str(Path(__file__).parent))
        from report import build
        build(Path(a.out), sd, today, RULES, weekly)
