"""
ingestion/handler.py
────────────────────
Git ingestion pipeline entry-point.

Reads the most recent commit(s) from a git repository, formats them as
enriched Markdown documents, and stores them inside a Supermemory workspace
container.  Designed to be called:

  1. Directly by the ``hooks/post-push`` shell hook after each ``git push``.
  2. From the GitHub Actions workflow on push / pull-request merge.
  3. Manually for back-filling history:
       python -m ingestion.handler --repo /path/to/repo --since HEAD~10

Environment variables (loaded from .env):
  SUPERMEMORY_API_KEY        — Supermemory bearer token
  SUPERMEMORY_CONTAINER_TAG  — logical project namespace
  REPO_PATH                  — path to the git repository (overridden by --repo)
  PUSH_REFS                  — raw stdin lines from git post-push hook
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from dotenv import load_dotenv

# Allow running as ``python -m ingestion.handler`` from project root
sys.path.insert(0, str(Path(__file__).parent.parent))

from ingestion.supermemory_client import store_memory

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ingestion.handler")

# ── Constants ─────────────────────────────────────────────────────────────────
MAX_DIFF_CHARS = 8_000   # Supermemory memory size guardrail
MAX_COMMITS = 20         # Safety cap when back-filling


# ─────────────────────────────────────────────────────────────────────────────
#  Git helpers
# ─────────────────────────────────────────────────────────────────────────────

def _git(args: list[str], cwd: str) -> str:
    """Run a git sub-command and return stdout as a string."""
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",   # replace undecodable bytes with ? instead of crashing
        check=True,
    )
    return result.stdout.strip()


def _resolve_range(repo: str, push_refs_env: str | None) -> str:
    """
    Determine the commit range to ingest.

    Priority:
      1. PUSH_REFS env var (lines from post-push hook stdin).
      2. Fall back to HEAD~1..HEAD (last commit only).
    """
    if push_refs_env:
        shas = []
        for line in push_refs_env.strip().splitlines():
            parts = line.split()
            # format: <local-ref> <local-sha> <remote-ref> <remote-sha>
            if len(parts) >= 4:
                remote_sha = parts[3]
                local_sha = parts[1]
                zero = "0" * 40
                if remote_sha == zero:
                    # New branch pushed — use last commit only
                    shas.append(f"{local_sha}~1..{local_sha}")
                else:
                    shas.append(f"{remote_sha}..{local_sha}")
        if shas:
            return shas[0]  # handle first ref; multi-ref pushes are uncommon

    return "HEAD~1..HEAD"


def _iter_commits(repo: str, commit_range: str) -> Iterator[str]:
    """Yield individual commit SHAs in the given range (oldest → newest)."""
    try:
        log = _git(["log", "--pretty=%H", "--reverse", commit_range], cwd=repo)
    except subprocess.CalledProcessError:
        # Range may fail on a brand-new repo with only one commit
        log = _git(["log", "--pretty=%H", "-1"], cwd=repo)

    for sha in log.splitlines():
        sha = sha.strip()
        if sha:
            yield sha


def _commit_metadata(repo: str, sha: str) -> dict:
    """Return a dict of commit metadata fields."""
    fmt = "%H|%an|%ae|%ai|%s"
    raw = _git(["show", "-s", f"--pretty={fmt}", sha], cwd=repo)
    parts = raw.split("|", 4)
    return {
        "sha": parts[0],
        "author_name": parts[1] if len(parts) > 1 else "",
        "author_email": parts[2] if len(parts) > 2 else "",
        "timestamp": parts[3] if len(parts) > 3 else "",
        "subject": parts[4] if len(parts) > 4 else "",
    }


def _commit_body(repo: str, sha: str) -> str:
    """Return the full commit message body (excluding subject line)."""
    try:
        return _git(["show", "-s", "--pretty=%b", sha], cwd=repo)
    except subprocess.CalledProcessError:
        return ""


def _commit_diff(repo: str, sha: str) -> str:
    """Return the unified diff for a commit, truncated if necessary."""
    try:
        diff = _git(
            ["show", "--unified=3", "--no-color", "--diff-filter=ACDMR", sha],
            cwd=repo,
        )
    except subprocess.CalledProcessError:
        diff = ""

    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n… [diff truncated — exceeds storage limit]"
    return diff


def _changed_files(repo: str, sha: str) -> list[str]:
    """Return a list of file paths touched in the commit."""
    try:
        output = _git(["diff-tree", "--no-commit-id", "-r", "--name-only", sha], cwd=repo)
        return [f for f in output.splitlines() if f.strip()]
    except subprocess.CalledProcessError:
        return []


# ─────────────────────────────────────────────────────────────────────────────
#  Document builder
# ─────────────────────────────────────────────────────────────────────────────

def build_memory_document(meta: dict, body: str, diff: str, files: list[str]) -> str:
    """
    Assemble a rich Markdown document for storage in Supermemory.

    The document combines structured metadata, human-written commit intent,
    and the raw unified diff so that semantic search can surface it when a
    stack trace references any of the mutated file paths or symbol names.
    """
    changed_section = "\n".join(f"- `{f}`" for f in files) if files else "_No file changes detected_"

    doc = f"""# Commit: {meta['subject']}

## Metadata
| Field   | Value |
|---------|-------|
| SHA     | `{meta['sha']}` |
| Author  | {meta['author_name']} <{meta['author_email']}> |
| Date    | {meta['timestamp']} |

## Developer Intent
{body.strip() if body.strip() else "_No extended commit message provided._"}

## Changed Files
{changed_section}

## Unified Diff
```diff
{diff}
```
"""
    return doc.strip()


# ─────────────────────────────────────────────────────────────────────────────
#  Main ingestion routine
# ─────────────────────────────────────────────────────────────────────────────

async def ingest(repo: str, commit_range: str, container_tag: str) -> int:
    """
    Ingest commits in *commit_range* from *repo* into Supermemory.

    Returns the number of memories successfully stored.
    """
    stored = 0
    commits = list(_iter_commits(repo, commit_range))

    if not commits:
        logger.info("No commits found in range '%s'. Nothing to ingest.", commit_range)
        return 0

    # Cap to avoid accidentally flooding the workspace
    if len(commits) > MAX_COMMITS:
        logger.warning("Clamping %d commits to MAX_COMMITS=%d", len(commits), MAX_COMMITS)
        commits = commits[-MAX_COMMITS:]

    logger.info("Ingesting %d commit(s) into container '%s'", len(commits), container_tag)

    for sha in commits:
        try:
            meta = _commit_metadata(repo, sha)
            body = _commit_body(repo, sha)
            diff = _commit_diff(repo, sha)
            files = _changed_files(repo, sha)

            document = build_memory_document(meta, body, diff, files)

            sm_meta = {
                "commit_sha": meta["sha"],
                "author": meta["author_name"],
                "timestamp": meta["timestamp"],
                "changed_files": files,
            }

            await store_memory(
                content=document,
                container_tag=container_tag,
                metadata=sm_meta,
            )
            stored += 1
            logger.info("✅ Stored commit %s (%s)", sha[:8], meta["subject"][:60])

        except Exception as exc:  # noqa: BLE001
            logger.error("❌ Failed to store commit %s: %s", sha[:8], exc)

    return stored


# ─────────────────────────────────────────────────────────────────────────────
#  CLI entry-point
# ─────────────────────────────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ingest git commits into Supermemory for hot-fix context."
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("REPO_PATH", "."),
        help="Absolute path to the git repository (default: REPO_PATH env var or CWD).",
    )
    parser.add_argument(
        "--since",
        default=None,
        metavar="REF",
        help="Git range to ingest, e.g. HEAD~5..HEAD or a specific SHA. "
             "Defaults to the range from the post-push hook or HEAD~1..HEAD.",
    )
    parser.add_argument(
        "--container",
        default=None,
        help="Override the Supermemory container tag (default: SUPERMEMORY_CONTAINER_TAG env var).",
    )
    return parser.parse_args()


def main() -> None:
    # Load .env from two possible locations: project root or CWD
    for env_path in [
        Path(__file__).parent.parent / ".env",
        Path.cwd() / ".env",
    ]:
        if env_path.exists():
            load_dotenv(env_path)
            break

    args = _parse_args()

    repo = str(Path(args.repo).resolve())
    container_tag = args.container or os.environ.get("SUPERMEMORY_CONTAINER_TAG", "hotfix-context-engine")
    push_refs_env = os.environ.get("PUSH_REFS")
    commit_range = args.since or _resolve_range(repo, push_refs_env)

    logger.info("Repo: %s  Range: %s  Container: %s", repo, commit_range, container_tag)

    stored = asyncio.run(ingest(repo, commit_range, container_tag))
    logger.info("Ingestion complete — %d memory/memories stored.", stored)
    sys.exit(0 if stored >= 0 else 1)


if __name__ == "__main__":
    main()
