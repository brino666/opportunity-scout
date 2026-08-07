"""
scouts.py - data collection using only official, documented APIs.

Every source here explicitly invites programmatic access:
  - HN Algolia: Hacker News search API, 100% free, no key
  - Brave Search API: free developer tier (2 000 req/month)

No web scraping. No Playwright. No unauthorized access.
"""

from __future__ import annotations

import datetime
import logging
import re
import time
from pathlib import Path
from typing import Any

import requests

from config import (
    BRAVE_API_KEY,
    FOCUS_AREAS,
    GITHUB_TOKEN,
    MAX_SAAS_IDEAS_PER_RUN,
    MAX_SEO_TOPICS_PER_RUN,
)

logger = logging.getLogger("income_agents.scouts")

# ---------------------------------------------------------------------------
# ScanKit market intelligence — surfaces demand signals relevant to the
# brianox8/ScanKit product (SBOM, dependency scanning, code security, supply
# chain) so the pipeline can feed feature ideas and content back to ScanKit.
# ---------------------------------------------------------------------------

SCANKIT_HN_QUERIES = [
    "Ask HN dependency vulnerability scanning",
    "Ask HN SBOM software bill of materials",
    "Ask HN supply chain security",
    "Ask HN static code analysis tool",
    "Ask HN software composition analysis",
    "Ask HN CVE dependency checker",
    "Ask HN license compliance open source",
    "Ask HN alternatives to snyk",
    "Ask HN alternatives to dependabot",
    "Ask HN security scanning CI",
    "Ask HN SAST tool small team",
    "Ask HN open source vulnerability scanner",
]

SCANKIT_SEO_TOPICS = [
    "dependency vulnerability scanning for developers",
    "SBOM generation open source",
    "software composition analysis free",
    "CVE scanner for npm packages",
    "static code analysis indie developer",
    "supply chain security small team",
    "alternatives to Snyk free tier",
    "dependency security scanning CI CD",
    "open source license compliance tool",
]


def scout_scankit_opportunities(max_results: int = 10) -> list[dict[str, Any]]:
    """
    Surface demand signals relevant to ScanKit — SBOM, dependency scanning,
    static analysis, supply-chain security.  Returns opportunities shaped for
    the income-agents pipeline (source='scankit_market').
    """
    try:
        import sqlite3 as _sq
        _con = _sq.connect(str(Path(__file__).parent / "income_agents.db"))
        _seen_urls: set[str] = {
            r[0] for r in _con.execute(
                "SELECT url FROM opportunities WHERE source='scankit_market'"
            ).fetchall()
        }
        _con.close()
    except Exception:
        _seen_urls = set()

    results: list[dict] = []

    # --- HN demand signals ---
    hits = _hn_collect(
        queries=SCANKIT_HN_QUERIES,
        seen_urls=_seen_urls,
        seen_titles=set(),
        want=max(1, max_results - 2),
        max_age_days=180,
        min_score=0,
        require_focus=False,
    )
    for hit in hits:
        title = hit.get("title", "")
        url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
        score = hit.get("points", 0) or 0
        ts = hit.get("created_at_i", 0)
        post_date = datetime.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d") if ts else "unknown"
        results.append({
            "type": "saas",
            "source": "scankit_market",
            "title": f"ScanKit market signal: {title}",
            "description": (
                f"HN post ({post_date}, {score} pts) about a problem ScanKit addresses directly. "
                "Consider: answering this thread with ScanKit, writing a targeted article, "
                "or using it as a feature-request signal."
            ),
            "keyword": title,
            "gap_score": min(100, max(10, score)),
            "sample_urls": [url],
            "hn_url": url,
        })

    # --- Brave SEO gaps ---
    if BRAVE_API_KEY and len(results) < max_results:
        for topic in SCANKIT_SEO_TOPICS[:max_results - len(results)]:
            data = _get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": topic, "count": 5, "freshness": "pm"},
                headers={"Accept": "application/json", "X-Subscription-Token": BRAVE_API_KEY},
            )
            if not data:
                time.sleep(0.3)
                continue
            web = data.get("web", {}).get("results", [])
            gap_score = max(0, 100 - len(web) * 15)
            if gap_score >= 25:
                results.append({
                    "type": "seo",
                    "source": "scankit_market",
                    "title": f"ScanKit SEO gap: {topic}",
                    "description": (
                        f"Brave returned only {len(web)} fresh results for '{topic}'. "
                        "A ScanKit-focused article here has low competition and a warm audience."
                    ),
                    "keyword": topic,
                    "gap_score": gap_score,
                    "sample_urls": [r.get("url") for r in web[:3]],
                })
            time.sleep(0.35)

    logger.info("ScanKit scout: %d market signals found", len(results))
    return results[:max_results]

_HEADERS_BASE = {"User-Agent": "income-agents/1.0 (autonomous income research; contact via github)"}


def _get(url: str, params: dict | None = None, headers: dict | None = None, timeout: int = 10) -> dict | list | None:
    h = {**_HEADERS_BASE, **(headers or {})}
    try:
        r = requests.get(url, params=params, headers=h, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.HTTPError as e:
        logger.warning("HTTP %s from %s", e.response.status_code, url)
    except Exception as e:
        logger.warning("Scout fetch failed (%s): %s", url, e)
    return None


# ---------------------------------------------------------------------------
# SEO Content Scout - Brave Search API + HN Algolia (both free)
# ---------------------------------------------------------------------------

HN_CONTENT_QUERIES = [
    "Ask HN looking for tool",
    "Ask HN is there a way to",
    "Ask HN does anyone know software",
    "what's the best way to automate",
    "looking for a SaaS that",
    "Ask HN best library for",
    "Ask HN how do you handle",
    "Ask HN how do you manage",
    "Ask HN alternatives to",
    "Ask HN open source alternative",
    "Ask HN self hosted alternative",
    "Ask HN what do you use for",
    "Ask HN is there a free",
    "Ask HN cheapest way to",
    "Ask HN which framework",
]

SEO_SEED_TOPICS = [
    f"{area} tutorial" for area in FOCUS_AREAS
] + [
    f"best {area} tools" for area in FOCUS_AREAS
] + [
    f"how to automate {area}" for area in FOCUS_AREAS
]


def _hn_search_page(query: str, tags: str = "story", page: int = 0) -> tuple[list[dict], int]:
    """
    Fetch one page of HN results sorted newest-first.
    Returns (hits, total_pages).
    """
    data = _get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={"query": query, "tags": tags, "hitsPerPage": 20, "page": page},
    )
    if not data:
        return [], 0
    nb_pages = data.get("nbPages", 1)
    return data.get("hits", []), nb_pages


def _hn_collect(
    queries: list[str],
    seen_urls: set[str],
    seen_titles: set[str],
    want: int = 10,
    max_age_days: int = 1095,   # 3 years hard stop
    min_score: int = 0,
    require_focus: bool = False,
) -> list[dict]:
    """
    Page through HN results newest-first across all queries until `want`
    unique hits are collected or every query has been exhausted back to
    max_age_days.  Returns hits in descending date order.
    """
    cutoff_ts = int((datetime.datetime.utcnow() - datetime.timedelta(days=max_age_days)).timestamp())
    results: list[dict] = []
    # Track per-query page position
    query_pages: dict[str, int] = {q: 0 for q in queries}
    query_done: dict[str, bool] = {q: False for q in queries}

    while len(results) < want and not all(query_done.values()):
        made_progress = False
        for query in queries:
            if query_done[query] or len(results) >= want:
                continue
            page = query_pages[query]
            hits, nb_pages = _hn_search_page(query, page=page)
            query_pages[query] = page + 1
            if page + 1 >= nb_pages:
                query_done[query] = True

            for hit in hits:
                ts = hit.get("created_at_i", 0)
                if ts and ts < cutoff_ts:
                    query_done[query] = True  # gone past max age for this query
                    break
                title = hit.get("title", "")
                url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                if not title or title in seen_titles or url in seen_urls:
                    continue
                if require_focus and not any(fa.lower() in title.lower() for fa in FOCUS_AREAS):
                    continue
                score = hit.get("points", 0) or 0
                if score < min_score:
                    continue
                seen_titles.add(title)
                seen_urls.add(url)
                results.append(hit)
                made_progress = True
                if len(results) >= want:
                    break

            time.sleep(0.2)  # be polite to the free API

        if not made_progress:
            break  # nothing new on any query — stop

    return results


def scout_seo_content() -> list[dict[str, Any]]:
    """
    Find SEO content opportunities, newest-first, up to MAX_SEO_TOPICS_PER_RUN.
    1. Brave Search API — keyword gap analysis (past-month freshness filter).
    2. HN Algolia — 'Ask HN' demand signals, paged newest-first until we have enough.
    """
    results: list[dict] = []

    # --- Brave Search API ---
    if BRAVE_API_KEY:
        for topic in SEO_SEED_TOPICS[:MAX_SEO_TOPICS_PER_RUN]:
            data = _get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": topic, "count": 5, "freshness": "pm"},
                headers={"Accept": "application/json", "X-Subscription-Token": BRAVE_API_KEY},
            )
            if not data:
                time.sleep(0.3)
                continue
            web = data.get("web", {}).get("results", [])
            freshness_count = len(web)
            gap_score = max(0, 100 - freshness_count * 15)
            if gap_score >= 30:
                results.append({
                    "source": "brave",
                    "title": f"Content gap: {topic}",
                    "description": f"Brave returned only {freshness_count} fresh results for '{topic}'. "
                                   "A well-optimised article here has low competition.",
                    "keyword": topic,
                    "gap_score": gap_score,
                    "sample_urls": [r.get("url") for r in web[:3]],
                })
            time.sleep(0.35)
    else:
        logger.info("SEO Brave scout skipped — set BRAVE_API_KEY for keyword gap analysis")

    # --- HN Algolia: newest-first, stop at 10 valid results ---
    try:
        import sqlite3 as _sq
        _con = _sq.connect(str(Path(__file__).parent / "income_agents.db"))
        _seen_urls: set[str] = {
            r[0] for r in _con.execute("SELECT url FROM opportunities WHERE type='seo'").fetchall()
        }
        _con.close()
    except Exception:
        _seen_urls = set()

    want = max(0, MAX_SEO_TOPICS_PER_RUN - len(results))
    if want > 0:
        hits = _hn_collect(
            queries=HN_CONTENT_QUERIES,
            seen_urls=_seen_urls,
            seen_titles=set(),
            want=want,
            max_age_days=42,
            min_score=0,
            require_focus=False,
        )
        for hit in hits:
            title = hit.get("title", "")
            # "Show HN"/"Launch HN" posts usually link out to an external project —
            # that's what sample_urls carries. The real discussion thread is a
            # different URL and must be kept separately, or it's lost entirely
            # (this is what write_article needs to credit/link back to the source).
            hn_url = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
            url = hit.get("url") or hn_url
            score = hit.get("points", 0) or 0
            ts = hit.get("created_at_i", 0)
            post_date = datetime.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d") if ts else "unknown"
            results.append({
                "source": "hn",
                "title": f"HN demand signal: {title}",
                "description": f"HN post ({post_date}) with {score} points asking about tooling. "
                               "Write a definitive guide targeting this query.",
                "keyword": title,
                "gap_score": min(100, score),
                "sample_urls": [url],
                "hn_url": hn_url,
            })

    logger.info("SEO scout: %d opportunities found", len(results))
    return results[:MAX_SEO_TOPICS_PER_RUN]


# ---------------------------------------------------------------------------
# SaaS Idea Scout - HN Algolia 'Ask HN' + GitHub Trending
# ---------------------------------------------------------------------------

_SAAS_HN_QUERIES = [
    "Ask HN: Is there a tool",
    "Ask HN: Does anyone have a",
    "Ask HN: Looking for software",
    "Ask HN: What do you use for",
    "Ask HN: Any good alternatives to",
]


def scout_saas_ideas() -> list[dict[str, Any]]:
    """
    Find SaaS ideas newest-first, paging back until MAX_SAAS_IDEAS_PER_RUN
    valid results are collected or posts go older than 3 years.
    """
    try:
        import sqlite3 as _sq
        _con = _sq.connect(str(Path(__file__).parent / "income_agents.db"))
        _seen_urls: set[str] = {
            r[0] for r in _con.execute("SELECT url FROM opportunities WHERE type='saas'").fetchall()
        }
        _con.close()
    except Exception:
        _seen_urls = set()

    hits = _hn_collect(
        queries=_SAAS_HN_QUERIES,
        seen_urls=_seen_urls,
        seen_titles=set(),
        want=MAX_SAAS_IDEAS_PER_RUN,
        max_age_days=28,
        min_score=10,
        require_focus=False,
    )

    results = []
    for hit in hits:
        title = hit.get("title", "")
        # Same distinction as scout_seo_content: an Ask HN post can link out to
        # something else while asking the actual question. The whole point of
        # this pipeline is going back to whoever asked — losing the real thread
        # URL would make that impossible, so keep it separately, always.
        hn_url = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
        url = hit.get("url") or hn_url
        score = hit.get("points", 0) or 0
        ts = hit.get("created_at_i", 0)
        post_date = datetime.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d") if ts else "unknown"
        results.append({
            "source": "hn",
            "title": title,
            "description": f"HN post ({post_date}) with {score} points. High engagement = real demand.",
            "url": url,
            "hn_url": hn_url,
            "demand_score": min(100, score),
        })

    logger.info("SaaS scout: %d ideas found", len(results))
    return results


# ---------------------------------------------------------------------------
# GitHub Bounty Scout — the discovery-and-filter step add-bounty was always
# missing. Searches GitHub's own public issue-search API for bounty-labeled
# issues across many repos at once, then screens out the obvious junk with
# real, checkable signals (archived repos, dead repos, no traction) before
# anything reaches a human. This does NOT decide anything is worth working —
# it only narrows a large, noisy field down to a short, plausible list.
#
# Stored under a SEPARATE opportunity type ("bounty_candidate", not "bounty")
# on purpose: `work --type bounty` / `run` only ever pick up type="bounty"
# rows, so nothing this scout finds can ever get auto-worked. Actually
# authorizing one still requires the same explicit `add-bounty --url ...`
# step as before -- this only removes the manual browsing/screening labor,
# not the human decision to commit real time to a specific one.
# ---------------------------------------------------------------------------

GITHUB_BOUNTY_LABEL_QUERIES = [
    'label:"💎 Bounty" state:open type:issue',   # Algora's own label convention — real, escrowed money
    'label:bounty state:open type:issue',        # generic "bounty" label used by many other repos/trackers
]

MIN_REPO_STARS = 20          # filters out brand-new/no-traction throwaway repos
MAX_REPO_INACTIVITY_DAYS = 180  # a bounty on a dead repo won't get reviewed or paid, however real the label

_BOUNTY_AMOUNT_RE = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)")


def _extract_bounty_amount(*texts: str) -> float:
    """Best-effort $ amount extraction from label text/title. Returns 0 if none found."""
    for text in texts:
        m = _BOUNTY_AMOUNT_RE.search(text or "")
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    return 0.0


def scout_github_bounties(max_results: int = 15) -> list[dict[str, Any]]:
    """
    Search GitHub's public issue-search API for bounty-labeled issues across
    many repos, fetch real repo-health signals for each candidate, and filter
    out the obvious junk. Returns a short list of plausible candidates —
    never auto-added to the real work queue, see module docstring above.
    """
    gh_headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        gh_headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

    try:
        import sqlite3 as _sq
        _con = _sq.connect(str(Path(__file__).parent / "income_agents.db"))
        _seen_urls: set[str] = {
            r[0] for r in _con.execute(
                "SELECT url FROM opportunities WHERE type='bounty_candidate'"
            ).fetchall()
        }
        _con.close()
    except Exception:
        _seen_urls = set()

    raw_hits: list[dict] = []
    raw_hit_urls: set[str] = set()
    for query in GITHUB_BOUNTY_LABEL_QUERIES:
        data = _get(
            "https://api.github.com/search/issues",
            params={"q": query, "sort": "created", "order": "desc", "per_page": 30},
            headers=gh_headers,
        )
        if not data:
            continue
        # An issue carrying both the "💎 Bounty" and generic "bounty" labels
        # matches both queries -- dedupe within this run, not just against
        # previous ones, or it'd get processed (and possibly counted) twice.
        for item in data.get("items", []):
            url = item.get("html_url", "")
            if url and url not in raw_hit_urls:
                raw_hit_urls.add(url)
                raw_hits.append(item)
        time.sleep(0.5)  # stay well clear of the search API's tighter rate limit

    repo_cache: dict[str, dict | None] = {}
    results: list[dict[str, Any]] = []

    # Tracked separately from "filtered out for being low-quality" on purpose —
    # a rate-limited repo lookup and a genuinely dead repo both end up skipped,
    # but they mean completely different things. Without this, "0 candidates"
    # looks identical whether nothing real was found or every single lookup
    # silently failed -- exactly what happened on a real run with no
    # GITHUB_TOKEN set (60 unauthenticated requests/hour is easy to exhaust).
    already_seen = 0
    lookup_failed = 0

    for hit in raw_hits:
        html_url = hit.get("html_url", "")
        if not html_url or html_url in _seen_urls:
            already_seen += 1
            continue

        repo_api_url = hit.get("repository_url", "")
        if not repo_api_url:
            continue

        if repo_api_url not in repo_cache:
            repo_cache[repo_api_url] = _get(repo_api_url, headers=gh_headers)
            time.sleep(0.2)
        repo = repo_cache[repo_api_url]
        if not repo:
            lookup_failed += 1
            continue  # couldn't fetch repo health signals — skip rather than guess

        # Real, checkable legitimacy signals — not a guess about the specific listing.
        if repo.get("archived"):
            continue
        if (repo.get("stargazers_count") or 0) < MIN_REPO_STARS:
            continue
        pushed_at = repo.get("pushed_at", "")
        if pushed_at:
            pushed_dt = datetime.datetime.strptime(pushed_at, "%Y-%m-%dT%H:%M:%SZ")
            if (datetime.datetime.utcnow() - pushed_dt).days > MAX_REPO_INACTIVITY_DAYS:
                continue  # repo looks abandoned — a real label won't get reviewed or paid here

        labels = [l.get("name", "") for l in hit.get("labels", [])]
        amount = _extract_bounty_amount(" ".join(labels), hit.get("title", ""))

        results.append({
            "type": "bounty_candidate",
            "source": "github_bounty_scout",
            "title": f"{repo.get('full_name', '?')}: {hit.get('title', '')}",
            "description": (
                f"{repo.get('stargazers_count', 0)}★ repo, last active {pushed_at[:10] or 'unknown'}. "
                f"Labels: {', '.join(labels) or 'none'}. {hit.get('comments', 0)} comment(s) on the issue."
            ),
            "url": html_url,
            "value_usd": amount,
            "repo_stars": repo.get("stargazers_count", 0),
            "repo_pushed_at": pushed_at,
            "issue_comments": hit.get("comments", 0),
        })

    # Rank by $ amount first (when known), then by repo popularity as a rough
    # tiebreaker — neither is a guarantee, just a reasonable default sort.
    results.sort(key=lambda r: (r["value_usd"], r["repo_stars"]), reverse=True)

    logger.info(
        "GitHub bounty scout: %d plausible candidate(s) found (of %d raw hits, "
        "%d already seen, %d repo lookups failed)",
        len(results), len(raw_hits), already_seen, lookup_failed,
    )
    # Unauthenticated GitHub API calls are capped at 60/hour total. If most or
    # all of this run's repo lookups failed, that's almost certainly why —
    # not that every single candidate happened to be junk today.
    unresolved = len(raw_hits) - already_seen
    if unresolved > 0 and lookup_failed >= unresolved * 0.5:
        logger.warning(
            "%d of %d repo lookups failed this run -- that's very likely GitHub's "
            "60-requests/hour UNAUTHENTICATED rate limit, not a lack of real candidates. "
            "Set GITHUB_TOKEN in your .env (no special scopes needed for this) to raise "
            "that to 5000/hour, then try again in a bit.",
            lookup_failed, unresolved,
        )
    return results[:max_results]
