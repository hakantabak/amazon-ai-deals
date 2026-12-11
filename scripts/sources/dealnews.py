"""
DealNews Amazon promo codes scraper.
Scrapes dealnews.com/features/amazon/promo-codes/ for real checkout codes.

DealNews structure (as of Dec 2026):
- Card-style blocks with product image, title, price, meta line, description
- Promo codes appear in descriptions: "apply code XXX at checkout"
- Prices: current + struck-through original
- Meta: seller · shipping · expiry (e.g. "Ends Dec 17")
- All links go through DealNews redirect (dealnews.com/lw/artclick.html?...)
- Some deals are "clip coupon" only (no promo code) — we skip these
"""

import logging
import re
from datetime import datetime, timezone
from typing import Optional

from bs4 import BeautifulSoup, Tag

from .base import BaseScraper, CouponDeal

logger = logging.getLogger(__name__)


class DealNewsScraper(BaseScraper):
    """Scrapes DealNews for Amazon promo codes."""

    BASE_URL = "https://www.dealnews.com/features/amazon/promo-codes/"
    DEFAULT_RATE_LIMIT = 3.0  # be polite to DealNews

    @property
    def source_name(self) -> str:
        return "dealnews"

    def scrape(self) -> list[CouponDeal]:
        """Scrape DealNews Amazon promo codes page."""
        self.logger.info("Scraping DealNews Amazon promo codes...")

        html = self.fetch_page(self.BASE_URL)
        if not html:
            self.logger.error("Failed to fetch DealNews page")
            return []

        soup = BeautifulSoup(html, "lxml")
        coupons = []

        # DealNews uses article/card containers for each deal
        # Try multiple selectors to find deal cards
        deal_cards = self._find_deal_cards(soup)
        self.logger.info(f"Found {len(deal_cards)} deal cards on DealNews")

        for card in deal_cards:
            try:
                coupon = self._parse_deal_card(card)
                if coupon:
                    coupons.append(coupon)
            except Exception as e:
                self.logger.warning(f"Error parsing deal card: {e}")
                continue

        # Also try to extract codes from the full page text as fallback
        if not coupons:
            self.logger.info("No cards found, trying full-page text extraction")
            coupons = self._extract_from_full_text(soup)

        self.logger.info(f"DealNews: found {len(coupons)} coupon codes")
        return coupons

    def _find_deal_cards(self, soup: BeautifulSoup) -> list[Tag]:
        """Find deal card elements using multiple selector strategies."""
        # Strategy 1: Common DealNews card selectors
        selectors = [
            "div.content-card",
            "div.deal-card",
            "article.deal",
            "div[class*='deal']",
            "div[class*='content-card']",
            "div[class*='product-card']",
            "div.featured-deal",
            "li[class*='deal']",
            # Generic article containers
            "article",
        ]

        for selector in selectors:
            cards = soup.select(selector)
            if cards and len(cards) >= 2:
                self.logger.debug(f"Found {len(cards)} cards with selector: {selector}")
                return cards

        # Strategy 2: Find containers that have both a heading and a price pattern
        all_divs = soup.find_all("div")
        cards = []
        for div in all_divs:
            text = div.get_text(" ", strip=True)
            # A deal card likely has a price ($XX.XX) and some discount text
            has_price = bool(re.search(r'\$\d+\.?\d*', text))
            has_code_context = bool(re.search(
                r'(?:code|promo|coupon|checkout|clip)', text, re.IGNORECASE
            ))
            # Must be reasonably sized (not the whole page, not tiny)
            text_len = len(text)
            if has_price and has_code_context and 50 < text_len < 2000:
                # Check it's not a parent of an already-found card
                is_parent = any(div in card.parents for card in cards if hasattr(card, 'parents'))
                if not is_parent:
                    cards.append(div)

        return cards

    def _parse_deal_card(self, card: Tag) -> Optional[CouponDeal]:
        """Parse a single deal card into a CouponDeal."""
        text = card.get_text(" ", strip=True)

        # Extract promo code from card text
        codes = self.extract_codes(text)
        if not codes:
            # Skip "clip coupon" only deals
            return None

        code = codes[0]  # Take the primary code

        # Extract product title
        title = self._extract_title(card)

        # Extract prices
        current_price, original_price = self._extract_prices(card, text)

        # Extract discount info
        discount_type, discount_value = self._extract_discount(text, current_price, original_price)

        # Extract expiry
        expires_at = self._extract_expiry(text)

        # Extract link (DealNews redirect, may contain ASIN)
        source_url, asin = self._extract_link_and_asin(card, text)

        # Calculate confidence
        confidence = self.calculate_confidence(
            source="dealnews",
            has_asin=bool(asin),
            verified=True,  # DealNews verifies codes
            hours_old=0,
            has_expiry=bool(expires_at),
        )

        return CouponDeal(
            coupon_code=code,
            source="dealnews",
            source_url=source_url or self.BASE_URL,
            asin=asin,
            product_title=title,
            discount_type=discount_type,
            discount_value=discount_value,
            original_price=original_price,
            expires_at=expires_at,
            confidence=confidence,
            verified=True,
            raw_text=text[:500],
        )

    def _extract_title(self, card: Tag) -> Optional[str]:
        """Extract product title from a deal card."""
        # Try headings first
        for tag in ["h2", "h3", "h4", "a[class*='title']", "span[class*='title']"]:
            elem = card.select_one(tag)
            if elem:
                title = elem.get_text(strip=True)
                if title and len(title) > 5:
                    return title

        # Try the first meaningful link text
        links = card.find_all("a")
        for link in links:
            link_text = link.get_text(strip=True)
            if link_text and len(link_text) > 10 and "$" not in link_text:
                return link_text

        return None

    def _extract_prices(self, card: Tag, text: str) -> tuple[Optional[float], Optional[float]]:
        """Extract current and original price."""
        current = None
        original = None

        # Look for struck-through price (original)
        struck = card.find(["s", "del", "strike"])
        if struck:
            price_match = re.search(r'\$(\d+\.?\d*)', struck.get_text())
            if price_match:
                original = float(price_match.group(1))

        # All prices in text
        prices = re.findall(r'\$(\d+\.?\d*)', text)
        prices_float = [float(p) for p in prices]

        if prices_float:
            if original and original in prices_float:
                # Current is the lowest non-original price
                others = [p for p in prices_float if p != original]
                if others:
                    current = min(others)
            elif len(prices_float) >= 2:
                current = min(prices_float)
                original = max(prices_float)
            else:
                current = prices_float[0]

        return current, original

    def _extract_discount(
        self, text: str, current: Optional[float], original: Optional[float]
    ) -> tuple[Optional[str], Optional[str]]:
        """Extract discount type and value."""
        # Check for percentage discount in text
        pct_match = re.search(r'(\d+)%\s*off', text, re.IGNORECASE)
        if pct_match:
            return "percentage", f"{pct_match.group(1)}%"

        # Check for dollar amount off
        dollar_match = re.search(r'\$(\d+\.?\d*)\s*off', text, re.IGNORECASE)
        if dollar_match:
            return "fixed", f"${dollar_match.group(1)}"

        # Calculate from prices
        if current and original and original > current:
            diff = original - current
            pct = (diff / original) * 100
            if pct == int(pct):
                return "percentage", f"{int(pct)}%"
            return "fixed", f"${diff:.2f}"

        return "unknown", None

    def _extract_expiry(self, text: str) -> Optional[str]:
        """Extract expiry date from text."""
        # "Ends Dec 17" or "Expires December 17, 2026"
        patterns = [
            r'[Ee]nds?\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'[Ee]xpires?\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'[Vv]alid\s+(?:until|through|thru)\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                date_str = match.group(1)
                return self._parse_date(date_str)
        return None

    def _parse_date(self, date_str: str) -> Optional[str]:
        """Parse a date string into ISO format."""
        formats = [
            "%B %d, %Y",   # December 17, 2026
            "%B %d %Y",    # December 17 2026
            "%b %d, %Y",   # Dec 17, 2026
            "%b %d %Y",    # Dec 17 2026
            "%B %d",       # December 17
            "%b %d",       # Dec 17
        ]
        for fmt in formats:
            try:
                dt = datetime.strptime(date_str.strip(), fmt)
                # If no year, assume current/next occurrence
                if dt.year == 1900:
                    now = datetime.now(timezone.utc)
                    dt = dt.replace(year=now.year)
                    if dt.month < now.month or (dt.month == now.month and dt.day < now.day):
                        dt = dt.replace(year=now.year + 1)
                return dt.replace(tzinfo=timezone.utc).isoformat()
            except ValueError:
                continue
        return None

    def _extract_link_and_asin(self, card: Tag, text: str) -> tuple[Optional[str], Optional[str]]:
        """Extract source URL and try to find ASIN."""
        source_url = None
        asin = None
        redirect_url = None

        # Get the primary link from the card
        links = card.find_all("a", href=True)
        for link in links:
            href = link.get("href", "")
            if "dealnews.com" in href or href.startswith("/"):
                if "artclick" in href or "/lw/" in href:
                    source_url = href if href.startswith("http") else f"https://www.dealnews.com{href}"
                    redirect_url = source_url
                    break

        if not source_url:
            # Use first meaningful link
            for link in links:
                href = link.get("href", "")
                if href and not href.startswith("#") and not href.startswith("javascript"):
                    source_url = href if href.startswith("http") else f"https://www.dealnews.com{href}"
                    break

        # Try to extract ASIN from any Amazon URLs in the card text
        asins = self.extract_asins(text)
        if asins:
            asin = asins[0]
        else:
            # Check all href attributes for Amazon links
            for link in links:
                href = link.get("href", "")
                link_asins = self.extract_asins(href)
                if link_asins:
                    asin = link_asins[0]
                    break

        # If no ASIN found and we have a DealNews redirect URL, follow it
        # to discover the Amazon destination URL and extract ASIN from there
        if not asin and redirect_url:
            asin = self._resolve_asin_from_redirect(redirect_url)

        return source_url, asin

    def _resolve_asin_from_redirect(self, redirect_url: str) -> Optional[str]:
        """Follow a DealNews redirect URL to find the Amazon ASIN."""
        try:
            self.logger.info(f"Resolving redirect: {redirect_url[:100]}")
            # Use HEAD request with allow_redirects to get final URL without
            # downloading the full page — saves bandwidth and is faster
            resp = self._session.head(
                redirect_url,
                headers=self._get_headers(),
                timeout=10,
                allow_redirects=True,
            )
            final_url = resp.url or ""
            self.logger.info(f"HEAD redirect -> {final_url[:120]}")
            asins = self.extract_asins(final_url)
            if asins:
                self.logger.info(f"Resolved ASIN {asins[0]} from redirect: {redirect_url[:80]}")
                return asins[0]

            # Sometimes HEAD doesn't redirect fully; try GET with stream
            if "amazon.com" not in final_url:
                resp2 = self._session.get(
                    redirect_url,
                    headers=self._get_headers(),
                    timeout=10,
                    allow_redirects=True,
                    stream=True,  # don't download body
                )
                final_url2 = resp2.url or ""
                resp2.close()
                self.logger.info(f"GET redirect -> {final_url2[:120]}")
                asins2 = self.extract_asins(final_url2)
                if asins2:
                    self.logger.info(f"Resolved ASIN {asins2[0]} from GET redirect: {redirect_url[:80]}")
                    return asins2[0]
                self.logger.info(f"No ASIN found in redirect chain for: {redirect_url[:80]}")

        except Exception as e:
            self.logger.info(f"Could not resolve redirect {redirect_url[:80]}: {e}")
        return None

    def _extract_from_full_text(self, soup: BeautifulSoup) -> list[CouponDeal]:
        """Fallback: extract codes from the full page text."""
        coupons = []
        full_text = soup.get_text(" ", strip=True)

        # Split into paragraphs/sections and look for code mentions
        paragraphs = soup.find_all(["p", "div", "li"])
        for p in paragraphs:
            text = p.get_text(" ", strip=True)
            if len(text) < 20 or len(text) > 1500:
                continue

            codes = self.extract_codes(text)
            if not codes:
                continue

            for code in codes:
                # Try to extract surrounding context
                title = None
                # Look for a heading before this element
                prev = p.find_previous(["h2", "h3", "h4"])
                if prev:
                    title = prev.get_text(strip=True)

                asins = self.extract_asins(text)
                asin = asins[0] if asins else None

                expires_at = self._extract_expiry(text)

                confidence = self.calculate_confidence(
                    source="dealnews",
                    has_asin=bool(asin),
                    verified=True,
                    hours_old=0,
                    has_expiry=bool(expires_at),
                )

                coupons.append(CouponDeal(
                    coupon_code=code,
                    source="dealnews",
                    source_url=self.BASE_URL,
                    asin=asin,
                    product_title=title,
                    expires_at=expires_at,
                    confidence=confidence,
                    verified=True,
                    raw_text=text[:500],
                ))

        return self.deduplicate_coupons(coupons)
