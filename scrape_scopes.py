#!/usr/bin/env python3
"""Weekly Aims & Scope checker for shervintvk/journal-scopes.

Fetches each journal's official Aims & Scope (or "About the journal") page,
extracts the scope text, compares a sha256 of the normalized text with the
stored one, updates scopes.json, and sends Telegram alerts (in Persian) when a
scope changes or when a journal has failed to be fetched 3 runs in a row.
A failed fetch never overwrites the stored text and never triggers a change alert.
"""
import datetime as dt
import difflib
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as cffi_requests
except Exception:  # pragma: no cover
    cffi_requests = None

SEP = "─────────────"
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
FA_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
FA_DAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]


def fa(v):
    return str(v).translate(FA_DIGITS)


def jalali(gy, gm, gd):
    g_days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    j_days = [31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29]
    y = gy - 1600
    n = 365 * y + (y + 3) // 4 - (y + 99) // 100 + (y + 399) // 400
    n += sum(g_days[:gm - 1])
    if gm > 2 and ((gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0):
        n += 1
    n += gd - 1 - 79
    jy = 979 + 33 * (n // 12053)
    n %= 12053
    jy += 4 * (n // 1461)
    n %= 1461
    if n >= 366:
        jy += (n - 1) // 365
        n = (n - 1) % 365
    jm = 1
    for length in j_days:
        if n < length:
            break
        n -= length
        jm += 1
    if jm == 13:
        return jy, 12, 30
    return jy, jm, n + 1


def persian_date(d, weekday=False):
    jy, jm, jd = jalali(d.year, d.month, d.day)
    text = f"{fa(jd)} {FA_MONTHS[jm - 1]} {fa(jy)}"
    return f"{FA_DAYS[d.weekday()]} {text}" if weekday else text


def visible_len(text):
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)).encode("utf-16-le")) // 2

HERE = os.path.dirname(os.path.abspath(__file__))
SCOPES = os.path.join(HERE, "scopes.json")
MAX_CHARS = 1500
FAIL_ALERT_AFTER = 3
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# Journals whose publisher blocks automated requests from GitHub runners.
# Their text was captured once from the official page (via a reader/search copy of it)
# and is kept as-is; the weekly job still tries to fetch them and updates the text
# automatically if the page ever becomes reachable.
JOURNALS = [
    # key, name, group, url, extractor, monitor
    ("annsurg", "Annals of Surgery", "s", "https://www.ovid.com/jnls/annalsofsurgery/pages/about-the-journal", "ovid", True),
    ("jamasurg", "JAMA Surgery", "s", "https://jamanetwork.com/journals/jamasurgery/pages/for-authors", "jama", False),
    ("jacs", "Journal of the American College of Surgeons (JACS)", "s", "https://www.ovid.com/jnls/journalacs/pages/about-the-journal", "ovid", True),
    ("bjs", "BJS", "s", "https://www.bjsacademy.com/page/bjs-journals/bjs", "bjs", True),
    ("surgery", "Surgery", "s", "https://www.sciencedirect.com/journal/surgery/about/aims-and-scope", "sd", False),
    ("surgendo", "Surgical Endoscopy", "s", "https://link.springer.com/journal/464/aims-and-scope", "springer", True),
    ("obes", "Obesity Surgery", "s", "https://link.springer.com/journal/11695/aims-and-scope", "springer", True),
    ("prs", "Plastic and Reconstructive Surgery (PRS)", "p", "https://www.ovid.com/jnls/plasreconsurg/pages/about-the-journal", "ovid", True),
    ("prsgo", "Plastic and Reconstructive Surgery - Global Open", "p", "https://www.ovid.com/jnls/prsgo/pages/about-the-journal", "ovid", True),
    ("asj", "Aesthetic Surgery Journal", "p", "https://www.theaestheticsociety.org/medical-professionals/publications/aesthetic-surgery-journal", "asj", True),
    ("jpras", "Journal of Plastic, Reconstructive & Aesthetic Surgery (JPRAS)", "p", "https://www.us.elsevierhealth.com/journal-of-plastic-reconstructive-aesthetic-surgery-1748-6815.html", "jpras", True),
    ("aps", "Annals of Plastic Surgery", "p", "https://www.ovid.com/jnls/annalsplasticsurgery/pages/about-the-journal", "ovid", True),
    ("jrm", "Journal of Reconstructive Microsurgery", "p", "https://lp.thieme.de/journals/journal-of-reconstructive-microsurgery/0743-684X", "jrm", True),
    ("jhs", "The Journal of Hand Surgery (American volume)", "p", "https://www.jhandsurg.org/content/aims", "jhs", False),
]
SOURCE_NOTE = {
    "ovid": "Official 'About the Journal' page on Ovid (Wolters Kluwer / LWW journal platform)",
    "springer": "Official 'Aims and scope' page on Springer Nature Link",
    "jrm": "Official journal page on Thieme (Aims & Scope section)",
    "asj": "Official journal page of The Aesthetic Society (ASJ publisher society)",
    "jpras": "Official Elsevier Health journal page (Aims and Scope)",
    "bjs": "Official BJS Foundation / BJS Academy journal page (BJS moved from Wiley to OUP; OUP blocks automated access)",
    "jama": "Official JAMA Network 'For Authors / About JAMA Surgery' page (blocks automated access)",
    "sd": "Official ScienceDirect 'Aims and scope' page (blocks automated access)",
    "jhs": "Official journal 'Aims and Scope' page (blocks automated access)",
}


def today():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def fetch(url):
    last = None
    for attempt in range(2):
        for mode in ("cffi", "urllib"):
            try:
                if mode == "cffi":
                    if cffi_requests is None:
                        continue
                    r = cffi_requests.get(url, impersonate="chrome", timeout=60)
                    status, body = r.status_code, r.text
                else:
                    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9"})
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        status, body = resp.status, resp.read().decode("utf-8", "ignore")
                if status != 200:
                    last = f"HTTP {status}"
                    continue
                low = body[:20000].lower()
                if "just a moment" in low or "client challenge" in low or "are you a robot" in low or "confirm you are a human" in low:
                    last = "bot challenge page"
                    continue
                return body
            except Exception as e:
                last = f"{type(e).__name__}: {str(e)[:100]}"
        time.sleep(3)
    raise RuntimeError(last or "fetch failed")


def clean_lines(el):
    for x in el(["script", "style", "noscript"]):
        x.decompose()
    out = []
    for raw in el.get_text("\n").split("\n"):
        l = html.unescape(raw).replace("\xa0", " ").replace("\u200b", "")
        l = re.sub(r"\s+", " ", l).strip()
        if not l or re.search(r" - Opens in a new tab$", l) or l == "[object Object]":
            continue
        out.append(l)
    return out


def join_inline(lines):
    text = ""
    for l in lines:
        if not text:
            text = l
        elif re.match(r"^[,.;:!?)\u2019']", l) or text.endswith("("):
            text += l
        elif len(text) == 1 and text.isupper() and l[:1].islower():
            text += l  # drop cap, e.g. "A" + "nnals"
        else:
            text += " " + l
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    return text.strip()


def paragraphs(container, seg):
    """Join inline fragments but keep <p> boundaries as new lines."""
    ps = [join_inline(clean_lines(p)) for p in container.find_all("p")]
    ps = [p for p in ps if p]
    full = join_inline(seg)
    if len(ps) >= 2 and normalize(" ".join(ps)).startswith(normalize(full)[:60]):
        # keep only paragraphs that belong to the extracted segment
        kept, acc = [], ""
        for p in ps:
            if normalize(p)[:40] in normalize(full):
                kept.append(p)
        if kept:
            return "\n".join(kept)
    return full


def block_text(el):
    """Text of a container, keeping paragraph/list-item breaks."""
    for x in el(["script", "style", "noscript"]):
        x.decompose()
    blocks = el.find_all(["p", "li", "h2", "h3", "h4"])
    if not blocks:
        return join_inline(clean_lines(el))
    parts = []
    # text that sits directly in the container before the first <p>/<li> (e.g. after a <br>)
    lead = []
    for child in el.children:
        if getattr(child, "name", None) in ("p", "li", "ul", "ol", "h2", "h3", "h4", "div"):
            break
        if getattr(child, "name", None) == "br":
            continue
        lead.append(child.get_text(" ") if hasattr(child, "get_text") else str(child))
    lead_t = join_inline([re.sub(r"\s+", " ", x).strip() for x in lead if x.strip()])
    if lead_t:
        parts.append(lead_t)
    for b in blocks:
        if b.find(["p", "li"]):
            continue
        t = join_inline(clean_lines(b))
        if t and not re.search(r" - Opens in a new tab$", t):
            parts.append(("\u2022 " + t) if b.name == "li" else t)
    return "\n".join(parts).strip()


def between(lines, start_pred, end_preds, include_start=False):
    s = next((i for i, l in enumerate(lines) if start_pred(l)), None)
    if s is None:
        raise ValueError("start marker not found")
    e = len(lines)
    for j in range(s + 1, len(lines)):
        if any(p(lines[j]) for p in end_preds):
            e = j
            break
    return lines[s if include_start else s + 1 : e]


def extract(kind, body):
    soup = BeautifulSoup(body, "lxml")
    if kind == "springer":
        el = soup.select_one("#aimsAndScope") or soup.select_one(".placeholder-aimsAndScope_content")
        if el is None:
            raise ValueError("aimsAndScope block not found")
        return block_text(el)
    if kind == "ovid":
        cands = []
        for sec in soup.select("section.omni-component"):
            h = sec.find(["h1", "h2", "h3"])
            if h is not None and h.get_text(strip=True) == "About the Journal":
                cands += sec.select("div.component.rich-text")
        if not cands:
            cands = [d for d in soup.select("div.component.rich-text") if "About the Journal" in d.get_text()]
        if not cands:
            raise ValueError("About the Journal block not found")
        lines = clean_lines(cands[0])
        if "About the Journal" in lines:
            lines = lines[lines.index("About the Journal") + 1 :]
        seg = between(["About the Journal"] + lines, lambda l: l == "About the Journal",
                      [lambda l: l.startswith("Publication & Editorial Staff"), lambda l: l.startswith("Publication &"),
                       lambda l: l == "Advertisement", lambda l: l.startswith("Editorial Board"), lambda l: l.startswith("Affiliated Societies")])
        # drop in-page navigation labels
        seg = [l for l in seg if l not in ("Open Access Publication", "Open Access Copyright and License Information", "Abstracting, Indexing, & Digital Archiving")]
        if seg and seg[0].startswith("Aims and Scope Statement for"):
            seg = seg[2:] if len(seg) > 1 and not seg[1].startswith("Plastic and Reconstructive Surgery—") and len(seg[1]) < 80 else seg[1:]
        # cut PRS Global Open before the generic open-access explanation / fees
        for j, l in enumerate(seg):
            if l.startswith("shares the distinctive features of open access"):
                seg = seg[:j]
                if seg and seg[-1].endswith("is an open access journal."):
                    seg = seg[:-1]
                break
        # paragraphs: lines ending a sentence followed by a line starting uppercase -> keep as paragraph
        if seg and seg[0] in ("Aims & Scope", "Aims and Scope"):
            seg = seg[1:]
        txt = paragraphs(cands[0], seg)
        txt = re.split(r"\s*Please see our Guide for Authors", txt)[0].strip()
        return txt
    if kind == "jrm":
        lines = clean_lines(soup)
        seg = between(lines, lambda l: l == "Aims & Scope", [lambda l: l.startswith("requires the authors"), lambda l: l == "Indexed In"])
        # rebuild with subject areas list
        if seg and seg[-1] == "JRM":
            seg = seg[:-1]
        out, in_subjects = [], False
        buf = []
        for l in seg:
            if l == "Subject Areas":
                out.append(join_inline(buf)); buf = []
                in_subjects = True
                continue
            if in_subjects:
                out.append("\u2022 " + l)
            else:
                buf.append(l)
        if buf:
            out.append(join_inline(buf))
        return "\n".join(x for x in out if x)
    if kind == "asj":
        lines = clean_lines(soup)
        seg = between(lines, lambda l: l.startswith("Recognized as the leading journal in aesthetic surgery"),
                      [lambda l: l == "Read the Latest Research", lambda l: l.startswith("Publish in the Aesthetic")], include_start=True)
        # bullets: lines after the "including:" line up to "is available in print"
        out, bullets = [], []
        mode = "intro"
        intro = []
        for l in seg:
            if mode == "intro":
                intro.append(l)
                if l.endswith("including:"):
                    mode = "bullets"
                continue
            if mode == "bullets":
                if l == "ASJ" or l.startswith("is available in print"):
                    mode = "tail"
                    out_tail = [l]
                    continue
                bullets.append(l)
                continue
            out_tail.append(l)
        res = [join_inline(intro)] + ["• " + b for b in bullets]
        if mode == "tail":
            res.append(join_inline(out_tail))
        return "\n".join(res)
    if kind == "bjs":
        lines = clean_lines(soup)
        seg = between(lines, lambda l: l.startswith("Established in 1913"), [lambda l: l == "Explore BJS"], include_start=True)
        return join_inline(seg)
    if kind == "jpras":
        el = soup.select_one("div.product.attribute.description div.value") or soup.select_one("#valueContainer")
        if el is None:
            raise ValueError("description block not found")
        t = block_text(el)
        t = re.sub(r"^Aims and Scope:\s*", "", t)
        return t
    raise ValueError("no extractor for blocked page: " + kind)


def normalize(text):
    t = html.unescape(text or "").replace("\xa0", " ")
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t


def sha(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def trim(text, n=MAX_CHARS):
    text = text.strip()
    if len(text) <= n:
        return text
    cut = text[:n]
    k = max(cut.rfind(". "), cut.rfind("\n"))
    if k > n * 0.5:
        cut = cut[: k + 1]
    return cut.rstrip() + " [\u2026]"


def diff_snippet(old, new, limit=350):
    ow, nw = old.split(), new.split()
    sm = difflib.SequenceMatcher(None, ow, nw, autojunk=False)
    removed, added = [], []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("delete", "replace"):
            removed.append(" ".join(ow[i1:i2]))
        if tag in ("insert", "replace"):
            added.append(" ".join(nw[j1:j2]))
    r = " / ".join(removed)[:limit]
    a = " / ".join(added)[:limit]
    return r, a


def esc(s):
    return html.escape(str(s or ""), quote=False)


def join_alerts(header, entries, footer, bullet=False):
    messages, current = [], header
    for entry in entries:
        if visible_len(current + "\n\n" + entry + "\n\n" + footer) > 3800 and current != header:
            messages.append(current)
            current = header + " <i>· ادامه</i>"
        current += "\n\n" + entry
    messages.append(current + "\n\n" + footer)
    return messages


def build_alerts(changes, fail_notes, d=None):
    msgs = []
    try:
        date_text = persian_date(dt.date.fromisoformat(d) if d else dt.date.today())
    except Exception:
        date_text = str(d or "")
    footer = f"{SEP}\n<i>📋 برای منو /menu رو بفرست</i>"

    def link(j):
        return f'🔗 <a href="{html.escape(str(j.get("url") or ""), quote=True)}">صفحه رسمی ژورنال</a>'

    if changes:
        header = f"<b>🎯 تغییر در Aims &amp; Scope ژورنال‌ها</b>\n<i>📅 {esc(date_text)} · {fa(len(changes))} ژورنال</i>"
        entries = []
        for n, (j, old, new) in enumerate(changes, 1):
            r, a = diff_snippet(old, new, limit=350)
            part = f"{SEP}\n<b>{fa(n)}. {esc(j['name'])}</b>\n{link(j)}"
            if r:
                part += f"\n\n<b>➖ قبل</b>\n<blockquote>{esc(r)}</blockquote>"
            if a:
                part += f"\n\n<b>➕ جدید</b>\n<blockquote>{esc(a)}</blockquote>"
            if not r and not a:
                part += "\n\n<i>تغییر در فاصله‌گذاری یا قالب متن.</i>"
            # Keep even a single oversized entry within Telegram's limit.
            if visible_len(part) > 3200:
                part = f"{SEP}\n<b>{fa(n)}. {esc(str(j['name'])[:120])}</b>\n{link(j)}"
                if r:
                    part += f"\n\n<b>➖ قبل</b>\n<blockquote>{esc(r[:1200])}</blockquote>"
                if a:
                    part += f"\n<b>➕ جدید</b>\n<blockquote>{esc(a[:1200])}</blockquote>"
            entries.append(part)
        change_footer = ("<i>برای دیدن متن کامل، از منوی اصلی ربات «🎯 Aims &amp; Scope» رو انتخاب کن.</i>\n" + footer)
        msgs.extend(join_alerts(header, entries, change_footer))
    if fail_notes:
        header = (f"<b>⚠️ بررسی هفتگی Aims &amp; Scope</b>\n<i>📅 {esc(date_text)} · {fa(len(fail_notes))} ژورنال</i>\n{SEP}\n"
                  f"این ژورنال‌ها {fa(FAIL_ALERT_AFTER)} بار پشت سر هم قابل دریافت نبودند. متن قبلی نگه داشته شد.")
        entries = [f"• <b>{esc(j['name'])}</b> · {link(j)}" for j in fail_notes]
        msgs.extend(join_alerts(header, entries, footer))
    return msgs


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram secrets not set; message not sent:\n" + text)
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            ok = json.loads(resp.read()).get("ok", False)
        print("Telegram message sent" if ok else "Telegram send failed")
        return ok
    except Exception as e:
        print("Telegram error:", type(e).__name__)
        return False


def main():
    dry = "--dry-run" in sys.argv
    state = {}
    if os.path.exists(SCOPES):
        state = json.load(open(SCOPES, encoding="utf-8"))
    journals = state.get("journals", {})
    d = today()
    changes, fail_notes, log = [], [], []

    for key, name, group, url, kind, monitor in JOURNALS:
        j = journals.get(key, {})
        j.update({"key": key, "name": name, "group": group, "url": url, "source_note": SOURCE_NOTE.get(kind, "")})
        j.setdefault("scope", "")
        j.setdefault("sha256", sha(j["scope"]) if j["scope"] else "")
        j.setdefault("fail_count", 0)
        j["monitored"] = monitor
        j["last_attempt"] = d
        try:
            body = fetch(url)
            text = trim(extract(kind, body))
            if len(normalize(text)) < 80:
                raise ValueError("extracted text too short")
            h = sha(text)
            if j["scope"] and j["sha256"] and h != j["sha256"]:
                changes.append((j, j["scope"], text))
                j["previous_scope"] = j["scope"]
                j["changed_date"] = d
            if not j["scope"] or h != j["sha256"]:
                j["scope"] = text
                j["sha256"] = h
                j["updated_date"] = d
            j.setdefault("fetched_date", d)
            j["last_checked"] = d
            j["fail_count"] = 0
            j["status"] = "ok"
            j.pop("last_error", None)
            log.append(f"OK    {key}: {len(text)} chars")
        except Exception as e:
            err = str(e)[:160]
            j["last_error"] = err
            if monitor:
                j["fail_count"] = int(j.get("fail_count", 0)) + 1
                j["status"] = "fetch_failed"
                if j["fail_count"] == FAIL_ALERT_AFTER:
                    fail_notes.append(j)
            else:
                j["status"] = "manual"
                j.setdefault("last_checked", j.get("fetched_date", d))
            log.append(f"FAIL  {key}: {err} (kept previous text)")
        journals[key] = j

    state["journals"] = {k[0]: journals[k[0]] for k in JOURNALS if k[0] in journals}
    state["last_run"] = d
    state["order"] = [k[0] for k in JOURNALS]
    print("\n".join(log))

    if not dry:
        with open(SCOPES, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")

    msgs = build_alerts(changes, fail_notes, d)
    for m in msgs:
        if dry:
            print("---- message ----\n" + m)
        else:
            send_telegram(m)
    print(f"changes={len(changes)} fail_notes={len(fail_notes)}")


if __name__ == "__main__":
    main()
