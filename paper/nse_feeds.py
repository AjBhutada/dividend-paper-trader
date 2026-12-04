"""NSE's official RSS news feeds: the bot's source of dividend news since NSE's website began refusing automated downloads
(3 Dec 2026, when it moved to nseindia.in).

The feeds sit on NSE's file archive (nsearchives.nseindia.com/content/RSS/), which NSE publishes for programs to read:
  Online_announcements.xml  every company announcement of the current day, with its time and NSE's short text, e.g.
                            "... informed the Exchange that Record date for the purpose of Dividend is 09-Oct-2026."
                            "... Board of Directors ... declared Interim Dividend of Rs. 12 per equity share."
  Corporate_action.xml      a handful of corporate actions about to go ex (too late for buying, kept as a check)
A feed holds only the current day, so feeds.yml runs this file every 30 minutes and saves the dividend-related items in
state/feeds/news_YYYY-MM.json (and the corporate actions in state/feeds/actions_YYYY-MM.json). The engine reads them back:
the announcement times give the news day exactly as before, and the record date + amount give the dividend list
(dividends_from_news below). When NSE's short text about a dividend has no amount or no record date, the attached PDF
letter is read (first pages, if pypdf is installed; only by feeds.yml, as the archive serves PDFs slowly).

Tested on Sep-Nov 2026 (the announcements the bot had saved from NSE's website, run through dividends_from_news): of 81
dividends that passed the rules, 64 were known by the rule's buy day with the right amount (57 from the short texts alone,
7 more from the letters), 1 with a wrong amount, 11 only after the buy day (missed) and 5 not at all. The archive's
record-date file alone (the fallback before this) had 5 in time. NSE's daily archive file of announcements (an...txt) leaves
out most "Record Date" notices, so it cannot replace the feed; whether the feed carries all of them is checked by
engine.py (FEED_CHECK) against the archive's record-date file, with an alert if it does not.

  python paper/nse_feeds.py            collect now and save (what feeds.yml runs)
  python paper/nse_feeds.py --dry      collect and show what is new, save nothing
Standard library only, plus pypdf for the PDF letters (optional)."""
import argparse, csv, html, io, json, re, sys, time, urllib.error, urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent.parent
FEEDS = ROOT / "state" / "feeds"
NEWS_URL = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
ACTIONS_URL = "https://nsearchives.nseindia.com/content/RSS/Corporate_action.xml"
EQUITY_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
UA = "dividend-paper-trader RSS reader"     # a plain name (NSE's server does not answer one that contains a web address)
PDF_MAX_BYTES = 15_000_000


def get(url, tries=3):
    for k in range(tries):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60).read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404) or k == tries - 1:
                raise
        except Exception:
            if k == tries - 1:
                raise
        time.sleep(3 + 5 * k)


# ---------------------------------------------------------------- reading NSE's short texts
MON = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
DATE_PATS = [(rf"(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+day\s+of)?[\s\-./,]+({MON})[\s\-./,]+(\d{{4}})", "dmy"),
             (rf"({MON})[\s\-./]+(\d{{1,2}})(?:st|nd|rd|th)?,?[\s\-./]+(\d{{4}})", "mdy"),
             (r"(\d{1,2})[\-./](\d{1,2})[\-./](\d{4})", "num")]
AMT = r"(?:Rs\.?|Re\.?|INR|₹)\s*/?-?\s*(\d*\.?\d+)"


def clean(text):
    return " ".join(str(text or "").split())


def dates_in(s):
    out = []
    for p, kind in DATE_PATS:
        for m in re.finditer(p, s, re.I):
            try:
                if kind == "dmy":
                    d = datetime.strptime(f"{m.group(1)} {m.group(2)[:3]} {m.group(3)}", "%d %b %Y").date()
                elif kind == "mdy":
                    d = datetime.strptime(f"{m.group(2)} {m.group(1)[:3]} {m.group(3)}", "%d %b %Y").date()
                else:
                    d = datetime.strptime(f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "%d-%m-%Y").date()
            except ValueError:
                continue
            out.append((m.start(), m.end(), d))
    return sorted(out)


def record_date(text):
    """NSE's standard wording '... Record date for the purpose of Dividend is 09-Oct-2026.', else a date right after
    'record date' or right before it ('has fixed Wednesday, 11th November, 2026 as record date'), in a text about a dividend."""
    s = clean(text)
    if "dividend" not in s.lower():
        return None
    m = re.search(r"record date for the purpose of (.{0,90}?dividend.{0,60}?) is (\d{1,2}-[A-Za-z]{3}-\d{4})", s, re.I)
    if m:
        return datetime.strptime(m.group(2), "%d-%b-%Y").date()
    if re.search(r"cancel|revised|postpone", s, re.I):
        return None
    ds = dates_in(s)
    for k in re.finditer(r"record date", s, re.I):
        after = [d for a, b, d in ds if 0 <= a - k.end() <= 60]
        before = [d for a, b, d in ds if 0 <= k.start() - b <= 25]
        if after or before:
            return (after or before)[0]
    return None


def dividend_amount(text):
    """Dividend per share the board declared or recommended ('declared Interim Dividend of Rs. 12 per equity share');
    several dividends in one text are added up. None if the text states no amount."""
    s = clean(text)
    tot, seen = 0.0, False
    for m in re.finditer(rf"(?:declared|recommended|approved|declare|recommend)\b.{{0,60}}?dividend.{{0,60}}?{AMT}\s*(?:/-)?\s*"
                         rf"(?:\([^)]*\)\s*)?(?:per|/)\s*(?:equity\s+)?share", s, re.I):
        tot += float(m.group(1)); seen = True
    return round(tot, 4) if seen else None


KIND = r"((?:(?:1st|2nd|3rd|first|second|third|fourth|special|interim|final)\s+){0,3})"


def letter_amount(text):
    """Dividend per share from a company letter: 'interim dividend of Rs. 1.50 (i.e. 75% ...) ... and a special dividend of
    Rs. 1.50 per equity share' -> 3.0. Different kinds (interim / special / final ...) are added; repeats of one kind count
    once. Only the cover letter (first 4,000 characters) is read; amounts after 'face value of' or followed by crore/lakh are
    skipped."""
    s = clean(text)[:4000]
    found = {}
    for m in re.finditer(rf"{KIND}dividend", s, re.I):
        kind = " ".join(m.group(1).lower().split()) or "dividend"
        win = s[m.end():m.end() + 70]
        for a in re.finditer(AMT, win, re.I):
            before, after = win[:a.start()], win[a.end():]
            if re.search(r"face value\s*(?:of)?\s*$", before, re.I) or re.search(r"crore|lakh|lac", after[:12], re.I):
                break
            if re.search(r"^\s*(?:/-)?\s*(?:\([^)]*\)\s*)?(?:per|/|each|for every)|^\s*(?:/-)?\s*\(", after, re.I) \
                    or re.search(r"\bof\s*$|@\s*$|i\.e\.?\s*$", before, re.I):
                found.setdefault(kind, float(a.group(1)))
            break
    if not found:
        return None
    if "dividend" in found and len(found) > 1:        # an unnamed mention repeating a named one
        found.pop("dividend")
    return round(sum(found.values()), 4)


def pdf_facts(url):
    """(record date, amount) from the first pages of the attached letter; (None, None) if it cannot be read."""
    try:
        from pypdf import PdfReader
        import logging
        logging.getLogger("pypdf").setLevel(logging.ERROR)
    except ImportError:
        return None, None
    try:
        b = get(url, tries=2)
        if not b or len(b) > PDF_MAX_BYTES or not b.startswith(b"%PDF"):
            return None, None
        r = PdfReader(io.BytesIO(b))
        s = " ".join((p.extract_text() or "") for p in r.pages[:4])
        am = dividend_amount(s)
        return record_date(s), (am if am is not None else letter_amount(s))
    except Exception:
        return None, None


# ---------------------------------------------------------------- the feeds
def rss_items(xml):
    """Items of an RSS file as dicts (title, link, description, pubDate); tolerant of NSE's loose XML."""
    out = []
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        f = {}
        for tag in ("title", "link", "description", "pubDate"):
            m = re.search(rf"<{tag}>(.*?)</{tag}>", it, re.S)
            f[tag] = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1))).strip() if m else ""
        out.append(f)
    return out


def norm_name(s):
    s = s.lower().replace("&", " and ")
    s = re.sub(r"\b(limited|ltd|the|india|co|company|corporation|corp)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


_names = None


def name_map():
    """NSE's equity list (EQUITY_L.csv on the archive): company name -> symbol, and the set of symbols."""
    global _names
    if _names is None:
        try:
            rows = list(csv.reader(io.StringIO(get(EQUITY_URL).decode("utf-8", "replace"))))
            syms = {r[0].strip() for r in rows[1:] if r}
            _names = ({norm_name(r[1]): r[0].strip() for r in rows[1:] if len(r) > 1}, syms)
        except Exception:
            _names = ({}, set())
    return _names


def symbol_of(title, link):
    names, syms = name_map()
    m = re.search(r"/corporate/(?:xbrl/)?([A-Za-z0-9&\-]+?)_\d{8,}", link or "")
    if m and (not syms or m.group(1).upper() in syms):
        return m.group(1).upper()
    return names.get(norm_name(title))


def relevant(text, subject):
    s = f"{text} {subject}".lower()
    return ("dividend" in s or "record date" in s) and "declaration of nav" not in s


def news_now(read_pdfs=True, known=None):
    """Dividend-related items of today's announcement feed, each with its symbol, time, NSE's short text and the record
    date / amount read from it (and from the PDF letter when the text has no amount). `known`: keys already saved
    (their PDFs are not read again)."""
    xml = get(NEWS_URL).decode("utf-8", "replace")
    out = []
    for it in rss_items(xml):
        d = it["description"]
        text, subject = (d.rsplit("|SUBJECT:", 1) + [""])[:2] if "|SUBJECT:" in d else (d, "")
        text, subject = text.strip(), subject.strip()
        if not relevant(text, subject):
            continue
        try:
            t = datetime.strptime(it["pubDate"], "%d-%b-%Y %H:%M:%S")
        except ValueError:
            continue
        x = dict(symbol=symbol_of(it["title"], it["link"]), company=it["title"], t=t.strftime("%d-%b-%Y %H:%M:%S"),
                 desc=subject, text=text, file=it["link"], rd=None, amt=None)
        x["key"] = f"{x['t']}|{x['company']}|{subject}|{it['link']}"
        rd, amt = record_date(text), dividend_amount(text)
        x["rd"], x["amt"] = rd.isoformat() if rd else None, amt
        if read_pdfs and (known is None or x["key"] not in known) and (amt is None or rd is None) and it["link"].lower().endswith(".pdf") \
                and "dividend" in f"{text} {subject}".lower() and "/content/debt/" not in it["link"]:
            prd, pamt = pdf_facts(it["link"])
            x["pdf_rd"], x["pdf_amt"] = (prd.isoformat() if prd else None), pamt
        out.append(x)
    return out


def actions_now():
    """Items of the corporate-action feed (no symbol in the feed: matched by company name)."""
    xml = get(ACTIONS_URL).decode("utf-8", "replace")
    out = []
    for it in rss_items(xml):
        m = re.match(r"(.*?)\s*-\s*Ex-Date:\s*(\d{1,2}-[A-Za-z]{3}-\d{4})", it["title"])
        if not m:
            continue
        f = dict(re.findall(r"([A-Z ]+):([^|]*)", it["description"]))
        f = {k.strip(): v.strip() for k, v in f.items()}
        out.append(dict(symbol=symbol_of(m.group(1), ""), comp=m.group(1).strip(), exDate=m.group(2), series=f.get("SERIES", ""),
                        subject=f.get("PURPOSE", ""), recDate=f.get("RECORD DATE", ""), seen=it["pubDate"]))
    return out


# ---------------------------------------------------------------- saved copies
def month_files(prefix, months=8, folder=None):
    folder = folder or FEEDS
    return sorted(folder.glob(f"{prefix}_*.json"))[-months:]


def load(prefix, months=8, folder=None):
    rows = []
    for f in month_files(prefix, months, folder):
        rows += json.loads(f.read_text(encoding="utf-8") or "[]")
    return rows


def save_new(prefix, rows, keyf, folder=None):
    """Add rows not saved yet to <prefix>_YYYY-MM.json (month of today, India time). Returns how many were new."""
    folder = folder or FEEDS
    have = {keyf(r) for r in load(prefix, 2, folder)}
    new = [r for r in rows if keyf(r) not in have]
    if new:
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"{prefix}_{datetime.now(IST):%Y-%m}.json"
        cur = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
        f.write_text(json.dumps(cur + new, indent=0, ensure_ascii=False), encoding="utf-8")
    return len(new)


def collect(save=True, read_pdfs=True, folder=None):
    """Download both feeds; save what is new (unless save=False). Returns (news items now in the feed, corporate actions)."""
    known = {r.get("key") for r in load("news", 2, folder)}
    news = news_now(read_pdfs=read_pdfs, known=known)
    try:
        acts = actions_now()
    except Exception as ex:
        print(f"corporate-action feed not read ({type(ex).__name__}: {ex})"); acts = []
    if save:
        n1 = save_new("news", news, lambda r: r.get("key"), folder)
        n2 = save_new("actions", acts, lambda r: f"{r['comp']}|{r['exDate']}|{r['subject']}", folder)
        st, day = (folder or FEEDS) / "status.json", datetime.now(IST).date().isoformat()
        if not st.exists() or json.loads(st.read_text() or "{}").get("last_ok_day") != day:      # heartbeat, changed once a day
            st.parent.mkdir(parents=True, exist_ok=True); st.write_text(json.dumps({"last_ok_day": day}))
        print(f"{datetime.now(IST):%d %b %H:%M}: {len(news)} dividend-related announcements in today's feed, {n1} new saved; "
              f"{len(acts)} corporate actions, {n2} new saved")
    return news, acts


# ---------------------------------------------------------------- dividends from the news (used by engine.py)
def dividends_from_news(items, is_trading, upto=None):
    """Dividends (one per stock and ex-date) whose record date and amount are known from the news items, as rows in the
    format of NSE's corporate-action list. Ex-date = record date, or the trading day before it if that is a holiday.
    The amount comes from the same text, else the newest amount the company announced after its previous dividend's
    ex-date (and within 200 days). upto: ignore items published after this datetime (tests of past days)."""
    def ex_of(rd):
        while not is_trading(rd):
            rd -= timedelta(days=1)
        return rd
    by_sym = {}
    for x in items:
        if x.get("symbol"):
            by_sym.setdefault(x["symbol"], []).append(x)
    rows = []
    for s, xs in by_sym.items():
        xs = sorted(xs, key=lambda x: datetime.strptime(x["t"], "%d-%b-%Y %H:%M:%S"))
        amounts, divs, seen_ex = [], {}, set()
        for x in xs:
            t = datetime.strptime(x["t"], "%d-%b-%Y %H:%M:%S")
            if upto is not None and t > upto:
                break
            rd = date.fromisoformat(x["rd"]) if x.get("rd") else None
            if rd is None and x.get("pdf_rd"):          # a date read from a letter: only a plausible record date (5-60 days ahead)
                p = date.fromisoformat(x["pdf_rd"])
                rd = p if t.date() + timedelta(days=5) <= p <= t.date() + timedelta(days=60) else None
            am = x.get("amt") if x.get("amt") is not None else x.get("pdf_amt")
            if rd is not None and rd < t.date():
                continue                                   # a past record date: news about an old dividend
            if rd is not None:
                X = ex_of(rd)
                seen_ex.add(X)
                d = divs.setdefault(X, dict(t_rd=t, amt=None, t_amt=None))
                if am is not None:
                    d.update(amt=am, t_amt=t)
                elif d["amt"] is None:
                    prev = max((e for e in seen_ex if e < X), default=None)
                    ok = [(ta, a) for ta, a in amounts if (prev is None or ta.date() > prev) and ta >= t - timedelta(days=200)]
                    if ok:
                        d.update(amt=ok[-1][1], t_amt=ok[-1][0])
            elif am is not None:
                amounts.append((t, am))
                for X, d in divs.items():                 # an amount announced after the record date
                    if d["amt"] is None and X >= t.date():
                        d.update(amt=am, t_amt=t)
        for X, d in divs.items():
            if d["amt"]:
                known = max(d["t_rd"], d["t_amt"])
                rows.append(dict(symbol=s, series="EQ", subject=f"Dividend - Rs {d['amt']:g} Per Share", exDate=X.strftime("%d-%b-%Y"),
                                 recDate="", comp="", source=f"NSE news feed {known:%d %b %H:%M}", known=known.strftime("%d-%b-%Y %H:%M:%S")))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true"); ap.add_argument("--no-pdf", action="store_true")
    a = ap.parse_args()
    news, acts = collect(save=not a.dry, read_pdfs=not a.no_pdf)
    if a.dry:
        for x in news:
            print(f"  {x['t']}  {x['symbol'] or '?':12} rd={x['rd'] or x.get('pdf_rd')} amt={x['amt'] if x['amt'] is not None else x.get('pdf_amt')}  "
                  f"{x['desc']}: {x['text'][:110]}")
        for c in acts:
            print(f"  action: {c['symbol'] or '?':12} ex {c['exDate']}  {c['subject']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
