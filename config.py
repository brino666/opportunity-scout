"""
config.py — environment wiring and tuneable settings for Income Agents.

All external services are optional except a single LLM key (Anthropic preferred,
OpenAI fallback). Scouts that lack their API key simply skip and log a note.
Nothing is enabled by default that requires a paid account.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Replit AI Integration auto-provision (set by Replit when integration is active)
_replit_base = os.getenv("AI_INTEGRATIONS_OPENAI_BASE_URL", "")
_replit_key = os.getenv("AI_INTEGRATIONS_OPENAI_API_KEY", "")
if _replit_key and not OPENAI_API_KEY:
    OPENAI_API_KEY = _replit_key
    os.environ["OPENAI_API_KEY"] = _replit_key
if _replit_base:
    os.environ["OPENAI_BASE_URL"] = _replit_base

# Fast/cheap model for classification, scoring, analysis
LLM_FAST = os.getenv("LLM_FAST", "claude-haiku-4-5" if ANTHROPIC_API_KEY else "gpt-4o-mini")
# Capable model for code generation and article writing
LLM_CAPABLE = os.getenv("LLM_CAPABLE", "claude-sonnet-4-5" if ANTHROPIC_API_KEY else "gpt-4o")

HAS_ANTHROPIC = bool(ANTHROPIC_API_KEY)
HAS_OPENAI = bool(OPENAI_API_KEY)
HAS_LLM = HAS_ANTHROPIC or HAS_OPENAI

# ---------------------------------------------------------------------------
# Platform API keys (all optional — scouts skip gracefully without them)
# ---------------------------------------------------------------------------
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")            # PAT with repo scope — needed for PR submission
BRAVE_API_KEY = os.getenv("BRAVE_API_KEY", "")         # Free 2000 queries/month at brave.com/search/api
DEVTO_API_KEY = os.getenv("DEVTO_API_KEY", "")         # Free at dev.to/settings/extensions
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "") # From dashboard.stripe.com — use a test key (sk_test_...) first
HASHNODE_TOKEN = os.getenv("HASHNODE_TOKEN", "")       # Free at hashnode.com/settings/developer
HASHNODE_PUB_ID = os.getenv("HASHNODE_PUB_ID", "")    # Your Hashnode publication ID
MEDIUM_TOKEN = os.getenv("MEDIUM_TOKEN", "")           # Free at medium.com/me/settings → Integration tokens

# ---------------------------------------------------------------------------
# Amazon Associates / Product Advertising API 5.0
# ---------------------------------------------------------------------------
AMAZON_ACCESS_KEY   = os.getenv("AMAZON_ACCESS_KEY", "")    # AWS access key from PAAPI console
AMAZON_SECRET_KEY   = os.getenv("AMAZON_SECRET_KEY", "")    # AWS secret key from PAAPI console
AMAZON_ASSOCIATE_TAG = os.getenv("AMAZON_ASSOCIATE_TAG", "") # e.g. "mytag-20"
AMAZON_MARKETPLACE  = os.getenv("AMAZON_MARKETPLACE", "www.amazon.com")
AMAZON_REGION       = os.getenv("AMAZON_REGION", "us-east-1")

# LLM mode only needs AMAZON_ASSOCIATE_TAG; PAAPI mode also needs the AWS keys
HAS_AMAZON_AFFILIATE = bool(AMAZON_ASSOCIATE_TAG)

# ---------------------------------------------------------------------------
# Pipeline settings
# ---------------------------------------------------------------------------
DB_PATH = os.getenv("OPPORTUNITY_DB_PATH", "income_agents.db")

# When set, income agents will POST new review items to the API server (Postgres-backed)
# instead of (or in addition to) writing to local SQLite.
# Example: API_SERVER_URL=http://localhost:8080
API_SERVER_URL = os.getenv("API_SERVER_URL", "")

# Optional: shared secret for /api/review/intake endpoint
INTERNAL_SECRET = os.getenv("INTERNAL_SECRET", "")

MAX_SEO_TOPICS_PER_RUN = int(os.getenv("MAX_SEO_TOPICS_PER_RUN", "10"))
MAX_SAAS_IDEAS_PER_RUN = int(os.getenv("MAX_SAAS_IDEAS_PER_RUN", "10"))

# Skill/topic focus — agents use this to filter relevant opportunities
FOCUS_AREAS = [
    t.strip()
    for t in os.getenv(
        "FOCUS_AREAS",
        "Python,TypeScript,React,SaaS,automation,productivity,developer tools",
    ).split(",")
    if t.strip()
]

# Articles are published to every configured platform simultaneously.
# Individual platforms are enabled by setting their API keys (see above).


@dataclass
class PlatformStatus:
    seo_scout: bool = field(default_factory=lambda: bool(BRAVE_API_KEY))
    saas_scout: bool = field(default_factory=lambda: True)            # HN Algolia is open
    github_delivery: bool = field(default_factory=lambda: bool(GITHUB_TOKEN))
    devto_delivery: bool = field(default_factory=lambda: bool(DEVTO_API_KEY))
    hashnode_delivery: bool = field(default_factory=lambda: bool(HASHNODE_TOKEN and HASHNODE_PUB_ID))
    medium_delivery: bool = field(default_factory=lambda: bool(MEDIUM_TOKEN))
    amazon_affiliate: bool = field(default_factory=lambda: HAS_AMAZON_AFFILIATE)
    stripe_monetize: bool = field(default_factory=lambda: bool(STRIPE_SECRET_KEY))
    llm: bool = field(default_factory=lambda: HAS_LLM)

    def summary(self) -> list[str]:
        lines = []
        lines.append(f"LLM: {'✓ Anthropic' if HAS_ANTHROPIC else ('✓ OpenAI' if HAS_OPENAI else '✗ none (heuristic fallback)')}")
        lines.append(f"SEO scout: {'✓ Brave' if self.seo_scout else '✗ (set BRAVE_API_KEY)'}")
        lines.append(f"GitHub PR delivery: {'✓' if self.github_delivery else '✗ (set GITHUB_TOKEN)'}")
        lines.append(f"dev.to publish: {'✓' if self.devto_delivery else '✗ (set DEVTO_API_KEY)'}")
        lines.append(f"Hashnode publish: {'✓' if self.hashnode_delivery else '✗ (set HASHNODE_TOKEN + HASHNODE_PUB_ID)'}")
        lines.append(f"Medium publish: {'✓' if self.medium_delivery else '✗ (set MEDIUM_TOKEN)'}")
        lines.append(f"Amazon affiliate: {'✓ book links auto-injected' if self.amazon_affiliate else '✗ (set AMAZON_ASSOCIATE_TAG)'}")
        lines.append(f"Stripe monetize: {'✓' if self.stripe_monetize else '✗ (set STRIPE_SECRET_KEY)'} (`monetize` command)")
        return lines


PLATFORMS = PlatformStatus()
