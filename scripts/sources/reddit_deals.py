"""
Reddit coupon/promo code scraper using PRAW.

Scans these subreddits for Amazon promo codes:
- r/deals — General deals, often has Amazon promo codes
- r/AmazonDeals — Dedicated Amazon deals
- r/coupons — Coupon codes including Amazon
- r/DiscountedProducts — Discounted Amazon products

Uses PRAW (Python Reddit API Wrapper) for API access.
Free tier: 60-100 requests/min for non-commercial read-only use.

Required GitHub Secrets:
- REDDIT_CLIENT_ID
- REDDIT_CLIENT_SECRET
"""

import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional

from .base import BaseScraper, CouponDeal

logger = logging.getLogger(__name__)

# Subreddits to scan for Amazon coupon codes
TARGET_SUBREDDITS = [
    "deals",
    "AmazonDeals",
    "coupons",
    "DiscountedProducts",
]

# How many posts to check per subreddit
POSTS_PER_SUBREDDIT = 50

# Minimum upvote score to consider a post
MIN_SCORE = 1


class RedditDealsScraper(BaseScraper):
    """Scrapes Reddit for Amazon promo codes using PRAW."""

    DEFAULT_RATE_LIMIT = 1.0  # PRAW handles its own rate limiting

    @property
    def source_name(self) -> str:
        return "reddit"

    def __init__(self, data_dir: str = "data"):
        super().__init__(data_dir=data_dir)
        self._reddit = None

    def _init_reddit(self):
        """Initialize PRAW Reddit client."""
        try:
            import praw
        except ImportError:
            self.logger.error("PRAW not installed. Run: pip install praw")
            return False

        client_id = os.environ.get("REDDIT_CLIENT_ID")
        client_secret = os.environ.get("REDDIT_CLIENT_SECRET")

        if not client_id or not client_secret:
            self.logger.error(
                "REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET must be set. "
                "Create an app at https://www.reddit.com/prefs/apps/"
            )
            return False

        try:
            self._reddit = praw.Reddit(
                client_id=client_id,
                client_secret=client_secret,
                user_agent="amazon-ai-deals:coupon-scanner:v1.0 (by /u/nabstash)",
            )
            # Verify connection with a simple read
            self._reddit.read_only = True
            self.logger.info("Reddit PRAW client initialized successfully")
            return True
        except Exception as e:
            self.logger.error(f"Failed to initialize Reddit client: {e}")
            return False

    def scrape(self) -> list[CouponDeal]:
        """Scrape Reddit for Amazon promo codes."""
        self.logger.info("Scraping Reddit for Amazon promo codes...")

        if not self._init_reddit():
            self.logger.error("Cannot scrape Reddit: PRAW not initialized")
            return []

        all_coupons: list[CouponDeal] = []

        for subreddit_name in TARGET_SUBREDDITS:
            try:
                coupons = self._scrape_subreddit(subreddit_name)
                all_coupons.extend(coupons)
                self.logger.info(
                    f"r/{subreddit_name}: {len(coupons)} coupon codes found"
                )
            except Exception as e:
                self.logger.warning(f"Error scraping r/{subreddit_name}: {e}")
                continue

        # Also search across Reddit for recent Amazon promo code posts
        search_coupons = self._search_reddit()
        all_coupons.extend(search_coupons)
        self.logger.info(f"Reddit search: {len(search_coupons)} codes")

        unique = self.deduplicate_coupons(all_coupons)
        self.logger.info(f"Reddit total: {len(unique)} unique coupon codes")
        return unique

    def _scrape_subreddit(self, subreddit_name: str) -> list[CouponDeal]:
        """Scrape a single subreddit for Amazon promo codes."""
        coupons = []

        try:
            subreddit = self._reddit.subreddit(subreddit_name)

            # Get hot and new posts
            posts = []
            try:
                posts.extend(list(subreddit.hot(limit=POSTS_PER_SUBREDDIT)))
            except Exception as e:
                self.logger.warning(f"Error fetching hot posts from r/{subreddit_name}: {e}")

            try:
                posts.extend(list(subreddit.new(limit=POSTS_PER_SUBREDDIT)))
            except Exception as e:
                self.logger.warning(f"Error fetching new posts from r/{subreddit_name}: {e}")

            # Deduplicate posts by ID
            seen_ids = set()
            unique_posts = []
            for post in posts:
                if post.id not in seen_ids:
                    seen_ids.add(post.id)
                    unique_posts.append(post)

            for post in unique_posts:
                post_coupons = self._process_post(post, subreddit_name)
                coupons.extend(post_coupons)

        except Exception as e:
            self.logger.error(f"Failed to access r/{subreddit_name}: {e}")

        return coupons

    def _search_reddit(self) -> list[CouponDeal]:
        """Search Reddit for Amazon promo code posts."""
        coupons = []
        search_queries = [
            "amazon promo code",
            "amazon coupon code",
            "amazon discount code checkout",
        ]

        for query in search_queries:
            try:
                results = self._reddit.subreddit("all").search(
                    query,
                    sort="new",
                    time_filter="week",
                    limit=25,
                )
                for post in results:
                    post_coupons = self._process_post(post, f"search:{post.subreddit.display_name}")
                    coupons.extend(post_coupons)
            except Exception as e:
                self.logger.warning(f"Search error for '{query}': {e}")
                continue

        return coupons

    def _process_post(self, post, subreddit_name: str) -> list[CouponDeal]:
        """Process a single Reddit post for coupon codes."""
        coupons = []

        # Skip posts below minimum score
        if post.score < MIN_SCORE:
            return []

        # Combine title + selftext + URL for analysis
        combined_text = f"{post.title} {post.selftext or ''} {post.url or ''}"

        # Must mention Amazon
        if not re.search(r'amazon', combined_text, re.IGNORECASE):
            return []

        # Extract codes from post
        codes = self.extract_codes(combined_text)

        # Also check top-level comments for codes (limited to avoid rate limits)
        comment_codes = self._extract_codes_from_comments(post)
        codes.extend(comment_codes)

        if not codes:
            return []

        # Remove duplicates
        codes = list(set(codes))

        # Extract ASINs from post
        asins = self.extract_asins(combined_text)
        asin = asins[0] if asins else None

        # Extract expiry if mentioned
        expires = self._extract_expiry(combined_text)

        # Calculate post age in hours
        post_time = datetime.fromtimestamp(post.created_utc, tz=timezone.utc)
        hours_old = (datetime.now(timezone.utc) - post_time).total_seconds() / 3600

        # Build permalink
        permalink = f"https://www.reddit.com{post.permalink}"

        for code in codes:
            confidence = self.calculate_confidence(
                source="reddit",
                has_asin=bool(asin),
                community_upvotes=max(0, post.score),
                hours_old=hours_old,
                has_expiry=bool(expires),
            )

            coupons.append(CouponDeal(
                coupon_code=code,
                source="reddit",
                source_url=permalink,
                asin=asin,
                product_title=post.title[:200] if post.title else None,
                expires_at=expires,
                confidence=confidence,
                community_upvotes=max(0, post.score),
                raw_text=combined_text[:500],
            ))

        return coupons

    def _extract_codes_from_comments(self, post) -> list[str]:
        """Extract coupon codes from top-level comments."""
        codes = []
        try:
            # Only fetch a few top comments to avoid rate limits
            post.comment_sort = "best"
            post.comments.replace_more(limit=0)  # Don't expand "load more"
            for comment in post.comments[:10]:  # Top 10 comments only
                if hasattr(comment, 'body'):
                    comment_codes = self.extract_codes(comment.body)
                    codes.extend(comment_codes)
        except Exception as e:
            self.logger.debug(f"Error fetching comments: {e}")
        return codes

    def _extract_expiry(self, text: str) -> Optional[str]:
        """Extract expiry date from Reddit post text."""
        patterns = [
            r'[Ee]nds?\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'[Ee]xpires?\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'[Vv]alid\s+(?:until|through|thru)\s+(\w+\s+\d{1,2}(?:,?\s*\d{4})?)',
            r'(?:expires?|ends?)\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)',
            r'(?:good|valid)\s+(?:until|through|thru|till)\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)',
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return self._parse_date(match.group(1))
        return None

    def _parse_date(self, date_str: str) -> Optional[str]:
        """Parse date string to ISO format."""
        # Try named month formats
        named_formats = [
            "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y",
            "%B %d", "%b %d",
        ]
        for fmt in named_formats:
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

        # Try numeric formats (M/D, M/D/YY, M/D/YYYY)
        numeric_formats = ["%m/%d/%Y", "%m/%d/%y", "%m/%d"]
        for fmt in numeric_formats:
            try:
                dt = datetime.strptime(date_str.strip(), fmt)
                if dt.year == 1900:
                    now = datetime.now(timezone.utc)
                    dt = dt.replace(year=now.year)
                return dt.replace(tzinfo=timezone.utc).isoformat()
            except ValueError:
                continue

        return None
