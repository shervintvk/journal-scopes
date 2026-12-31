#!/usr/bin/env python3
"""Research fellowship opportunity hunter for plastic surgery / surgery IMGs.
Checks free RSS/JSON sources and official fellowship pages, dedupes, saves opportunities.json,
and sends Telegram alerts for newly discovered items.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
OPPS_FILE = os.path.join(HERE, "opportunities.json")
SEEN_FILE = os.path.join(HERE, "seen_opps.json")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"}
SEP = "─────────────"
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

KEYWORDS_REQ = ("fellow", "fellowship", "postdoc", "postdoctoral", "research position", "research scholar", "grant", "internship")
KEYWORDS_FIELD = ("plastic", "reconstructive", "surgery", "surgical", "microsurgery", "craniofacial", "hand surgery", "burn", "img")

REDDIT_QUERIES = [
    ("r/IMGreddit", "https://old.reddit.com/r/IMGreddit/search.json?q=plastic+surgery+research+fellow&restrict_sr=1&sort=new&t=month&limit=10"),
    ("r/IMGreddit", "https://old.reddit.com/r/IMGreddit/search.json?q=surgery+research+fellowship+position&restrict_sr=1&sort=new&t=month&limit=10"),
    ("r/medicalschool", "https://old.reddit.com/r/medicalschool/search.json?q=plastic+surgery+research+fellowship&restrict_sr=1&sort=new&t=month&limit=10"),
    ("r/plasticsurgery", "https://old.reddit.com/r/plasticsurgery/search.json?q=research+fellowship&restrict_sr=1&sort=new&t=month&limit=10"),
]

RSS_QUERIES = [
    ("Bing News", "https://www.bing.com/news/search?q=" + urllib.parse.quote("plastic surgery research fellowship") + "&format=rss"),
    ("Bing News", "https://www.bing.com/news/search?q=" + urllib.parse.quote("postdoctoral research fellow plastic surgery") + "&format=rss"),
    ("Google News", "https://news.google.com/rss/search?q=" + urllib.parse.quote('"plastic surgery" ("research fellowship" OR "research fellow") when:14d') + "&hl=en-US&gl=US&ceid=US:en"),
]

OFFICIAL_PAGES = [
    ("PSF Research Grants", "https://www.thepsf.org/research/grants-program"),
    ("PSRC (Plastic Surgery Research Council)", "https://www.ps-rc.org/"),
    ("Harvard / BWH Plastic Surgery Research", "https://www.brighamandwomens.org/surgery/plastic-surgery/research"),
    ("NYU Plastic Surgery Research", "https://med.nyu.edu/departments-institutes/plastic-surgery/research"),
]


def fa(v):
    return str(v).translate(FA_DIGITS)


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "ignore")


def is_relevant(text):
    low = text.lower()
    return any(k in low for k in KEYWORDS_REQ) and any(k in low for k in KEYWORDS_FIELD)


def fetch_reddit():
    items, ok = [], 0
    for sub, url in REDDIT_QUERIES:
        try:
            data = json.loads(fetch(url))
            ok += 1
            for child in data.get("data", {}).get("children", []):
                d = child.get("data", {})
                title = (d.get("title") or "").strip()
                selftext = (d.get("selftext") or "")[:300]
                if not title or not is_relevant(title + " " + selftext):
                    continue
                created = dt.datetime.fromtimestamp(d.get("created_utc", 0), tz=dt.timezone.utc).strftime("%Y-%m-%d")
                link = "https://www.reddit.com" + d.get("permalink", "")
                items.append({"id": "rd_" + str(d.get("id")), "title": title, "source": sub, "url": link, "date": created})
        except Exception as e:
            print("reddit fail", sub, type(e).__name__, str(e)[:80])
    return items, ok


def fetch_rss():
    items, ok = [], 0
    for src, url in RSS_QUERIES:
        try:
            root = ET.fromstring(fetch(url))
            ok += 1
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()[:16]
                if not title or not link or not is_relevant(title):
                    continue
                items.append({"id": "rss_" + re.sub(r"\W+", "", title.lower())[:60], "title": title, "source": src, "url": link, "date": pub})
        except Exception as e:
            print("rss fail", src, type(e).__name__, str(e)[:80])
    return items, ok


def check_official():
    working = []
    for name, url in OFFICIAL_PAGES:
        try:
            body = fetch(url)
            if len(body) > 500:
                working.append({"name": name, "url": url, "status": "ok"})
        except Exception as e:
            print("official fail", name, type(e).__name__)
    return working


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram secrets not set; skipping send")
        return False
    payload = json.dumps({"chat_id": chat, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read()).get("ok", False)


def main():
    dry = "--dry-run" in sys.argv
    seen = set(json.load(open(SEEN_FILE))) if os.path.exists(SEEN_FILE) else set()
    rd_items, rd_ok = fetch_reddit()
    rss_items, rss_ok = fetch_rss()
    official = check_official()
    all_items = []
    dedup = set()
    for it in rd_items + rss_items:
        if it["id"] not in dedup:
            dedup.add(it["id"])
            all_items.append(it)
    all_items.sort(key=lambda x: x.get("date", ""), reverse=True)
    fresh = [x for x in all_items if x["id"] not in seen][:10]
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    out = {
        "updated": today,
        "sources_ok": {"reddit": rd_ok, "rss": rss_ok, "official": len(official)},
        "opportunities": all_items[:25],
        "official_portals": official,
    }
    print(f"Found total={len(all_items)} fresh={len(fresh)} rd_ok={rd_ok} rss_ok={rss_ok} official={len(official)}")
    for x in all_items[:8]:
        print(" ", x["source"], "|", x["date"], "|", x["title"][:90])
    if not dry:
        open(OPPS_FILE, "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        if fresh and os.environ.get("TELEGRAM_BOT_TOKEN"):
            lines = [f"<b>🎯 فرصت‌های جدید ریسرچ فلوشیپ</b>\n<i>{fa(len(fresh))} مورد جدید</i>\n{SEP}"]
            for i, x in enumerate(fresh, 1):
                lines.append(f"\u200f<b>{fa(i)}.</b> <b><a href=\"{html.escape(x['url'], quote=True)}\">\u200e{html.escape(x['title'][:150])}\u200e</a></b>\n<i>🌐 {html.escape(x['source'])}" + (f" · 📅 {html.escape(x['date'])}" if x.get("date") else "") + "</i>")
            lines.append(f"{SEP}\n<i>برای لیست کامل و پورتال‌های رسمی: /menu → 🎯 فرصت‌ها</i>")
            send_telegram("\n\n".join(lines))
        seen.update(x["id"] for x in fresh)
        open(SEEN_FILE, "w", encoding="utf-8").write(json.dumps(list(seen)[-2000:], ensure_ascii=False))


if __name__ == "__main__":
    main()
