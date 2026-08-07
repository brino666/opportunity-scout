"""
main.py — CLI entry point for Income Agents.

Commands:
  add-bounty     Manually add a specific GitHub issue bounty to the work queue
  add-saas       Manually add a real demand signal (a comment, a question) to
                 the SaaS spec queue -- e.g. a dev.to article comment
  security-scan  Review curated files in a local clone of an in-scope open source
                 repo (GitHub CLI / Desktop) for real, reachable vulnerabilities
  scout          Find new opportunities (SEO gaps, SaaS ideas, pre-filtered
                 GitHub bounty candidates -- discovery only, never auto-worked)
  work           Generate deliverables for top-ranked opportunities
  review         Interactive review queue — approve or reject agent output
  submit         Deliver all approved items to live platforms
  monetize       Create a real Stripe subscription link for an approved, already-built SaaS spec
  log            Record income manually
  dashboard      Show full pipeline overview
  run            Full cycle: scout → work → dashboard (skips submit — you review first)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import click
from rich.columns import Columns
from rich.console import Console
from rich.logging import RichHandler
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

import requests
import store
from agents import score_opportunity, solve_bounty, spec_saas, write_article
from config import (
    FOCUS_AREAS,
    GITHUB_TOKEN,
    HAS_LLM,
    MAX_SAAS_IDEAS_PER_RUN,
    MAX_SEO_TOPICS_PER_RUN,
    PLATFORMS,
)
from delivery import publish_all_articles, submit_github_pr
from scouts import scout_github_bounties, scout_saas_ideas, scout_seo_content, scout_scankit_opportunities
from security_agent import REPO_SLUGS, scan_repo_security

console = Console()
logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(console=console, show_path=False)],
)
logger = logging.getLogger("income_agents")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _status_panel() -> None:
    lines = PLATFORMS.summary()
    lines += [f"Focus areas: {', '.join(FOCUS_AREAS)}"]
    console.print(Panel("\n".join(lines), title="[bold cyan]Platform status[/bold cyan]", expand=False))


def _opp_table(opps: list[dict], title: str = "Opportunities") -> None:
    if not opps:
        console.print(f"[dim]No {title.lower()} to show.[/dim]")
        return
    t = Table(title=title, show_lines=False, expand=True)
    t.add_column("#", justify="right", width=3, style="dim")
    t.add_column("Type", width=8, style="cyan")
    t.add_column("Title", ratio=4)
    t.add_column("Value", justify="right", width=8, style="green")
    t.add_column("ROI", justify="right", width=5, style="yellow")
    t.add_column("Source", width=12, style="dim")
    for i, o in enumerate(opps, 1):
        val = f"${o['value_usd']:.0f}" if o.get("value_usd") else "—"
        t.add_row(str(i), o["type"], o["title"][:70], val, f"{o['roi_score']:.0f}", o["source"])
    console.print(t)


def _review_table(items: list[dict]) -> None:
    if not items:
        console.print("[dim]Review queue is empty.[/dim]")
        return
    t = Table(title="Review Queue", show_lines=True, expand=True)
    t.add_column("#", justify="right", width=3, style="dim")
    t.add_column("ID", width=10, style="dim")
    t.add_column("Type", width=10, style="cyan")
    t.add_column("Title", ratio=4)
    t.add_column("Created", width=12, style="dim")
    for i, item in enumerate(items, 1):
        t.add_row(str(i), item["id"], item["output_type"], item["title"] or "—", (item["created_at"] or "")[:10])
    console.print(t)


# ---------------------------------------------------------------------------
# add-bounty  (manual intake — user curates, agent solves)
# ---------------------------------------------------------------------------

@click.group()
def cli() -> None:
    """Income Agents — autonomous agentic income pipeline."""


@cli.command("add-bounty")
@click.option("--url", required=True, help="Full GitHub issue URL, e.g. https://github.com/owner/repo/issues/123")
@click.option("--title", default="", help="Override issue title (fetched from GitHub API if omitted)")
@click.option("--reward", default=0.0, type=float, help="Bounty reward in USD (optional)")
def add_bounty(url: str, title: str, reward: float) -> None:
    """Manually add a specific GitHub issue to the bounty work queue."""
    store.init_db()

    # Validate URL shape
    if "github.com" not in url or "/issues/" not in url:
        console.print("[red]URL must be a GitHub issue: https://github.com/owner/repo/issues/N[/red]")
        raise SystemExit(1)

    # Check for duplicate
    import sqlite3
    from config import DB_PATH
    with sqlite3.connect(DB_PATH) as con:
        existing = con.execute(
            "SELECT id, status FROM opportunities WHERE url=? AND type='bounty'", (url,)
        ).fetchone()
    if existing:
        oid, status = existing
        console.print(f"[yellow]Already in DB (id: {oid}, status: {status}) — skipping.[/yellow]")
        return

    # Fetch issue title from GitHub API if not provided
    if not title:
        gh_headers = {"Accept": "application/vnd.github+json", "User-Agent": "income-agents/1.0"}
        if GITHUB_TOKEN:
            gh_headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
        api_url = url.replace("https://github.com/", "https://api.github.com/repos/")
        try:
            with console.status("Fetching issue title from GitHub…"):
                r = requests.get(api_url, headers=gh_headers, timeout=12)
                r.raise_for_status()
                data = r.json()
                title = data.get("title") or url
                description = (data.get("body") or "")[:500]
        except Exception as e:
            console.print(f"[yellow]Could not fetch from GitHub ({e}) — using URL as title.[/yellow]")
            title = url
            description = ""
    else:
        description = ""

    roi = score_opportunity({"type": "bounty", "title": title, "value_usd": reward}) if HAS_LLM else 70.0
    oid = store.upsert_opportunity(
        type_="bounty",
        title=title,
        description=description,
        url=url,
        source="manual",
        value_usd=reward,
        roi_score=roi,
        metadata={"reward_usd": reward},
    )
    console.print(f"[green]✓ Bounty added (id: {oid})[/green]")
    console.print(f"  Title:  {title}")
    console.print(f"  URL:    {url}")
    if reward:
        console.print(f"  Reward: ${reward:.2f}")
    console.print("\nRun [bold]python main.py work --type bounty --limit 1[/bold] to generate a solution.")


# ---------------------------------------------------------------------------
# add-saas  (manual intake — a real person asked for a real tool; capture it
# so spec_saas can turn it into a spec + an outreach pitch to send back to them)
# ---------------------------------------------------------------------------

@cli.command("add-saas")
@click.option("--description", required=True, help="The real pain point / question, e.g. paste the comment text")
@click.option("--title", default="", help="Short title (defaults to a truncated version of the description)")
@click.option("--source-url", required=True, help="Link back to where this came from -- the whole point is answering the person who asked")
def add_saas(description: str, title: str, source_url: str) -> None:
    """Manually add a real demand signal (a comment, a question) to the SaaS spec queue."""
    store.init_db()

    if not title:
        title = description[:70] + ("..." if len(description) > 70 else "")

    import sqlite3
    from config import DB_PATH
    with sqlite3.connect(DB_PATH) as con:
        existing = con.execute(
            "SELECT id, status FROM opportunities WHERE url=? AND type='saas'", (source_url,)
        ).fetchone()
    if existing:
        oid, status = existing
        console.print(f"[yellow]Already in DB (id: {oid}, status: {status}) — skipping.[/yellow]")
        return

    roi = score_opportunity({"type": "saas", "title": title, "description": description}) if HAS_LLM else 60.0
    oid = store.upsert_opportunity(
        type_="saas", title=title, description=description,
        url=source_url, source="manual", value_usd=0,
        roi_score=roi, metadata={"hn_url": source_url},
    )
    console.print(f"[green]✓ SaaS signal added (id: {oid})[/green]")
    console.print(f"  Title:  {title}")
    console.print(f"  Source: {source_url}")
    console.print("\nRun [bold]python main.py work --type saas --limit 1[/bold] to generate a spec + outreach pitch.")


# ---------------------------------------------------------------------------
# security-scan  (GitHub's own official bug bounty — CLI/Desktop, both open
# source, both explicitly in-scope, no hosted infra needed to research them)
# ---------------------------------------------------------------------------

@cli.command("security-scan")
@click.option("--repo", "repo_key", type=click.Choice(sorted(REPO_SLUGS)), required=True,
              help="Which curated target to scan")
@click.option("--path", "clone_path", required=True,
              help="Local path to a git clone of that repo, e.g. git clone https://github.com/cli/cli first")
def security_scan(repo_key: str, clone_path: str) -> None:
    """
    Review a curated, hand-picked set of files in a local clone of an
    in-scope GitHub-owned open source repo (cli/cli or desktop/desktop) for
    real, reachable vulnerabilities. Every flagged finding goes straight to
    the review queue -- nothing here is ever auto-submitted anywhere.
    """
    store.init_db()
    if not HAS_LLM:
        console.print(Panel(
            "No LLM credentials found. Set ANTHROPIC_API_KEY or OPENAI_API_KEY.",
            title="[yellow]LLM required for security-scan[/yellow]",
        ))
        return

    console.print(f"[bold cyan]Scanning {REPO_SLUGS[repo_key]} ({clone_path})...[/bold cyan]")
    console.print("[dim]This reviews a small, curated set of files -- not the whole repo. "
                  "Most files should come back clean; that's expected.[/dim]\n")

    with console.status("Reviewing curated target files..."):
        findings = scan_repo_security(repo_key, clone_path)

    if not findings:
        console.print("[dim]Nothing flagged this pass. That's a normal result, not a failure -- "
                       "these are hand-picked files, not a bulk scan.[/dim]")
        return

    for f in findings:
        report = (
            f"## {f['title']}\n\n"
            f"**Repo:** {f['repo']}\n"
            f"**File:** {f['file_path']}\n"
            f"**Confidence:** {f['confidence']} (LLM self-assessed -- verify by hand before reporting)\n\n"
            f"### Summary\n{f['summary']}\n\n"
            f"### Reachability\n{f['reachability']}\n\n"
            f"### Impact\n{f['impact']}\n\n"
            f"### Suggested repro steps\n{f['repro_steps']}\n"
        )
        url = f"https://github.com/{f['repo']}/blob/main/{f['file_path']}"
        oid = store.upsert_opportunity(
            type_="security_finding", title=f["title"], description=f["summary"],
            url=url, source="security_agent", value_usd=0, roi_score=50,
            metadata=f,
        )
        store.mark_opportunity(oid, "working")
        rqid = store.add_to_review(
            opportunity_id=oid, output_type="vuln_candidate",
            title=f["title"], output_content=report, metadata=f,
        )
        console.print(f"[green]  -> flagged:[/green] {f['file_path']} "
                       f"[dim](confidence: {f['confidence']}, review id: {rqid})[/dim]")

    console.print(f"\n[bold]{len(findings)} candidate(s) queued for review.[/bold]")
    console.print("Run [bold]python main.py review[/bold] to read them -- "
                   "verify every single one by hand before it goes anywhere near HackerOne.")


# ---------------------------------------------------------------------------
# scout
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--type", "pipeline", default="all",
              type=click.Choice(["all", "bounty", "seo", "saas", "scankit"]),
              help="Which pipeline to run")
def scout(pipeline: str) -> None:
    """Scan official APIs for new income opportunities."""
    store.init_db()
    _status_panel()

    total = 0

    if pipeline in ("all", "bounty"):
        with console.status("[bold cyan]Scouting GitHub bounty-labeled issues..."):
            bounty_candidates = scout_github_bounties()
        console.print(f"[green]Bounty candidates (pre-filtered, not yet authorized): {len(bounty_candidates)}[/green]")
        if bounty_candidates:
            t = Table(title="Bounty Candidates — review, then add-bounty the ones you want", show_lines=True, expand=True)
            t.add_column("#", justify="right", width=3, style="dim")
            t.add_column("Value", justify="right", width=8, style="green")
            t.add_column("★", justify="right", width=6, style="yellow")
            t.add_column("Title", ratio=1)
            for i, c in enumerate(bounty_candidates, 1):
                val = f"${c['value_usd']:.0f}" if c["value_usd"] else "?"
                t.add_row(str(i), val, str(c["repo_stars"]), c["title"][:70])
            console.print(t)
            # Full URLs printed separately, one per line -- a table column on a
            # narrow phone terminal truncates them to something unusable, and a
            # cut-off URL can't be pasted into add-bounty or checked by hand.
            console.print("\n[bold]Full URLs:[/bold]")
            for i, c in enumerate(bounty_candidates, 1):
                console.print(f"  {i}. {c['url']}")
        for c in bounty_candidates:
            store.upsert_opportunity(
                type_="bounty_candidate", title=c["title"], description=c.get("description", ""),
                url=c["url"], source=c["source"], value_usd=c["value_usd"],
                roi_score=min(100, c["value_usd"] / 10 + 20), metadata=c,
            )
        if bounty_candidates:
            console.print(
                "\n[dim]These are pre-filtered candidates, NOT authorized for work -- `work`/`run` can never "
                "touch them. Pick one and run [bold]add-bounty --url <url>[/bold] yourself to actually queue it.[/dim]"
            )
        total += len(bounty_candidates)

    if pipeline in ("all", "seo"):
        with console.status("[bold cyan]Scouting SEO content gaps (Brave + HN Algolia)..."):
            seo_opps = scout_seo_content()
        console.print(f"[green]SEO opportunities: {len(seo_opps)}[/green]")
        for s in seo_opps:
            roi = score_opportunity({**s, "type": "seo"}) if HAS_LLM else float(s.get("gap_score", 40))
            store.upsert_opportunity(
                type_="seo", title=s["title"], description=s.get("description", ""),
                url=s.get("sample_urls", [""])[0] if s.get("sample_urls") else "",
                source=s["source"], value_usd=0, roi_score=roi, metadata=s,
            )
        total += len(seo_opps)

    if pipeline in ("all", "saas"):
        with console.status("[bold cyan]Scouting SaaS ideas (HN Algolia + GitHub trending)..."):
            saas_opps = scout_saas_ideas()
        console.print(f"[green]SaaS ideas: {len(saas_opps)}[/green]")
        for s in saas_opps:
            roi = score_opportunity({**s, "type": "saas"}) if HAS_LLM else float(s.get("demand_score", 40))
            store.upsert_opportunity(
                type_="saas", title=s["title"], description=s.get("description", ""),
                url=s.get("url", ""), source=s["source"], value_usd=0,
                roi_score=roi, metadata=s,
            )
        total += len(saas_opps)

    if pipeline in ("all", "scankit"):
        with console.status("[bold cyan]Scouting ScanKit market signals (HN + Brave)..."):
            sk_opps = scout_scankit_opportunities()
        console.print(f"[green]ScanKit signals: {len(sk_opps)}[/green]")
        for s in sk_opps:
            roi = score_opportunity({**s, "type": s.get("type", "saas")}) if HAS_LLM else float(s.get("gap_score", 50))
            store.upsert_opportunity(
                type_=s.get("type", "saas"), title=s["title"], description=s.get("description", ""),
                url=s.get("hn_url") or (s.get("sample_urls", [""])[0] if s.get("sample_urls") else ""),
                source="scankit_market", value_usd=0, roi_score=roi, metadata=s,
            )
        total += len(sk_opps)

    console.print(f"\n[bold]Scout complete — {total} opportunities processed into the database.[/bold]")


# ---------------------------------------------------------------------------
# work
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--type", "pipeline", default="all",
              type=click.Choice(["all", "bounty", "seo", "saas", "scankit"]),
              help="Which pipeline to run")
@click.option("--limit", default=3, show_default=True, help="Max opportunities to work on per type")
def work(pipeline: str, limit: int) -> None:
    """Generate deliverables for top-ranked opportunities. Results go to review queue."""
    store.init_db()

    if not HAS_LLM:
        console.print(Panel(
            "No LLM credentials found. Set ANTHROPIC_API_KEY or OPENAI_API_KEY to enable agent work.\n"
            "See .env.example for setup instructions.",
            title="[yellow]LLM required for work command[/yellow]",
        ))
        return

    generated = 0

    # Bounties first when explicitly requested (or all) — user already curated these
    if pipeline in ("all", "bounty"):
        bounty_opps = store.fetch_opportunities(type_="bounty", limit=limit)
        if not bounty_opps:
            console.print("[dim]No bounties in queue. Use `add-bounty --url <github_issue_url>` first.[/dim]")
        for opp in bounty_opps:
            console.print(f"[cyan]Solving bounty:[/cyan] {opp['title'][:70]}")
            try:
                with console.status("Fetching issue context + generating solution…"):
                    result = solve_bounty({**opp, **json.loads(opp.get("metadata") or "{}")})
            except Exception as exc:
                logger.warning("Bounty solve failed for %s: %s", opp["id"], exc)
                continue
            if not result:
                logger.warning("solve_bounty returned nothing for %s", opp["id"])
                continue
            rqid = store.add_to_review(
                opportunity_id=opp["id"],
                output_type="pr",
                title=result.get("pr_title") or opp["title"],
                output_content=result.get("solution_code", ""),
                metadata={
                    "pr_title": result.get("pr_title"),
                    "pr_body": result.get("pr_body"),
                    "file_hints": result.get("file_hints", []),
                    "confidence": result.get("confidence"),
                },
            )
            store.mark_opportunity(opp["id"], "working")
            confidence = result.get("confidence", "?")
            console.print(f"[green]  → Solution queued for review (id: {rqid}, confidence: {confidence})[/green]")
            generated += 1

    # SEO articles — fastest to generate, highest volume, most valuable for long-term traffic
    if pipeline in ("all", "seo"):
        seo_opps = store.fetch_opportunities(type_="seo", limit=limit)
        if not seo_opps:
            console.print("[dim]No new SEO opportunities in queue. Run `scout` first.[/dim]")
        for opp in seo_opps:
            console.print(f"[cyan]Writing article for:[/cyan] {opp['title'][:70]}")
            meta = json.loads(opp.get("metadata") or "{}")
            try:
                with console.status("Generating article..."):
                    result = write_article({**opp, **meta})
            except Exception as exc:
                logger.warning("Article generation failed for %s: %s", opp["id"], exc)
                continue
            if not result:
                logger.warning("write_article returned empty for %s", opp["id"])
                continue
            rqid = store.add_to_review(
                opportunity_id=opp["id"],
                output_type="article",
                title=result.get("title") or opp["title"],
                output_content=result.get("body", ""),
                metadata={k: v for k, v in result.items() if k != "body"},
            )
            store.mark_opportunity(opp["id"], "working")
            console.print(f"[green]  → Article queued for review (id: {rqid})[/green]")
            generated += 1

    # SaaS specs next
    if pipeline in ("all", "saas"):
        saas_opps = store.fetch_opportunities(type_="saas", limit=limit)
        if not saas_opps:
            console.print("[dim]No new SaaS ideas in queue. Run `scout` first.[/dim]")
        for opp in saas_opps:
            console.print(f"[cyan]Speccing SaaS idea:[/cyan] {opp['title'][:70]}")
            meta = json.loads(opp.get("metadata") or "{}")
            try:
                with console.status("Generating product spec + scaffold..."):
                    result = spec_saas({**opp, **meta})
            except Exception as exc:
                logger.warning("SaaS spec failed for %s: %s", opp["id"], exc)
                continue
            if not result:
                continue
            import json as _json
            rqid = store.add_to_review(
                opportunity_id=opp["id"],
                output_type="saas_spec",
                title=result.get("product_name") or opp["title"],
                output_content=_json.dumps(result, indent=2),
                metadata=result,
            )
            store.mark_opportunity(opp["id"], "working")
            console.print(f"[green]  → SaaS spec queued for review (id: {rqid})[/green]")
            generated += 1


    console.print(f"\n[bold]Work complete — {generated} items added to review queue.[/bold]")
    console.print("Run [bold]python main.py review[/bold] to approve or reject them.")


# ---------------------------------------------------------------------------
# review (interactive)
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--show-content/--no-content", default=True, help="Print the full generated content")
def review(show_content: bool) -> None:
    """Interactive review queue — read agent output, then approve or reject."""
    store.init_db()
    items = store.fetch_review_queue(status="pending")

    if not items:
        console.print("[green]No items pending review.[/green]")
        return

    console.print(f"[bold]{len(items)} item(s) pending your review.[/bold]\n")
    _review_table(items)
    console.print()

    for item in items:
        console.rule(f"[bold cyan]{item['output_type'].upper()}[/bold cyan]  {item['title']}")
        console.print(f"[dim]ID: {item['id']} | Opportunity: {item.get('opp_url', '—')} | Value: ${item.get('value_usd', 0):.0f}[/dim]\n")

        if show_content:
            content = item.get("output_content") or ""
            if item["output_type"] in ("article",):
                console.print(Markdown(content[:4000]))
            else:
                console.print(content[:4000])
            if len(content) > 4000:
                console.print(f"[dim]... ({len(content) - 4000} more characters)[/dim]")

        console.print()
        action = Prompt.ask(
            "[bold]Action[/bold]",
            choices=["approve", "reject", "skip"],
            default="skip",
        )

        if action == "approve":
            store.set_review_status(item["id"], "approved")
            store.mark_opportunity(item["opportunity_id"], "done")
            console.print("[green]✓ Approved — run `submit` to deliver to live platform.[/green]")
        elif action == "reject":
            note = Prompt.ask("Rejection reason (optional)", default="")
            store.set_review_status(item["id"], "rejected", note)
            store.mark_opportunity(item["opportunity_id"], "new")  # recycle — regenerate on next run
            console.print("[red]✗ Rejected — opportunity reset for next run.[/red]")
        else:
            console.print("[dim]Skipped.[/dim]")

        console.print()


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------

@cli.command()
def submit() -> None:
    """Deliver all approved items to their respective live platforms."""
    store.init_db()
    approved = store.fetch_review_queue(status="approved")

    if not approved:
        console.print("[dim]No approved items to submit. Run `review` first.[/dim]")
        return

    for item in approved:
        otype = item["output_type"]
        console.print(f"[cyan]Submitting[/cyan] [{otype}] {item['title'][:60]}")

        result: dict = {}
        if otype == "pr":
            result = submit_github_pr(item)
        elif otype == "article":
            result = publish_all_articles(item)
        elif otype == "saas_spec":
            console.print(
                "[yellow]SaaS specs are for manual implementation — build and deploy it yourself, "
                f"then run `python main.py monetize {item['id']} --price N` for a real subscription link.[/yellow]"
            )
            continue
        elif otype == "vuln_candidate":
            # NEVER auto-submitted to HackerOne or anywhere else — a wrong or
            # unverified security report is worse than no report at all, and
            # only you can actually reproduce and confirm this by hand.
            reports_dir = Path(__file__).parent / "security_reports"
            reports_dir.mkdir(exist_ok=True)
            report_path = reports_dir / f"{item['id']}.md"
            report_path.write_text(item.get("output_content") or "")
            store.set_review_status(item["id"], "submitted", submission_url=str(report_path))
            console.print(f"[green]  ✓ Report written to:[/green] {report_path}")
            console.print(
                "[yellow]  This is NOT submitted anywhere. Reproduce it yourself first, then "
                "paste it into a report at https://hackerone.com/github if it holds up.[/yellow]"
            )
            continue
        else:
            console.print(f"[red]Unknown output type: {otype}[/red]")
            continue

        if result.get("status") == "submitted":
            url = result.get("pr_url") or result.get("article_url") or result.get("all_urls") or ""
            store.set_review_status(item["id"], "submitted", submission_url=url)
            console.print(f"[green]  ✓ Submitted: {url}[/green]")
            # Show per-platform breakdown if multi-platform
            for line in result.get("message", "").splitlines():
                console.print(f"  [dim]{line}[/dim]")
        else:
            console.print(f"[red]  ✗ Error: {result.get('message', 'Unknown error')}[/red]")


# ---------------------------------------------------------------------------
# monetize — real Stripe subscription link for an approved, already-built SaaS spec
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("review_id")
@click.option("--price", type=float, required=True, help="Monthly subscription price in USD")
def monetize(review_id: str, price: float) -> None:
    """
    Create a real Stripe subscription payment link for an approved SaaS spec,
    and produce the final outreach message with the real link dropped in.

    This does NOT build or deploy anything — only use it after you've actually
    built and deployed the product yourself. Use a test-mode STRIPE_SECRET_KEY
    (sk_test_...) to try this safely before ever pointing it at a live key.
    """
    store.init_db()
    approved = store.fetch_review_queue(status="approved")
    item = next((i for i in approved if i["id"] == review_id and i["output_type"] == "saas_spec"), None)
    if not item:
        console.print(f"[red]No approved SaaS spec found with id {review_id}.[/red]")
        console.print("[dim]Run `python main.py review` first, or check the id with `dashboard`.[/dim]")
        return

    spec = json.loads(item.get("metadata") or "{}")
    product_name = spec.get("product_name") or item["title"]
    pitch = spec.get("outreach_pitch", "")

    console.print(f"[cyan]Product:[/cyan] {product_name}")
    console.print(f"[cyan]Price:[/cyan] ${price:.2f}/month")
    if not Confirm.ask(
        "\n[bold]This creates a REAL product + price + payment link in your Stripe account.[/bold] Continue?",
        default=False,
    ):
        console.print("[yellow]Cancelled — nothing created.[/yellow]")
        return

    from stripe_link import create_subscription_link
    try:
        link = create_subscription_link(product_name, price, description=spec.get("tagline", ""))
    except Exception as exc:
        console.print(f"[red]Stripe error: {exc}[/red]")
        return

    final_pitch = pitch.replace("[PRODUCT_URL]", link["payment_link_url"]) if pitch else (
        f"Built this for you: {product_name} — {link['payment_link_url']}"
    )
    store.set_review_status(item["id"], "submitted", submission_url=link["payment_link_url"])

    console.print(f"\n[green]✓ Real subscription link created:[/green] {link['payment_link_url']}")
    console.print("\n[bold]Final message — read it before you send it anywhere:[/bold]\n")
    console.print(Panel(final_pitch))


# ---------------------------------------------------------------------------
# log (manual income entry)
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("amount", type=float)
@click.option("--platform", default="github", help="Platform where income was received")
@click.option("--notes", default="", help="Optional notes")
def log(amount: float, platform: str, notes: str) -> None:
    """Manually log income received."""
    store.init_db()
    iid = store.log_income(review_id="manual", amount_usd=amount, platform=platform, notes=notes)
    console.print(f"[green]Logged ${amount:.2f} from {platform} (id: {iid})[/green]")


# ---------------------------------------------------------------------------
# dashboard
# ---------------------------------------------------------------------------

@cli.command()
def dashboard() -> None:
    """Full pipeline overview: opportunities, review queue, income."""
    store.init_db()
    _status_panel()

    # Opportunity counts
    counts = store.opportunity_counts()
    count_lines = []
    for type_ in ("bounty", "seo", "saas"):
        new = counts.get(f"{type_}:new", 0)
        working = counts.get(f"{type_}:working", 0)
        done = counts.get(f"{type_}:done", 0)
        count_lines.append(f"[bold]{type_.upper()}[/bold]  new:{new}  working:{working}  done:{done}")
    console.print(Panel("\n".join(count_lines) or "No opportunities yet — run `scout`",
                         title="[bold magenta]Opportunity Pipeline[/bold magenta]"))

    # Top opportunities
    top = store.fetch_opportunities(status="new", limit=10)
    _opp_table(top, title="Top New Opportunities (ranked by ROI)")

    # Review queue
    pending = store.fetch_review_queue(status="pending")
    approved = store.fetch_review_queue(status="approved")
    console.print(f"\n[bold]Review queue:[/bold] {len(pending)} pending, {len(approved)} approved & ready to submit")
    if pending:
        _review_table(pending[:5])

    # Income
    summary = store.income_summary()
    total = summary.get("total", 0)
    by_platform = summary.get("by_platform", {})
    income_str = f"[bold green]Total earned: ${total:.2f}[/bold green]"
    if by_platform:
        income_str += "\n" + "  ".join(f"{p}: ${v:.2f}" for p, v in by_platform.items())
    console.print(Panel(income_str, title="[bold green]Income Log[/bold green]", expand=False))

    console.print("\n[dim]Commands: scout | work | review | submit | log <amount> | run[/dim]")


# ---------------------------------------------------------------------------
# run (full cycle without submit — you review before anything goes live)
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--type", "pipeline", default="all",
              type=click.Choice(["all", "bounty", "seo", "saas", "scankit"]),
              help="Which pipeline to run")
@click.option("--limit", default=3, show_default=True, help="Max items to work on per pipeline type")
def run(pipeline: str, limit: int) -> None:
    """Full cycle: scout → work → dashboard. You still review before submit."""
    ctx = click.get_current_context()
    ctx.invoke(scout, pipeline=pipeline)
    console.print()
    ctx.invoke(work, pipeline=pipeline, limit=limit)
    console.print()
    ctx.invoke(dashboard)
    console.print(
        Panel(
            "Agent cycle complete.\n\n"
            "Next step: [bold]python main.py review[/bold] — read and approve/reject generated output.\n"
            "Then:       [bold]python main.py submit[/bold] — deliver approved items to live platforms.",
            title="[bold]What to do next[/bold]",
        )
    )


if __name__ == "__main__":
    cli()
