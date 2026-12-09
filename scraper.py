#!/usr/bin/env python3
"""Watch chromehearts.com for new products.

Usage:
    python scraper.py                 # single check
    python scraper.py --loop 300      # check every 300 seconds
    DISCORD_WEBHOOK=https://... python scraper.py --loop 300

Text alerts (set TEXT_TO to your number, e.g. +15551234567):
    iMessage via the Messages app on this Mac (free):
        TEXT_TO=+1... python scraper.py --loop 300
    SMS via Twilio:
        TEXT_TO=+1... TWILIO_SID=AC... TWILIO_TOKEN=... TWILIO_FROM=+1... python scraper.py --loop 300
    Test it:
        TEXT_TO=+1... python scraper.py --test-text
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlencode, parse_qsl, urlunparse

import requests
from bs4 import BeautifulSoup

BASE = "https://www.chromehearts.com"
SITEMAP_INDEX = f"{BASE}/sitemap_index.xml"
STATE_FILE = Path(__file__).with_name("seen_products.json")
PAGE_SIZE = 500

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

session = requests.Session()
session.headers.update(HEADERS)


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def get(url):
    r = session.get(url, timeout=30)
    r.raise_for_status()
    return r.text


def with_params(url, **params):
    parts = urlparse(url)
    query = dict(parse_qsl(parts.query))
    query.update({k: str(v) for k, v in params.items()})
    return urlunparse(parts._replace(query=urlencode(query)))


def category_urls():
    """Category listing URLs from the sitemap (it only contains categories)."""
    urls = []
    index = BeautifulSoup(get(SITEMAP_INDEX), "xml")
    for sm in index.find_all("loc"):
        sitemap = BeautifulSoup(get(sm.text.strip()), "xml")
        urls += [loc.text.strip() for loc in sitemap.find_all("loc")]
    skip = ("Default-Start",)
    urls = [u for u in urls if urlparse(u).path not in ("", "/") and not u.endswith(skip)]
    return sorted(set(urls))


def parse_tiles(html, page_url):
    soup = BeautifulSoup(html, "html.parser")
    products = {}
    for tile in soup.select("[data-pid]"):
        pid = tile.get("data-pid", "").strip()
        if not pid or pid in products:
            continue
        # Skip nested data-pid elements (swatches, quickview buttons) inside a tile already seen
        if tile.find_parent(attrs={"data-pid": pid}):
            continue

        link = tile.select_one(".pdp-link a, a.link, .product-name a, a[href]")
        name_el = tile.select_one(".product-name, .pdp-link, .tile-body .link, [itemprop=name]")
        name = name_el.get_text(" ", strip=True) if name_el else ""
        if not name and link:
            name = link.get_text(" ", strip=True)
        name = re.sub(r"\s*(\$[\d,.]+.*|OUT OF STOCK.*)$", "", name, flags=re.I).strip()
        if not name:
            img = tile.select_one("img[alt]")
            name = img["alt"].strip() if img else ""

        price = ""
        price_el = tile.select_one(".price .sales .value, .price .value, [itemprop=price]")
        if price_el:
            price = price_el.get("content") or price_el.get_text(" ", strip=True)
        if not price:
            m = re.search(r"\$\s?[\d,]+(?:\.\d{2})?", tile.get_text(" ", strip=True))
            price = m.group(0) if m else ""

        img = tile.select_one("img")
        image = ""
        if img:
            image = img.get("data-src") or img.get("src") or ""

        products[pid] = {
            "pid": pid,
            "name": name,
            "price": price,
            "url": urljoin(BASE, link["href"]) if link and link.get("href") else "",
            "image": urljoin(BASE, image) if image else "",
            "category": page_url,
        }

    more = soup.select_one(".show-more button[data-url], button.more[data-url]")
    next_url = urljoin(BASE, more["data-url"]) if more else None
    return products, next_url


def scrape_all():
    all_products = {}
    for cat in category_urls():
        url = with_params(cat, start=0, sz=PAGE_SIZE)
        pages = 0
        while url and pages < 20:
            try:
                found, url = parse_tiles(get(url), cat)
            except requests.RequestException as e:
                log(f"  failed {cat}: {e}")
                break
            for pid, p in found.items():
                all_products.setdefault(pid, p)
            pages += 1
            time.sleep(1)
        log(f"  {cat} -> {sum(1 for p in all_products.values() if p['category'] == cat)} products")
    return all_products


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return None


def save_state(products):
    STATE_FILE.write_text(json.dumps(products, indent=2, sort_keys=True))


IMESSAGE_SCRIPT = """
on run argv
    tell application "Messages"
        set svc to 1st account whose service type = iMessage
        send (item 2 of argv) to participant (item 1 of argv) of svc
    end tell
end run
"""


def send_text(body):
    to = os.environ.get("TEXT_TO")
    if not to:
        return
    sid, token, from_ = (os.environ.get(k) for k in ("TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM"))
    try:
        if sid and token and from_:
            r = session.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=(sid, token),
                data={"From": from_, "To": to, "Body": body[:1500]},
                timeout=15,
            )
            r.raise_for_status()
        else:
            subprocess.run(["osascript", "-e", IMESSAGE_SCRIPT, to, body], check=True, capture_output=True, text=True)
        log(f"texted {to}")
    except (requests.RequestException, subprocess.CalledProcessError, OSError) as e:
        detail = getattr(e, "stderr", "") or getattr(getattr(e, "response", None), "text", "")
        log(f"text failed: {e} {detail}")


def send_push(body, click_url=None, image=None):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    headers = {"Title": "Chrome Hearts drop", "Tags": "rotating_light", "Priority": "high"}
    if click_url:
        headers["Click"] = click_url
    if image:
        headers["Attach"] = image
    try:
        session.post(f"https://ntfy.sh/{topic}", data=body.encode(), headers=headers, timeout=15).raise_for_status()
        log("push sent")
    except requests.RequestException as e:
        log(f"push failed: {e}")


def send_alert(body, click_url=None, image=None):
    send_text(body)
    send_push(body, click_url, image)


def text_message(new):
    lines = [f"Chrome Hearts: {len(new)} new product{'s' if len(new) != 1 else ''}"]
    for p in new[:5]:
        lines.append(f"\n{p['name'] or p['pid']} {p['price']}\n{p['url'] or p['category']}")
    if len(new) > 5:
        lines.append(f"\n+{len(new) - 5} more")
    return "\n".join(lines)


def notify(new):
    for p in new:
        log(f"NEW: {p['name']} | {p['price']} | {p['url'] or p['category']}")

    first = new[0]
    send_alert(text_message(new), first["url"] or first["category"], first["image"])

    webhook = os.environ.get("DISCORD_WEBHOOK")
    if not webhook:
        return
    for p in new:
        embed = {
            "title": p["name"] or p["pid"],
            "url": p["url"] or p["category"],
            "description": f"{p['price']}\nPID: {p['pid']}",
        }
        if p["image"]:
            embed["thumbnail"] = {"url": p["image"]}
        try:
            session.post(webhook, json={"content": "New Chrome Hearts product", "embeds": [embed]}, timeout=15)
            time.sleep(0.5)
        except requests.RequestException as e:
            log(f"webhook failed: {e}")


def check():
    log("Checking...")
    current = scrape_all()
    if not current:
        log("Scraped 0 products; the site may be blocking requests. Keeping previous state.")
        return

    seen = load_state()
    if seen is None:
        save_state(current)
        log(f"First run: saved baseline of {len(current)} products. New ones will be reported next time.")
        return

    new = [p for pid, p in current.items() if pid not in seen]
    if new:
        notify(new)
    else:
        log(f"No new products ({len(current)} live).")

    seen.update(current)
    save_state(seen)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="seconds between checks (0 = run once)")
    ap.add_argument("--test-text", action="store_true", help="send a test alert and exit")
    args = ap.parse_args()

    if args.test_text:
        if not (os.environ.get("TEXT_TO") or os.environ.get("NTFY_TOPIC")):
            sys.exit("Set TEXT_TO or NTFY_TOPIC first")
        send_alert("Chrome Hearts watcher test: alerts are working.", BASE)
        return

    if not args.loop:
        check()
        return
    while True:
        try:
            check()
        except Exception as e:
            log(f"error: {e}")
        time.sleep(args.loop)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
