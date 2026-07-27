# Income Agents

An autonomous multi-agent system that finds, completes, and delivers income-generating work — using only official, documented APIs. Nothing scrapes. Nothing touches a platform without your explicit approval.

```
Official APIs (IssueHunt, GitHub, HN Algolia, Brave Search)
       │
       ▼
  scouts.py  ──► raw opportunities (bounties, SEO gaps, SaaS ideas)
       │
       ▼
  agents.py  ──► LLM agents generate real deliverables
       │               CodeAgent → PR-ready code solution
       │               ContentAgent → full SEO article (markdown)
       │               SaaSAgent → product spec + code scaffold
       ▼
  [REVIEW QUEUE] ◄── YOU approve or reject before anything goes anywhere
       │
       ▼
  delivery.py ──► GitHub PR · dev.to draft · Hashnode post
       │
       ▼
  income_log ──► track earnings per platform
```

## Three income pipelines

| Pipeline | Source APIs | What agents do | Income model |
|---|---|---|---|
| **GitHub Bounties** | IssueHunt REST API, GitHub API | Scout paid issues → read repo → write code solution → create PR | Paid out per merged PR |
| **SEO Content** | Brave Search API, HN Algolia | Find keyword gaps → write optimised article → publish to dev.to or Hashnode | Affiliate links, sponsored posts, traffic to your SaaS |
| **Micro-SaaS** | HN Algolia Ask HN, GitHub Trending | Spot demand signals → spec a product → scaffold the code | Subscription SaaS revenue |

## Setup

### 1. Install dependencies

```bash
cd income-agents
pip install -r requirements.txt
```

Replit installs these automatically if you use the agent to set up the project.

### 2. Configure your keys (copy `.env.example` to `.env`)

**Start with these two — everything else is optional:**

| Key | Where to get it | Cost |
|---|---|---|
| `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com) | Pay per token (~$0.25 / 1M tokens for Haiku) |
| `GITHUB_TOKEN` | [github.com/settings/tokens](https://github.com/settings/tokens) → New classic token, scope: `repo` | Free |

**Add these to unlock more pipelines:**

| Key | Where to get it | Cost |
|---|---|---|
| `BRAVE_API_KEY` | [brave.com/search/api](https://brave.com/search/api) | Free (2,000 req/month) |
| `DEVTO_API_KEY` | dev.to → Settings → Extensions | Free |
| `HASHNODE_TOKEN` | hashnode.com → Settings → Developer | Free |

In Replit, add these as **Secrets** (padlock icon in the sidebar) rather than in a `.env` file — Secrets are encrypted and never committed to git.

### 3. Set your focus areas

In `.env` (or Replit Secrets):
```
FOCUS_AREAS=Python,TypeScript,React,SaaS,automation,productivity
```

Agents use this to filter relevant bounties and generate on-topic content.

### 4. Run the full cycle

```bash
# Find opportunities → generate deliverables → show dashboard
python main.py run

# Or step by step:
python main.py scout        # find new opportunities
python main.py work         # generate code / articles / specs (uses LLM)
python main.py review       # YOU approve or reject each item interactively
python main.py submit       # deliver approved items to live platforms
python main.py dashboard    # see full pipeline status + income log
```

## Command reference

```
scout  [--type all|bounty|seo|saas]         Find new opportunities
work   [--type all|bounty|seo|saas]         Generate deliverables for top items
       [--limit N]                           Max items to work on per type (default 3)
review [--show-content / --no-content]      Interactive approve/reject queue
submit                                       Deliver approved items to platforms
log    <amount> [--platform X] [--notes Y]  Manually record income received
dashboard                                    Full pipeline overview
run    [--type all|...] [--limit N]          scout + work + dashboard in one step
```

## Review gate

**Nothing is sent to any platform until you explicitly approve it.** The flow is:

1. `work` → agents generate output → saved to local SQLite review queue
2. `review` → you read every piece of output, then type `approve`, `reject`, or `skip`
3. `submit` → only approved items get delivered; articles go as **drafts** first

For articles specifically, dev.to and Hashnode receive them as **unpublished drafts** — you still control when they go live on the platform.

## What each scout uses

### Bounty Scout
- **IssueHunt** (`api.issuehunt.io/v1/issues`) — public REST API, no auth, explicitly designed for third-party integrations. Lists open bounties with amounts, repo info, and issue descriptions.
- **GitHub search** (`api.github.com/search/issues`) — official GitHub REST API. Searches for issues labelled "bounty" or "good first issue" matching your focus areas. Free with a PAT (5,000 requests/hour).

### SEO Content Scout
- **Brave Search API** (`api.search.brave.com`) — Brave's documented developer API with a generous free tier. Used for keyword gap analysis: topics with few recent results = writing opportunities.
- **HN Algolia** (`hn.algolia.com/api/v1/search`) — the official Hacker News search API maintained by Algolia. 100% free, no authentication, designed for open use. Surfaces "Ask HN" posts where people ask for tools = demand signals for articles.

### SaaS Scout
- **HN Algolia** (same as above) — "Ask HN: Is there a tool for..." posts.
- **GitHub search API** — repos gaining stars rapidly in your focus areas = hot markets where a simpler/cheaper alternative might win.

## Token cost estimates

| Operation | Model | Approx cost per item |
|---|---|---|
| Score/rank an opportunity | Haiku | ~$0.0001 |
| Write a code PR solution | Sonnet | ~$0.004 |
| Write an SEO article (1000 words) | Sonnet | ~$0.006 |
| Generate a SaaS spec | Sonnet | ~$0.005 |

A full `run` cycle working on 3 items per pipeline ≈ **$0.05–0.10 in LLM tokens**.

## Extending it

- **New scout:** add a function to `scouts.py` that calls an official API and returns a list of dicts. Wire it into `main.py` scout/work commands.
- **New delivery target:** add a function to `delivery.py` and call it from `submit`.
- **Different LLM:** change `LLM_FAST` / `LLM_CAPABLE` in `.env`. Any Anthropic or OpenAI model name works.
- **Auto-submit without review:** not recommended, but possible by calling `submit` inside the `run` command. Review exists to protect your reputation on platforms.

## Legal and ethical notes

This system is designed from the ground up to be fully above-board:

- **No scraping** — every data source has a documented, official API or RSS feed that explicitly invites programmatic access.
- **No impersonation** — PRs and articles are clearly AI-assisted (disclosure recommended in PR body and article footer).
- **Platform ToS compliance** — IssueHunt, GitHub, HN Algolia, Brave Search, dev.to, and Hashnode all permit the API usage patterns used here.
- **Human in the loop** — the review gate means a human reads every piece of output before it reaches a live platform.
- **Rate limiting** — scouts sleep between requests and respect each platform's documented limits.

If you add a new data source, check its ToS and `robots.txt` before scraping. If it doesn't have a documented API and doesn't explicitly allow programmatic access, don't use it.
