"""
Slickdeals Amazon coupon / promo code scraper.

Slickdeals has two relevant sections:
1. coupons.slickdeals.net/amazon/ — Dedicated coupon codes page
2. slickdeals.net/deals/amazon/ — General Amazon deals (some have codes)

Both pages may block direct scraping, so we use multiple strategies:
- Direct HTTP with rotating User-Agents
- RSS/Atom feeds where available
- Slickdeals API endpoints (undocumented but used by their frontend)

The scraper extracts promo codes from deal descriptions, titles, and
comment snippets. Slickdeals community verification (thumbs up/down)
is used for confidence scoring.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode

from bs4 import BeautifulSoup, Tag

from .base import BaseScraper, CouponDeal

logger = logging.getLogger(__name__)


class SlickdealsScraper(BaseScraper):
    """Scrapes Slickdeals for Amazon promo codes and deals with codes."""

    COUPON_PAGE_URL = "https://coupons.slickdeals.net/amazon/"
    DEALS_PAGE_URL = "https://slickdeals.net/deals/amazon/"
    PROMO_CODES_URL = "https://slickdeals.net/promo-codes/amazon/"
    # Slickdeals RSS feed for Amazon deals
    RSS_FEED_URL = "https://slickdeals.net/newsearch.php?mode=frontpage&searcharea=deals&searchin=first&rss=1&q=amazon+promo+code"
    # Slickdeals API (used by their frontend)
    API_SEARCH_URL = "https://slickdeals.net/rest/api/9/deals"

    DEFAULT_RATE_LIMIT = 4.0  # extra polite — Slickdeals is aggressive with blocks

    @property
    def source_name(self) -> str:
        return "slickdeals"

    def scrape(self) -> list[CouponDeal]:
        """Scrape Slickdeals for Amazon coupon codes."""
        self.logger.info("Scraping Slickdeals for Amazon promo codes...")
        all_coupons: list[CouponDeal] = []

        # Strategy 1: Coupon codes page
        coupons_from_page = self._scrape_coupon_page()
        all_coupons.extend(coupons_from_page)
        self.logger.info(f"Coupon page: {len(coupons_from_page)} codes")

        # Strategy 2: Promo codes page (different URL)
        promo_coupons = self._scrape_promo_codes_page()
        all_coupons.extend(promo_coupons)
        self.logger.info(f"Promo codes page: {len(promo_coupons)} codes")

        # Strategy 3: RSS feed for Amazon deals with codes
        rss_coupons = self._scrape_rss_feed()
        all_coupons.extend(rss_coupons)
        self.logger.info(f"RSS feed: {len(rss_coupons)} codes")

        # Strategy 4: Deals page
        deals_coupons = self._scrape_deals_page()
        all_coupons.extend(deals_coupons)
        self.logger.info(f"Deals page: {len(deals_coupons)} codes")

        # Deduplicate
        unique = self.deduplicate_coupons(all_coupons)
        self.logger.info(f"Slickdeals total: {len(unique)} unique coupon codes")
        return unique

    # -- Strategy 1: Coupon codes page --------------------------------------

    def _scrape_coupon_page(self) -> list[CouponDeal]:
        """Scrape coupons.slickdeals.net/amazon/"""
        html = self.fetch_page(self.COUPON_PAGE_URL)
        if not html:
            self.logger.warning("Could not fetch Slickdeals coupon page")
            return []

        soup = BeautifulSoup(html, "lxml")
        coupons = []

        # Look for coupon card containers
        cards = self._find_coupon_cards(soup)
        for card in cards:
            coupon = self._parse_coupon_card(card)
            if coupon:
                coupons.append(coupon)

        # Fallback: scan full text
        if not coupons:
            coupons = self._extract_codes_from_soup(soup, self.COUPON_PAGE_URL)

        return coupons

    # -- Strategy 2: Promo codes page ---------------------------------------

    def _scrape_promo_codes_page(self) -> list[CouponDeal]:
        """Scrape slickdeals.net/promo-codes/amazon/"""
        html = self.fetch_page(self.PROMO_CODES_URL)
        if not html:
            self.logger.warning("Could not fetch Slickdeals promo codes page")
            return []

        soup = BeautifulSoup(html, "lxml")
        return self._extract_codes_from_soup(soup, self.PROMO_CODES_URL)

    # -- Strategy 3: RSS feed -----------------------------------------------

    def _scrape_rss_feed(self) -> list[CouponDeal]:
        """Scrape Slickdeals RSS feed for Amazon promo code deals."""
        html = self.fetch_page(self.RSS_FEED_URL)
        if not html:
            self.logger.warning("Could not fetch Slickdeals RSS feed")
            return []

        coupons = []
        try:
            soup = BeautifulSoup(html, "lxml-xml")  # XML parser for RSS
            items = soup.find_all("item")
            self.logger.info(f"RSS feed: {len(items)} items")

            for item in items:
                title = item.find("title")
                description = item.find("description")
                link = item.find("link")

                title_text = title.get_text(strip=True) if title else ""
                desc_text = description.get_text(strip=True) if description else ""
                link_text = link.get_text(strip=True) if link else ""

                combined_text = f"{title_text} {desc_text}"

                # Only process items that mention codes/coupons
                if not re.search(r'(?:code|promo|coupon)', combined_text, re.IGNORECASE):
                    continue

                codes = self.extract_codes(combined_text)
                if not codes:
                    continue

                asins = self.extract_asins(combined_text)
                asin = asins[0] if asins else None
                # If no ASIN in text, try following the deal link redirect
                if not asin and link_text:
                    asin = self._resolve_asin_from_url(link_text)
                expires = self._extract_expiry(combined_text)

                for code in codes:
                    coupons.append(CouponDeal(
                        coupon_code=code,
                        source="slickdeals",
                        source_url=link_text or self.RSS_FEED_URL,
                        asin=asin,
                        product_title=title_text[:200] if title_text else None,
                        expires_at=expires,
                        confidence=self.calculate_confidence(
                            source="slickdeals",
                            has_asin=bool(asin),
                            has_expiry=bool(expires),
                        ),
                        raw_text=combined_text[:500],
                    ))

        except Exception as e:
            self.logger.warning(f"Error parsing RSS feed: {e}")
            # Try as HTML fallback
            soup = BeautifulSoup(html, "lxml")
            coupons = self._extract_codes_from_soup(soup, self.RSS_FEED_URL)

        return coupons

    # -- Strategy 4: Deals page ---------------------------------------------

    def _scrape_deals_page(self) -> list[CouponDeal]:
        """Scrape slickdeals.net/deals/amazon/ for deals with promo codes."""
        html = self.fetch_page(self.DEALS_PAGE_URL)
        if not html:
            self.logger.warning("Could not fetch Slickdeals deals page")
            return []

        soup = BeautifulSoup(html, "lxml")
        coupons = []

        # Find deal listing items
        deal_items = soup.select(
            "li[class*='deal'], div[class*='dealCard'], "
            "div[class*='deal-card'], article[class*='deal'], "
            "div[class*='fpItem'], li[class*='fpItem']"
        )

        if not deal_items:
            # Broader search
            deal_items = soup.find_all(["li", "div", "article"])
            deal_items = [
                item for item in deal_items
                if self._looks_like_deal(item)
            ]

        for item in deal_items[:50]:  # Limit to prevent over-processing
            text = item.get_text(" ", strip=True)
            if len(text) < 20 or len(text) > 3000:
                continue

            # Must mention Amazon
            if not re.search(r'amazon', text, re.IGNORECASE):
                continue

            codes = self.extract_codes(text)
            if not codes:
                continue

            title = self._extract_deal_title(item)
            asins = self.extract_asins(text)
            asin = asins[0] if asins else None
            source_url = self._extract_deal_link(item)
            # If no ASIN in text, try following the deal link redirect
            if not asin and source_url:
                asin = self._resolve_asin_from_url(source_url)
            upvotes = self._extract_upvotes(item)
            expires = self._extract_expiry(text)

            for code in codes:
                coupons.append(CouponDeal(
                    coupon_code=code,
                    source="slickdeals",
                    source_url=source_url or self.DEALS_PAGE_URL,
                    asin=asin,
                    product_title=title,
                    expires_at=expires,
                    confidence=self.calculate_confidence(
                        source="slickdeals",
                        has_asin=bool(asin),
                        community_upvotes=upvotes,
                        has_expiry=bool(expires),
                    ),
                    community_upvotes=upvotes,
                    raw_text=text[:500],
                ))

        return coupons

    # -- Shared parsers -----------------------------------------------------

    def _find_coupon_cards(self, soup: BeautifulSoup) -> list[Tag]:
        """Find coupon card elements on coupon pages."""
        selectors = [
            "div[class*='coupon']",
            "div[class*='code-card']",
            "div[class*='promoCard']",
            "li[class*='coupon']",
            "div[class*='offer']",
            "div[class*='dealRow']",
        ]
        for sel in selectors:
            cards = soup.select(sel)
            if cards:
                return cards
        return []

    def _parse_coupon_card(self, card: Tag) -> Optional[CouponDeal]:
        """Parse a coupon card from the coupons page."""
        text = card.get_text(" ", strip=True)
        codes = self.extract_codes(text)
        if not codes:
            return None

        # Check if this is Amazon-related (positive mention, not "Non-Amazon")
        if not re.search(r'(?<!\bNon[- ])amazon', text, re.IGNORECASE):
            return None
        # Must not be primarily about another retailer
        other_retailers = ["target", "walmart", "best buy", "costco", "ebay"]
        lower_text = text.lower()
        if any(r in lower_text for r in other_retailers) and "amazon" not in lower_text.split("at ")[-1]:
            # If another retailer is mentioned and "amazon" isn't the destination, skip
            if not re.search(r'(?:on|at|from)\s+amazon', text, re.IGNORECASE):
                return None

        code = codes[0]
        title = self._extract_deal_title(card)
        asins = self.extract_asins(text)
        asin = asins[0] if asins else None
        source_url = self._extract_deal_link(card) or self.COUPON_PAGE_URL
        # If no ASIN in text, try following the deal link redirect
        if not asin and source_url and source_url != self.COUPON_PAGE_URL:
            asin = self._resolve_asin_from_url(source_url)
        expires = self._extract_expiry(text)

        # Look for discount info
        discount_type, discount_value = self._extract_discount(text)

        return CouponDeal(
            coupon_code=code,
            source="slickdeals",
            source_url=source_url,
            asin=asin,
            product_title=title,
            discount_type=discount_type,
            discount_value=discount_value,
            expires_at=expires,
            confidence=self.calculate_confidence(
                source="slickdeals",
                has_asin=bool(asin),
                has_expiry=bool(expires),
            ),
            raw_text=text[:500],
        )

    def _extract_codes_from_soup(self, soup: BeautifulSoup, page_url: str) -> list[CouponDeal]:
        """Fallback: extract codes from any text blocks in the soup."""
        coupons = []
        blocks = soup.find_all(["p", "div", "li", "span", "td"])

        for block in blocks:
            text = block.get_text(" ", strip=True)
            if len(text) < 15 or len(text) > 2000:
                continue

            codes = self.extract_codes(text)
            if not codes:
                continue

            # Must be Amazon-related (check block text only, not distant parents)
            if not re.search(r'amazon', text, re.IGNORECASE):
                # Check immediate parent container only (not body/html)
                parent = block.parent
                if parent and parent.name in ["div", "section", "article", "li"]:
                    parent_text = parent.get_text(" ", strip=True)[:500]
                    if not re.search(r'amazon', parent_text, re.IGNORECASE):
                        continue
                else:
                    continue

            asins = self.extract_asins(text)
            asin = asins[0] if asins else None
            expires = self._extract_expiry(text)
            title_elem = block.find_previous(["h2", "h3", "h4", "a"])
            title = title_elem.get_text(strip=True) if title_elem else None

            for code in codes:
                coupons.append(CouponDeal(
                    coupon_code=code,
                    source="slickdeals",
                    source_url=page_url,
                    asin=asin,
                    product_title=title,
                    expires_at=expires,
                    confidence=self.calculate_confidence(
                        source="slickdeals",
                        has_asin=bool(asin),
                        has_expiry=bool(expires),
                    ),
                    raw_text=text[:500],
                ))

        return self.deduplicate_coupons(coupons)

    def _looks_like_deal(self, elem: Tag) -> bool:
        """Heuristic: does this element look like a deal listing?"""
        text = elem.get_text(" ", strip=True)
        if len(text) < 30 or len(text) > 3000:
            return False
        has_price = bool(re.search(r'\$\d+', text))
        has_code_hint = bool(re.search(r'(?:code|promo|coupon|checkout)', text, re.IGNORECASE))
        return has_price and has_code_hint

    def _extract_deal_title(self, elem: Tag) -> Optional[str]:
        """Extract deal title from an element."""
        for tag in ["h2", "h3", "h4", "a[class*='title']", "a[class*='deal']"]:
            found = elem.select_one(tag)
            if found:
                title = found.get_text(strip=True)
                if title and len(title) > 5:
                    return title[:200]
        # Try first meaningful link
        for a in elem.find_all("a"):
            text = a.get_text(strip=True)
            if text and len(text) > 10 and "$" not in text:
                return text[:200]
        return None

    def _extract_deal_link(self, elem: Tag) -> Optional[str]:
        """Extract the deal link URL."""
        for a in elem.find_all("a", href=True):
            href = a.get("href", "")
            if href and not href.startswith("#") and not href.startswith("javascript"):
                if href.startswith("/"):
                    return f"https://slickdeals.net{href}"
                if href.startswith("http"):
                    return href
        return None

    def _resolve_asin_from_url(self, url: str) -> Optional[str]:
        """Follow a redirect URL to find the Amazon ASIN."""
        if not url:
            return None
        try:
            resp = self._session.head(
                url,
                headers=self._get_headers(),
                timeout=10,
                allow_redirects=True,
            )
            final_url = resp.url or ""
            asins = self.extract_asins(final_url)
            if asins:
                self.logger.info(f"Resolved ASIN {asins[0]} from redirect: {url[:80]}")
                return asins[0]

            # HEAD might not fully redirect; try GET with stream
            if "amazon.com" not in final_url:
                resp2 = self._session.get(
                    url,
                    headers=self._get_headers(),
                    timeout=10,
                    allow_redirects=True,
                    stream=True,
                )
                final_url2 = resp2.url or ""
                resp2.close()
                asins2 = self.extract_asins(final_url2)
                if asins2:
                    self.logger.info(f"Resolved ASIN {asins2[0]} from GET redirect: {url[:80]}")
                    return asins2[0]

        except Exception as e:
            self.logger.debug(f"Could not resolve redirect {url[:80]}: {e}")
        return None

    def _extract_upvotes(self, elem: Tag) -> int:
        """Extract community upvote count."""
        # Look for vote count elements
        vote_selectors = [
            "span[class*='vote']",
            "span[class*='score']",
            "span[class*='thumb']",
            "div[class*='vote']",
        ]
        for sel in vote_selectors:
            vote_elem = elem.select_one(sel)
            if vote_elem:
                text = vote_elem.get_text(strip=True)
                match = re.search(r'(\d+)', text)
                if match:
                    return int(match.group(1))

        # Try to find "+XX" pattern in text
        text = elem.get_text(" ", strip=True)
        vote_match = re.search(r'\+(\d+)', text)
        if vote_match:
            return int(vote_match.group(1))

        return 0

    def _extract_discount(self, text: str) -> tuple[Optional[str], Optional[str]]:
        """Extract discount type and value from text."""
        pct = re.search(r'(\d+)%\s*off', text, re.IGNORECASE)
        if pct:
            return "percentage", f"{pct.group(1)}%"

        dollar = re.search(r'\$(\d+\.?\d*)\s*off', text, re.IGNORECASE)
        if dollar:
            return "fixed", f"${dollar.group(1)}"

        save = re.search(r'save\s+\$(\d+\.?\d*)', text, re.IGNORECASE)
        if save:
            return "fixed", f"${save.group(1)}"

        return "unknown", None

    def _extract_expiry(self, text: str) -> Optional[str]:
        """Extract expiry date from text."""
        patterns = [
            r'[Ee]nds?\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'[Ee]xpires?\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'[Vv]alid\s+(?:until|through|thru)\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'(?:through|thru|until)\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return self._parse_date(match.group(1))
        return None

    def _parse_date(self, date_str: str) -> Optional[str]:
        """Parse date string to ISO format."""
        formats = [
            "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y",
            "%B %d", "%b %d",
        ]
        for fmt in formats:
            try:
                dt = datetime.strptime(date_str.strip(), fmt)
                if dt.year == 1900:
                    now = datetime.now(timezone.utc)
                    dt = dt.replace(year=now.year)
                    if dt.month < now.month or (dt.month == now.month and dt.day < now.day):
                        dt = dt.replace(year=now.year + 1)
                return dt.replace(tzinfo=timezone.utc).isoformat()
            except ValueError:
                continue
        return None
