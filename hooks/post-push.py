#!/usr/bin/env python3
"""
post-push hook (Python — works on Windows, macOS, and Linux)

Install:
    copy this file to .git/hooks/post-push  (Windows)
    cp this file to .git/hooks/post-push    (macOS/Linux)

No chmod needed on Windows.
"""
import os
import sys
import subprocess
from pathlib import Path

# ── Locate the engine ─────────────────────────────────────────────────────────
ENGINE_DIR = os.environ.get(
    "HOTFIX_ENGINE_DIR",
    str(Path(__file__).parent.parent.parent.parent / "hotfix-context-engine")
)
ENGINE_DIR = str(Path(ENGINE_DIR).resolve())

# ── Find Python inside the engine's venv ─────────────────────────────────────
candidates = [
    Path(ENGINE_DIR) / ".venv" / "Scripts" / "python.exe",   # Windows venv
    Path(ENGINE_DIR) / ".venv" / "bin" / "python",            # Unix venv
]
python = next((str(p) for p in candidates if p.exists()), sys.executable)

# ── Resolve repo root (two levels up from .git/hooks/) ───────────────────────
REPO_ROOT = str(Path(__file__).parent.parent.parent.resolve())

# ── Load PUSH_REFS from stdin (git passes refs on stdin) ─────────────────────
push_refs = sys.stdin.read() if not sys.stdin.isatty() else ""

env = {**os.environ, "PUSH_REFS": push_refs, "REPO_PATH": REPO_ROOT}

print("🔁 hotfix-context-engine: ingesting commit context into Supermemory…")

result = subprocess.run(
    [python, "-m", "ingestion.handler", "--repo", REPO_ROOT],
    cwd=ENGINE_DIR,
    env=env,
)

if result.returncode == 0:
    print("✅ hotfix-context-engine: ingestion complete.")
else:
    print(f"⚠️  hotfix-context-engine: ingestion failed (exit {result.returncode}). Push succeeded.", file=sys.stderr)

# Always exit 0 — never block the push
sys.exit(0)
