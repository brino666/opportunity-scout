"""
Plagiarism checker — uses Brave Search to look for verbatim sentence matches.

Usage (CLI):
    python3 plagiarism.py <review_queue_id>

Output (JSON):
    {
      "risk": "low" | "medium" | "high",
      "score": 0-100,
      "checked": 5,
      "hits": 2,
      "matches": [
        { "sentence": "...", "url": "...", "title": "..." }
      ]
    }
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import sqlite3
from pathlib import Path

import requests

BRAVE_API_KEY = os.getenv("BRAVE_API_KEY", "")
DB_PATH = Path(__file__).parent / "income_agents.db"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"


def _brave_search(query: str) -> list[dict]:
    """Return Brave web results for *query*.  Returns [] on any error."""
    if not BRAVE_API_KEY:
        return []
    try:
        r = requests.get(
            BRAVE_URL,
            params={"q": query, "count": 5},
            headers={"Accept": "application/json", "X-Subscription-Token": BRAVE_API_KEY},
            timeout=10,
        )
        r.raise_for_status()
        return r.json().get("web", {}).get("results", [])
    except Exception:
        return []


def _extract_sentences(text: str, min_words: int = 10, max_sentences: int = 6) -> list[str]:
    """Pull distinct, content-rich sentences from *text* to use as search probes."""
    # Strip markdown headings and code blocks
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"`[^`]+`", " ", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    # Split into sentences (crude but good enough)
    raw = re.split(r"(?<=[.!?])\s+", text)

    seen: set[str] = set()
    sentences: list[str] = []
    for s in raw:
        s = s.strip()
        words = s.split()
        if len(words) < min_words:
            continue
        # Deduplicate by first 6 words
        key = " ".join(words[:6]).lower()
        if key in seen:
            continue
        seen.add(key)
        sentences.append(s)
        if len(sentences) >= max_sentences:
            break

    return sentences


def _result_contains(results: list[dict], sentence: str) -> dict | None:
    """Return the first result whose snippet contains ≥ 8 consecutive words from *sentence*."""
    probe_words = sentence.lower().split()
    # Build all 8-word ngrams from the sentence
    ngrams = {
        " ".join(probe_words[i : i + 8])
        for i in range(len(probe_words) - 7)
    }

    for r in results:
        text_blob = (
            (r.get("description") or "")
            + " "
            + (r.get("title") or "")
        ).lower()
        for ng in ngrams:
            if ng in text_blob:
                return r
    return None


def check_plagiarism(article_text: str) -> dict:
    """
    Run plagiarism check on *article_text*.

    Returns a dict with keys: risk, score, checked, hits, matches.
    """
    if not BRAVE_API_KEY:
        return {
            "risk": "unknown",
            "score": 0,
            "checked": 0,
            "hits": 0,
            "matches": [],
            "note": "BRAVE_API_KEY not set — cannot check",
        }

    sentences = _extract_sentences(article_text)
    if not sentences:
        return {"risk": "low", "score": 0, "checked": 0, "hits": 0, "matches": []}

    matches: list[dict] = []

    for sentence in sentences:
        # Quote the sentence so Brave treats it as an exact-phrase query
        query = f'"{sentence[:200]}"'
        results = _brave_search(query)
        hit = _result_contains(results, sentence)
        if hit:
            matches.append({
                "sentence": sentence[:160],
                "url": hit.get("url", ""),
                "title": hit.get("title", ""),
            })
        time.sleep(0.4)  # stay within Brave rate limits

    hits = len(matches)
    checked = len(sentences)
    ratio = hits / checked if checked else 0

    if ratio >= 0.5:
        risk = "high"
        score = 80 + int(ratio * 20)
    elif ratio >= 0.25:
        risk = "medium"
        score = 40 + int(ratio * 100)
    else:
        risk = "low"
        score = int(ratio * 100)

    return {
        "risk": risk,
        "score": min(score, 100),
        "checked": checked,
        "hits": hits,
        "matches": matches,
    }


def check_by_id(review_id: str) -> dict:
    """Fetch article content from the DB and run the check."""
    if not re.match(r"^[a-f0-9]+$", review_id):
        return {"error": "Invalid ID"}
    con = sqlite3.connect(str(DB_PATH))
    row = con.execute(
        "SELECT output_content, output_type FROM review_queue WHERE id=?",
        (review_id,),
    ).fetchone()
    con.close()
    if not row:
        return {"error": "Item not found"}
    content, output_type = row
    if output_type != "article":
        return {"error": "Plagiarism check only applies to articles", "output_type": output_type}
    return check_plagiarism(content)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"error": "Usage: plagiarism.py <review_id>"}))
        sys.exit(1)
    result = check_by_id(sys.argv[1])
    print(json.dumps(result))
