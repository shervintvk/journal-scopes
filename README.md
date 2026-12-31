# journal-scopes

Aims & Scope texts of 14 major surgery and plastic surgery journals, used by the Telegram bot @Plastic_newsbot.

- `scopes.json` — per journal: name, official page URL, scope text, fetched/last checked dates (UTC), sha256 of the normalized text, status.
- `scrape_scopes.py` — fetches each page, extracts the scope text, compares hashes, updates `scopes.json`, and sends a Telegram alert (Persian) if a scope changed. Failed fetches keep the old text; a journal that fails 3 monitored runs in a row is reported once.
- `.github/workflows/scopes.yml` — runs weekly on Mondays 05:30 UTC and on demand.

Journals whose publishers block automated requests (JAMA Surgery, Surgery, The Journal of Hand Surgery) hold a text captured once from their official page; the weekly job still tries them and will update them automatically if they become reachable.

Raw data for the bot: https://raw.githubusercontent.com/shervintvk/journal-scopes/main/scopes.json
