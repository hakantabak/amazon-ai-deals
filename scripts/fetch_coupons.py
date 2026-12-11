"""
Coupon Discovery Orchestrator
=============================
Main script that runs all coupon scrapers, deduplicates results,
and sends discovered coupons to Nabstash via webhook.

This runs as a separate GitHub Actions step alongside the existing
Keepa deal sync. It does NOT modify fetch_deals.py.

Usage:
    python scripts/fetch_coupons.py

Environment variables:
    NABSTASH_WEBHOOK_SECRET  - Required for webhook delivery
    REDDIT_CLIENT_ID         - Required for Reddit scraping
    REDDIT_CLIENT_SECRET     - Required for Reddit scraping
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

# Add parent directory to path so imports work
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sources.base import BaseScraper, CouponDeal
from sources.dealnews import DealNewsScraper
from sources.slickdeals import SlickdealsScraper
from sources.reddit_deals import RedditDealsScraper

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

WEBHOOK_URL = "https://www.nabstash.com/api/keepa-webhook.php"
WEBHOOK_SECRET = os.environ.get("NABSTASH_WEBHOOK_SECRET")

DATA_DIR = "data"
DISCOVERED_FILE = os.path.join(DATA_DIR, "discovered_coupons.json")
SENT_FILE = os.path.join(DATA_DIR, "coupon_sent.json")
HEALTH_FILE = os.path.join(DATA_DIR, "source_health.json")

# Max coupons to send per run (avoid overwhelming the webhook)
MAX_COUPONS_PER_RUN = 30

# Minimum confidence score to send
MIN_CONFIDENCE = 35

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_json(path: str, default):
    """Load JSON file or return default."""
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        logging.warning(f"Error loading {path}: {e}")
    return default


def save_json(path: str, data):
    """Save data to JSON file."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def run_all_scrapers(data_dir: str = DATA_DIR) -> list[CouponDeal]:
    """
    Run all enabled scrapers and return combined results.
    Each scraper handles its own errors — a failing source
    doesn't stop the others.
    """
    all_coupons: list[CouponDeal] = []

    scrapers = [
        ("DealNews", DealNewsScraper),
        ("Slickdeals", SlickdealsScraper),
        ("Reddit", RedditDealsScraper),
    ]

    for name, scraper_class in scrapers:
        try:
            logging.info(f"--- Running {name} scraper ---")
            scraper = scraper_class(data_dir=data_dir)

            # Skip if source is unhealthy
            health = scraper.get_health()
            if health.is_in_cooldown():
                logging.warning(f"{name} is in cooldown until {health.cooldown_until}, skipping")
                continue

            coupons = scraper.scrape()
            logging.info(f"{name}: found {len(coupons)} coupon(s)")
            all_coupons.extend(coupons)

        except Exception as e:
            logging.error(f"{name} scraper failed: {e}", exc_info=True)
            continue

    return all_coupons


def filter_and_rank(
    coupons: list[CouponDeal],
    already_sent: set[str],
    min_confidence: int = MIN_CONFIDENCE,
) -> list[CouponDeal]:
    """
    Filter out already-sent coupons and low-confidence ones,
    then rank by confidence (highest first).
    """
    filtered = []
    for c in coupons:
        # Create a unique key for dedup against previously sent
        key = f"{c.coupon_code}:{c.asin or 'no-asin'}"
        if key in already_sent:
            # Zaten aynı ASIN ile gönderilmiş → atla
            continue
        # Daha önce ASIN'siz gönderildiyse ama şimdi ASIN bulunduysa → tekrar gönder (güncelleme)
        key_no_asin = f"{c.coupon_code}:no-asin"
        if not c.asin and key_no_asin in already_sent:
            logging.debug(f"Skipping already-sent coupon: {key}")
            continue

        if c.confidence < min_confidence:
            logging.debug(f"Skipping low-confidence coupon: {c.coupon_code} ({c.confidence})")
            continue

        filtered.append(c)

    # Sort by confidence (highest first)
    filtered.sort(key=lambda c: c.confidence, reverse=True)
    return filtered


def send_to_nabstash(coupons: list[CouponDeal]) -> bool:
    """
    Send discovered coupons to Nabstash via webhook.
    Uses the same webhook endpoint as fetch_deals.py but with
    a different payload structure (coupon_discoveries field).
    """
    if not WEBHOOK_SECRET:
        logging.warning("NABSTASH_WEBHOOK_SECRET not set — skipping webhook")
        return False

    if not coupons:
        logging.info("No coupons to send")
        return True

    # Build payload
    payload = {
        "coupon_discoveries": [c.to_dict() for c in coupons],
        "discovery_meta": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "total_found": len(coupons),
            "sources": list(set(c.source for c in coupons)),
            "avg_confidence": round(
                sum(c.confidence for c in coupons) / len(coupons), 1
            ),
        },
    }

    try:
        response = requests.post(
            f"{WEBHOOK_URL}?secret={WEBHOOK_SECRET}",
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Secret": WEBHOOK_SECRET,
            },
            json=payload,
            timeout=35,
        )
        logging.info(f"Nabstash response: {response.status_code} {response.text[:200]}")

        if response.status_code == 200:
            return True
        else:
            logging.error(f"Webhook failed with status {response.status_code}")
            return False

    except requests.RequestException as e:
        logging.error(f"Webhook request failed: {e}")
        return False


def run():
    """Main entry point."""
    BaseScraper.setup_logging(logging.INFO)
    logging.info("=" * 60)
    logging.info("Coupon Discovery System — Starting")
    logging.info(f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    logging.info("=" * 60)

    os.makedirs(DATA_DIR, exist_ok=True)

    # Load previously sent coupons
    sent_data = load_json(SENT_FILE, {"sent_keys": [], "last_run": None})
    already_sent = set(sent_data.get("sent_keys", []))
    logging.info(f"Previously sent coupon keys: {len(already_sent)}")

    # Run all scrapers
    raw_coupons = run_all_scrapers(data_dir=DATA_DIR)
    logging.info(f"Total raw coupons from all sources: {len(raw_coupons)}")

    # Deduplicate across sources
    unique_coupons = BaseScraper.deduplicate_coupons(raw_coupons)
    logging.info(f"After deduplication: {len(unique_coupons)}")

    # Filter and rank
    to_send = filter_and_rank(unique_coupons, already_sent)
    logging.info(f"After filtering (min confidence={MIN_CONFIDENCE}): {len(to_send)}")

    # Limit per run
    to_send = to_send[:MAX_COUPONS_PER_RUN]
    logging.info(f"Sending {len(to_send)} coupons (max {MAX_COUPONS_PER_RUN}/run)")

    # Save discovered coupons to file (for debugging/auditing)
    discovered_data = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "total_raw": len(raw_coupons),
        "total_unique": len(unique_coupons),
        "total_sending": len(to_send),
        "coupons": [c.to_dict() for c in to_send],
    }
    save_json(DISCOVERED_FILE, discovered_data)

    # Send to Nabstash
    if to_send:
        success = send_to_nabstash(to_send)

        if success:
            # Update sent tracking
            new_keys = [f"{c.coupon_code}:{c.asin or 'no-asin'}" for c in to_send]
            all_sent = list(already_sent) + new_keys
            # Keep last 2000 entries to prevent unbounded growth
            all_sent = all_sent[-2000:]
            save_json(SENT_FILE, {
                "sent_keys": all_sent,
                "last_run": datetime.now(timezone.utc).isoformat(),
                "last_count": len(to_send),
            })
            logging.info(f"Successfully sent {len(to_send)} coupons to Nabstash")
        else:
            logging.error("Failed to send coupons to Nabstash")
    else:
        logging.info("No new coupons to send this run")
        save_json(SENT_FILE, {
            "sent_keys": list(already_sent),
            "last_run": datetime.now(timezone.utc).isoformat(),
            "last_count": 0,
        })

    # Print summary
    print("\n" + "=" * 60)
    print("COUPON DISCOVERY SUMMARY")
    print("=" * 60)
    print(f"Raw coupons found:     {len(raw_coupons)}")
    print(f"After dedup:           {len(unique_coupons)}")
    print(f"Sent to Nabstash:      {len(to_send)}")

    if to_send:
        print("\nCoupons sent:")
        for c in to_send:
            print(f"  [{c.source}] {c.coupon_code} — {c.product_title or 'N/A'} (confidence: {c.confidence})")

    # Print source health
    health_data = load_json(HEALTH_FILE, {})
    if health_data:
        print("\nSource Health:")
        for source, h in health_data.items():
            status = "✓ healthy" if h.get("is_healthy", True) else "✗ unhealthy"
            total = h.get("total_coupons_found", 0)
            print(f"  {source}: {status} (total coupons found: {total})")

    print("=" * 60)


if __name__ == "__main__":
    run()
