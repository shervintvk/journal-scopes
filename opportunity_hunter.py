#!/usr/bin/env python3
"""Live Research Opportunities Hunter for Plastic Surgery, General Surgery & Surgical AI (IMGs/MDs).

Discovers CURRENT (<=60 days old or future deadline) research positions from:
  1. LinkedIn Guest Jobs API (US, Canada, UK; no login required)
  2. Nature Careers RSS
  3. Science Careers RSS

Every candidate is verified by fetching its live job page (HTTP 200, not closed/expired,
title matches, relevant to Plastic Surgery / Surgery / Surgical AI, research role not attending).
Optionally uses Groq (openai/gpt-oss-120b) when GROQ_API_KEY is set to refine 1-line notes
and catch subtle non-research/off-specialty false positives, with deterministic fallback.

Outputs opportunities.json in the same directory and tracks seen_opps.json.
"""
import datetime as dt
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import official_sources as official

HERE = os.path.dirname(os.path.abspath(__file__))
OPPS_FILE = os.path.join(HERE, "opportunities.json")
SEEN_FILE = os.path.join(HERE, "seen_opps.json")

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
TEHRAN_TZ = dt.timezone(dt.timedelta(hours=3, minutes=30))
MAX_AGE_DAYS = 60

# --- LinkedIn Guest Search Queries ---
# f_TPR=r5184000 => past 60 days (5,184,000 seconds)
LINKEDIN_QUERIES = [
    # Plastic & Reconstructive Surgery (highest priority — run first!)
    ("plastic", "US", "plastic surgery clinical research coordinator"),
    ("plastic", "US", "plastic reconstructive surgery postdoctoral"),
    ("plastic", "US", "plastic surgery research fellow"),
    ("plastic", "US", "plastic surgery research assistant"),
    # Surgical AI
    ("ai", "US", "surgical AI OR robotic surgery research"),
    ("ai", "US", "artificial intelligence surgery postdoctoral"),
    # General / Academic Surgery
    ("general", "US", "department of surgery postdoctoral research fellow"),
    ("general", "US", "surgery research associate"),
    # Canada & UK
    ("plastic", "CA", "plastic surgery research"),
    ("plastic", "UK", "plastic surgery research fellow"),
]

RSS_FEEDS = []  # Nature/Science Careers dropped: they returned almost no surgery research positions

# --- Role & Specialty Rules ---
RESEARCH_TITLE_RE = re.compile(
    r"\b("
    r"research\s+fellow|post[-\s]?doctoral|postdoc|research\s+scholar|"
    r"research\s+associate|research\s+assistant|clinical\s+research|"
    r"research\s+coordinator|research\s+scientist|research\s+specialist|"
    r"research\s+engineer|research\s+analyst|research\s+intern|"
    r"research\s+volunteer|visiting\s+research|clinical\s+trials?\s+coordinator|"
    r"laboratory\s+research|fellow[,\s-]+.*research"
    r")\b",
    re.I,
)

EXCLUDE_TITLE_RE = re.compile(
    r"\b("
    r"attending|faculty\s+position|assistant\s+professor|associate\s+professor|"
    r"full\s+professor|professor\s+and\s+chair|department\s+chair|chief\s+of|"
    r"registered\s+nurse|nurse\s+practitioner|physician\s+assistant|scrub\s+tech|"
    r"surgical\s+tech|medical\s+assistant|billing|coder|receptionist|sales|"
    r"territory\s+manager|veterinar|animal\s+care|pharmacist|anesthesiolog|"
    r"radiolog\w*\s+tech|ultrasound\s+tech|sonographer|phlebotom|"
    r"endocrinology|cardiology|ophthalmology|dermatology\s+physician|"
    r"psychiatry|literary\s+studies|history\s+of|humanities|art\s+history|"
    r"plastic\s+&\s+reconstructive\s+surgeon\b|plastic\s+surgery\s+physician\b|"
    r"general\s+surgeon\b|trauma\s+surgeon\b|breast\s+surgeon\b"
    r")",
    re.I,
)

PLASTIC_RE = re.compile(
    r"\b("
    r"plastic\s+surg|plastic\s*&\s*reconstructive|plastic\s+reconstruct|reconstructive\s+surg|"
    r"microsurg|craniofacial\s+surg|cleft\s+lip|cleft\s+palate|hand\s+surg|"
    r"burn\s+surg|burn\s+center|burn\s+research|wound\s+healing|"
    r"aesthetic\s+surg|cosmetic\s+surg|breast\s+reconstruct|"
    r"facial\s+reanimation|peripheral\s+nerve\s+reconstruct|"
    r"vascularized\s+composite|composite\s+tissue\s+allotransplant"
    r")",
    re.I,
)

AI_SURG_RE = re.compile(
    r"\b("
    r"surgical\s+ai|ai\s+in\s+surgery|artificial\s+intelligence|machine\s+learning|"
    r"deep\s+learning|computer\s+vision|surgical\s+robotics|robotic\s+surgery|"
    r"multimodal.*surg|surg.*multimodal|computational\s+surg|surgical\s+data\s+science|"
    r"large\s+language\s+model|llm|image[-\s]guided\s+surg"
    r")",
    re.I,
)

SURGERY_RE = re.compile(
    r"\b("
    r"department\s+of\s+surgery|division\s+of\s+surgery|surgical\s+research|"
    r"general\s+surgery|surgical\s+oncology|transplant\s+surgery|trauma\s+surgery|"
    r"vascular\s+surgery|cardiothoracic\s+surgery|pediatric\s+surgery|"
    r"orthopaedic\s+research|orthopedic\s+research|neurosurgery|otolaryngology|"
    r"urology\s+research|surgery\s+research|post\s*doctoral\s+scholar\s*-\s*surgery|"
    r"postdoctoral.*surgery|surgery.*postdoctoral|research\s+fellow.*surgery|surgery.*research\s+fellow"
    r")",
    re.I,
)

CLOSED_RE = re.compile(
    r"(no\s+longer\s+accepting\s+applications|this\s+job\s+has\s+expired|"
    r"position\s+has\s+been\s+filled|job\s+posting\s+is\s+closed|"
    r"applications\s+are\s+now\s+closed|job\s+is\s+no\s+longer\s+available|no\s+longer\s+posted)",
    re.I,
)

US_STATES = {
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA","HI","ID","IL","IN","IA","KS","KY",
    "LA","ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY","NC","ND",
    "OH","OK","OR","PA","RI","SC","SD","TN","TX","UT","VT","VA","WA","WV","WI","WY","DC",
}
CA_WORDS = ("CANADA", "ONTARIO", "QUEBEC", "BRITISH COLUMBIA", "ALBERTA", "TORONTO", "VANCOUVER", "MONTREAL", "OTTAWA", "CALGARY", "EDMONTON")
UK_WORDS = ("UNITED KINGDOM", "ENGLAND", "SCOTLAND", "WALES", "LONDON, UK", "OXFORD, UK", "CAMBRIDGE, UK", "MANCHESTER", "EDINBURGH", "GLASGOW", "NHS ")


def now_tehran():
    return dt.datetime.now(TEHRAN_TZ)


def clean_text(s):
    if not s:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"\s+", " ", s).strip()


def fetch_url(url, timeout=12, retries=1, delay=2.0):
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.geturl(), r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries:
                time.sleep(delay * (attempt + 2))
                continue
            return e.code, url, ""
        except Exception:
            if attempt < retries:
                time.sleep(delay)
                continue
            return 0, url, ""
    return 0, url, ""


def detect_country(location, hint=""):
    loc_u = (location or "").upper()
    if any(k in loc_u for k in ("UNITED STATES", "USA", "U.S.")) or re.search(r",\s*(" + "|".join(US_STATES) + r")\b", loc_u):
        return "US"
    if any(k in loc_u for k in CA_WORDS) or re.search(r",\s*(ON|QC|BC|AB|MB|SK|NS|NB)\b", loc_u):
        return "CA"
    if any(k in loc_u for k in UK_WORDS) or re.search(r",\s*UK\b", loc_u):
        return "UK"
    if hint in ("US", "CA", "UK"):
        return hint
    return ""


def parse_iso_date(s):
    if not s:
        return None
    s = s.strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed:
            return parsed.date()
    except Exception:
        pass
    return None


def is_fresh(posted_date, deadline_date, today):
    if deadline_date:
        if deadline_date < today:
            return False
        return True
    if posted_date:
        age = (today - posted_date).days
        return -2 <= age <= MAX_AGE_DAYS
    return False


def classify_type(title):
    t = title.lower()
    if re.search(r"post[-\s]?doc|research\s+fellow|post\s+doctoral|fellow", t):
        return "Research Fellow / Postdoc"
    if re.search(r"clinical\s+research\s+coordinator|research\s+coordinator|clinical\s+trials?\s+coordinator", t):
        return "Clinical Research Coordinator"
    if re.search(r"research\s+associate|research\s+scientist|research\s+engineer", t):
        return "Research Associate"
    if re.search(r"research\s+assistant|research\s+specialist|research\s+analyst", t):
        return "Research Assistant"
    if re.search(r"scholar|volunteer|intern", t):
        return "Research Scholar"
    return "Research Position"


AI_ROLE_RE = re.compile(
    r"(\bAI\b|artificial\s+intelligence|machine\s+learning|deep\s+learning|computer\s+vision|"
    r"surgical\s+intelligence|robotic|robotics|data\s+scien|computational|digital\s+twin)",
    re.I,
)
SURG_ANY_RE = re.compile(r"surg", re.I)


def classify_category(title, desc="", dept="", plastic_hint=False):
    """Strict categories.
    plastic: title/department explicitly plastic/reconstructive surgery (or a plastic-surgery board/page).
    ai: the role itself is AI/ML/robotics/data science AND it is in a surgical context.
    general: other surgery research roles.
    """
    head = f"{title} {dept}"
    full = f"{title} {dept} {desc[:2500]}"
    plastic = bool(PLASTIC_RE.search(head)) or plastic_hint
    ai_role = bool(AI_ROLE_RE.search(title))
    surgical = bool(SURG_ANY_RE.search(full)) or plastic
    if plastic:
        return "plastic"
    if ai_role and surgical:
        return "ai"
    if SURGERY_RE.search(head) or re.search(r"surg", head, re.I):
        return "general"
    if SURGERY_RE.search(desc[:1500]) and re.search(r"research|fellow|postdoc", title, re.I):
        return "general"
    return ""


def extract_note_and_meta(desc, title):
    """Extract only explicitly stated facts from the job description — never invent."""
    notes = []
    low = desc.lower()
    # Visa / IMG / MD eligibility
    if re.search(r"\bj-?1\b", low) and re.search(r"\bh-?1b\b", low):
        notes.append("J-1/H-1B mentioned")
    elif re.search(r"\bj-?1\b", low):
        notes.append("J-1 visa mentioned")
    elif re.search(r"\bh-?1b\b", low):
        notes.append("H-1B mentioned")
    elif re.search(r"international\s+medical\s+graduate|\bimgs?\b", low):
        notes.append("IMG-friendly stated")
    elif re.search(r"no\s+visa\s+sponsorship|unable\s+to\s+sponsor|not\s+sponsor\s+visa|must\s+be\s+authorized\s+to\s+work.*without\s+sponsorship", low):
        notes.append("No visa sponsorship")

    if re.search(r"\bm\.?d\.?\b.*\bph\.?d\.?\b|\bmd/phd\b|\bmd\s+or\s+phd\b", low):
        notes.append("MD or PhD")
    elif re.search(r"\bm\.?d\.?\b|\bmedical\s+degree\b", low):
        notes.append("MD eligible")

    if re.search(r"\bhybrid\b", f"{title} {desc[:600]}", re.I):
        notes.append("Hybrid")
    elif re.search(r"\bremote\b", f"{title} {desc[:400]}", re.I):
        notes.append("Remote")

    # Department
    dept = ""
    dm = re.search(r"(?:Department|Division)\s+of\s+([A-Z][A-Za-z&\s,-]{3,55}?)(?:\.|,|\n|\s{2,}|\s+at\b|\s+is\b|\s+in\b)", desc)
    if dm:
        dept = clean_text(dm.group(0)).rstrip(".,;:")[:65]

    # Deadline (future date explicitly labeled as deadline/closing)
    deadline = ""
    dlm = re.search(r"(?:application\s+deadline|closing\s+date|apply\s+by|deadline)[:\s]+([A-Z][a-z]+\s+\d{1,2},?\s+202[67]|202[67]-\d{2}-\d{2})", desc, re.I)
    if dlm:
        raw_dl = dlm.group(1).strip()
        for fmt in ("%Y-%m-%d", "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y"):
            try:
                d = dt.datetime.strptime(raw_dl, fmt).date()
                deadline = d.isoformat()
                break
            except ValueError:
                pass

    return "; ".join(notes[:3]), dept, deadline


def parse_linkedin_cards(html_text, country_hint):
    cards = []
    for b in re.split(r"<li[^>]*>", html_text)[1:]:
        idm = re.search(r"urn:li:jobPosting:(\d+)", b)
        tm = re.search(r"base-search-card__title[^>]*>([\s\S]*?)</h3>", b)
        cm = (
            re.search(r"base-search-card__subtitle[^>]*>[\s\S]*?<a[^>]*>([\s\S]*?)</a>", b)
            or re.search(r"base-search-card__subtitle[^>]*>([\s\S]*?)</h4>", b)
        )
        lm = re.search(r"job-search-card__location[^>]*>([\s\S]*?)</span>", b)
        dm = re.search(r'datetime="([^"]+)"', b)
        um = re.search(r'href="(https://www\.linkedin\.com/jobs/view/[^"?]+)', b)
        if not (idm and tm):
            continue
        jid = idm.group(1)
        title = clean_text(tm.group(1))
        inst = clean_text(cm.group(1)) if cm else ""
        loc = clean_text(lm.group(1)) if lm else ""
        pdate = dm.group(1).strip() if dm else ""
        url = um.group(1) if um else f"https://www.linkedin.com/jobs/view/{jid}"
        cards.append({
            "id": f"li_{jid}",
            "li_id": jid,
            "title": title,
            "institution": inst,
            "location": loc,
            "country": detect_country(loc, country_hint),
            "posted_date": pdate,
            "source": "LinkedIn",
            "url": url,
        })
    return cards


def fetch_linkedin(today):
    raw = {}
    ok_queries = 0
    loc_map = {"US": "United States", "CA": "Canada", "UK": "United Kingdom"}
    for idx, (cat_hint, country, kw) in enumerate(LINKEDIN_QUERIES):
        if idx > 0:
            time.sleep(2.4)
        url = (
            "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
            f"?keywords={urllib.parse.quote(kw)}&location={urllib.parse.quote(loc_map[country])}&f_TPR=r5184000&start=0"
        )
        st, _, body = fetch_url(url, timeout=18, retries=2, delay=3.0)
        if st == 200 and body:
            ok_queries += 1
            for c in parse_linkedin_cards(body, country):
                if c["id"] not in raw:
                    raw[c["id"]] = c
    return list(raw.values()), ok_queries


def fetch_rss_jobs(today):
    items = []
    ok_feeds = 0
    for src_name, url in RSS_FEEDS:
        st, _, body = fetch_url(url, timeout=18, retries=1, delay=2.0)
        if st != 200 or not body:
            continue
        ok_feeds += 1
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            continue
        for it in root.findall(".//item"):
            raw_title = clean_text(it.findtext("title") or "")
            link = (it.findtext("link") or "").strip().split("?")[0]
            pub = (it.findtext("pubDate") or "").strip()
            desc = clean_text(it.findtext("description") or "")
            pdate = parse_iso_date(pub)
            if not raw_title or not link or not pdate:
                continue
            # Nature Careers titles are often "Institution: Job Title"
            inst, title = "", raw_title
            if ": " in raw_title and len(raw_title.split(": ", 1)[0]) <= 110:
                inst, title = raw_title.split(": ", 1)
            loc = ""
            lm = re.search(r"([A-Z][a-zA-Z.\s]+,\s*(?:" + "|".join(US_STATES) + r"|United States|Canada|United Kingdom|UK))", desc)
            if lm:
                loc = lm.group(1).strip()
            country = detect_country(f"{loc} {desc[:300]}")
            items.append({
                "id": "rss_" + re.sub(r"\W+", "", link)[-24:],
                "title": title.strip(),
                "institution": inst.strip(),
                "location": loc,
                "country": country,
                "posted_date": pdate.isoformat(),
                "source": src_name,
                "url": link,
                "rss_desc": desc,
            })
    return items, ok_feeds


def verify_and_enrich(cand, today):
    """Fetch live page, confirm HTTP 200 + not closed + title present, extract description & metadata."""
    title = cand["title"]
    if EXCLUDE_TITLE_RE.search(title):
        return None
    if not RESEARCH_TITLE_RE.search(title):
        return None

    pdate = parse_iso_date(cand.get("posted_date", ""))
    if pdate and (today - pdate).days > MAX_AGE_DAYS:
        return None

    # Pre-filter country if already known to be non-US/CA/UK
    if cand.get("country") and cand["country"] not in ("US", "CA", "UK"):
        return None

    # Verify live URL (for LinkedIn, try guest API then public view URL as fallback)
    verify_url = (
        f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{cand['li_id']}"
        if cand.get("li_id")
        else cand["url"]
    )
    time.sleep(1.8 if cand.get("li_id") else 0.6)
    st, final_url, body = fetch_url(verify_url, timeout=12, retries=1, delay=2.5)
    if (st != 200 or not body) and cand.get("li_id"):
        time.sleep(2.0)
        st, final_url, body = fetch_url(cand["url"], timeout=12, retries=0, delay=1.0)
    if st != 200 or not body:
        return None
    if CLOSED_RE.search(body):
        return None

    # Confirm title tokens appear on page
    title_words = [w.lower() for w in re.findall(r"[A-Za-z]{4,}", title) if w.lower() not in ("with", "from", "that", "this", "position", "opportunity")]
    body_low = body.lower()
    if title_words and sum(1 for w in title_words[:5] if w in body_low) < max(1, min(2, len(title_words))):
        return None

    # Extract description
    desc = ""
    if cand.get("li_id"):
        dm = re.search(r"show-more-less-html__markup[^>]*>([\s\S]*?)</div>", body)
        desc = clean_text(dm.group(1)) if dm else clean_text(body)[:4000]
    else:
        desc = clean_text(body)[:4000]
        if not cand.get("institution"):
            im = re.search(r'class="[^"]*employer[^"]*"[^>]*>([^<]+)<', body, re.I)
            if im:
                cand["institution"] = clean_text(im.group(1))

    # Re-detect country from full text if unknown
    country = cand.get("country") or detect_country(f"{cand.get('location','')} {desc[:800]}")
    if country not in ("US", "CA", "UK"):
        return None

    note, dept, deadline = extract_note_and_meta(desc, title)
    dl_date = parse_iso_date(deadline)
    if not is_fresh(pdate, dl_date, today):
        return None

    cat = classify_category(title, desc, dept)
    if not cat:
        return None

    return {
        "id": cand["id"],
        "title": title[:140],
        "institution": (cand.get("institution") or "Academic Medical Center")[:90],
        "department": dept,
        "location": (cand.get("location") or country)[:70],
        "country": country,
        "posted_date": pdate.isoformat() if pdate else "",
        "deadline": deadline,
        "type": classify_type(title),
        "category": cat,
        "source": cand["source"],
        "url": cand["url"],
        "note": note,
        "_desc_snippet": desc[:700],
    }


def groq_refine(items):
    """Optional Groq pass (openai/gpt-oss-120b) to drop false positives and refine 1-line notes."""
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key or not items:
        return items
    compact = [
        {
            "id": x["id"],
            "title": x["title"],
            "institution": x["institution"],
            "department": x["department"],
            "category": x["category"],
            "note": x["note"],
            "snippet": x.get("_desc_snippet", "")[:450],
        }
        for x in items
    ]
    prompt = (
        "You are filtering academic research job postings for an international medical graduate (MD) "
        "applying to US/Canada/UK research positions in Plastic Surgery (priority), Surgical AI, or General/Academic Surgery.\n"
        "For each item, decide:\n"
        "- keep: true ONLY if it is a genuine research position (research fellow, postdoc, research associate/assistant, clinical research coordinator/scholar) "
        "in plastic/reconstructive surgery, surgery department, or surgical AI. Set keep=false for attending surgeon roles, pure non-surgical internal medicine/endocrinology/cardiology/basic-science unrelated to surgery.\n"
        "- category: 'plastic' | 'ai' | 'general'\n"
        "- note: concise <=70 char factual note ONLY from the snippet (e.g. visa/MD eligibility, lab focus, hybrid). Leave empty string if nothing noteworthy is stated. Never invent.\n"
        "Return ONLY a JSON array of objects with keys id, keep (bool), category, and note.\n\n"
        + json.dumps(compact)
    )
    payload = {
        "model": "openai/gpt-oss-120b",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 2000,
    }
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=35) as r:
            d = json.loads(r.read().decode())
            txt = d["choices"][0]["message"]["content"]
            m = re.search(r"\[[\s\S]*\]", txt)
            if not m:
                return items
            decisions = {row["id"]: row for row in json.loads(m.group(0)) if isinstance(row, dict) and "id" in row}
            out = []
            for x in items:
                dec = decisions.get(x["id"])
                if dec is None:
                    out.append(x)
                    continue
                if not dec.get("keep", True):
                    continue
                # categories come from strict deterministic rules; Groq only filters and writes notes
                if isinstance(dec.get("note"), str) and dec["note"].strip():
                    x["note"] = dec["note"].strip()[:80]
                out.append(x)
            return out
    except Exception as e:
        print(f"Groq refine skipped: {e}", file=sys.stderr)
        return items


def dedupe_and_sort(items):
    seen_urls = set()
    seen_keys = set()
    out = []
    for x in items:
        u = x["url"].rstrip("/").lower()
        k = (
            re.sub(r"\W+", "", x["institution"].lower())[:25],
            re.sub(r"\W+", "", x["title"].lower()).replace("clevelandclinic", "")[:48],
        )
        if u in seen_urls or k in seen_keys:
            continue
        seen_urls.add(u)
        seen_keys.add(k)
        x.pop("_desc_snippet", None)
        out.append(x)

    cat_rank = {"plastic": 0, "ai": 1, "general": 2}
    country_rank = {"US": 0, "CA": 1, "UK": 2}
    out.sort(
        key=lambda x: (
            cat_rank.get(x["category"], 9),
            country_rank.get(x["country"], 9),
            -(int(x["posted_date"].replace("-", "")) if re.match(r"^\d{4}-\d{2}-\d{2}$", x.get("posted_date", "")) else 0),
        )
    )
    return out[:48]


DEPT_TITLES = [
    (r"hansenlab", "UCSF Plastic Surgery Research Fellowship (Hansen Lab)"),
    (r"surgeryailab\.mayoclinic", "Research Fellow - Mayo Clinic Surgery AI Lab"),
    (r"surgery\.ucsd\.edu", "UC San Diego Plastic Surgery Research Fellowship"),
    (r"medicine\.utah\.edu", "Research Fellowship in Plastic Surgery - University of Utah"),
    (r"rushu\.rush\.edu", "Rush Plastic Surgery Research Fellowship"),
    (r"student-research-fellowships", "UVA Plastic Surgery Research Fellowship"),
    (r"hand-center/Education-and-Research/research-fellow", "1-Year Clinical Research Assistant in Hand Surgery - University of Mississippi Medical Center"),
    (r"research\.massgeneralbrigham\.org", "Research Fellowship - Plastic Surgery Research Laboratory, Mass General Brigham"),
]


def _mdy(s):
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return dt.datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    return None


def verify_official(c, today):
    """Verify an official-source candidate and build the output record, or return None."""
    title = c["title"]
    text = c.get("_text", "")
    deadline = ""
    posted = c.get("posted_date", "")
    desc = text

    if c.get("board") or c.get("dept_page"):
        ok, dl, why = official.evaluate_official_openness(c, today)
        if not ok:
            return None
        deadline = dl
        if c.get("dept_page"):
            for pat, t in DEPT_TITLES:
                if re.search(pat, c["url"], re.I):
                    title = t
                    break
        if not re.search(r"research|fellow|postdoc", title, re.I):
            return None
    else:
        if EXCLUDE_TITLE_RE.search(title):
            return None
        if not (RESEARCH_TITLE_RE.search(title) or re.search(r"research\s+technician|data\s+scien", title, re.I)):
            return None
        st, final, body = official.http(c["url"])
        if st != 200 or not body:
            return None
        if CLOSED_RE.search(body):
            return None
        words = [w.lower() for w in re.findall(r"[A-Za-z]{4,}", title)]
        low = body.lower()
        if words and sum(1 for w in words[:5] if w in low) < max(1, min(2, len(words))):
            return None
        desc = official.page_text(body)
        if not posted:
            m = re.search(r"Posting Open Date\s*\|\s*(\d{1,2}/\d{1,2}/\d{4})", desc)
            if m and _mdy(m.group(1)):
                posted = _mdy(m.group(1)).isoformat()
        if not posted:
            m = re.search(r'"datePosted"\s*:\s*"(\d{4}-\d{2}-\d{2})', body)
            if m:
                posted = m.group(1)
        if not posted and "taleo" in c["url"]:
            m = re.search(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},\s+20\d{2}", desc)
            if m:
                try:
                    posted = dt.datetime.strptime(m.group(0), "%b %d, %Y").date().isoformat()
                except ValueError:
                    posted = ""
        m = re.search(r"Application Deadline\s*\|\s*(\d{1,2}/\d{1,2}/\d{4})", desc)
        if m and _mdy(m.group(1)):
            deadline = _mdy(m.group(1)).isoformat()
        pdate = parse_iso_date(posted)
        dl_date = parse_iso_date(deadline)
        if dl_date and dl_date < today:
            return None
        if not dl_date:
            if not pdate or not (-2 <= (today - pdate).days <= MAX_AGE_DAYS):
                return None
        dm = re.search(r"Department\s*\|\s*([^|]+?)\s*\|", desc)
        if dm and not c.get("department"):
            c["department"] = "Department: " + dm.group(1).strip()[:70]

    dept = c.get("department", "")
    plain = desc.replace("|", " ")
    board_text = f"{title} {plain[:2500]}"
    plastic_hint = bool(c.get("_plastic_page")) or bool(PLASTIC_RE.search(dept))
    if c.get("board"):
        plastic_hint = bool(re.search(r"plastic\s+surg|plastic\s+and\s+reconstructive|plastic\s*&\s*reconstructive|plastic\s+reconstruct", board_text, re.I)) or bool(re.search(r"plastic", title, re.I))
        if "aceps" in c.get("source", "").lower() and re.search(r"research\s+fellow", title, re.I):
            plastic_hint = True
    cat = classify_category(title, plain[:3000], dept, plastic_hint=plastic_hint)
    if not cat:
        return None
    if c.get("portal") and not (re.search(r"surg", f"{title} {dept}", re.I) or PLASTIC_RE.search(f"{title} {dept}")):
        return None

    note = official.eligibility_note(plain) if (c.get("board") or c.get("dept_page")) else ""
    if c.get("board") and not posted:
        start = official.start_date_from_text(plain, c.get("_avail", ""))
        if start:
            note = (("Starts " + start.isoformat() + ". ") + note).strip()
    auto_note, dept2, dl2 = extract_note_and_meta(plain, title)
    if not note:
        note = auto_note
    if not dept:
        dept = dept2
    location = c.get("location", "") or "United States"
    is_assist = bool(re.search(r"assistant|technician|coordinator", title, re.I))
    return {
        "id": c["id"],
        "title": title[:140],
        "institution": (c.get("institution") or "")[:90],
        "department": dept[:80],
        "location": location[:70],
        "country": "US",
        "posted_date": posted or "",
        "deadline": deadline,
        "type": classify_type(title) if not (c.get("dept_page") and not is_assist) else "Research Fellow / Postdoc",
        "category": cat,
        "source": c["source"],
        "url": c["url"],
        "note": note,
        "official": True,
        "_desc_snippet": plain[:700],
    }


def main():
    now = now_tehran()
    today = now.date()
    print(f"Running opportunity hunter for {today.isoformat()} (Tehran)...")

    print("Official sources (society boards, department pages, institutional job portals)...")
    off_cands, off_stats = official.discover_official(today)
    official_verified = []
    seen_off = set()
    for c in off_cands:
        key = c["url"].rstrip("/").lower()
        if key in seen_off:
            continue
        seen_off.add(key)
        v = verify_official(c, today)
        if v:
            official_verified.append(v)
            print(f"  [OK:{v['category']}] {v['posted_date'] or '-'} dl={v['deadline'] or '-'} | {v['title']} @ {v['institution']} | {v['source']}")

    li_cands, li_ok = fetch_linkedin(today)
    print(f"Discovered {len(li_cands)} LinkedIn candidates ({li_ok}/{len(LINKEDIN_QUERIES)} queries)")

    PRE_SURG_RE = re.compile(
        r"plastic|reconstruct|microsurg|craniofacial|burn|wound|maxillofacial|"
        r"surg|orthop|neurosurg|otolaryng|urolog|transplant|trauma|bioengineer|"
        r"regenerative|artificial\s+intelligence|machine\s+learning|computer\s+vision|robotic|multimodal",
        re.I,
    )
    all_cands = []
    seen_pre = set()
    for c in li_cands:
        t = c["title"]
        blob = f"{t} {c.get('institution', '')}"
        if EXCLUDE_TITLE_RE.search(t) or not RESEARCH_TITLE_RE.search(t):
            continue
        if not PRE_SURG_RE.search(blob):
            continue
        pdate = parse_iso_date(c.get("posted_date", ""))
        if pdate and (today - pdate).days > MAX_AGE_DAYS:
            continue
        key = c["url"].rstrip("/").lower()
        if key in seen_pre:
            continue
        seen_pre.add(key)
        prio = 0 if PLASTIC_RE.search(blob) else (1 if AI_SURG_RE.search(blob) else 2)
        c["_prio"] = prio
        all_cands.append(c)

    all_cands.sort(key=lambda x: (x["_prio"], -(int(x["posted_date"].replace("-", "")) if re.match(r"^\d{4}-\d{2}-\d{2}$", x.get("posted_date", "")) else 0)))
    print(f"Pre-filtered to {len(all_cands)} surgical/plastic/AI research candidates; verifying live pages...")
    verified = list(official_verified)
    for c in all_cands[:32]:
        v = verify_and_enrich(c, today)
        if v:
            verified.append(v)
            print(f"  [OK:{v['category']}/{v['country']}] {v['posted_date']} | {v['title']} @ {v['institution']}")

    refined = groq_refine(verified)
    # Carry forward still-fresh verified items from previous run (guards against transient LinkedIn 429s)
    prev_valid = []
    if os.path.exists(OPPS_FILE):
        try:
            prev_data = json.load(open(OPPS_FILE, encoding="utf-8"))
            for x in prev_data.get("opportunities", []):
                if not x.get("category") or x.get("country") not in ("US", "CA", "UK"):
                    continue
                if x.get("institution", "").startswith("Université"):
                    continue
                if x.get("source") in ("Nature Careers", "Science Careers"):
                    continue
                if x.get("official"):
                    continue  # official sources are re-checked live every run
                pdate = parse_iso_date(x.get("posted_date", ""))
                dl = parse_iso_date(x.get("deadline", ""))
                if is_fresh(pdate, dl, today):
                    x["source"] = x.get("source") or "LinkedIn"
                    prev_valid.append(x)
        except Exception:
            pass
    final = dedupe_and_sort(refined + prev_valid)

    counts = {
        "total": len(final),
        "plastic": sum(1 for x in final if x["category"] == "plastic"),
        "ai": sum(1 for x in final if x["category"] == "ai"),
        "general": sum(1 for x in final if x["category"] == "general"),
    }

    payload = {
        "updated": now.isoformat(timespec="minutes"),
        "updated_date": today.isoformat(),
        "sources_ok": {"linkedin_queries": li_ok, **off_stats},
        "counts": counts,
        "opportunities": final,
    }

    with open(OPPS_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    # Track seen IDs for new-opportunity detection
    seen_old = set()
    if os.path.exists(SEEN_FILE):
        try:
            seen_old = set(json.load(open(SEEN_FILE, encoding="utf-8")))
        except Exception:
            seen_old = set()
    new_ids = [x["id"] for x in final if x["id"] not in seen_old]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen_old | {x["id"] for x in final})[-500:], f, indent=2)

    print(f"Saved {len(final)} verified opportunities ({counts}); {len(new_ids)} newly discovered.")


if __name__ == "__main__":
    main()
