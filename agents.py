"""
agents.py — LLM-powered agents that turn raw opportunities into real deliverables.

Three agents, each scoped tightly to minimize token spend:

  AnalystAgent   — ranks opportunities by ROI/time/tokens (fast model)
  CodeAgent      — reads a GitHub issue + repo context, writes a solution (capable model)
  ContentAgent   — writes an SEO article given a keyword/topic (capable model)
  SaaSAgent      — turns an HN demand signal into a product spec + code scaffold (capable model)

When no LLM credentials are set, AnalystAgent falls back to deterministic scoring
and the other three agents return None (they cannot produce useful output without LLM).
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import requests

from config import (
    ANTHROPIC_API_KEY,
    FOCUS_AREAS,
    GITHUB_TOKEN,
    HAS_LLM,
    LLM_CAPABLE,
    LLM_FAST,
    OPENAI_API_KEY,
)

logger = logging.getLogger("income_agents.agents")


# ---------------------------------------------------------------------------
# LLM wrapper — Anthropic preferred, OpenAI fallback
# ---------------------------------------------------------------------------

def _call_llm(prompt: str, system: str = "", model: str | None = None, max_tokens: int = 1500) -> str:
    """Single-call LLM helper. Returns empty string on failure."""
    m = model or LLM_FAST
    if ANTHROPIC_API_KEY:
        import anthropic
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msgs = [{"role": "user", "content": prompt}]
        try:
            resp = client.messages.create(
                model=m if "claude" in m else "claude-haiku-4-5",
                max_tokens=max_tokens,
                system=system or "You are a precise, concise assistant. Output only what is asked.",
                messages=msgs,
            )
            if resp.stop_reason == "max_tokens":
                logger.warning(
                    "LLM response hit the max_tokens cap (%d) and was cut off — "
                    "output was truncated. Consider raising max_tokens for this call.",
                    max_tokens,
                )
            else:
                logger.info(
                    "LLM call used %d/%d output tokens (stop_reason=%s)",
                    resp.usage.output_tokens, max_tokens, resp.stop_reason,
                )
            return resp.content[0].text
        except Exception as e:
            logger.warning("Anthropic error: %s", e)
    if OPENAI_API_KEY:
        import openai
        client = openai.OpenAI(api_key=OPENAI_API_KEY)
        om = m if "gpt" in m else "gpt-4o-mini"
        try:
            resp = client.chat.completions.create(
                model=om,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system or "You are a precise, concise assistant."},
                    {"role": "user", "content": prompt},
                ],
            )
            return resp.choices[0].message.content or ""
        except Exception as e:
            logger.warning("OpenAI error: %s", e)
    return ""


def _safe_json(raw: str) -> dict:
    """Strip markdown fences then parse JSON. Falls back to bracket extraction."""
    raw = re.sub(r"```(?:json)?", "", raw).strip().strip("`").strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # LLM sometimes adds preamble text before the JSON object — extract it
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(raw[start:end + 1])
            except json.JSONDecodeError:
                pass
        return {}


# ---------------------------------------------------------------------------
# Analyst Agent — score and rank opportunities
# ---------------------------------------------------------------------------

def _heuristic_roi(opp: dict) -> float:
    """Deterministic fallback score when no LLM is available."""
    value = float(opp.get("value_usd") or opp.get("demand_score") or 30)
    difficulty_map = {"easy": 1.5, "medium": 1.0, "hard": 0.5}
    diff = difficulty_map.get(opp.get("difficulty", "medium"), 1.0)
    return min(100, value * diff * 0.5 + 20)


def score_opportunity(opp: dict) -> float:
    """
    Ask the fast LLM to rate this opportunity 0-100 for ROI vs effort.
    Falls back to deterministic scoring if no LLM.
    """
    if not HAS_LLM:
        return _heuristic_roi(opp)

    prompt = f"""Rate this freelance/content/SaaS opportunity for an AI agent team.
Return ONLY a JSON object with keys:
  roi_score    (0-100 integer, higher = better return on time+tokens invested)
  difficulty   (easy | medium | hard)
  rationale    (one sentence)

Opportunity:
type: {opp.get('type', 'unknown')}
title: {opp.get('title', '')}
description: {opp.get('description', '')[:400]}
estimated value (USD): {opp.get('value_usd', 0)}
source: {opp.get('source', '')}
focus areas we cover: {', '.join(FOCUS_AREAS)}

Be conservative. Prefer quick wins (small bounties, short articles) over ambitious projects."""

    raw = _call_llm(prompt, max_tokens=200)
    parsed = _safe_json(raw)
    return float(parsed.get("roi_score") or _heuristic_roi(opp))


# ---------------------------------------------------------------------------
# Code Agent — GitHub bounty solver
# ---------------------------------------------------------------------------

_GH_HEADERS: dict[str, str] = {"Accept": "application/vnd.github+json", "User-Agent": "income-agents/1.0"}
if GITHUB_TOKEN:
    _GH_HEADERS["Authorization"] = f"Bearer {GITHUB_TOKEN}"


def _fetch_issue_context(issue_url: str) -> dict[str, str]:
    """Fetch issue title + body + repo README excerpt via the GitHub REST API."""
    ctx: dict[str, str] = {}
    try:
        # Convert https://github.com/owner/repo/issues/123 → API URL
        api_url = (
            issue_url
            .replace("https://github.com/", "https://api.github.com/repos/")
        )
        r = requests.get(api_url, headers=_GH_HEADERS, timeout=12)
        r.raise_for_status()
        data = r.json()
        ctx["issue_title"] = data.get("title") or ""
        ctx["issue_body"] = (data.get("body") or "")[:2000]
        repo_api = data.get("repository_url", "")
        if repo_api:
            rr = requests.get(
                f"{repo_api}/readme",
                headers={**_GH_HEADERS, "Accept": "application/vnd.github.raw"},
                timeout=10,
            )
            ctx["readme"] = rr.text[:1500] if rr.ok else ""
    except Exception as e:
        logger.warning("GitHub context fetch failed for %s: %s", issue_url, e)
    return ctx


def solve_bounty(opp: dict) -> dict[str, Any] | None:
    """
    Given a bounty opportunity, fetch the GitHub issue context and call Claude
    Sonnet to produce a code solution + PR description.

    Returns a dict with keys: solution_code, pr_title, pr_body, file_hints, confidence.
    Returns None if LLM is unavailable or issue context cannot be fetched.
    """
    if not HAS_LLM:
        return None

    ctx = _fetch_issue_context(opp.get("url", ""))
    issue_title = ctx.get("issue_title") or opp.get("title", "")
    if not ctx:
        logger.warning("Could not fetch issue context for %s", opp.get("url"))

    system = (
        "You are an expert software engineer. Write clean, well-commented, production-quality code. "
        "Output only valid JSON — no preamble, no markdown fences."
    )
    prompt = f"""Solve this GitHub issue for a bounty reward.

Issue title: {issue_title}
Issue body:
{ctx.get('issue_body', '(not available)')[:1500]}

Repository README (excerpt):
{ctx.get('readme', '(not available)')[:1000]}

Our focus areas: {', '.join(FOCUS_AREAS)}

Produce a JSON object with exactly these keys:
  solution_code  — complete code fix / new file(s) as a single string (use \\n for newlines)
  file_hints     — list of file paths where these changes should live
  pr_title       — short PR title (≤72 chars)
  pr_body        — markdown PR description (what changed, why, how to test)
  confidence     — "high" | "medium" | "low"

Be conservative about confidence. If the issue is unclear, set confidence to "low" and explain in pr_body."""

    # Generous on purpose for a first real test — a truncated bounty solution
    # is worse than an oversized one, and we can't know the real ceiling until
    # we see actual usage logged by _call_llm. 8000 sits just under Sonnet's
    # standard 8192-token output cap; ratchet this down once real runs show
    # what solutions actually need.
    raw = _call_llm(prompt, system=system, model=LLM_CAPABLE, max_tokens=8000)
    parsed = _safe_json(raw)
    if not parsed or not parsed.get("solution_code"):
        # Return raw text as the solution body if JSON parsing failed
        return {
            "solution_code": raw,
            "pr_title": f"Fix: {issue_title[:60]}",
            "pr_body": "AI-generated solution — please review carefully before merging.",
            "file_hints": [],
            "confidence": "low",
        }
    return parsed


# ---------------------------------------------------------------------------
# Content Agent — SEO article writer
# ---------------------------------------------------------------------------

def write_article(opp: dict) -> dict[str, Any] | None:
    """
    Write a complete SEO article for a given keyword/topic opportunity.
    Returns a dict with title, slug, body (markdown), meta_description, tags.

    If Amazon affiliate credentials are configured the article body will have
    a "Recommended Reading" section appended with 2-3 relevant book links.
    """
    if not HAS_LLM:
        return None

    keyword = opp.get("keyword") or opp.get("title", "")
    sample_urls = opp.get("sample_urls") or []

    # "url" is often an external project a Show HN/Launch HN post links to, not
    # the discussion itself — prefer the real thread URL scouts.py now preserves.
    hn_thread_url = opp.get("hn_url") or opp.get("url", "")
    is_hn_source = "news.ycombinator.com" in hn_thread_url
    hn_comment_field = (
        "\n  hn_comment       — 2-3 sentence direct answer to this Ask HN question, ending exactly with "
        '"Full writeup: [ARTICLE_URL]". Be concrete and practical — no filler, no meta-commentary.'
        if is_hn_source else ""
    )

    system = (
        "You are a senior technical content writer. Write engaging, accurate, SEO-optimised articles. "
        "Use markdown. Be opinionated and practical.\n\n"
        "CRITICAL — do not fabricate: you were given only a keyword/topic and possibly a title, not any "
        "real source material. Never invent specific statistics, percentages, benchmark numbers, or pricing "
        "figures you cannot actually verify from what was given to you. Never write first-person or "
        "production-experience claims ('I've seen...', 'In production, we...', 'In my testing...') — you "
        "have none. If the topic names a specific real product/tool/library you were not given documentation "
        "for, do not invent its function names, imports, or API as if it's that product's real interface — "
        "write clearly generic/illustrative pseudocode instead (labelled as such), or discuss the underlying "
        "technique/pattern in general terms rather than asserting specific unverified facts about a named "
        "product. When in doubt, favor accurate and general over specific and invented."
    )
    prompt = f"""Write a complete SEO-optimised article targeting this keyword:

Keyword / topic: {keyword}
Existing top content URLs (write something better / more comprehensive — do not assume you know their contents):
{chr(10).join(sample_urls) or 'None found'}

Our focus areas: {', '.join(FOCUS_AREAS)}

Produce a JSON object with:
  title            — compelling H1 title (include keyword naturally)
  slug             — URL-friendly slug
  meta_description — 150-char SEO description
  tags             — list of 5 relevant tags
  body             — complete article in markdown (aim for 800-1200 words, include intro, 3-5 sections with H2s, practical code snippet if relevant, conclusion){hn_comment_field}

Make it genuinely useful. Avoid fluff. Do not editorialize about being an AI mid-article (a disclosure is added separately)."""

    raw = _call_llm(prompt, system=system, model=LLM_CAPABLE, max_tokens=3000)
    parsed = _safe_json(raw)
    if not parsed or not parsed.get("body"):
        # Fallback: treat raw output as article body
        result: dict[str, Any] = {
            "title": keyword,
            "slug": re.sub(r"[^a-z0-9]+", "-", keyword.lower()).strip("-"),
            "meta_description": f"A comprehensive guide to {keyword}.",
            "tags": FOCUS_AREAS[:5],
            "body": raw,
        }
    else:
        result = parsed

    # Source attribution — this is literally answering a question someone asked
    # publicly; link back to it. Added in code (not trusted to the LLM's prose)
    # so it can never be silently omitted, and so the URL is always the real one.
    if is_hn_source and hn_thread_url:
        result["body"] = (
            f"*This piece was written in response to [a discussion on Hacker News]({hn_thread_url}).*\n\n"
            + result.get("body", "")
        )

    # Disclosure footer — README commits to "clearly AI-assisted" articles; added
    # in code rather than trusted to the LLM's prose so it's never accidentally dropped.
    result["body"] = result.get("body", "") + (
        "\n\n---\n*This article was drafted with AI assistance and reviewed by a human before publishing.*"
    )

    # Inject SaaS tool recommendations — curated list, Claude picks relevant ones
    try:
        tools_section = _recommend_tools(keyword, result.get("body", ""))
        if tools_section:
            result["body"] = result.get("body", "") + tools_section
            logger.info("Appended SaaS tool recommendations to article")
    except Exception as exc:
        logger.debug("Tool injection skipped: %s", exc)

    # Append Amazon affiliate book recommendations (LLM mode — only needs ASSOCIATE_TAG)
    try:
        from amazon_affiliate import books_to_markdown, search_books
        books = search_books(keyword, max_results=2)
        if books:
            suffix = books_to_markdown(
                books,
                intro=f"Want to go deeper on {keyword.split()[-1] if keyword else 'this topic'}? These are worth it:",
            )
            result["body"] = result.get("body", "") + suffix
            result["affiliate_books"] = [b["asin"] for b in books]
            logger.info("Appended %d affiliate book link(s) to article", len(books))
    except Exception as exc:
        logger.debug("Affiliate book injection skipped: %s", exc)

    return result


# ---------------------------------------------------------------------------
# SaaS tool catalogue — curated links injected into articles contextually
# ---------------------------------------------------------------------------

# Each entry: (name, url, one-line description, list of topic keywords it suits)
_TOOL_CATALOGUE: list[tuple[str, str, str, list[str]]] = [
    ("Vercel",          "https://vercel.com",                    "Deploy frontend apps instantly — free tier available",                        ["React", "Next.js", "TypeScript", "frontend", "deployment", "JAMstack", "web"]),
    ("Supabase",        "https://supabase.com",                  "Open-source Firebase alternative with PostgreSQL and built-in auth",           ["database", "PostgreSQL", "auth", "backend", "SaaS", "API", "serverless"]),
    ("Railway",         "https://railway.app",                   "Deploy any app with a git push — free starter plan",                          ["deployment", "Docker", "Node.js", "Python", "backend", "hosting"]),
    ("Neon",            "https://neon.tech",                     "Serverless PostgreSQL with branching — generous free tier",                    ["PostgreSQL", "database", "serverless", "SaaS", "backend"]),
    ("Upstash",         "https://upstash.com",                   "Serverless Redis and Kafka — pay per request",                                 ["Redis", "caching", "queue", "serverless", "performance", "rate limiting"]),
    ("Clerk",           "https://clerk.com",                     "Drop-in authentication for React and Next.js — free up to 10k users",          ["auth", "authentication", "React", "Next.js", "SaaS", "login"]),
    ("Resend",          "https://resend.com",                    "Email API built for developers — 3,000 emails/month free",                     ["email", "notifications", "transactional", "API", "SaaS"]),
    ("Stripe",          "https://stripe.com",                    "Payment processing with a developer-first API",                               ["payments", "billing", "SaaS", "subscriptions", "e-commerce", "monetisation"]),
    ("LemonSqueezy",    "https://lemonsqueezy.com",              "Sell digital products and SaaS — handles EU VAT automatically",                ["payments", "digital products", "SaaS", "subscriptions", "indie hacker"]),
    ("PostHog",         "https://posthog.com",                   "Open-source product analytics — self-host or cloud, free tier",               ["analytics", "product", "tracking", "SaaS", "user behaviour", "A/B testing"]),
    ("Sentry",          "https://sentry.io",                     "Error tracking and performance monitoring — free for small projects",          ["error tracking", "monitoring", "debugging", "Python", "JavaScript", "SaaS"]),
    ("GitHub Copilot",  "https://github.com/features/copilot",  "AI pair programmer integrated into VS Code and JetBrains IDEs",               ["AI", "coding", "developer tools", "productivity", "automation"]),
    ("Cloudflare Workers", "https://workers.cloudflare.com",    "Serverless at the edge — 100k requests/day free",                             ["serverless", "edge", "CDN", "performance", "API", "caching"]),
    ("PlanetScale",     "https://planetscale.com",               "Serverless MySQL with non-blocking schema changes",                           ["MySQL", "database", "serverless", "SaaS", "backend", "scaling"]),
    ("Render",          "https://render.com",                    "Cloud hosting for web apps and APIs — free tier for small services",           ["hosting", "deployment", "Docker", "PostgreSQL", "backend", "SaaS"]),
    ("Linear",          "https://linear.app",                    "Issue tracking that doesn't get in your way — built for engineering teams",   ["project management", "productivity", "developer tools", "team", "SaaS"]),
]


def _recommend_tools(keyword: str, article_body: str) -> str:
    """
    Ask Claude to pick 2-3 tools from _TOOL_CATALOGUE that are genuinely
    relevant to this article topic, then format them as a markdown section.
    Returns an empty string if nothing relevant or LLM unavailable.
    """
    if not HAS_LLM:
        return ""

    catalogue_text = "\n".join(
        f"{i+1}. {name} ({url}) — {desc} [relevant for: {', '.join(tags)}]"
        for i, (name, url, desc, tags) in enumerate(_TOOL_CATALOGUE)
    )

    prompt = f"""You are curating a "🛠 Recommended Tools" section for a technical article.

Article topic: {keyword}

Tool catalogue (pick 2-3 that genuinely fit this topic — do not force irrelevant ones):
{catalogue_text}

Return a JSON array of the tool numbers you picked (e.g. [2, 7, 12]).
If fewer than 2 tools are relevant, return an empty array [].
Return ONLY the JSON array, nothing else."""

    raw = _call_llm(prompt, model=LLM_FAST, max_tokens=64)
    picks: list[int] = []
    try:
        raw = re.sub(r"```(?:json)?", "", raw).strip().strip("`").strip()
        picks = [int(x) - 1 for x in json.loads(raw) if isinstance(x, int) and 1 <= x <= len(_TOOL_CATALOGUE)]
    except Exception:
        return ""

    if not picks:
        return ""

    lines = ["\n\n---\n", "## 🛠 Recommended Tools\n"]
    for idx in picks:
        name, url, desc, _ = _TOOL_CATALOGUE[idx]
        lines.append(f"- **[{name}]({url})** — {desc}")

    lines.append(
        "\n*Disclosure: some links above may earn a referral commission if you sign up.*"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# SaaS Agent — micro-SaaS ideation + scaffold
# ---------------------------------------------------------------------------

def spec_saas(opp: dict) -> dict[str, Any] | None:
    """
    Turn a demand signal (HN post or trending GitHub topic) into:
      - A tight product spec (problem, target user, core features, pricing)
      - A starter code scaffold (Next.js + Supabase or plain Python API)

    Returns None if LLM unavailable.
    """
    if not HAS_LLM:
        return None

    system = (
        "You are an experienced indie hacker and full-stack developer. "
        "Design simple, shippable micro-SaaS tools. Avoid feature creep. "
        "Prioritise tools that can be built in a weekend and charge $9-$29/month."
    )

    # Split into two calls on purpose: asking for the full spec text AND a
    # multi-file code scaffold in one response risks running past the token
    # budget before the JSON closes — exactly what happened here (product_name
    # silently became the raw opportunity title, and outreach_pitch never even
    # got generated, because the whole response failed to parse). The spec
    # fields are the part that actually matters for deciding what to build and
    # what to say to the person who asked — losing those to a truncated code
    # block is a much worse failure than the scaffold itself coming back short.
    spec_prompt = f"""Design a micro-SaaS based on this demand signal:

Signal: {opp.get('title', '')}
Context: {opp.get('description', '')[:600]}
Source: {opp.get('source', '')}

Our focus areas: {', '.join(FOCUS_AREAS)}

Produce a JSON object with:
  product_name      — short, memorable name
  tagline           — one-sentence value prop
  target_user       — who pays for this (be specific)
  problem           — the exact pain being solved
  core_features     — list of 3-5 MVP features only
  pricing           — suggested pricing tier(s) with justification
  monetisation      — how money flows in (subscription | one-time | usage-based)
  build_time_days   — realistic estimate for a solo dev + AI agent
  risks             — top 2 risks to validate before building
  outreach_pitch    — a short (3-4 sentence) message to post back to whoever originally asked this
                       question, for AFTER the product is actually built and live. It must reference
                       their specific problem to show you genuinely read their post, then point to the
                       live product (use the placeholder [PRODUCT_URL]) as the answer. CRITICAL: this
                       field must NEVER include code, deployment steps, specific implementation
                       details, or anything else that would let them build this themselves instead of
                       paying for it — it sells the finished product, it does not teach how to make it."""

    raw = _call_llm(spec_prompt, system=system, model=LLM_CAPABLE, max_tokens=2500)
    parsed = _safe_json(raw)
    source_url = opp.get("hn_url") or opp.get("url", "")
    if not parsed:
        # Spec text itself failed to parse — nothing reliable to build on.
        return {
            "product_name": opp.get("title", "Unnamed"),
            "spec": raw,
            "source_url": source_url,
        }
    parsed["source_url"] = source_url

    # _safe_json's fallback bracket-matcher can find *a* closing brace on a
    # truncated response and "succeed" with a partial result instead of
    # failing — silently dropping whichever fields the model hadn't gotten
    # to yet. outreach_pitch and risks are asked for last, so they're what's
    # most exposed to this. Missing must be visible, never silently absent.
    for field in ("outreach_pitch", "risks"):
        if not parsed.get(field):
            logger.warning(
                "spec_saas: %s missing from parsed response for %r — likely a partial/truncated parse",
                field, parsed.get("product_name"),
            )
            parsed[field] = f"[GENERATION INCOMPLETE — {field} was not produced, re-run `work` for this opportunity]"

    # Second call, entirely dedicated to code — if this fails or truncates,
    # the spec above (already validated and returned-ready) is unaffected.
    scaffold_prompt = f"""Give this micro-SaaS a starter code scaffold and deploy notes:

Product: {parsed.get('product_name', '')} — {parsed.get('tagline', '')}
Core features: {', '.join(parsed.get('core_features', []) or [])}
Tech stack preference: Next.js (frontend), Supabase (DB/auth), Stripe (payments), Vercel (deploy).

Produce a JSON object with:
  scaffold_code — a Next.js or Python FastAPI starter (key files only, as a single markdown code block)
  deploy_notes  — step-by-step to get live on Vercel + Supabase"""

    # Generous on purpose -- same undersized-budget bug already found and
    # fixed twice today elsewhere (solve_bounty, and this same function's
    # first call above): a real multi-file starter easily runs past 3000
    # tokens before the JSON closes.
    scaffold_raw = _call_llm(scaffold_prompt, system=system, model=LLM_CAPABLE, max_tokens=8000)
    scaffold_parsed = _safe_json(scaffold_raw)
    if scaffold_parsed:
        parsed["scaffold_code"] = scaffold_parsed.get("scaffold_code", "")
        parsed["deploy_notes"] = scaffold_parsed.get("deploy_notes", "")
    else:
        logger.warning("Scaffold generation failed to parse for %r — spec is still usable without it", parsed.get("product_name"))
        parsed["scaffold_code"] = ""
        # NOT "re-run work to retry" -- this opportunity is already marked
        # "working" by the time this runs, and work() only ever fetches
        # status="new" rows, so a re-run grabs a DIFFERENT idea, not this one.
        parsed["deploy_notes"] = (
            "Scaffold code generation didn't complete this time. The spec above is real and "
            "usable on its own -- describe the product to Claude directly if you want scaffold "
            "code for it now; `work` will not retry this specific opportunity."
        )

    return parsed
