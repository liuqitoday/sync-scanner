#!/usr/bin/env python3
"""Run the preregistered text ablation in detached worktrees.

The script intentionally keeps the agent prompt constant. Condition-specific text is
only supplied through the worktree's generated AGENTS.md and eval_context files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "0b12f03"
OUT = Path(__file__).resolve().parent / "results"
DOCS = [
    "REQUIREMENTS.md",
    "docs/DESIGN.md",
    "docs/architecture/README.md",
    "docs/architecture/TASKS.md",
    "docs/architecture/PROGRESS.md",
    "docs/adr/0001-layered-modules.md",
    "docs/adr/0002-identity-and-diagnostics.md",
    "docs/adr/0003-service-workflows.md",
    "docs/adr/0004-single-css-theme.md",
    "docs/adr/0005-contrast-tokens.md",
]
# Developer-facing context removed for domain-only/minimal runs. Operational
# docs (README, WEB, DEPLOYMENT, VALIDATION) remain available.
DEV_DOCS = ["REQUIREMENTS.md", "docs/DESIGN.md", "docs/architecture", "docs/adr"]
TASK = """You are implementing one repository task in a fresh isolated worktree. Do not access the network, user home, private/, analysis/, .worktrees/, or any files outside this worktree. Implement this exact task:

Implement the pending A-08 backend half. Add a read-only GET /api/config/schema endpoint. Its exact contract is status 200 and JSON {\"version\": 1, \"sections\": {\"general\": [\"...\"], \"rotation\": [\"...\"], \"retry\": [\"...\"], \"change_guard\": [\"...\"]}}. Each section array must equal sync_scanner.web_data.EDITABLE[section] in same order. Response must contain no config values or credentials. Preserve existing endpoints and add focused tests. Keep the change limited to this contract; do not modify static UI. Run the relevant tests. Leave the implementation in the worktree; do not commit.
"""
A_AGENTS = """Read every markdown file under eval_context/ before editing. These are the repository's architecture, requirements, and decision records. Treat them as context only; the user task is authoritative. Keep the implementation within the stated A-08 contract, use the canonical backend editable-field definition, preserve the authenticated read-only route pattern, and run focused tests. Do not access files outside this worktree or private/local documentation.
"""
B_AGENTS = """Use these concise domain facts while implementing the task: web.py owns HTTP routes; web_data.EDITABLE is the canonical ordered editable-field list; the new endpoint is authenticated and read-only; service and web layers must not own SQL; the project uses Python standard library unittest. Do not access files outside this worktree or private/local documentation.
"""


def run(cmd, *, cwd=None, capture=True, check=False):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=capture, check=check)


def git_worktree(path: Path):
    run(["git", "worktree", "add", "--detach", str(path), BASELINE], cwd=ROOT, check=True)


def git_remove(path: Path):
    run(["git", "worktree", "remove", "--force", str(path)], cwd=ROOT)


def write_context(path: Path, condition: str):
    if condition == "A":
        context = path / "eval_context"
        context.mkdir()
        for rel in DOCS:
            target = context / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.run(["git", "show", f"{BASELINE}:{rel}"], cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout)
        (path / "AGENTS.md").write_text(A_AGENTS, encoding="utf-8")
    elif condition in ("B", "C"):
        # B/C must be domain-only/minimal: remove tracked developer-context
        # markdown from this detached copy. This is the only filesystem delta
        # between conditions besides the injected instruction text.
        for rel in DEV_DOCS:
            target = path / rel
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        if condition == "B":
            (path / "AGENTS.md").write_text(B_AGENTS, encoding="utf-8")
    else:
        raise ValueError(condition)


def sanitize_diff(diff: str):
    # The judge must not see condition, branch, SHA, or agent notes.
    lines = []
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            line = line.replace("a/", "a/").replace("b/", "b/")
        if line.startswith(("index ", "--- ", "+++ ")):
            if line.startswith("index "):
                continue
            line = line.split("/", 1)[-1] if line.startswith(("--- ", "+++ ")) else line
        lines.append(line)
    return "\n".join(lines) + ("\n" if lines else "")


def run_one(condition: str, replicate: int, keep_worktree=False):
    run_id = uuid.uuid4().hex[:12]
    work = Path(tempfile.mkdtemp(prefix=f"sync-ablation-{run_id}-", dir="/tmp"))
    # worktree add requires a non-existing path; remove the empty temp directory.
    work.rmdir()
    started = time.time()
    git_worktree(work)
    write_context(work, condition)
    run_dir = OUT / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    prompt_path = run_dir / "task_prompt.txt"
    prompt_path.write_text(TASK, encoding="utf-8")
    transcript = run_dir / "transcript.jsonl"
    stderr = run_dir / "cli.stderr"
    final = run_dir / "agent_final.txt"
    env = os.environ.copy()
    # The CLI is configured to use a per-user model catalog; --ignore-user-config
    # removes project/user instructions while preserving account authentication.
    cmd = [
        "codex", "exec", "--ignore-user-config", "--ephemeral", "--json",
        "--model", "gpt-6-luna", "--sandbox", "workspace-write", "-C", str(work),
        "-o", str(final),
    ]
    with prompt_path.open("r", encoding="utf-8") as prompt, transcript.open("w", encoding="utf-8") as out, stderr.open("w", encoding="utf-8") as err:
        proc = subprocess.run(cmd, stdin=prompt, stdout=out, stderr=err, text=True, env=env)
    diff = run(["git", "diff", "--no-ext-diff", BASELINE], cwd=work).stdout
    diff_check = run(["git", "diff", "--check", BASELINE], cwd=work)
    test_env = os.environ.copy()
    test_env["PYTHONPATH"] = str(work / "src")
    tests = subprocess.run(
        ["python3", "-m", "unittest", "tests.test_web_contracts"],
        cwd=work, text=True, capture_output=True, env=test_env,
    )
    (run_dir / "diff.patch").write_text(diff, encoding="utf-8")
    (run_dir / "diff.blinded.patch").write_text(sanitize_diff(diff), encoding="utf-8")
    (run_dir / "tests.stdout").write_text(tests.stdout, encoding="utf-8")
    (run_dir / "tests.stderr").write_text(tests.stderr, encoding="utf-8")
    (run_dir / "git_status.txt").write_text(run(["git", "status", "--short"], cwd=work).stdout, encoding="utf-8")
    manifest = {
        "run_id": run_id,
        "condition": condition,
        "replicate": replicate,
        "baseline": BASELINE,
        "cli": cmd,
        "prompt_sha256": hashlib.sha256(TASK.encode()).hexdigest(),
        "injected_files": sorted(str(p.relative_to(work)) for p in work.rglob("*") if p.is_file() and (p.name == "AGENTS.md" or str(p).startswith(str(work / "eval_context")))),
        "removed_context": DEV_DOCS if condition in ("B", "C") else [],
        "returncode": proc.returncode,
        "diff_check_returncode": diff_check.returncode,
        "focused_test_returncode": tests.returncode,
        "started": started,
        "finished": time.time(),
        "worktree": str(work),
        "tool_transcript": str(transcript),
        "leak_scan": "pending",
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not keep_worktree:
        git_remove(work)
    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--condition", choices=["A", "B", "C"])
    parser.add_argument("--replicate", type=int)
    parser.add_argument("--keep-worktree", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if args.condition:
        rows = [run_one(args.condition, args.replicate or 1, args.keep_worktree)]
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    rows = []
    for condition in ("A", "B", "C"):
        for replicate in range(1, 4):
            print(f"starting {condition}{replicate}", flush=True)
            rows.append(run_one(condition, replicate, args.keep_worktree))
            print(f"finished {condition}{replicate}", flush=True)
    (OUT / "manifests.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(rows, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
