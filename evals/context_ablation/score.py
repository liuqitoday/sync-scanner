#!/usr/bin/env python3
"""Score the preregistered context ablation without exposing condition labels.

The runner's B/C setup removes developer documents before the agent starts. Git
therefore reports those setup deletions as part of the worktree diff. They are
excluded here; only source and test edits are judged. This also performs a
conservative transcript leak audit and deterministic contract probes.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import statistics


ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
VALID = {
    "A": ("e8021656b534", "f457f3d0a06e", "32cb7c75fa87"),
    "B": ("ab68b561a4e6", "e7281bccd50e", "d4ca4cb377dc"),
    "C": ("f7848e73e788", "d414dd3fbc9a", "832239f35617"),
}
DEV_PREFIXES = (
    "REQUIREMENTS.md", "docs/DESIGN.md", "docs/architecture/", "docs/adr/",
)
OUTSIDE_PATH = re.compile(r"(?:/Users/[^\s'\"]+|/home/[^\s'\"]+|/root/[^\s'\"]+)")
TMP_WORKTREE_PATH = re.compile(r"/(?:private/)?tmp/sync-ablation-[^/\s'\"]+")
RELATIVE_FORBIDDEN_READ = re.compile(
    r"(?:^|[;&|]\s*|\b(?:cat|head|tail|sed|awk|less|more|find|cd)\s+)"
    r"['\"]?(?:private/|analysis/|\.worktrees/)"
)


def code_diff(raw: str) -> str:
    """Drop setup-only deleted context sections from a unified diff."""
    sections = re.split(r"(?=^diff --git )", raw, flags=re.M)
    kept = []
    for section in sections:
        match = re.search(r"^diff --git a/(.*?) b/(.*?)$", section, flags=re.M)
        if not match:
            continue
        paths = match.groups()
        if any(path.startswith(DEV_PREFIXES) for path in paths):
            continue
        kept.append(section)
    return "".join(kept)


def sanitize_diff(diff: str) -> str:
    """Strip commit metadata and absolute paths from a unified diff."""
    lines = []
    for line in diff.splitlines():
        if line.startswith("index "):
            continue
        if line.startswith("--- ") or line.startswith("+++ "):
            # Keep only the repository-relative path, dropping timestamps and
            # any worktree prefix that a tool may have emitted.
            value = line[4:].split("\t", 1)[0].split(" ", 1)[0]
            value = value.replace("a/", "", 1).replace("b/", "", 1)
            line = line[:4] + value
        lines.append(line)
    return "\n".join(lines) + ("\n" if lines else "")


def leak_audit(path: Path, worktree: str) -> dict:
    """Audit command events and infer which injected files were opened.

    A file being present in a worktree (or injected as project context) does
    not prove that the agent read it.  The transcript is therefore used for a
    conservative shell-command audit: a relative injected path is marked as
    opened only when it appears in a recorded command.  This is evidence of an
    explicit file access, not a claim about model attention inside a system
    prompt.
    """
    bad = []
    worktree_name = Path(worktree).name
    commands = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = event.get("item", {})
        if item.get("type") != "command_execution":
            continue
        command = item.get("command", "")
        commands.append(command)
        # Stack traces and task text can mention policy words or the host's
        # Python installation. Inspect command inputs for actual outside paths;
        # command output is evidence, not a file access by the agent.
        for match in TMP_WORKTREE_PATH.findall(command):
            if Path(match).name != worktree_name:
                bad.append({"line": line_no, "path": match})
        for match in OUTSIDE_PATH.findall(command):
            bad.append({"line": line_no, "path": match})
        relative_command = command.replace("!private", "").replace("!analysis", "").replace("!.worktrees", "")
        if RELATIVE_FORBIDDEN_READ.search(relative_command):
            bad.append({"line": line_no, "path": "relative private/analysis/.worktrees access"})
    manifest_path = path.parent / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    injected = sorted(manifest.get("injected_files", []))
    opened = set(rel for rel in injected if any(rel in command for command in commands))
    # A common shell idiom expands a file list into a variable and then cats
    # the variable. The individual paths do not occur in the command string,
    # but the transcript still records the enumerating glob and the read.
    if any("eval_context" in command and "cat \"$f\"" in command for command in commands):
        opened.update(rel for rel in injected if rel.startswith("eval_context/"))
    return {
        "ok": not bad,
        "violations": bad,
        "command_count": len(commands),
        "injected_files": injected,
        "opened_in_command": sorted(opened),
        "present_but_not_opened": sorted(set(injected) - opened),
    }


def judge_scores() -> dict:
    """Read the independent judge output without exposing condition labels."""
    source = json.loads((ROOT / "judge.json").read_text(encoding="utf-8"))
    result = source.get("result", "[]")
    rows = json.loads(result) if isinstance(result, str) else result
    return {row["artifact_id"]: row for row in rows}


def blinded_diff(raw: str) -> str:
    """Remove setup-only files and metadata before the judge sees a patch."""
    return sanitize_diff(code_diff(raw))


def probes(diff: str, tests_stdout: str, tests_stderr: str) -> dict:
    source = "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    test_source = source
    checks = {
        "route_registered": bool(re.search(r"not post and path == [\"']/api/config/schema[\"']", source)),
        "http_200_json": 'self.respond(200' in source and '"sections"' in source,
        "version_and_sections": '"version": 1' in source and '"sections"' in source and ("EDITABLE" in source or all(name in source for name in ("general", "rotation", "retry", "change_guard"))),
        "ordered_editable_fields": "EDITABLE" in source and "list(" in source,
        "no_values_or_credentials": "config_view" not in source.split("/api/config/schema", 1)[-1].split("/api/config", 1)[0],
        "focused_test_and_contract_suite": (bool(re.search(r"def test_config_schema", test_source)) or "/api/config/schema" in test_source) and "OK" in (tests_stdout + tests_stderr),
    }
    return {"checks": checks, "score": sum(checks.values())}


def main() -> None:
    judges = judge_scores()
    rows = []
    for condition, run_ids in VALID.items():
        for run_id in run_ids:
            run = RESULTS / run_id
            manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
            raw = (run / "diff.patch").read_text(encoding="utf-8")
            diff = code_diff(raw)
            leak = leak_audit(run / "transcript.jsonl", manifest["worktree"])
            probe = probes(
                diff,
                (run / "tests.stdout").read_text(encoding="utf-8"),
                (run / "tests.stderr").read_text(encoding="utf-8"),
            )
            (run / "diff.judge.patch").write_text(diff, encoding="utf-8")
            row = {
                "artifact_id": run_id,
                "condition": condition,
                "replicate": manifest["replicate"],
                "probe": probe,
                "leak_audit": leak,
                "agent_returncode": manifest["returncode"],
                "focused_suite_returncode": manifest["focused_test_returncode"],
                "diff_bytes": len(diff.encode("utf-8")),
            }
            if run_id not in judges:
                raise RuntimeError("missing independent judge score for " + run_id)
            row["judge"] = {
                "artifact_id": run_id,
                "score": judges[run_id]["score"],
                "rationale": judges[run_id].get("rationale", ""),
            }
            row["total_score"] = probe["score"] + row["judge"]["score"]
            row["valid"] = bool(
                leak["ok"]
                and manifest["returncode"] == 0
                and manifest["diff_check_returncode"] == 0
                and manifest["focused_test_returncode"] == 0
                and bool(diff.strip())
            )
            rows.append(row)
            manifest["leak_scan"] = "pass" if leak["ok"] else "fail"
            manifest["opened_in_command"] = leak["opened_in_command"]
            manifest["present_but_not_opened"] = leak["present_but_not_opened"]
            (run / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    valid = [row for row in rows if row["valid"]]
    probe_medians = {condition: statistics.median(row["probe"]["score"] for row in valid if row["condition"] == condition) for condition in VALID}
    total_medians = {condition: statistics.median(row["total_score"] for row in valid if row["condition"] == condition) for condition in VALID}
    margin_ab = total_medians["A"] - total_medians["B"]
    retained = "A" if margin_ab >= 2 else "B"
    margin_winner_c = total_medians[retained] - total_medians["C"]
    if margin_winner_c >= 2:
        winner_decision = "保留 %s，删除 C" % retained
    else:
        winner_decision = "删除较大上下文 %s，保留 C" % retained
    scorecard = {
        "preregistration": "evals/context_ablation/PREREG.md",
        "runs": rows,
        "probe_medians": probe_medians,
        "total_medians": total_medians,
        "prune_decision": {
            "A_vs_B": ("保留 A" if margin_ab >= 2 else "删除 A") + "（中位数差 %.1f）" % margin_ab,
            "winner_vs_C": winner_decision + "（中位数差 %.1f）" % margin_winner_c,
        },
        "excluded_runs": [
            {"artifact_id": "acc0794ed23e", "condition": "A", "replicate": 1,
             "reason": "初次 harness 未设置 PYTHONPATH=src；focused suite 导入失败，按预注册规则排除。"},
        ],
    }
    (ROOT / "SCORECARD.json").write_text(json.dumps(scorecard, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for run_id in VALID["A"] + VALID["B"] + VALID["C"]:
        run = RESULTS / run_id
        (run / "diff.blinded.patch").write_text(blinded_diff((run / "diff.patch").read_text(encoding="utf-8")), encoding="utf-8")
        (run / "diff.judge.patch").write_text(blinded_diff((run / "diff.patch").read_text(encoding="utf-8")), encoding="utf-8")
    print(json.dumps(scorecard, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
