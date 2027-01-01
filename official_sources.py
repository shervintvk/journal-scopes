#!/usr/bin/env python3
"""Official-source discovery for research positions (plastic surgery / surgery / surgical AI).

Reads sources/departments.json and returns candidate postings from:
  - society boards where departments post research fellowships (ACEPS job board, PSRC opportunities board)
  - official department / division research-fellowship pages
  - official institutional job portals (Oracle HCM REST, SuccessFactors, PeopleAdmin, Phenom, Taleo)
Candidates are dicts consumed by opportunity_hunter.py. Network access is polite (small thread pool,
per-host spacing) and bounded so the whole daily run fits in the GitHub Actions timeout.
"""
import concurrent.futures as cf
import datetime as dt
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES_FILE = os.path.join(HERE, "sources", "departments.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

PORTAL_KEYWORDS = [
    "plastic surgery research",
    "plastic surgery",
    "surgery postdoctoral",
    "research fellow surgery",
    "research assistant surgery",
    "clinical research coordinator surgery",
    "surgery research",
    "surgical artificial intelligence",
]

_host_locks = {}
_host_last = {}
_global_lock = threading.Lock()


def _throttle(url, gap=0.8):
    host = urllib.parse.urlparse(url).netloc
    with _global_lock:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        wait = gap - (time.time() - _host_last.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        _host_last[host] = time.time()


def http(url, data=None, headers=None, timeout=18, retries=1):
    h = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)
    for attempt in range(retries + 1):
        _throttle(url)
        req = urllib.request.Request(url, data=data, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.geturl(), r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries:
                time.sleep(3)
                continue
            return e.code, url, ""
        except Exception:
            if attempt < retries:
                time.sleep(2)
                continue
            return 0, url, ""
    return 0, url, ""


def clean(s):
    if not s:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"\s+", " ", s).strip()


def page_text(s):
    s = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<noscript[\s\S]*?</noscript>", " ", s, flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", " | ", s))
    s = re.sub(r"(\s*\|\s*)+", " | ", s)
    return s


MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
MONTHS["sept"] = 9
MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"


def _mk(y, m, d):
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def parse_date_token(tok, today, allow_no_year=True):
    tok = tok.strip().rstrip(".")
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", tok)
    if m:
        return _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", tok)
    if m:
        y = int(m.group(3))
        y = y + 2000 if y < 100 else y
        return _mk(y, int(m.group(1)), int(m.group(2)))
    m = re.match(MON + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", tok, re.I)
    if m:
        mon = MONTHS.get(m.group(1).lower().rstrip("."))
        day = int(m.group(2))
        if m.group(3):
            return _mk(int(m.group(3)), mon, day)
        if allow_no_year:
            # no year printed: assume the next occurrence on/after today (rolling annual deadline)
            d = _mk(today.year, mon, day)
            if d and d > today + dt.timedelta(days=270):
                # e.g. "December 1" read in January: the most recent occurrence was last month
                d = _mk(today.year - 1, mon, day)
            return d
    m = re.match(r"(\d{1,2})\s+" + MON + r"\s+(\d{4})", tok, re.I)
    if m:
        return _mk(int(m.group(3)), MONTHS.get(m.group(2).lower()), int(m.group(1)))
    return None


DEADLINE_PATTERNS = [
    r"(?:application\s+deadline|deadline\s+(?:to\s+apply|for\s+applications?)|deadline|applications?\s+(?:will\s+)?(?:close|are\s+due)|application\s+submissions?\s+close|applications?\s+close|apply\s+(?:by|before)|applications?\s+(?:are\s+)?due|due\s+(?:by|on)|no\s+later\s+than|(?:submit|send|email|return)\b.{0,160}?\bby|will\s+be\s+accepted\s+until|accepted\s+until|submitted\s+after)\s*(?:is|are|:|-|on)?\s*(?:[A-Za-z]+,\s+)?(" + MON + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+" + MON + r"\s+\d{4})",
]


def find_deadline(text, today):
    text = text.replace("|", " ")
    text = re.sub(r"\s+", " ", text)
    """Return deadline date or None. If any explicit deadline has passed and none is in the future, returns the latest past one."""
    found = []
    for m in re.finditer(r"(?:filled\s+by|position\s+will\s+be\s+filled\s+by)\s+(" + MON + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})", text, re.I):
        d = parse_date_token(m.group(1), today)
        if d:
            found.append(d)
    for pat in DEADLINE_PATTERNS:
        for m in re.finditer(pat, text, re.I):
            d = parse_date_token(m.group(1), today)
            if d:
                found.append(d)
    if not found:
        return None
    future = [d for d in found if d >= today]
    return min(future) if future else max(found)


CLOSED_PATTERNS = re.compile(
    r"(no\s+longer\s+accepting\s+applications|not\s+accepting\s+applications|applications?\s+(?:are|is)\s+(?:now\s+)?closed|"
    r"position\s+(?:has\s+been\s+)?filled|this\s+job\s+has\s+expired|job\s+posting\s+is\s+closed|job\s+is\s+no\s+longer\s+available|"
    r"applications?\s+submitted\s+after\s+the\s+deadline\s+will\s+not\s+be\s+accepted\s*$)",
    re.I,
)

OPEN_SIGNAL = re.compile(
    r"(rolling\s+basis|rolling\s+applications?|accept(?:ing|s)?\s+(?:rolling\s+)?applications|currently\s+taking\s+applications|"
    r"applications?\s+(?:are\s+)?(?:currently\s+)?(?:being\s+)?accepted|inviting\s+applications|seeking\s+(?:a\s+|an\s+)?(?:highly\s+motivated\s+)?[^.]{0,60}(?:fellow|research)|"
    r"position\s+(?:is\s+)?available|open\s+position|to\s+apply|how\s+to\s+apply|apply\s+now|begin\s+application)",
    re.I,
)

ROLLING_SIGNAL = re.compile(
    r"(rolling\s+basis|rolling\s+applications?|accept(?:ing|s)?\s+(?:rolling\s+)?applications|currently\s+taking\s+applications|"
    r"applications?\s+(?:are\s+)?(?:currently\s+)?being\s+accepted|inviting\s+applications|welcome\s+to\s+apply|position\s+available)",
    re.I,
)

MONTH_WINDOW = re.compile(r"applications?\s+are\s+accepted\s+from\s+" + MON + r"\s+(?:to|through|until|-)\s+" + MON, re.I)


def window_open(text, today):
    m = MONTH_WINDOW.search(text)
    if not m:
        return None
    a = MONTHS.get(m.group(1).lower())
    b = MONTHS.get(m.group(2).lower())
    if not a or not b:
        return None
    if a <= b:
        return a <= today.month <= b
    return today.month >= a or today.month <= b


def start_date_from_text(text, avail=""):
    for src in (avail, text):
        if not src:
            continue
        m = re.search(r"(?:start(?:ing|s)?|begin(?:s|ning)?|commenc\w*)\s+(?:on\s+)?(?:in\s+)?(" + MON + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|" + MON + r"\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})", src, re.I)
        if m:
            tok = m.group(1)
            d = parse_date_token(tok, dt.date.today(), allow_no_year=False)
            if d:
                return d
            mm = re.match(MON + r"\s+(\d{4})", tok, re.I)
            if mm:
                return _mk(int(mm.group(2)), MONTHS.get(mm.group(1).lower()), 1)
    m = re.match(r"\s*(\d{1,2}/\d{1,2}/\d{4}|" + MON + r"\.?\s+\d{1,2},?\s+\d{4}|" + MON + r"\s+\d{4})", avail or "", re.I)
    if m:
        d = parse_date_token(m.group(1), dt.date.today(), allow_no_year=False)
        if d:
            return d
        mm = re.match(MON + r"\s+(\d{4})", m.group(1), re.I)
        if mm:
            return _mk(int(mm.group(2)), MONTHS.get(mm.group(1).lower()), 1)
    m = re.search(r"(?:summer|spring|fall)\s+(20\d{2})", avail or "", re.I)
    if m:
        return _mk(int(m.group(1)), 6 if "summer" in m.group(0).lower() else 3, 30)
    return None


def eligibility_note(text):
    notes = []
    low = text.lower()
    if re.search(r"international\s+(?:medical\s+graduates|applicants|mds?)\s+(?:are\s+)?(?:not|cannot)|not\s+accepting\s+international|international\s+students\s+are\s+not\s+eligible", low):
        notes.append("International applicants not accepted")
    elif re.search(r"international\s+medical\s+graduates|\bimgs?\b|international\s+equivalents?|international\s+(?:md|applicants)|foreign\s+medical", low):
        notes.append("IMGs/international applicants mentioned")
    if re.search(r"visa\s+sponsorship\s+is\s+not\s+available|no\s+visa\s+sponsorship|unable\s+to\s+sponsor", low):
        notes.append("No visa sponsorship")
    elif re.search(r"\bj-?1\b", low):
        notes.append("J-1 visa mentioned")
    if re.search(r"accredited\s+u\.?s\.?\s+(?:md|medical)|u\.?s\.?\s+medical\s+schools?|us\s+md/do", low) and not any("IMG" in n for n in notes):
        notes.append("US medical students/schools specified")
    if re.search(r"\bunfunded\b|salary\s+is\s+unfunded|\bunpaid\b", low):
        notes.append("Unfunded/unpaid")
    elif re.search(r"\bfunded\b|\bstipend\b|salary\s+and\s+benefits|\bpaid\s+position", low):
        notes.append("Funded")
    return "; ".join(notes[:3])


def load_sources():
    with open(SOURCES_FILE, encoding="utf-8") as f:
        return json.load(f)


# ---------------- Society boards ----------------

def _field(text, label, stops):
    m = re.search(re.escape(label) + r"\s*\|\s*(.*?)\s*\|\s*(?:" + "|".join(re.escape(s) for s in stops) + ")", text)
    return m.group(1).strip() if m else ""


def fetch_aceps(board, today):
    st, _, s = http(board["url"])
    if st != 200 or not s:
        return [], False
    ids = []
    for m in re.finditer(r'<a href="\?jobID=(\d+)">([^<]+)</a></td>\s*<td valign="top">([\s\S]*?)</td>\s*<td valign="top">([\s\S]*?)</td>', s):
        ids.append((m.group(1), clean(m.group(2)), clean(m.group(3).replace("<br>", ", ")), clean(m.group(4))))
    out = []
    for jid, title, loc, avail in ids:
        if not re.search(r"research", title, re.I):
            continue
        dst, _, d = http(f"https://aceplasticsurgeons.org/jobs/?jobID={jid}")
        if dst != 200 or not d:
            continue
        t = page_text(d)
        a = t.find("Back to Job Search")
        b = t.find("Acceptance of advertisements", a)
        body = t[a:b if b > 0 else None]
        desc = body[body.find("Description:"):] if "Description:" in body else body
        inst = _field(body, "Institution:", ["Location:"]) or loc
        location = _field(body, "Location:", ["Description:"]) or loc
        full_title = title
        if inst and inst.split(",")[0].lower() not in title.lower() and len(title.split()) <= 3:
            full_title = f"{title} - {inst.split(',')[0]}"
        out.append({
            "id": f"aceps_{jid}",
            "title": full_title[:140],
            "institution": inst[:90],
            "location": location[:70],
            "country": "US",
            "posted_date": "",
            "source": "ACEPS Job Board (official)",
            "url": f"https://aceplasticsurgeons.org/jobs/?jobID={jid}",
            "official": True,
            "board": True,
            "_text": desc,
            "_avail": avail,
            "_prefetched": True,
        })
        time.sleep(0.3)
    return out, True


def fetch_psrc(board, today):
    st, _, s = http(board["url"])
    if st != 200 or not s:
        return [], False
    entries = re.findall(r'<a href="\?eID=(\d+)"><b>([^<]+)</b></a>', s)
    out = []
    for eid, title in entries:
        title = clean(title)
        dst, _, d = http(f"https://ps-rc.org/opportunities/?eID={eid}")
        if dst != 200 or not d:
            continue
        t = page_text(d)
        a = t.find("Back to PSRC Opportunities Board")
        body = t[a:] if a >= 0 else t
        if not re.search(r"research", title + " " + body[:2500], re.I):
            continue
        loc = _field(body, "Location:", ["Description:"])
        avail = _field(body, "Date Available:", ["Location:"])
        inst = ""
        m = re.search(r"(?:at|from)\s+([A-Z][A-Za-z.&' ]{3,60}?)(?:\s+is|\s+offers|,|$)", title)
        if "Northwell" in title:
            inst = "Northwell Health"
        elif "Mount Sinai" in title:
            inst = "Icahn School of Medicine at Mount Sinai"
        elif "Vanderbilt" in title:
            inst = "Vanderbilt University Medical Center"
        elif "Cleveland Clinic" in title:
            inst = "Cleveland Clinic"
        elif "Moffitt" in loc:
            inst = "H. Lee Moffitt Cancer Center"
        elif m:
            inst = m.group(1).strip()
        out.append({
            "id": f"psrc_{eid}",
            "title": title[:140],
            "institution": (inst or "Plastic Surgery Research Council listing")[:90],
            "location": loc[:70],
            "country": "US",
            "posted_date": "",
            "source": "PSRC Opportunities Board (official)",
            "url": f"https://ps-rc.org/opportunities/?eID={eid}",
            "official": True,
            "board": True,
            "_text": body,
            "_avail": avail,
            "_prefetched": True,
        })
        time.sleep(0.3)
    return out, True


# ---------------- Department pages ----------------

def fetch_department_page(inst, page, today):
    st, final, s = http(page["url"])
    if st != 200 or not s:
        return None, st
    t = page_text(s)
    m = re.search(r"<title[^>]*>([\s\S]*?)</title>", s, re.I)
    ptitle = clean(m.group(1)) if m else ""
    label = page.get("label") or ptitle.split("|")[0].strip()
    if not re.search(r"research|fellow", t[:20000], re.I):
        return None, st
    return {
        "id": "dept_" + re.sub(r"\W+", "", page["url"].lower())[-40:],
        "title": label[:140],
        "institution": inst["name"],
        "location": "",
        "country": "US",
        "posted_date": "",
        "source": f"{inst['name']} (official site)",
        "url": final or page["url"],
        "official": True,
        "dept_page": True,
        "_text": t,
        "_avail": "",
        "_prefetched": True,
        "_plastic_page": bool(re.search(r"plastic", page["url"] + " " + ptitle, re.I)),
    }, st


# ---------------- Job portals ----------------

def _portal_candidate(portal, inst, jid, title, location, posted, url, dept=""):
    return {
        "id": f"portal_{re.sub(r'\W+', '', portal['label'].lower())[:14]}_{jid}",
        "title": clean(title)[:140],
        "institution": inst["name"],
        "department": dept,
        "location": clean(location)[:70],
        "country": "US",
        "posted_date": posted or "",
        "source": portal["label"] + " (official)",
        "url": url,
        "official": True,
        "portal": True,
    }


def query_oracle(portal, inst, kw):
    host, site = portal["host"], portal["site"]
    q = urllib.parse.quote(f'"{kw}"')
    url = (f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations"
           f"&finder=findReqs;siteNumber={site},keyword={q},limit=25,sortBy=POSTING_DATES_DESC")
    st, _, body = http(url, headers={"Accept": "application/json"})
    if st != 200:
        return [], False
    try:
        d = json.loads(body)
    except Exception:
        return [], False
    out = []
    public = portal.get("public_base") or host
    for it in d.get("items", []):
        for r in it.get("requisitionList", []):
            jid = str(r.get("Id"))
            out.append(_portal_candidate(portal, inst, jid, r.get("Title", ""), r.get("PrimaryLocation", ""), (r.get("PostedDate") or "")[:10],
                                         f"{public}/hcmUI/CandidateExperience/en/sites/{site}/job/{jid}"))
    return out, True


def query_successfactors(portal, inst, kw):
    base = portal["base"]
    url = f"{base}/search/?createNewAlert=false&q={urllib.parse.quote_plus(kw)}&locationsearch=&sortColumn=referencedate&sortDirection=desc"
    st, _, s = http(url)
    if st != 200:
        return [], False
    out = []
    for row in re.findall(r'<tr class="data-row">(.*?)</tr>', s, re.S):
        a = re.search(r'<a[^>]+href="([^"]+)"[^>]*class="jobTitle-link"[^>]*>([^<]+)</a>', row)
        d = re.search(r'jobDate[^>]*>\s*([^<]+)<', row)
        if not a:
            continue
        posted = ""
        if d:
            try:
                posted = dt.datetime.strptime(d.group(1).strip(), "%b %d, %Y").date().isoformat()
            except ValueError:
                posted = ""
        href = html.unescape(a.group(1))
        jid = re.sub(r"\W+", "", href)[-18:]
        out.append(_portal_candidate(portal, inst, jid, html.unescape(a.group(2)), "", posted, urllib.parse.urljoin(base, href)))
    return out, True


def query_peopleadmin(portal, inst, kw):
    base = portal["base"]
    st, _, s = http(f"{base}/postings/search?query={urllib.parse.quote_plus(kw)}")
    if st != 200:
        return [], False
    out = []
    for m in re.finditer(r'data-posting-title="([^"]+)"([\s\S]*?)(?=data-posting-title=|$)', s):
        title = html.unescape(m.group(1))
        blk = m.group(2)
        h = re.search(r'href="(/postings/\d+)"', blk)
        if not h:
            continue
        dept = ""
        cols = re.findall(r"job-title-text-wrap[^>]*>\s*([^<]*?)\s*</div>", blk)
        if cols:
            dept = clean(cols[0])
        jid = h.group(1).rsplit("/", 1)[-1]
        c = _portal_candidate(portal, inst, jid, title, "", "", base + h.group(1), dept=("Department: " + dept) if dept else "")
        out.append(c)
    return out, True


def query_phenom(portal, inst, kw):
    base = portal["base"]
    st, _, s = http(f"{base}/us/en/search-results?keywords={urllib.parse.quote_plus(kw)}")
    if st != 200:
        return [], False
    out = []
    seen = set()
    for m in re.finditer(r'"title":"([^"]+)"', s):
        title = m.group(1)
        if title == "shareInfoText":
            continue
        seg = s[m.start():m.start() + 1800]
        j = re.search(r'"jobSeqNo":"([^"]+)"', seg)
        d = re.search(r'"postedDate":"([^"]+)"', seg)
        loc = re.search(r'"location":"([^"]+)"', seg)
        if not j or j.group(1) in seen:
            continue
        seen.add(j.group(1))
        try:
            title = json.loads('"' + title + '"')
        except Exception:
            pass
        slug = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")
        out.append(_portal_candidate(portal, inst, j.group(1), title, loc.group(1) if loc else "", (d.group(1)[:10] if d else ""),
                                     f"{base}/us/en/job/{j.group(1)}/{slug}"))
    return out, True


def query_taleo(portal, inst, kw):
    host = portal["host"]
    payload = {"multilineEnabled": True, "sortingSelection": {"sortBySelectionParam": "3", "ascendingSortingOrder": "false"},
               "fieldData": {"fields": {"KEYWORD": kw, "LOCATION": ""}, "valid": True},
               "filterSelectionParam": {"searchFilterSelections": []}, "advancedSearchFiltersSelectionParam": {"searchFilterSelections": []}, "pageNo": 1}
    st, _, body = http(f"{host}/careersection/rest/jobboard/searchjobs?lang=en&portal={portal['portal']}", data=json.dumps(payload).encode(),
                       headers={"Content-Type": "application/json", "tz": "GMT-05:00"})
    if st != 200:
        return [], False
    try:
        d = json.loads(body)
    except Exception:
        return [], False
    out = []
    for r in d.get("requisitionList", []):
        cols = r.get("column", [])
        title = cols[0] if cols else ""
        loc = ""
        for c in cols[1:]:
            if isinstance(c, str) and c.startswith("["):
                loc = c.strip('[]"').replace('","', "; ")
                break
        contest = r.get("contestNo", "")
        out.append(_portal_candidate(portal, inst, contest, title, loc, "", f"{host}/careersection/{portal['section']}/jobdetail.ftl?job={contest}&lang=en"))
    return out, True


PORTAL_FUNCS = {
    "oracle": query_oracle,
    "successfactors": query_successfactors,
    "peopleadmin": query_peopleadmin,
    "phenom": query_phenom,
    "taleo": query_taleo,
}


def discover_official(today, log=print):
    src = load_sources()
    stats = {"boards_ok": 0, "dept_pages_ok": 0, "dept_pages_total": 0, "portals_ok": 0, "portals_total": 0}
    cands = []

    for b in src.get("society_boards", []):
        if not b.get("verified"):
            continue
        try:
            items, ok = (fetch_aceps if b["type"] == "aceps" else fetch_psrc)(b, today)
        except Exception as e:
            items, ok = [], False
            log(f"  board {b['name']} error: {e}")
        stats["boards_ok"] += int(ok)
        log(f"  board {b['name']}: {'ok' if ok else 'FAILED'}, {len(items)} research listings")
        cands.extend(items)

    dept_jobs = [(inst, p) for inst in src.get("institutions", []) for p in inst.get("department_pages", []) if p.get("verified")]
    stats["dept_pages_total"] = len(dept_jobs)

    def dept_work(job):
        inst, p = job
        try:
            return fetch_department_page(inst, p, today)
        except Exception:
            return None, 0

    with cf.ThreadPoolExecutor(6) as ex:
        for c, st in ex.map(dept_work, dept_jobs):
            if st == 200:
                stats["dept_pages_ok"] += 1
            if c:
                cands.append(c)

    portal_jobs = []
    for inst in src.get("institutions", []):
        p = inst.get("jobs_portal")
        if p and p.get("verified") and p.get("type") in PORTAL_FUNCS:
            stats["portals_total"] += 1
            for kw in PORTAL_KEYWORDS:
                portal_jobs.append((inst, p, kw))

    portal_ok = set()

    def portal_work(job):
        inst, p, kw = job
        try:
            return inst, p, PORTAL_FUNCS[p["type"]](p, inst, kw)
        except Exception:
            return inst, p, ([], False)

    with cf.ThreadPoolExecutor(4) as ex:
        for inst, p, (items, ok) in ex.map(portal_work, portal_jobs):
            if ok:
                portal_ok.add(p["label"])
            cands.extend(items)
    stats["portals_ok"] = len(portal_ok)
    log(f"  department pages ok: {stats['dept_pages_ok']}/{stats['dept_pages_total']}; portals ok: {stats['portals_ok']}/{stats['portals_total']}; official raw candidates: {len(cands)}")
    return cands, stats


def evaluate_official_openness(c, today):
    """For board listings / department pages: decide if currently open. Returns (ok, deadline_iso, reason)."""
    text = c.get("_text", "")
    if CLOSED_PATTERNS.search(text):
        return False, "", "closed"
    dl = find_deadline(text, today)
    if dl:
        if dl < today:
            return False, dl.isoformat(), "deadline passed"
        return True, dl.isoformat(), "future deadline"
    w = window_open(text, today)
    if w is False:
        return False, "", "outside application window"
    start = start_date_from_text(text, c.get("_avail", ""))
    if start and start < today - dt.timedelta(days=30):
        return False, "", "start date passed"
    if w is True:
        return True, "", "application window open"
    if c.get("board"):
        # currently listed on the society board and starting in the future (or start unspecified)
        if start and start >= today - dt.timedelta(days=30):
            return True, "", "listed, future start"
        if re.search(r"\bASAP\b", c.get("_avail", ""), re.I) and OPEN_SIGNAL.search(text):
            return True, "", "listed ASAP"
        return False, "", "no future start/deadline"
    if ROLLING_SIGNAL.search(text):
        return True, "", "page says accepting/rolling applications"
    return False, "", "no explicit open signal"
