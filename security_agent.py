"""
security_agent.py — points the LLM at specific, hand-picked files in GitHub's
own open-source clients (GitHub CLI, GitHub Desktop) and asks it to reason
about real, reachable vulnerabilities.

This deliberately mirrors the bounty pipeline's philosophy: point it at
specific, chosen targets rather than let it roam free across an entire
codebase. TARGET_FILES below is a curated list, picked by hand after reading
real directory structure and a few real files (not guessed) — see the git
history / conversation this was built in for the recon that produced it.

Grounded in the actual, currently-published GitHub Bug Bounty rules
(bounty.github.com — Scope / Targets / Rules / Ineligible submissions, as
pasted into this project in the session that built this file):

  - GitHub CLI (cli/cli) and GitHub Desktop (desktop/desktop) are both
    explicitly listed as in-scope Targets, and both are fully open source —
    no hosted infrastructure, license, or trial signup needed to research them.
  - Findings should be reported through HackerOne (hackerone.com/github) to be
    eligible for a bounty reward — confirmed directly from both repos'
    SECURITY.md files, which point there for bounty-eligible reports.
  - "Local access" vulnerabilities are ineligible ACROSS THE WHOLE PROGRAM,
    not just GES. Anything that requires the attacker to already have a shell
    on the victim's machine is worthless here — the agent needs to reason
    about remote/network-reachable attack paths: a malicious repository, a
    malicious CLI extension or "skill" package, a crafted URL/deep-link, a
    malicious git remote — not "if an attacker already has your machine..."
  - "Use of known-vulnerable software" is only eligible with DEMONSTRATED,
    REACHABLE impact — cli/cli's own SECURITY.md is explicit about this: they
    use govulncheck to check reachability and will close reports that just
    cite a CVE without a call chain or PoC into the vulnerable symbol.
  - Vulnerabilities in upstream dependencies themselves are out of scope —
    report those to the dependency's maintainers, not here.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agents import _call_llm, _safe_json
from config import HAS_LLM, LLM_CAPABLE

logger = logging.getLogger("income_agents.security_agent")


# ---------------------------------------------------------------------------
# Curated targets — picked from real recon, not a blind directory walk.
# Each tuple is (relative_path, why_this_file_specifically).
# ---------------------------------------------------------------------------

TARGET_FILES: dict[str, list[tuple[str, str]]] = {
    "cli": [
        ("internal/authflow/flow.go",
         "OAuth device-flow implementation — logic bugs here affect how every user authenticates."),
        ("internal/keyring/keyring.go",
         "Where CLI tokens/secrets are actually stored on disk/OS keychain."),
        ("internal/config/config.go",
         "Config file read/write — may handle tokens or trust boundaries between hosts."),
        ("git/command.go",
         "Builds and runs real git subprocess commands — check whether repo/branch/remote names "
         "or other externally-influenced strings can smuggle extra git arguments or shell content."),
        ("git/client.go",
         "Higher-level git operations built on command.go — same injection concern, different call sites."),
        ("git/url.go",
         "Parses git remote URLs — a malicious remote/clone URL is fully attacker-controlled input."),
        ("pkg/cmd/extension/manager.go",
         "Installs and RUNS third-party gh extensions — an extension is attacker-controlled code by "
         "design once installed; check what happens BEFORE a user consciously chooses to trust one "
         "(name confusion, path handling, verification gaps)."),
        ("pkg/cmd/extension/git.go",
         "How extension source is fetched via git — same remote-URL concern as git/url.go, narrower scope."),
        ("pkg/cmd/extension/http.go",
         "How extension release artifacts are fetched over HTTP — check download source validation."),
        ("internal/skills/installer/installer.go",
         "NEW subsystem (gh 'skills' feature) — installs downloaded packages. Newer code is "
         "statistically less audited; this is exactly the kind of recently-launched feature "
         "GitHub's own bounty rules point researchers toward."),
        ("internal/skills/lockfile/lockfile.go",
         "Integrity/lockfile verification for installed skills — the actual security boundary "
         "for the installer above. If this can be bypassed, the installer's checks don't matter."),
        ("internal/skills/registry/registry.go",
         "Where the skill registry/download source is resolved and validated."),
        ("internal/zip/zip.go",
         "Zip extraction used by the extension/skill installers above. Already spot-checked by hand "
         "and looks correct (uses internal/safepaths.Absolute.Join, which rejects path-traversal "
         "entries) — included so the LLM double-checks that read, not to re-guess from scratch."),
        ("internal/skills/discovery/discovery.go",
         "Where file.Path values actually come from for skill installation -- the real source feeding "
         "installer.go's TrimPrefix/Join logic (already checked and found sound). The installer's "
         "downstream containment check held up on manual review, so the more interesting open question "
         "is upstream: can DiscoverSkillFiles itself be made to return something unexpected from a "
         "crafted repo tree (odd characters, symlink tree entries, huge/degenerate trees)? This file "
         "was too large for the first version of this tool's code-truncation limit to fully see -- "
         "raised the limit specifically so this file gets read in full."),
        ("internal/skills/frontmatter/frontmatter.go",
         "Injects metadata into SKILL.md content pulled from an attacker-controllable repo -- check for "
         "template/content injection into whatever consumes this file after install (an agent runtime)."),
        ("pkg/ssh/ssh_keys.go",
         "SSH key handling/generation for git operations -- not reviewed yet."),
        ("internal/config/migration/multi_account.go",
         "Config format migration logic -- migrations that read an older, less-validated format are a "
         "classic spot for a trust-boundary gap that normal read/write paths don't have."),
    ],
    "desktop": [
        ("app/src/main-process/main.ts",
         "Electron main process — registers the x-github-client:// protocol handler for deep links "
         "and sets up IPC. Classic Electron attack surface: a crafted URL/link is fully "
         "attacker-controlled and reaches this code without the user 'choosing' anything first."),
        ("app/src/main-process/squirrel-updater.ts",
         "Real native auto-updater (Squirrel). Auto-updaters are one of the highest-value classes "
         "of desktop-app vulnerability if update source/signature verification is weak — check "
         "whether the update source and payload are actually verified before being applied."),
        ("app/src/lib/trampoline/trampoline-server.ts",
         "Local server Desktop uses to hand git credentials to a git subprocess without them "
         "touching disk directly. NOTE: pure same-machine access to this is 'local access' and "
         "ineligible per the bounty rules — only flag this if there's a way to reach it or confuse "
         "it about WHICH repo's credentials to serve beyond ordinary local-process access."),
        ("app/src/lib/trampoline/trampoline-tokens.ts",
         "Token issuance/scoping for the trampoline server above — the actual boundary that decides "
         "which credential goes to which request."),
        ("app/src/lib/trampoline/trampoline-credential-helper.ts",
         "Git credential-helper protocol implementation talking to the trampoline server."),
        ("app/src/lib/ssh/ssh.ts",
         "SSH key handling for git operations over SSH."),
    ],
}

# GitHub's own repo slugs, for building the report's target field.
REPO_SLUGS = {
    "cli": "cli/cli",
    "desktop": "desktop/desktop",
}

# Generous on purpose: Claude's context window is ~200k tokens, so 40k chars
# (roughly 1300-1500 lines of code) costs nothing and actually gets read.
# The first version of this capped at 9000 chars, which silently truncated
# several of the larger target files below by 60-70% -- e.g. git/client.go
# (29k chars) and pkg/cmd/extension/manager.go (24k chars) were reviewed on
# barely a third of their real content, with no warning that it happened.
# review_file_for_vulnerabilities() now logs explicitly whenever a file still
# exceeds this and gets cut, so that failure mode can't happen silently again.
MAX_CODE_CHARS = 40_000


INELIGIBLE_GUARDRAILS = """\
Do NOT report a finding if it falls into any of these categories — GitHub's \
published bug bounty rules explicitly classify them as ineligible, so flagging \
them wastes the researcher's time:

- Requires the attacker to already have local/shell access to the victim's machine.
  ("Local access" is ineligible across the ENTIRE program, not just this repo.)
- A dependency has a known CVE, but you cannot show a concrete, reachable call
  chain from this application's own code into the vulnerable symbol. Citing a
  CVE number alone is not enough.
- The vulnerability is actually IN an upstream dependency's own code, not in
  code this repository wrote — that belongs to the dependency's maintainers.
- OAuth client ID/secret being visible/embedded in this client — that's expected
  and explicitly called out as by-design for GitHub-owned clients like this one.
- Anything that's just "this code could theoretically be cleaner/safer" without
  a concrete way an attacker actually reaches and exploits it. A code smell is
  not a vulnerability submission.
"""


def _build_prompt(repo_key: str, file_path: str, why: str, code: str) -> str:
    return f"""You are an experienced application security researcher doing PAID BUG \
BOUNTY research under GitHub's own published, currently-active bug bounty program. \
Your target today is {REPO_SLUGS[repo_key]}, which is an explicitly IN-SCOPE, \
fully open-source target under that program.

FILE UNDER REVIEW: {file_path}
WHY THIS FILE WAS PICKED: {why}

{INELIGIBLE_GUARDRAILS}

Your job: read the code below and decide whether it contains a REAL, REMOTELY- \
OR NETWORK-REACHABLE security vulnerability — something a human researcher could \
actually verify, reproduce, and report for a reward. This is a CANDIDATE for a \
human to manually verify before anything is ever reported — it is fine and \
expected to flag things at medium confidence for a human to triage, but do NOT \
claim high confidence unless the code plainly demonstrates the flaw in front of \
you. Do not invent behavior you cannot see in this snippet. Do not fabricate CVE \
numbers or claim to have tested something dynamically — you are reasoning about \
this static code only.

If nothing here rises to a real, reachable, reportable issue, say so plainly — \
returning vulnerable: false is a completely normal and expected outcome, and is \
much more useful than a stretched finding.

CODE:
```
{code[:MAX_CODE_CHARS]}
```

Respond with ONLY a JSON object with exactly these keys:
  vulnerable      — true | false
  title           — short title (only meaningful if vulnerable: true)
  summary         — what the issue is, in plain terms
  reachability    — SPECIFICALLY how an attacker triggers this remotely/over the \
network (e.g. "a malicious git remote URL", "a crafted deep link", "a malicious \
extension package") — not "an attacker could theoretically..."
  impact          — what actually happens if exploited, and who is affected
  repro_steps     — numbered plain-text steps a human could follow to verify this
  confidence      — "high" | "medium" | "low\""""


def review_file_for_vulnerabilities(repo_key: str, file_path: str, why: str, code: str) -> dict[str, Any] | None:
    """
    Ask the capable LLM to reason about one specific, hand-picked file.
    Returns a finding dict if it believes there's a real, reachable issue,
    or None if it found nothing worth a human's time (the expected, common case).
    """
    if not HAS_LLM:
        return None

    if len(code) > MAX_CODE_CHARS:
        logger.warning(
            "%s is %d chars, only reviewing the first %d — the LLM did NOT see "
            "the rest of this file. A 'nothing flagged' result here is not a clean bill of health.",
            file_path, len(code), MAX_CODE_CHARS,
        )

    prompt = _build_prompt(repo_key, file_path, why, code)
    raw = _call_llm(
        prompt,
        system="You are a precise, conservative security researcher. Output only valid JSON — no preamble, no markdown fences.",
        model=LLM_CAPABLE,
        max_tokens=3000,
    )
    parsed = _safe_json(raw)
    if not parsed or not parsed.get("vulnerable"):
        return None

    return {
        "type": "security_finding",
        "source": "security_agent",
        "repo": REPO_SLUGS[repo_key],
        "file_path": file_path,
        "title": f"{REPO_SLUGS[repo_key]}: {parsed.get('title') or file_path}",
        "summary": parsed.get("summary", ""),
        "reachability": parsed.get("reachability", ""),
        "impact": parsed.get("impact", ""),
        "repro_steps": parsed.get("repro_steps", ""),
        "confidence": parsed.get("confidence", "low"),
    }


def scan_repo_security(repo_key: str, clone_path: str) -> list[dict[str, Any]]:
    """
    Walk this repo's curated TARGET_FILES, read each real file from the local
    clone, and ask the LLM to review it. Returns only the files it flagged —
    most files should come back with nothing, and that's the expected, healthy
    result of pointing this at a small, hand-picked set rather than everything.
    """
    if repo_key not in TARGET_FILES:
        raise ValueError(f"Unknown repo_key {repo_key!r} — expected one of {list(TARGET_FILES)}")

    base = Path(clone_path)
    findings: list[dict[str, Any]] = []

    for rel_path, why in TARGET_FILES[repo_key]:
        full_path = base / rel_path
        if not full_path.is_file():
            logger.warning("Target file not found (repo layout may have changed): %s", full_path)
            continue

        code = full_path.read_text(errors="replace")
        logger.info("Reviewing %s (%d lines)...", rel_path, code.count("\n") + 1)

        try:
            finding = review_file_for_vulnerabilities(repo_key, rel_path, why, code)
        except Exception as exc:
            logger.warning("Review failed for %s: %s", rel_path, exc)
            continue

        if finding:
            logger.info("  -> flagged (confidence: %s)", finding["confidence"])
            findings.append(finding)
        else:
            logger.info("  -> nothing flagged")

    return findings
