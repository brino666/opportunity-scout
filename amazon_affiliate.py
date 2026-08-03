"""
amazon_affiliate.py — Amazon affiliate link injection for articles.

Two modes, used automatically in priority order:

  1. PAAPI mode  — requires AMAZON_ACCESS_KEY + AMAZON_SECRET_KEY + AMAZON_ASSOCIATE_TAG
                   Live search; returns whatever Amazon has in stock today.
                   (Amazon requires 10 qualifying sales before granting API access.)

  2. LLM mode   — requires AMAZON_ASSOCIATE_TAG only
                   Claude picks the 2-3 best-known books for the topic from training
                   knowledge. No API call, works immediately. Since the model's guessed
                   ASIN isn't verified against Amazon's real catalog, links are built as
                   a search-results page for the title (amazon.com/s?k=...&tag=yourtag-20)
                   rather than a direct product page — a wrong-but-valid-length ASIN would
                   otherwise silently link to some unrelated real product.

Either way, articles get a "Recommended Reading" affiliate section appended automatically.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import requests

from config import (
    AMAZON_ACCESS_KEY,
    AMAZON_ASSOCIATE_TAG,
    AMAZON_MARKETPLACE,
    AMAZON_REGION,
    AMAZON_SECRET_KEY,
    LLM_FAST,
    HAS_ANTHROPIC,
    HAS_OPENAI,
)

logger = logging.getLogger("income_agents.amazon_affiliate")


# ---------------------------------------------------------------------------
# Mode 1 — Amazon Product Advertising API 5.0 (SigV4 signed)
# ---------------------------------------------------------------------------

_PAAPI_HOST = f"webservices.{AMAZON_MARKETPLACE}"
_PAAPI_URL  = f"https://{_PAAPI_HOST}/paapi5/searchitems"
_SERVICE    = "ProductAdvertisingAPI"
_TARGET     = "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems"


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date_stamp: str, region: str, service: str) -> bytes:
    k = _sign(("AWS4" + secret).encode("utf-8"), date_stamp)
    k = _sign(k, region)
    k = _sign(k, service)
    k = _sign(k, "aws4_request")
    return k


def _paapi_search(keyword: str, max_results: int) -> list[dict[str, str]]:
    """Live PAAPI search — only called when full credentials are present."""
    now = datetime.now(timezone.utc)
    amz_date  = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    payload = {
        "Keywords": keyword,
        "PartnerTag": AMAZON_ASSOCIATE_TAG,
        "PartnerType": "Associates",
        "Marketplace": f"https://{AMAZON_MARKETPLACE}",
        "SearchIndex": "Books",
        "ItemCount": min(max_results, 10),
        "Resources": [
            "ItemInfo.Title",
            "ItemInfo.ByLineInfo",
            "Offers.Listings.Price",
        ],
    }
    body     = json.dumps(payload, separators=(",", ":"))
    body_hash = hashlib.sha256(body.encode()).hexdigest()

    canonical_headers = (
        f"content-encoding:amz-1.0\n"
        f"content-type:application/json; charset=utf-8\n"
        f"host:{_PAAPI_HOST}\n"
        f"x-amz-date:{amz_date}\n"
        f"x-amz-target:{_TARGET}\n"
    )
    signed_headers = "content-encoding;content-type;host;x-amz-date;x-amz-target"
    canonical_request = "\n".join([
        "POST", "/paapi5/searchitems", "",
        canonical_headers, signed_headers, body_hash,
    ])
    credential_scope = f"{date_stamp}/{AMAZON_REGION}/{_SERVICE}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, credential_scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    sig_key   = _signing_key(AMAZON_SECRET_KEY, date_stamp, AMAZON_REGION, _SERVICE)
    signature = hmac.new(sig_key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    auth = (
        f"AWS4-HMAC-SHA256 "
        f"Credential={AMAZON_ACCESS_KEY}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )
    headers = {
        "content-encoding": "amz-1.0",
        "content-type": "application/json; charset=utf-8",
        "host": _PAAPI_HOST,
        "x-amz-date": amz_date,
        "x-amz-target": _TARGET,
        "Authorization": auth,
    }

    r = requests.post(_PAAPI_URL, headers=headers, data=body, timeout=10)
    r.raise_for_status()
    items = r.json().get("SearchResult", {}).get("Items") or []

    results = []
    for item in items:
        asin  = item.get("ASIN", "")
        info  = item.get("ItemInfo", {})
        title = (info.get("Title", {}).get("DisplayValue") or "").strip()
        authors = [
            c.get("Name", "")
            for c in (info.get("ByLineInfo", {}).get("Contributors") or [])
            if c.get("RoleType") == "author"
        ]
        listing = ((item.get("Offers", {}).get("Listings") or [{}])[0])
        price   = listing.get("Price", {}).get("DisplayAmount", "")
        if title and asin:
            results.append({
                "title":  title,
                "author": ", ".join(authors) or "Unknown",
                "asin":   asin,
                "price":  price,
                "url":    _affiliate_url(asin),
            })
    return results[:max_results]


# ---------------------------------------------------------------------------
# Mode 2 — LLM-based ASIN lookup (no API credentials needed)
# ---------------------------------------------------------------------------

_LLM_BOOK_PROMPT = """\
You are an Amazon book expert. Given a technical article topic, suggest the
2-3 best books a developer would buy to go deeper on it.

IMPORTANT: Only recommend books that actually exist on Amazon with a real ASIN.
Do NOT invent ASINs — if you are not certain of an ASIN, omit that book.

Topic: {keyword}

Return ONLY a JSON array of objects. Each object must have:
  title   — exact book title as sold on Amazon
  author  — primary author's full name
  asin    — 10-character Amazon ASIN (e.g. "0135957052")
  reason  — one sentence: why this book fits this topic

Example:
[
  {{"title": "Designing Data-Intensive Applications", "author": "Martin Kleppmann",
    "asin": "1449373321", "reason": "Covers distributed systems in depth."}}
]
"""


def _llm_book_search(keyword: str, max_results: int) -> list[dict[str, str]]:
    """Ask the LLM for relevant book ASINs — no Amazon credentials required."""
    prompt = _LLM_BOOK_PROMPT.format(keyword=keyword)

    raw: str = ""
    if HAS_ANTHROPIC:
        import anthropic
        from config import ANTHROPIC_API_KEY
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(
            model=LLM_FAST,
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = msg.content[0].text if msg.content else ""
    elif HAS_OPENAI:
        import openai
        client = openai.OpenAI()
        resp = client.chat.completions.create(
            model=LLM_FAST,
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.choices[0].message.content or ""

    if not raw:
        return []

    # Strip markdown fences if present
    import re
    raw = re.sub(r"```(?:json)?", "", raw).strip().strip("`").strip()

    try:
        books_raw: list[dict] = json.loads(raw)
    except json.JSONDecodeError:
        logger.debug("LLM book response was not valid JSON: %s", raw[:200])
        return []

    results = []
    for b in books_raw[:max_results]:
        asin = (b.get("asin") or "").strip()
        title = (b.get("title") or "").strip()
        if not asin or not title or len(asin) != 10:
            continue
        results.append({
            "title":  title,
            "author": b.get("author", ""),
            "asin":   asin,        # kept for reference only — not verified, so not used for the link
            "price":  "",          # unknown without the API
            "url":    _affiliate_search_url(title, b.get("author", "")),
        })

    logger.info("LLM suggested %d book(s) for %r", len(results), keyword)
    return results


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _affiliate_url(asin: str) -> str:
    return (
        f"https://www.amazon.com/dp/{asin}"
        f"?tag={AMAZON_ASSOCIATE_TAG}&linkCode=ogi&th=1&psc=1"
    )


def _affiliate_search_url(title: str, author: str = "") -> str:
    """
    Search-results link instead of a direct product page. Used for LLM-mode
    results specifically, where the ASIN came from the model's memory, not a
    real lookup — a wrong-but-valid-length ASIN is a real product page, just
    the wrong one, which would send readers to some unrelated item. A search
    link for the real title still earns affiliate credit on any resulting
    purchase without needing a verified ASIN.
    """
    query = f"{title} {author}".strip()
    return (
        f"https://www.amazon.com/s?k={quote_plus(query)}"
        f"&tag={AMAZON_ASSOCIATE_TAG}&linkCode=ogi&th=1&psc=1"
    )


def search_books(keyword: str, max_results: int = 2) -> list[dict[str, str]]:
    """
    Return up to *max_results* Amazon book dicts for *keyword*.

    Tries PAAPI first (if fully configured), falls back to LLM-based lookup.
    Returns [] if AMAZON_ASSOCIATE_TAG is not set.
    """
    if not AMAZON_ASSOCIATE_TAG:
        logger.debug("AMAZON_ASSOCIATE_TAG not set — affiliate links disabled")
        return []

    if AMAZON_ACCESS_KEY and AMAZON_SECRET_KEY:
        try:
            books = _paapi_search(keyword, max_results)
            if books:
                logger.info("PAAPI mode: %d book(s)", len(books))
                return books
        except Exception as exc:
            logger.warning("PAAPI search failed, falling back to LLM mode: %s", exc)

    # Fall back to LLM-based ASIN lookup
    return _llm_book_search(keyword, max_results)


def books_to_markdown(books: list[dict[str, str]], intro: str = "") -> str:
    """
    Format book dicts as a markdown "Recommended Reading" section.

    Example output:

        ---

        ## 📚 Recommended Reading

        > Want to go deeper? These are worth it:

        - **[Designing Data-Intensive Applications](https://amazon.com/dp/1449373321?tag=...)** by Martin Kleppmann
    """
    if not books:
        return ""

    lines = ["\n\n---\n", "## 📚 Recommended Reading\n"]
    if intro:
        lines.append(f"> {intro}\n")

    for b in books:
        price_part  = f" — {b['price']}" if b.get("price") else ""
        author_part = f" by {b['author']}" if b.get("author") else ""
        lines.append(f"- **[{b['title']}]({b['url']})**{author_part}{price_part}")

    lines.append(
        "\n*These are affiliate links — if you buy through them I earn a small "
        "commission at no extra cost to you.*"
    )
    return "\n".join(lines)
