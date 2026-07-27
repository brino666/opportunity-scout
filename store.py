"""
store.py — SQLite persistence for all pipeline state.

Tables:
  opportunities  - raw leads from scouts (bounties, SEO gaps, SaaS ideas)
  review_queue   - agent-generated output waiting for your approval
  income_log     - record of submitted/accepted work and payments
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from config import DB_PATH, API_SERVER_URL, INTERNAL_SECRET


@contextmanager
def _conn():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with _conn() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS opportunities (
            id          TEXT PRIMARY KEY,
            type        TEXT NOT NULL,       -- bounty | seo | saas
            title       TEXT NOT NULL,
            description TEXT,
            url         TEXT,
            source      TEXT,               -- issuehunt | algora | github | hn | brave
            value_usd   REAL DEFAULT 0,     -- estimated value (bounty amount, 0 for content/saas)
            difficulty  TEXT DEFAULT 'medium',  -- easy | medium | hard
            roi_score   REAL DEFAULT 50,    -- 0-100 composite: value / effort / speed
            status      TEXT DEFAULT 'new', -- new | working | done | skipped
            metadata    TEXT DEFAULT '{}',  -- JSON blob for source-specific fields
            created_at  TEXT DEFAULT (datetime('now')),
            updated_at  TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS review_queue (
            id              TEXT PRIMARY KEY,
            opportunity_id  TEXT REFERENCES opportunities(id),
            output_type     TEXT NOT NULL,  -- pr | article | saas_spec
            title           TEXT,
            output_content  TEXT,           -- the generated work (code, article body, spec)
            metadata        TEXT DEFAULT '{}',
            status          TEXT DEFAULT 'pending', -- pending | approved | rejected | submitted
            rejection_note  TEXT,
            submission_url  TEXT,           -- URL returned by the platform after submission
            created_at      TEXT DEFAULT (datetime('now')),
            reviewed_at     TEXT
        );

        CREATE TABLE IF NOT EXISTS income_log (
            id          TEXT PRIMARY KEY,
            review_id   TEXT REFERENCES review_queue(id),
            amount_usd  REAL DEFAULT 0,
            platform    TEXT,
            notes       TEXT,
            logged_at   TEXT DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_opp_type   ON opportunities(type);
        CREATE INDEX IF NOT EXISTS idx_opp_status ON opportunities(status);
        CREATE INDEX IF NOT EXISTS idx_rq_status  ON review_queue(status);
        """)
        # Migrate: add submission_url column if it doesn't exist yet
        cols = [r[1] for r in con.execute("PRAGMA table_info(review_queue)").fetchall()]
        if "submission_url" not in cols:
            con.execute("ALTER TABLE review_queue ADD COLUMN submission_url TEXT")
    print(f"[store] SQLite ready at {DB_PATH}")


# ---------------------------------------------------------------------------
# Opportunities
# ---------------------------------------------------------------------------

def _opp_id(type_: str, url: str) -> str:
    return hashlib.sha1(f"{type_}:{url}".encode()).hexdigest()[:16]


def upsert_opportunity(
    type_: str,
    title: str,
    description: str,
    url: str,
    source: str,
    value_usd: float = 0,
    difficulty: str = "medium",
    roi_score: float = 50,
    metadata: dict[str, Any] | None = None,
) -> str:
    oid = _opp_id(type_, url)
    meta = json.dumps(metadata or {})
    with _conn() as con:
        con.execute("""
            INSERT INTO opportunities
                (id, type, title, description, url, source, value_usd, difficulty, roi_score, metadata)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                title       = excluded.title,
                description = excluded.description,
                roi_score   = excluded.roi_score,
                updated_at  = datetime('now')
        """, (oid, type_, title, description, url, source, value_usd, difficulty, roi_score, meta))
    return oid


def fetch_opportunities(type_: str | None = None, status: str = "new", limit: int = 50) -> list[dict]:
    with _conn() as con:
        if type_:
            rows = con.execute(
                "SELECT * FROM opportunities WHERE type=? AND status=? ORDER BY roi_score DESC LIMIT ?",
                (type_, status, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM opportunities WHERE status=? ORDER BY roi_score DESC LIMIT ?",
                (status, limit),
            ).fetchall()
    return [dict(r) for r in rows]


def mark_opportunity(oid: str, status: str) -> None:
    with _conn() as con:
        con.execute("UPDATE opportunities SET status=?, updated_at=datetime('now') WHERE id=?", (status, oid))


def opportunity_counts() -> dict[str, int]:
    with _conn() as con:
        rows = con.execute("SELECT type, status, COUNT(*) n FROM opportunities GROUP BY type, status").fetchall()
    counts: dict[str, int] = {}
    for r in rows:
        counts[f"{r['type']}:{r['status']}"] = r["n"]
    return counts


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

def _rq_id(opportunity_id: str, output_type: str) -> str:
    return hashlib.sha1(f"{opportunity_id}:{output_type}:{datetime.utcnow().isoformat()}".encode()).hexdigest()[:16]


def add_to_review(
    opportunity_id: str,
    output_type: str,
    title: str,
    output_content: str,
    metadata: dict[str, Any] | None = None,
) -> str:
    rqid = _rq_id(opportunity_id, output_type)

    # Try HTTP API first so the item lands in Postgres (visible on published URL)
    if API_SERVER_URL:
        try:
            import urllib.request
            import urllib.error

            # Fetch the opportunity from local SQLite so we can sync it to Postgres
            opp_data: dict | None = None
            try:
                with _conn() as con:
                    row = con.execute("SELECT * FROM opportunities WHERE id=?", (opportunity_id,)).fetchone()
                    if row:
                        opp_data = dict(row)
            except Exception:
                pass

            payload = json.dumps({
                "opportunity": opp_data,
                "review_item": {
                    "id": rqid,
                    "opportunity_id": opportunity_id,
                    "output_type": output_type,
                    "title": title,
                    "output_content": output_content,
                    "metadata": json.dumps(metadata or {}),
                },
            }).encode()
            headers = {"Content-Type": "application/json"}
            if INTERNAL_SECRET:
                headers["x-internal-secret"] = INTERNAL_SECRET
            req = urllib.request.Request(
                f"{API_SERVER_URL}/api/review/intake",
                data=payload,
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    print(f"[store] review item {rqid} sent to API server")
                    # Also write to local SQLite as a backup
                    _sqlite_add_to_review(rqid, opportunity_id, output_type, title, output_content, metadata)
                    return rqid
        except Exception as exc:
            print(f"[store] API POST failed ({exc}), falling back to SQLite only")

    # SQLite-only path (local dev without API server, or API server unavailable)
    _sqlite_add_to_review(rqid, opportunity_id, output_type, title, output_content, metadata)
    return rqid


def _sqlite_add_to_review(
    rqid: str,
    opportunity_id: str,
    output_type: str,
    title: str,
    output_content: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    with _conn() as con:
        con.execute("""
            INSERT OR IGNORE INTO review_queue
                (id, opportunity_id, output_type, title, output_content, metadata)
            VALUES (?,?,?,?,?,?)
        """, (rqid, opportunity_id, output_type, title, output_content, json.dumps(metadata or {})))


def fetch_review_queue(status: str = "pending") -> list[dict]:
    with _conn() as con:
        rows = con.execute("""
            SELECT rq.*, o.type opp_type, o.url opp_url, o.value_usd
            FROM review_queue rq
            LEFT JOIN opportunities o ON o.id = rq.opportunity_id
            WHERE rq.status = ?
            ORDER BY rq.created_at DESC
        """, (status,)).fetchall()
    return [dict(r) for r in rows]


def set_review_status(rqid: str, status: str, rejection_note: str = "", submission_url: str = "") -> None:
    with _conn() as con:
        con.execute("""
            UPDATE review_queue
            SET status=?, rejection_note=?, submission_url=?, reviewed_at=datetime('now')
            WHERE id=?
        """, (status, rejection_note, submission_url, rqid))


# ---------------------------------------------------------------------------
# Income log
# ---------------------------------------------------------------------------

def log_income(review_id: str, amount_usd: float, platform: str, notes: str = "") -> str:
    iid = hashlib.sha1(f"{review_id}:{datetime.utcnow().isoformat()}".encode()).hexdigest()[:16]
    with _conn() as con:
        con.execute(
            "INSERT OR IGNORE INTO income_log (id, review_id, amount_usd, platform, notes) VALUES (?,?,?,?,?)",
            (iid, review_id, amount_usd, platform, notes),
        )
    return iid


def income_summary() -> dict[str, float]:
    with _conn() as con:
        rows = con.execute("SELECT platform, SUM(amount_usd) total FROM income_log GROUP BY platform").fetchall()
        total = con.execute("SELECT SUM(amount_usd) t FROM income_log").fetchone()["t"] or 0.0
    return {"by_platform": {r["platform"]: r["total"] for r in rows}, "total": total}
