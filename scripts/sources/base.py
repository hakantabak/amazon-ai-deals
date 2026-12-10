"""
Base scraper class for coupon discovery sources.
Provides common infrastructure: rate limiting, retry logic,
User-Agent rotation, logging, and health tracking.
"""

import json
import logging
import os
import random
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class CouponDeal:
    """Represents a discovered coupon / promo code for an Amazon product."""
    coupon_code: str
    source: str                     # dealnews | slickdeals | reddit
    source_url: str
    asin: Optional[str] = None
    product_title: Optional[str] = None
    discount_type: Optional[str] = None   # percentage | fixed | bogo | unknown
    discount_value: Optional[str] = None  # e.g. "20%" or "$5"
    original_price: Optional[float] = None
    expires_at: Optional[str] = None      # ISO-8601
    discovered_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    confidence: int = 50                  # 0-100
    community_upvotes: int = 0
    verified: bool = False
    raw_text: Optional[str] = None        # original snippet for debugging

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class SourceHealth:
    """Tracks health metrics for a scraping source."""
    source: str
    last_success: Optional[str] = None
    last_failure: Optional[str] = None
    last_error: Optional[str] = None
    consecutive_failures: int = 0
    total_requests: int = 0
    total_failures: int = 0
    total_coupons_found: int = 0
    avg_response_time_ms: float = 0.0
    is_healthy: bool = True
    cooldown_until: Optional[str] = None  # ISO-8601, skip requests until

    def record_success(self, response_time_ms: float, coupons_found: int = 0):
        now = datetime.now(timezone.utc).isoformat()
        self.last_success = now
        self.consecutive_failures = 0
        self.total_requests += 1
        self.total_coupons_found += coupons_found
        self.is_healthy = True
        self.cooldown_until = None
        # Rolling average
        self.avg_response_time_ms = (
            (self.avg_response_time_ms * (self.total_requests - 1) + response_time_ms)
            / self.total_requests
        )

    def record_failure(self, error: str, cooldown_minutes: int = 0):
        now = datetime.now(timezone.utc).isoformat()
        self.last_failure = now
        self.last_error = error
        self.consecutive_failures += 1
        self.total_requests += 1
        self.total_failures += 1
        if self.consecutive_failures >= 3:
            self.is_healthy = False
        if cooldown_minutes > 0:
            from datetime import timedelta
            cooldown_end = datetime.now(timezone.utc) + timedelta(minutes=cooldown_minutes)
            self.cooldown_until = cooldown_end.isoformat()

    def is_in_cooldown(self) -> bool:
        if not self.cooldown_until:
            return False
        cooldown_end = datetime.fromisoformat(self.cooldown_until)
        return datetime.now(timezone.utc) < cooldown_end

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# User-Agent rotation pool
# ---------------------------------------------------------------------------

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
]


# ---------------------------------------------------------------------------
# Base scraper
# ---------------------------------------------------------------------------

class BaseScraper(ABC):
    """
    Abstract base class for all coupon discovery scrapers.

    Subclasses must implement:
        - source_name (property): e.g. "dealnews"
        - scrape() -> list[CouponDeal]: perform the actual scraping
    """

    # Subclasses can override
    DEFAULT_TIMEOUT = 15          # seconds
    DEFAULT_RATE_LIMIT = 2.0      # min seconds between requests
    MAX_RETRIES = 2
    BACKOFF_FACTOR = 1.0          # exponential backoff multiplier

    def __init__(self, data_dir: str = "data"):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.logger = logging.getLogger(f"coupon.{self.source_name}")
        self._last_request_time: float = 0.0
        self._session = self._build_session()
        self._health = self._load_health()

    # -- Abstract interface --------------------------------------------------

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Unique identifier for this source, e.g. 'dealnews'."""
        ...

    @abstractmethod
    def scrape(self) -> list[CouponDeal]:
        """
        Perform the scraping logic and return discovered coupons.
        Implementations should call self.fetch_page() for HTTP requests.
        """
        ...

    # -- HTTP helpers --------------------------------------------------------

    def _build_session(self) -> requests.Session:
        """Create a requests session with retry logic."""
        session = requests.Session()
        retry = Retry(
            total=self.MAX_RETRIES,
            backoff_factor=self.BACKOFF_FACTOR,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    def _get_headers(self) -> dict:
        """Return headers with a rotated User-Agent."""
        return {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Cache-Control": "no-cache",
        }

    def _rate_limit(self):
        """Enforce minimum delay between requests."""
        elapsed = time.time() - self._last_request_time
        if elapsed < self.DEFAULT_RATE_LIMIT:
            sleep_time = self.DEFAULT_RATE_LIMIT - elapsed
            self.logger.debug(f"Rate limit: sleeping {sleep_time:.1f}s")
            time.sleep(sleep_time)

    def fetch_page(self, url: str, timeout: Optional[int] = None) -> Optional[str]:
        """
        Fetch a URL with rate limiting, retries, and health tracking.
        Returns the response text, or None on failure.
        """
        if self._health.is_in_cooldown():
            self.logger.warning(
                f"Source {self.source_name} is in cooldown until "
                f"{self._health.cooldown_until}. Skipping request."
            )
            return None

        self._rate_limit()
        start = time.time()
        try:
            resp = self._session.get(
                url,
                headers=self._get_headers(),
                timeout=timeout or self.DEFAULT_TIMEOUT,
            )
            self._last_request_time = time.time()
            elapsed_ms = (time.time() - start) * 1000

            if resp.status_code == 429:
                self.logger.warning(f"Rate limited (429) on {url}")
                self._health.record_failure("HTTP 429 rate limited", cooldown_minutes=30)
                self._save_health()
                return None

            resp.raise_for_status()
            self._health.record_success(elapsed_ms)
            self._save_health()
            return resp.text

        except requests.RequestException as e:
            elapsed_ms = (time.time() - start) * 1000
            error_msg = f"{type(e).__name__}: {e}"
            self.logger.error(f"Failed to fetch {url}: {error_msg}")
            cooldown = 30 if "429" in str(e) else 5
            self._health.record_failure(error_msg, cooldown_minutes=cooldown)
            self._save_health()
            return None

    def fetch_json(self, url: str, timeout: Optional[int] = None) -> Optional[dict]:
        """Fetch a URL and parse JSON response."""
        if self._health.is_in_cooldown():
            self.logger.warning(f"Source {self.source_name} in cooldown. Skipping.")
            return None

        self._rate_limit()
        start = time.time()
        try:
            resp = self._session.get(
                url,
                headers={**self._get_headers(), "Accept": "application/json"},
                timeout=timeout or self.DEFAULT_TIMEOUT,
            )
            self._last_request_time = time.time()
            elapsed_ms = (time.time() - start) * 1000

            if resp.status_code == 429:
                self._health.record_failure("HTTP 429", cooldown_minutes=30)
                self._save_health()
                return None

            resp.raise_for_status()
            self._health.record_success(elapsed_ms)
            self._save_health()
            return resp.json()

        except (requests.RequestException, json.JSONDecodeError) as e:
            error_msg = f"{type(e).__name__}: {e}"
            self.logger.error(f"Failed to fetch JSON {url}: {error_msg}")
            self._health.record_failure(error_msg, cooldown_minutes=5)
            self._save_health()
            return None

    # -- Health tracking -----------------------------------------------------

    @property
    def _health_file(self) -> Path:
        return self.data_dir / "source_health.json"

    def _load_health(self) -> SourceHealth:
        """Load health data from disk, or start fresh."""
        try:
            if self._health_file.exists():
                with open(self._health_file, "r") as f:
                    all_health = json.load(f)
                if self.source_name in all_health:
                    data = all_health[self.source_name]
                    return SourceHealth(**data)
        except (json.JSONDecodeError, TypeError, KeyError) as e:
            self.logger.warning(f"Failed to load health data: {e}")
        return SourceHealth(source=self.source_name)

    def _save_health(self):
        """Persist health data to disk."""
        all_health = {}
        try:
            if self._health_file.exists():
                with open(self._health_file, "r") as f:
                    all_health = json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
        all_health[self.source_name] = self._health.to_dict()
        with open(self._health_file, "w") as f:
            json.dump(all_health, f, indent=2)

    def get_health(self) -> SourceHealth:
        return self._health

    # -- Coupon detection utilities ------------------------------------------

    # Amazon promo code pattern: 4-12 alphanumeric chars, usually uppercase
    COUPON_CODE_PATTERNS = [
        # Explicit "code: XXX" patterns
        r'(?:promo|coupon|discount|promotional|checkout|clip)\s*(?:code|codes)?\s*[:\-–—=]?\s*["\']?([A-Z0-9]{4,12})["\']?',
        # "Use code XXX" / "Apply code XXX" / "Enter code XXX"
        r'(?:use|apply|enter|try|redeem|input)\s+(?:(?:promo|coupon|discount|checkout)\s+)?(?:code\s+)?["\']?([A-Z0-9]{4,12})["\']?',
        # "code XXX at checkout"
        r'code\s+["\']?([A-Z0-9]{4,12})["\']?\s+(?:at\s+)?checkout',
        # Standalone code in bold/quotes near discount context
        r'(?:save|off|discount)\s+.*?["\']([A-Z0-9]{4,12})["\']',
    ]

    ASIN_PATTERNS = [
        r'amazon\.com/(?:dp|gp/product)/([A-Z0-9]{10})',
        r'amazon\.com/[^/]+/dp/([A-Z0-9]{10})',
        r'(?:asin|ASIN)[=:\s]+([A-Z0-9]{10})',
        r'/dp/([A-Z0-9]{10})',
    ]

    @staticmethod
    def extract_codes(text: str) -> list[str]:
        """Extract potential coupon codes from text using regex patterns."""
        import re
        codes = set()
        for pattern in BaseScraper.COUPON_CODE_PATTERNS:
            matches = re.findall(pattern, text, re.IGNORECASE)
            for match in matches:
                code = match.upper().strip()
                # Filter out common false positives
                if BaseScraper._is_valid_code(code):
                    codes.add(code)
        return list(codes)

    @staticmethod
    def extract_asins(text: str) -> list[str]:
        """Extract Amazon ASINs from text."""
        import re
        asins = set()
        for pattern in BaseScraper.ASIN_PATTERNS:
            matches = re.findall(pattern, text, re.IGNORECASE)
            for match in matches:
                asin = match.upper()
                if len(asin) == 10 and asin.startswith("B0"):
                    asins.add(asin)
        return list(asins)

    @staticmethod
    def _is_valid_code(code: str) -> bool:
        """Filter out common false positives."""
        # Too short or too long
        if len(code) < 4 or len(code) > 12:
            return False
        # Pure numbers that look like prices or percentages
        if code.isdigit():
            return False
        # Common words that match the pattern
        false_positives = {
            "SAVE", "FREE", "CODE", "DEAL", "SALE", "SHIP", "BOGO",
            "GIFT", "BEST", "GOOD", "NICE", "COOL", "ITEM", "CART",
            "SHOP", "OPEN", "HELP", "INFO", "NONE", "NULL", "TEST",
            "HOME", "PAGE", "LINK", "HERE", "THIS", "THAT", "WITH",
            "FROM", "HAVE", "BEEN", "WILL", "YOUR", "THEM", "THAN",
            "JUST", "ONLY", "MORE", "SOME", "VERY", "ALSO", "LIKE",
            "BACK", "OVER", "SUCH", "TAKE", "DOES", "WORK", "FIND",
            "NEXT", "LAST", "EACH", "MUCH", "MANY", "MAKE", "MADE",
            "AMAZON", "PRIME", "CHECKOUT", "PROMO", "COUPON",
        }
        if code in false_positives:
            return False
        # Must have at least one letter and one digit (most real codes do)
        has_letter = any(c.isalpha() for c in code)
        has_digit = any(c.isdigit() for c in code)
        if not (has_letter and has_digit):
            # Allow all-letter codes that are 5+ chars (e.g. TSLUSTECH)
            if not has_letter or len(code) < 5:
                return False
        return True

    @staticmethod
    def calculate_confidence(
        source: str,
        has_asin: bool = False,
        verified: bool = False,
        community_upvotes: int = 0,
        hours_old: float = 0,
        has_expiry: bool = False,
    ) -> int:
        """
        Calculate a confidence score (0-100) for a coupon.

        Factors:
        - Source reliability: DealNews (high), Slickdeals (medium-high), Reddit (medium)
        - Has associated ASIN: +10
        - Verified: +15
        - Community upvotes: up to +15
        - Recency: decays over time
        - Has expiry date: +5
        """
        # Base score by source
        source_scores = {
            "dealnews": 60,
            "slickdeals": 55,
            "reddit": 40,
        }
        score = source_scores.get(source, 35)

        # ASIN association
        if has_asin:
            score += 10

        # Verification
        if verified:
            score += 15

        # Community votes (logarithmic scaling, max +15)
        if community_upvotes > 0:
            import math
            vote_bonus = min(15, int(math.log2(community_upvotes + 1) * 3))
            score += vote_bonus

        # Recency decay (lose points after 24 hours)
        if hours_old > 24:
            decay = min(25, int((hours_old - 24) / 24 * 5))
            score -= decay

        # Expiry info
        if has_expiry:
            score += 5

        return max(0, min(100, score))

    # -- Deduplication -------------------------------------------------------

    @staticmethod
    def deduplicate_coupons(coupons: list[CouponDeal]) -> list[CouponDeal]:
        """
        Remove duplicate coupons. Keep the one with the highest confidence.
        Duplicates are identified by (coupon_code, asin) pair.
        """
        best: dict[tuple, CouponDeal] = {}
        for c in coupons:
            key = (c.coupon_code.upper(), c.asin)
            if key not in best or c.confidence > best[key].confidence:
                best[key] = c
        return list(best.values())

    # -- Logging setup -------------------------------------------------------

    @staticmethod
    def setup_logging(level: int = logging.INFO):
        """Configure logging for the coupon discovery system."""
        logging.basicConfig(
            level=level,
            format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
