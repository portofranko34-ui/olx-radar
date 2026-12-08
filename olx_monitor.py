#!/usr/bin/env python3
"""
OLX Ukraine antique-book monitor.
Uses ordinary public search pages; does not bypass CAPTCHA, login, or access controls.
Check OLX terms and local rules before use. Keep polling intervals conservative.
"""
import os
import re
import time
import json
import sqlite3
import logging
import argparse
from urllib.parse import quote
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

OLX_BASE = "https://www.olx.ua"
KEYWORDS = [
    "антикварна книга",
    "антикварные книги",
    "старовинна книга",
    "стара книга",
    "рідкісна книга",
    "редкая книга",
    "стародрук",
    "букіністична книга",
    "прижиттєве видання",
    "перше видання книга",
    "книги 19 століття",
    "книги 19 века",
    "дореволюційні книги",
    "дореволюционные книги",
    "старі енциклопедії",
    "старинные энциклопедии",
    "книга з автографом",
    "книга с автографом",
]
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "900"))  # 15 minutes
DB_PATH = os.getenv("DB_PATH", "olx_seen.sqlite3")
TIMEOUT = 25

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
)

def get_config():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise SystemExit(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID environment variables. "
            "See README.txt."
        )
    return token, chat_id

def telegram_send(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": chat_id, "text": text, "disable_web_page_preview": False},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")

def discover_chat_id(token):
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    response = requests.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    updates = response.json().get("result", [])
    chats = {}
    for update in updates:
        msg = update.get("message") or update.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            chats[str(chat["id"])] = chat.get("title") or chat.get("username") or chat.get("first_name") or "chat"
    return chats

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen (
            url TEXT PRIMARY KEY,
            title TEXT,
            first_seen TEXT
        )
    """)
    conn.commit()
    return conn

def clean_text(value):
    return re.sub(r"\s+", " ", value or "").strip()

def parse_cards(html, search_url):
    soup = BeautifulSoup(html, "html.parser")
    results = []
    seen_urls = set()

    # OLX commonly places each advert in a card marked by data-testid="l-card".
    cards = soup.select('[data-testid="l-card"]')
    if not cards:
        # Fallback: locate public advert links in the returned page.
        cards = soup.select("a[href*='/d/']")

    for card in cards:
        link = card if card.name == "a" else card.select_one("a[href*='/d/']")
        if not link:
            continue
        href = link.get("href", "")
        if not href:
            continue
        if href.startswith("/"):
            href = OLX_BASE + href
        href = href.split("?")[0]
        if "/d/" not in href or href in seen_urls:
            continue
        seen_urls.add(href)

        title_el = card.select_one("h4, h6, [data-testid='ad-title']")
        title = clean_text(title_el.get_text(" ", strip=True) if title_el else link.get("title", ""))
        if not title:
            title = clean_text(link.get_text(" ", strip=True))
        price_el = card.select_one("[data-testid='ad-price'], p[data-testid='ad-price']")
        price = clean_text(price_el.get_text(" ", strip=True) if price_el else "")
        location_el = card.select_one("[data-testid='location-date']")
        location = clean_text(location_el.get_text(" ", strip=True) if location_el else "")
        if not title:
            title = "Оголошення OLX"
        results.append({
            "url": href,
            "title": title[:250],
            "price": price[:100],
            "location": location[:150],
            "search_url": search_url,
        })
    return results

def search_url(keyword):
    # OLX public search URL; the keyword is URL-encoded.
    return f"{OLX_BASE}/uk/list/q-{quote(keyword, safe='')}/"

def fetch_search(session, url):
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; AntiqueBookMonitor/1.0; +personal-use)",
        "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.7",
    }
    response = session.get(url, headers=headers, timeout=TIMEOUT)
    if response.status_code in (403, 429):
        logging.warning("OLX returned %s; pausing this search.", response.status_code)
        return []
    response.raise_for_status()
    if "captcha" in response.url.lower() or "captcha" in response.text[:5000].lower():
        logging.warning("Possible CAPTCHA/challenge detected; skipping without attempting to bypass.")
        return []
    return parse_cards(response.text, url)

def format_message(item, keyword):
    lines = [
        "📚 НОВЕ ОГОЛОШЕННЯ OLX",
        item["title"],
        f"Ціна: {item['price'] or 'не вказана'}",
    ]
    if item["location"]:
        lines.append(f"Місце / дата: {item['location']}")
    lines += [f"Пошуковий запит: {keyword}", item["url"]]
    return "\n".join(lines)

def run_once(token, chat_id, conn):
    session = requests.Session()
    total_new = 0
    # On first successful run, register currently visible adverts silently.
    # Notifications then start with adverts first seen in later cycles.
    is_baseline = conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    for keyword in KEYWORDS:
        url = search_url(keyword)
        try:
            items = fetch_search(session, url)
        except requests.RequestException as exc:
            logging.warning("Search failed for %r: %s", keyword, exc)
            continue

        for item in items:
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen(url, title, first_seen) VALUES (?, ?, ?)",
                (item["url"], item["title"], datetime.now(timezone.utc).isoformat()),
            )
            if cur.rowcount and not is_baseline:
                try:
                    telegram_send(token, chat_id, format_message(item, keyword))
                    total_new += 1
                    logging.info("Sent: %s", item["title"])
                except requests.RequestException as exc:
                    logging.error("Telegram send failed: %s", exc)
                    # Keep it recorded to avoid repeated message storms.
        conn.commit()
        time.sleep(3)  # small pause between public search requests
    if is_baseline:
        telegram_send(token, chat_id, "ℹ️ Початковий список оголошень збережено без сповіщень. Тепер надсилатиму лише нові знайдені оголошення.")
        logging.info("Initial baseline saved; no notifications sent for existing adverts.")
    logging.info("Cycle complete. New adverts sent: %d", total_new)

def main():
    parser = argparse.ArgumentParser(description="Monitor OLX Ukraine for antique and rare books.")
    parser.add_argument("--get-chat-id", action="store_true", help="Show Telegram chat IDs received by your bot.")
    parser.add_argument("--once", action="store_true", help="Run one monitoring cycle and exit.")
    args = parser.parse_args()

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if args.get_chat_id:
        if not token:
            raise SystemExit("Set TELEGRAM_BOT_TOKEN first.")
        chats = discover_chat_id(token)
        print(json.dumps(chats, ensure_ascii=False, indent=2) if chats else
              "No chats found. Open your bot in Telegram, press Start, send a message, then run again.")
        return

    token, chat_id = get_config()
    conn = init_db()
    telegram_send(token, chat_id, "✅ Моніторинг OLX запущено. Шукаю антикварні та рідкісні книги.")
    if args.once:
        run_once(token, chat_id, conn)
        return

    logging.info("Monitoring started; polling interval: %s seconds", POLL_SECONDS)
    while True:
        run_once(token, chat_id, conn)
        time.sleep(max(POLL_SECONDS, 600))

if __name__ == "__main__":
    main()
