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

Tested on Sep-Nov 2026 (the announcements the bot had saved from NSE's website + their letters, run through
dividends_from_news; scratchpad val_v2.py): all 81 dividends that passed the rules were found with the right amount. 75 were
known on the research's buy day (max(ex-10, first record-date announcement since the previous dividend)); 6 only 2-13 days
later, because on the research's day the company had not yet announced the amount (BSOFT, IGPL, INSECTICID, SASKEN: record
date first, amount at a later board meeting) or the dividend at all (GOLDIAM, SIYSIL: the research counted an earlier
bonus record date). The archive's record-date file alone (the fallback before this) had 5 in time. NSE's daily archive
file of announcements (an...txt) leaves out most "Record Date" notices, so it cannot replace the feed; whether the feed
carries all of them is checked by engine.py (FEED_CHECK) against the archive's record-date file, with an alert if not.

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


def get(url, tries=3, retry_403=False):
    """Download url (same plain request each time). retry_403: the two feeds are asked again after 20 s and 60 s when NSE's
    server refuses with 403 - it did so once on 8 Dec 2026 6:58 am and answered normally again minutes later. Letters are
    not retried on 403, so a refused letter costs no waiting."""
    for k in range(tries):
        wait = 3 + 5 * k
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60).read()
        except urllib.error.HTTPError as e:
            if k == tries - 1 or e.code == 404 or (e.code == 403 and not retry_403):
                raise
            if e.code == 403:
                wait = 20 + 40 * k
            print(f"{url.rsplit('/', 1)[-1]}: HTTP {e.code}, asking again in {wait} s")
        except Exception:
            if k == tries - 1:
                raise
        time.sleep(wait)


# ---------------------------------------------------------------- reading NSE's short texts
MON = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
DATE_PATS = [(rf"(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+day\s+of)?[\s\-./,]+({MON})[\s\-./,]+(\d{{4}})", "dmy"),
             (rf"({MON})[\s\-./]+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,\s*|[\s\-./]+)(\d{{4}})", "mdy"),     # 'November 13 , 2026' too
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
    'record date' (or further on in the same sentence: 'Record Date to determine ... will be Friday, July 10, 2026'), or right
    before it ('Friday, November 13, 2026 has been fixed as the Record Date'), in a text about a dividend. A book closure
    ('closure of the Register of Members ... from Saturday, September 19, 2026') gives the day before it starts."""
    s = clean(text)
    m = re.search(r"record date for the purpose of (.{0,90}?) is (\d{1,2}-[A-Za-z]{3}-\d{4})", s, re.I)
    if m and re.search(r"dividend|\bdiv\b|\b(?:DI|FD|ID|SD)\b", m.group(1), re.I):     # NSE also writes 'DI' (interim) and 'FD' (final)
        return datetime.strptime(m.group(2), "%d-%b-%Y").date()
    if "dividend" not in s.lower():
        return None
    if re.search(r"cancel|revised|postpone", s, re.I):
        return None
    ds = dates_in(s)
    for k in re.finditer(r"record date", s, re.I):
        after = [d for a, b, d in ds if 0 <= a - k.end() <= 60]
        before = [d for a, b, d in ds if 0 <= k.start() - b <= 50]           # the closest one ('held on 5th Nov ... fixed 11th Nov as')
        further = [d for a, b, d in ds if 60 < a - k.end() <= 160 and not re.search(r"\.\s+[A-Z]", s[k.end():a])]
        if after or before or further:
            return after[0] if after else before[-1] if before else further[0]
    bc = re.search(r"book closure|closure of (?:the )?register of members", s, re.I)
    if bc:
        later = [d for a, b, d in ds if 0 <= a - bc.end() <= 160]
        if later:
            return later[0] - timedelta(days=1)
    return None


def dividend_amount(text):
    """Dividend per share the board declared or recommended ('declared Interim Dividend of Rs. 12 per equity share');
    several dividends in one text are added up. None if the text states no amount."""
    s = clean(text)
    tot, seen = 0.0, False
    for m in re.finditer(rf"(?:declar\w*|recommend\w*|approv\w*)\b.{{0,60}}?dividend.{{0,60}}?{AMT}\s*(?:/-)?\s*"
                         rf"(?:\([^)]*\)\s*)?(?:per|/)\s*(?:equity\s+)?share", s, re.I):
        tot += float(m.group(1)); seen = True
    return round(tot, 4) if seen else None


PCT = r"(\d{1,4}(?:\.\d{1,2})?)\s*(?:%|o/o|per\s?cent\b)"


def percent_amount(text, face_value):
    """A dividend stated only as a percentage of the face value ('Interim Dividend of 250% (i.e. ...) on a face value of Rs 2'
    -> 5.0; 'INTERIM DIVIDEND OF 20% OF FACE VALUE'). Needs the face value from NSE's equity list."""
    if not face_value:
        return None
    s = clean(text)
    m = (re.search(rf"dividend\s+(?:of|@|at the rate of|at a rate of|at)\s+{PCT}", s, re.I)
         or re.search(rf"dividend\b.{{0,60}}?{PCT}\s*(?:\(\s*)?(?:i\.e\.?\s*)?of\s+(?:the\s+)?face value", s, re.I))
    return round(float(m.group(1)) / 100 * face_value, 4) if m else None


def amount_in(text, face_value=None, letter=False):
    """The dividend per share a text states: NSE's standard wording, else (for a company's own declaration, or a letter) the
    first amount after 'dividend', else a percentage of the face value."""
    am = dividend_amount(text)
    if am is None and (letter or re.search(r"declar|recommend|approv", str(text or ""), re.I)):
        am = letter_amount(text)
    if am is None and (letter or re.search(r"declar|recommend|approv", str(text or ""), re.I)):
        am = percent_amount(text, face_value)
    return am


def recommended(text):
    """True for a dividend the board only recommended (a final dividend, paid after the shareholders approve it at the AGM,
    usually 1-4 months later), as opposed to one it declared."""
    s = str(text or "")
    return bool(re.search(r"recommend", s, re.I)) and not re.search(r"\bdeclared\b", s, re.I)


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
            if re.search(r"face value\s*(?:of)?\s*$|shares?\s+of\s*$", before, re.I) or re.search(r"^\s*(?:/-)?\s*each", after, re.I):
                continue                                   # the face value ('per equity share of Rs. 10/- each'), not the dividend
            if re.search(r"crore|lakh|lac", after[:12], re.I):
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


def letter_text(b):
    """Text of the first 4 pages of a PDF letter (bytes); '' if it cannot be read."""
    try:
        from pypdf import PdfReader
        import logging
        logging.getLogger("pypdf").setLevel(logging.ERROR)
    except ImportError:
        return ""
    try:
        if not b or len(b) > PDF_MAX_BYTES or not b.startswith(b"%PDF"):
            return ""
        return " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(b)).pages[:4])
    except Exception:
        return ""


def letter_facts(s, face_value=None):
    """(record date, amount, recommended?) from a letter's text."""
    return record_date(s), amount_in(s, face_value, letter=True), recommended(s[:4000])


def pdf_facts(url, face_value=None):
    """(record date, amount, recommended?) from the first pages of the attached letter; (None, None, False) if unreadable."""
    try:
        s = letter_text(get(url, tries=2))
    except Exception:
        s = ""
    return letter_facts(s, face_value) if s else (None, None, False)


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


_fv = {}


def name_map():
    """NSE's equity list (EQUITY_L.csv on the archive): company name -> symbol, and the set of symbols (face values kept in _fv)."""
    global _names
    if _names is None:
        try:
            rows = list(csv.reader(io.StringIO(get(EQUITY_URL).decode("utf-8", "replace"))))
            head = [h.strip().upper() for h in rows[0]]
            k = head.index("FACE VALUE") if "FACE VALUE" in head else None
            syms = {r[0].strip() for r in rows[1:] if r}
            _names = ({norm_name(r[1]): r[0].strip() for r in rows[1:] if len(r) > 1}, syms)
            for r in rows[1:]:
                try:
                    _fv[r[0].strip()] = float(r[k])
                except (TypeError, ValueError, IndexError):
                    pass
        except Exception:
            _names = ({}, set())
    return _names


def face_value(symbol):
    name_map()
    return _fv.get(symbol)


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
    xml = get(NEWS_URL, retry_403=True).decode("utf-8", "replace")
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
        enrich(x)
        if read_pdfs and (known is None or x["key"] not in known) and (x["amt"] is None or x["rd"] is None) \
                and it["link"].lower().endswith(".pdf") and "dividend" in f"{text} {subject}".lower() and "/content/debt/" not in it["link"]:
            prd, pamt, prec = pdf_facts(it["link"], face_value(x["symbol"]))
            x["pdf_rd"], x["pdf_amt"], x["pdf_rec"] = (prd.isoformat() if prd else None), pamt, prec
        out.append(x)
    return out


def enrich(x):
    """Record date, amount and 'recommended?' read from an item's short text (x: symbol, desc, text)."""
    s = f"{x.get('text') or ''} {x.get('desc') or ''}"
    rd = record_date(x.get("text"))
    x["rd"] = rd.isoformat() if rd else None
    x["amt"] = dividend_amount(x.get("text"))          # NSE's standard wording: certain
    x["amt_text"] = None if x["amt"] is not None else amount_in(x.get("text"), face_value(x.get("symbol")) if x.get("symbol") else None)
    x["rec"] = recommended(s)
    x["rd_news"] = "record date" in s.lower()          # a record-date announcement (the research's 'record date announced')
    return x


def actions_now():
    """Items of the corporate-action feed (no symbol in the feed: matched by company name)."""
    xml = get(ACTIONS_URL, retry_403=True).decode("utf-8", "replace")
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
def dividends_from_news(items, is_trading, upto=None, pending=None):
    """Dividends (one per stock and ex-date) whose record date and amount are known from the news items, as rows in the
    format of NSE's corporate-action list. Ex-date = record date, or the trading day before it if that is a holiday.
    Amount: the one in the record-date text itself; else the newest amount the company declared after its previous
    dividend's ex-date (within 200 days); else a final dividend the board recommended 3 weeks to 6 months before (paid after
    the AGM; each recommendation pays one dividend); an amount announced after the record date fills it in then. NSE's own
    short texts beat amounts read from letters. 'known' = when both the record date and the amount were public.
    upto: ignore items published after this datetime (tests of past days)."""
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
        declared, recs, divs, seen_ex = [], [], {}, set()     # declared: (time, amount, strong); recs: [time, amount, used, strong]

        def rec_fits(ta, X):                           # a recommended final dividend is paid after the AGM: 3 weeks to 6 months on
            return 21 <= (X - ta.date()).days <= 180

        def earlier_amount(X, t, strong_only):
            prev = max((e for e in seen_ex if e < X), default=None)
            ok = [(ta, a) for ta, a, st in declared if (prev is None or ta.date() > prev) and ta >= t - timedelta(days=200)
                  and (st or not strong_only)]
            if ok:
                return ok[-1]
            fit = [r for r in recs if not r[2] and rec_fits(r[0], X) and (r[3] or not strong_only)]
            return (fit[-1][0], fit[-1][1]) if fit else None

        def settle(X, d):                              # a recommended amount that paid this dividend pays no other
            for r in recs:
                if not r[2] and r[1] == d["amt"] and rec_fits(r[0], X) and r[0] <= max(d["t_rd"], d["t_amt"]):
                    r[2] = True

        for x in xs:
            t = datetime.strptime(x["t"], "%d-%b-%Y %H:%M:%S")
            if upto is not None and t > upto:
                break
            rd = date.fromisoformat(x["rd"]) if x.get("rd") else None
            if rd is None and x.get("pdf_rd"):          # a date read from a letter: only a plausible record date (2-60 days ahead)
                p = date.fromisoformat(x["pdf_rd"])
                rd = p if t.date() + timedelta(days=2) <= p <= t.date() + timedelta(days=60) else None
            strong = x.get("amt") is not None                # NSE's standard wording beats any other amount in a text or letter
            am = x.get("amt") if strong else x.get("amt_text") if x.get("amt_text") is not None else x.get("pdf_amt")
            rec = bool(x.get("rec") or (not strong and x.get("pdf_rec")))
            if rd is not None and rd < t.date():
                continue                                   # a past record date: news about an old dividend
            if rd is not None:
                X = ex_of(rd)
                seen_ex.add(X)
                d = divs.setdefault(X, dict(t_rd=t, amt=None, t_amt=None, strong=False))
                if am is not None and strong:
                    if d["amt"] != am:
                        d.update(amt=am, t_amt=t, strong=True)       # a repeat of the same amount keeps the first time
                elif not d["strong"]:
                    e = earlier_amount(X, t, strong_only=True)
                    if e:
                        d.update(amt=e[1], t_amt=e[0], strong=True)
                    elif d["amt"] is None:
                        e = (t, am) if am is not None else earlier_amount(X, t, strong_only=False)
                        if e:
                            d.update(amt=e[1], t_amt=e[0])
                if d["amt"] is not None:
                    settle(X, d)
            elif am is not None:
                if rec:
                    if not any(not r[2] and r[1] == am for r in recs):   # a letter repeating the recommendation adds nothing
                        recs.append([t, am, False, strong])
                else:
                    declared.append((t, am, strong))
                open_ = [(d["t_rd"], X) for X, d in divs.items()          # an amount announced after the record date: it belongs to
                         if X >= t.date() and (d["amt"] is None or (strong and not d["strong"])) and (not rec or rec_fits(t, X))]
                if open_:                                                 # the most recently announced record date still open
                    X = max(open_)[1]
                    divs[X].update(amt=am, t_amt=t, strong=strong)
                    settle(X, divs[X])
        for X, d in divs.items():
            if not d["amt"] and pending is not None:
                pending.append((s, X))                    # record date known, amount not (yet)
            if d["amt"]:
                known = max(d["t_rd"], d["t_amt"])
                rows.append(dict(symbol=s, series="EQ", subject=f"Dividend - Rs {d['amt']:g} Per Share", exDate=X.strftime("%d-%b-%Y"),
                                 recDate="", comp="", source=f"NSE news feed {known:%d %b %H:%M}", known=known.strftime("%d-%b-%Y %H:%M:%S")))
    return rows


def other_actions_from_news(items, is_trading):
    """Bonus issues, splits, rights and schemes from NSE's record-date texts ('Record date for the purpose of Bonus is
    21-Aug-2026'), as corporate-action rows, so the rule 'no bonus/split/rights nearby' still works while NSE's website
    refuses (a dividend recommended before a bonus or split is cut per share afterwards)."""
    out, seen = [], set()
    for x in items:
        m = re.search(r"record date for the purpose of (.{0,90}?) is (\d{1,2}-[A-Za-z]{3}-\d{4})", clean(x.get("text")), re.I)
        if not (m and x.get("symbol")) or not re.search(r"bonus|split|sub-?division|rights|consolidat|demerger|scheme|arrangement",
                                                         m.group(1), re.I):
            continue
        X = datetime.strptime(m.group(2), "%d-%b-%Y").date()
        while not is_trading(X):
            X -= timedelta(days=1)
        k = (x["symbol"], X)
        if k not in seen:
            seen.add(k)
            out.append(dict(symbol=x["symbol"], series="EQ", subject=m.group(1).strip(), exDate=X.strftime("%d-%b-%Y"), recDate="", comp="",
                            source=f"NSE news feed {x['t'][:17]}"))
    return out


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
