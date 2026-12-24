"""
Social Sentiment Provider
Fetches Reddit + Twitter/X data for social momentum scoring.
"""

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field

import requests

from ..shared.cache import TTLCache

logger = logging.getLogger(__name__)

# ── Positive/Negative Word Lists (Social/Financial) ────────────────────────

SOCIAL_POSITIVE = {
    "moon",
    "mooning",
    "bullish",
    "buy",
    "buying",
    "long",
    "hold",
    "hodl",
    "rocket",
    "🚀",
    "💎",
    "💎🙌",
    "undervalued",
    "cheap",
    "discount",
    "breakout",
    "squeeze",
    "rally",
    "gain",
    "profit",
    "bull",
    "up",
    "strong",
    "beat",
    "upgrade",
    "outperform",
    "accumulate",
}

SOCIAL_NEGATIVE = {
    "bearish",
    "sell",
    "selling",
    "short",
    "overvalued",
    "expensive",
    "dump",
    "dumping",
    "crash",
    "plunge",
    "loss",
    "bear",
    "down",
    "weak",
    "miss",
    "downgrade",
    "underperform",
    "avoid",
    "panic",
    "bagholder",
    "rekt",
    "bubble",
    "scam",
    "fraud",
}

# ── Cache ───────────────────────────────────────────────────────────────────

_SOCIAL_CACHE: TTLCache[dict] = TTLCache(ttl=4 * 3600, namespace="social_sentiment")


def _social_sentiment(text: str) -> float:
    """Simple keyword sentiment for social text. Returns -1.0 to 1.0."""
    if not text:
        return 0.0
    words = set(re.findall(r"\b\w+\b", text.lower()))
    emojis = set(
        re.findall(
            r"[\U0001f600-\U0001f9ff]|[\U0001f300-\U0001f5ff]|[\U0001f680-\U0001f6ff]|[\U0001f900-\U0001f9ff]",
            text,
        )
    )
    all_tokens = words | emojis
    pos = len(all_tokens & SOCIAL_POSITIVE)
    neg = len(all_tokens & SOCIAL_NEGATIVE)
    total = pos + neg
    if total == 0:
        return 0.0
    return (pos - neg) / total


# ── Reddit Provider ────────────────────────────────────────────────────────


@dataclass
class RedditSentiment:
    """Social sentiment from Reddit."""

    ticker: str
    mention_count: int
    sentiment_score: float  # -1.0 to 1.0
    bullish_pct: float  # % of bullish posts
    bearish_pct: float  # % of bearish posts
    top_posts: list[dict] = field(default_factory=list)  # [{title, score, url}]
    subreddits: list[str] = field(default_factory=list)
    cached: bool = False


def fetch_reddit_sentiment(
    ticker: str,
    subreddits: list[str] | None = None,
    limit: int = 25,
) -> RedditSentiment | None:
    """
    Fetch Reddit sentiment for a ticker.
    Uses Reddit's public JSON API (no auth required for read).

    Args:
        ticker: Stock ticker (e.g., "RELIANCE")
        subreddits: Subreddits to search (default: IndianStreetBets, stocks, wallstreetbets)
        limit: Max posts per subreddit

    Returns:
        RedditSentiment or None
    """
    from ..shared.market import is_us

    if subreddits is None:
        subreddits = ["wallstreetbets", "stocks"] if is_us() else ["IndianStreetBets", "stocks"]

    # Strip suffixes for Reddit search
    symbol = ticker if is_us() else ticker.replace(".NS", "").replace(".BO", "")

    cache_k = hashlib.md5(
        f"reddit:{symbol}".encode(), usedforsecurity=False
    ).hexdigest()
    cached = _SOCIAL_CACHE.get(cache_k)
    if cached:
        return RedditSentiment(**cached, cached=True)

    all_posts = []
    sentiments = []
    bullish = 0
    bearish = 0

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }

    # Parallel fetch from all subreddits simultaneously
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _search_subreddit(sub):
        """Search a single subreddit and return posts."""
        posts = []
        try:
            url = f"https://www.reddit.com/r/{sub}/search.json"
            params = {
                "q": symbol,
                "restrict_sr": "on",
                "sort": "new",
                "t": "week",
                "limit": limit,
            }
            resp = requests.get(url, headers=headers, params=params, timeout=15)
            if resp.status_code in (429, 403):
                return posts
            resp.raise_for_status()
            data = resp.json()
            for post in data.get("data", {}).get("children", []):
                p_data = post.get("data", {})
                title = p_data.get("title", "")
                selftext = p_data.get("selftext", "")[:500]
                text = f"{title} {selftext}"
                score = _social_sentiment(text)
                posts.append(
                    {
                        "title": title[:120],
                        "score": p_data.get("score", 0),
                        "url": f"https://reddit.com{p_data.get('permalink', '')}",
                        "subreddit": sub,
                        "sentiment": round(score, 3),
                        "raw_score": score,
                    }
                )
        except (requests.RequestException, KeyError, ValueError) as e:
            logger.debug("Reddit search failed for r/%s: %s", sub, e)
        return posts

    # Run all subreddit searches in parallel (2 workers for 2 subs)
    with ThreadPoolExecutor(max_workers=min(2, len(subreddits))) as executor:
        futures = {executor.submit(_search_subreddit, sub): sub for sub in subreddits}
        for future in as_completed(futures):
            for post in future.result():
                score = post.pop("raw_score")
                sentiments.append(score)
                if score > 0.1:
                    bullish += 1
                elif score < -0.1:
                    bearish += 1
                all_posts.append(post)

    if not sentiments:
        return RedditSentiment(
            ticker=ticker,
            mention_count=0,
            sentiment_score=0.0,
            bullish_pct=0.0,
            bearish_pct=0.0,
            top_posts=[],
            subreddits=[],
            cached=False,
        )

    avg_sentiment = sum(sentiments) / len(sentiments)
    total = bullish + bearish + 1
    bull_pct = bullish / total
    bear_pct = bearish / total

    # Sort by score and take top 5
    all_posts.sort(key=lambda x: abs(x.get("score", 0)), reverse=True)
    top = all_posts[:5]

    result = RedditSentiment(
        ticker=ticker,
        mention_count=len(sentiments),
        sentiment_score=round(avg_sentiment, 3),
        bullish_pct=round(bull_pct, 3),
        bearish_pct=round(bear_pct, 3),
        top_posts=top,
        subreddits=list({p["subreddit"] for p in all_posts}),
        cached=False,
    )

    _SOCIAL_CACHE.set(
        cache_k,
        {
            "ticker": ticker,
            "mention_count": result.mention_count,
            "sentiment_score": result.sentiment_score,
            "bullish_pct": result.bullish_pct,
            "bearish_pct": result.bearish_pct,
            "top_posts": result.top_posts,
            "subreddits": result.subreddits,
        },
    )

    return result


# ── Twitter/X Provider ─────────────────────────────────────────────────────


@dataclass
class TwitterSentiment:
    """Social sentiment from Twitter/X."""

    ticker: str
    mention_count: int
    sentiment_score: float  # -1.0 to 1.0
    avg_retweets: float
    avg_likes: float
    top_tweets: list[dict] = field(default_factory=list)
    cached: bool = False


def _score_tweets(
    ticker: str, tweets: list, cache_k: str, max_results: int
) -> TwitterSentiment:
    """Score a tweet list into TwitterSentiment; cache when non-empty."""
    sentiments = []
    total_retweets = 0
    total_likes = 0
    top_tweets = []

    for tweet in tweets[:max_results]:
        if not isinstance(tweet, dict):
            continue
        text = tweet.get("text") or tweet.get("full_text") or ""
        if not isinstance(text, str):
            text = str(text)
        if not text:
            continue
        sentiments.append(_social_sentiment(text))
        try:
            retweets = int(tweet.get("retweet_count") or tweet.get("retweets") or 0)
            likes = int(
                tweet.get("favorite_count")
                or tweet.get("like_count")
                or tweet.get("likes")
                or 0
            )
        except (TypeError, ValueError):
            retweets = likes = 0
        total_retweets += retweets
        total_likes += likes
        top_tweets.append(
            {
                "text": text[:200],
                "retweets": retweets,
                "likes": likes,
                "sentiment": round(sentiments[-1], 3),
            }
        )

    if not sentiments:
        return TwitterSentiment(
            ticker=ticker,
            mention_count=0,
            sentiment_score=0.0,
            avg_retweets=0,
            avg_likes=0,
            top_tweets=[],
            cached=False,
        )

    n = len(sentiments)
    top_tweets.sort(key=lambda x: x["retweets"] + x["likes"], reverse=True)
    result = TwitterSentiment(
        ticker=ticker,
        mention_count=n,
        sentiment_score=round(sum(sentiments) / n, 3),
        avg_retweets=round(total_retweets / n, 1),
        avg_likes=round(total_likes / n, 1),
        top_tweets=top_tweets[:5],
        cached=False,
    )
    _SOCIAL_CACHE.set(
        cache_k,
        {
            "ticker": ticker,
            "mention_count": result.mention_count,
            "sentiment_score": result.sentiment_score,
            "avg_retweets": result.avg_retweets,
            "avg_likes": result.avg_likes,
            "top_tweets": result.top_tweets,
        },
    )
    return result


def fetch_twitter_sentiment(
    ticker: str,
    api_key: str | None = None,
    max_results: int = 20,
    cookies: tuple | None = None,
) -> TwitterSentiment | None:
    """
    Fetch Twitter/X sentiment for a ticker.
    Primary: GetXAPI/TweetAPI (api_key or env TWITTER_API_KEY).
    Fallback: local ``twitter-cli`` (cookies = env TWITTER_AUTH_TOKEN/CT0).

    Returns:
        TwitterSentiment or None when no source produced data
    """
    from ..shared.market import is_us

    symbol = ticker if is_us() else ticker.replace(".NS", "").replace(".BO", "")
    cache_k = hashlib.md5(
        f"twitter:{symbol}".encode(), usedforsecurity=False
    ).hexdigest()
    cached = _SOCIAL_CACHE.get(cache_k)
    if cached:
        return TwitterSentiment(**cached, cached=True)

    tweets = None
    api_key = api_key or os.environ.get("TWITTER_API_KEY")
    if api_key:
        try:
            url = "https://api.getxapi.com/v2/tweets/search"
            headers = {"Authorization": f"Bearer {api_key}"}
            params = {
                "query": f"${symbol} OR #{symbol} stock",
                "max_results": max_results,
                "sort": "recent",
            }
            resp = requests.get(url, headers=headers, params=params, timeout=10)
            resp.raise_for_status()
            body = resp.json()
            tweets = body.get("data", body.get("tweets", []))
        except (requests.RequestException, KeyError, ValueError) as e:
            logger.warning("Twitter API failed for %s, trying CLI: %s", ticker, e)

    if tweets is None:
        from . import channels

        tweets = channels.twitter_search(
            f"${symbol} OR #{symbol} stock", max_results, cookies
        )

    if tweets is None:
        logger.debug("Twitter: no API key / CLI unavailable, skipping")
        return None
    return _score_tweets(ticker, tweets, cache_k, max_results)


# ── Unified Social Sentiment ───────────────────────────────────────────────


def fetch_social_sentiment(
    ticker: str,
    twitter_api_key: str | None = None,
    subreddits: list[str] | None = None,
    twitter_cookies: tuple | None = None,
) -> dict:
    """
    Fetch social sentiment from Reddit + Twitter with fallback.

    Returns:
        {
            "social_score": float,  # -1.0 to 1.0
            "mention_count": int,
            "source": str,  # "reddit+twitter" | "reddit" | "twitter" | "none"
            "reddit": RedditSentiment | None,
            "twitter": TwitterSentiment | None,
        }
    """
    reddit = fetch_reddit_sentiment(ticker, subreddits)
    twitter = fetch_twitter_sentiment(ticker, twitter_api_key, cookies=twitter_cookies)

    # Weight Reddit more heavily (more relevant for Indian stocks)
    scores = []
    weights = []
    mention_total = 0

    if reddit and reddit.mention_count > 0:
        scores.append(reddit.sentiment_score)
        weights.append(2.0)  # Reddit weighted 2x
        mention_total += reddit.mention_count

    if twitter and twitter.mention_count > 0:
        scores.append(twitter.sentiment_score)
        weights.append(1.0)
        mention_total += twitter.mention_count

    if not scores:
        return {
            "social_score": 0.0,
            "mention_count": 0,
            "source": "none",
            "reddit": None,
            "twitter": None,
        }

    weighted_score = sum(s * w for s, w in zip(scores, weights, strict=True)) / sum(
        weights
    )

    sources = []
    if reddit and reddit.mention_count > 0:
        sources.append("reddit")
    if twitter and twitter.mention_count > 0:
        sources.append("twitter")

    # ── WallstreetBets (free, no key) ──────────────────────────────────
    wsb = None
    try:
        from .free_apis import fetch_wallstreetbets_sentiment

        wsb = fetch_wallstreetbets_sentiment(ticker)
        if wsb and wsb.mention_count > 0:
            scores.append(wsb.sentiment_score)
            weights.append(1.5)  # WSB weighted 1.5x
            mention_total += wsb.mention_count
            sources.append("wsb")
            # Recalculate weighted score
            weighted_score = sum(
                s * w for s, w in zip(scores, weights, strict=True)
            ) / sum(weights)
    except Exception as e:
        logger.info("WSB sentiment fetch failed for %s: %s", ticker, e)

    return {
        "social_score": round(weighted_score, 3),
        "mention_count": mention_total,
        "source": "+".join(sources),
        "reddit": reddit,
        "twitter": twitter,
        "wsb": wsb,
    }
