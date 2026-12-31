#!/usr/bin/env python3
"""Daily deadline reminder for conferences, ERAS and NRMP -> Telegram."""
import datetime as dt
import html
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEADLINES_FILE = os.path.join(HERE, "deadlines.json")
SENT_FILE = os.path.join(HERE, "sent_deadlines.json")
TRIGGERS = {30, 14, 7, 3, 1}
SEP = "─────────────"
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(v):
    return str(v).translate(FA_DIGITS)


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
    tehran_today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3, minutes=30)).date()
    data = json.load(open(DEADLINES_FILE, encoding="utf-8"))
    sent = set(json.load(open(SENT_FILE))) if os.path.exists(SENT_FILE) else set()
    due = []
    for d in data.get("deadlines", []):
        target = dt.date.fromisoformat(d["date"])
        days_left = (target - tehran_today).days
        key = f"{d['id']}:{days_left}"
        if days_left in TRIGGERS and key not in sent:
            due.append((days_left, d, key))
    print(f"today={tehran_today} due={len(due)}")
    if not due:
        return
    due.sort(key=lambda x: x[0])
    lines = [f"<b>⏰ یادآور ددلاین‌ها</b>\n<i>{fa(len(due))} ددلاین نزدیک</i>\n{SEP}"]
    for days_left, d, _ in due:
        badge = "🚨 فردا!" if days_left == 1 else f"⏳ {fa(days_left)} روز مانده"
        lines.append(
            f"<b>{badge} — {html.escape(d['name'])}</b>\n"
            f"<i>📅 {html.escape(d['date'])} · 📍 {html.escape(d.get('location', ''))}</i>\n"
            f"🔗 <a href=\"{html.escape(d['url'], quote=True)}\">صفحه رسمی</a>"
        )
    lines.append(f"{SEP}\n<i>برای لیست کامل: /menu → ⏰ ددلاین‌ها</i>")
    msg = "\n\n".join(lines)
    if dry:
        print(msg)
    else:
        if send_telegram(msg):
            sent.update(k for _, _, k in due)
            open(SENT_FILE, "w").write(json.dumps(sorted(sent)))


if __name__ == "__main__":
    main()
