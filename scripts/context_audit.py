#!/usr/bin/env python3
"""Inventory repository prose without publishing ignored local document contents.

The ledger hashes exact source blocks. By default it reads the working tree so
the report describes the workspace being reviewed; ``--revision HEAD`` creates a
repeatable pre-change baseline for an ablation. Taxonomy rules are reviewable
heuristics: named test owners identify where a claim belongs, not a claim that
every sentence has been proved by those tests.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import subprocess


CATEGORIES = (
    "restates_code_or_types",
    "mechanically_enforceable",
    "irreducible_judgment",
)
EXCLUDE_PARTS = {
    ".git", ".worktrees", "dist", "build", "node_modules", ".venv", "venv", "evals",
    "__pycache__",
}
OPERATOR = {"README.md", "docs/DEPLOYMENT.md", "docs/WEB.md", "SECURITY.md"}
HISTORY = {"CHANGELOG.md", "docs/VALIDATION.md", "docs/architecture/PROGRESS.md"}
AGENT_NAMES = {"AG" + "ENTS.md", "CLAUDE.md", "AGENTS.md"}
CURSOR_NAMES = {".cursorrules"}
RULE_NAMES = AGENT_NAMES | CURSOR_NAMES | {".editorconfig", ".gitignore"}

OWNER_RULES = [
    (r"indent|charset|end_of_line|trailing_whitespace|insert_final_newline|root =|indent_style", [
        ".editorconfig",
    ]),
    (r"schema|DDL|迁移|旧账本|旧版|user_version|SQLite|数据库|事务|账本", [
        "src/sync_scanner/schema.py", "src/sync_scanner/db.py",
        "tests/test_manifest.py", "tests/test_endpoint_migration.py",
    ]),
    (r"叶子|导入|依赖|模块|Service|service|facade|门面|编排|分层|SQL|权威实现|重复实现", [
        "tests/test_architecture.py",
    ]),
    (r"CSS|token|theme|对比度|颜色|布局|px|前端|HTML|界面|断点|样式|textContent|页面", [
        "tests/test_web_contracts.py", "tests/test_web.py",
    ]),
    (r"重试|retry|Retry|退避|冷却|429|503|HTTP 5|耗尽|jitter", [
        "tests/test_retry.py", "tests/test_rclone.py",
    ]),
    (r"轮换|rotation|时区|午夜|日期|日界|start_date|utc_offset", [
        "tests/test_rotation_guard.py", "tests/test_retry.py",
    ]),
    (r"guard|保护|暂停|基准|approve|批准|阈值|affected", [
        "tests/test_rotation_guard.py",
    ]),
    (r"删除|missing|deleted|delete|重命名", [
        "tests/test_deletion.py", "tests/test_config_scanner.py",
    ]),
    (r"预算|限速|bytes|HARD|CAUTIOUS|max_transfer|max_duration|bwlimit|额度|上限", [
        "tests/test_run_budget.py", "tests/test_workflows.py", "tests/test_rclone.py",
    ]),
    (r"接管|adopt|parity|Cloud Sync|cloud.sync|映射|指纹|远端.*mtime", [
        "tests/test_workflows.py", "tests/test_cloudsync.py", "tests/test_manifest.py",
    ]),
    (r"扫描|scandir|符号链接|子树|设备|stat|本地元数据|文件内容|目录描述符", [
        "tests/test_config_scanner.py", "tests/test_workflows.py",
    ]),
    (r"rclone|远端|上传|Copied|成功证据|幂等", [
        "tests/test_rclone.py", "tests/test_workflows.py",
    ]),
    (r"web|Web|HTTP|口令|凭据|权限|认证|会话|登录|配置保存|Origin|Host|CSRF|JSON|白名单", [
        "tests/test_web.py", "tests/test_config_scanner.py",
    ]),
    (r"锁|flock|SIGKILL|中断|崩溃|日志|原子|运行目录", [
        "tests/test_runtime.py", "tests/test_manifest.py",
    ]),
    (r"发布|压缩包|打包|allowlist|凭据|private/|生产配置", [
        "scripts/build-release.py", "tests/test_release_contract.py",
    ]),
    (r"Python|标准库|第三方|依赖|语法|缩进|UTF.8|LF|行宽", [
        "pyproject.toml", ".editorconfig", ".github/workflows/ci.yml",
        "tests/test_architecture.py",
    ]),
    (r"配置|默认|参数|CLI|命令|退出码|黑名单|blacklist|include|exclude", [
        "src/sync_scanner/config.py", "tests/test_config_scanner.py", "tests/test_cli.py",
    ]),
]
JUDGMENT = re.compile(
    r"PCDN|运营商|为什么不用|为什么不|不采用|不在.*范围|非目标|不追求|不实现快照|不提供历史|"
    r"不能替代|不能证明|不承诺|不适合|exactly.once|共同事务|假设|权衡|取舍|人工|确认|建议|原则|"
    r"优先选择|产品决策|理由|issue|PR|review|复审|提交信息|解释|调查|实测|测量|参照|量级|性能承诺|"
    r"参考环境|外部资料|目标读者|恢复演练"
)
RESTATES = re.compile(
    r"^状态[:：]|^基线|^关联[:：]|^日期[:：]|^决策者[:：]|^\[|代码|当前|已有|目前|从.*提取|"
    r"约 \d+ 行|行降到|共用|默认值|唯一权威|职责|定义|文件|字段|枚举"
)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root)] + list(args))


def is_doc(path):
    p = Path(path)
    if any(part in EXCLUDE_PARTS for part in p.parts) or path.startswith("evals/context_audit/"):
        return False
    if p.suffix.lower() in {".md", ".mdc", ".rst", ".adoc", ".rules"}:
        return True
    return (p.name in RULE_NAMES or p.name == "SKILL.md"
            or path.startswith(".cursor/rules/"))


def tracked_paths(root):
    raw = git(root, "ls-files", "-z").decode("utf-8")
    return [p for p in raw.split("\0") if p and is_doc(p)]


def source_bytes(root, rel, revision):
    """Read a tracked file from a revision, or the current workspace."""
    if revision:
        return git(root, "show", revision + ":" + rel)
    return (root / rel).read_bytes()


def local_paths(root):
    found = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if is_doc(rel):
            found.append(rel)
    return sorted(found)


def ignored_local_summary(root, tracked):
    """Summarize non-tracked prose without emitting paths or source text."""
    count = 0
    total_bytes = 0
    extensions = Counter()
    scopes = Counter()
    scope_bytes = Counter()
    byte_sizes = []
    for rel in local_paths(root):
        if rel in tracked:
            continue
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", "--", rel],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0
        if not ignored:
            continue
        raw = (root / rel).read_bytes()
        count += 1
        total_bytes += len(raw)
        byte_sizes.append(len(raw))
        extensions[Path(rel).suffix.lower() or "<none>"] += 1
        scope = "private" if rel.startswith("private/") else ("analysis" if rel.startswith("analysis/") else "other")
        scopes[scope] += 1
        scope_bytes[scope] += len(raw)
    return {
        "file_count": count,
        "total_bytes": total_bytes,
        "extensions": dict(sorted(extensions.items())),
        "scope_counts": dict(sorted(scopes.items())),
        "scope_bytes": dict(sorted(scope_bytes.items())),
        "byte_sizes": sorted(byte_sizes),
        "source_text_emitted": False,
        "paths_emitted": False,
    }


def owner_for(text):
    for pattern, owners in OWNER_RULES:
        if re.search(pattern, text, flags=re.I):
            return owners
    return []


def classify(text, path):
    # Explicit operator guidance is retained as user-facing documentation, but
    # still tagged according to whether a machine owner exists.
    if JUDGMENT.search(text) and not owner_for(text):
        return "irreducible_judgment"
    if owner_for(text):
        if RESTATES.search(text) or path.startswith("docs/architecture/") or "/adr/" in path:
            return "restates_code_or_types"
        return "mechanically_enforceable"
    return "irreducible_judgment"


def disposition(path, category):
    if path in HISTORY:
        return "retain_as_historical_record"
    if path in OPERATOR:
        return "retain_as_user_reference"
    if category == "restates_code_or_types":
        return "delete_after_owner_check"
    if category == "mechanically_enforceable":
        return "convert_to_or_link_existing_check_then_delete"
    return "keep_only_concise_claim"


def claim_records(root, path, text):
    lines = text.splitlines()
    records = []
    active_heading = ""
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("<!--") or stripped.startswith("```"):
            continue
        if stripped.startswith("#"):
            active_heading = stripped
            continue
        # A list/table row or prose paragraph is the smallest reviewable block.
        if path == ".gitignore":
            is_claim = not stripped.startswith("#")
        else:
            is_claim = stripped.startswith(("- ", "* ", "+ ", "> ", "|")) or len(stripped) >= 24
        if not is_claim:
            continue
        category = classify(stripped, path)
        owners = owner_for(stripped)
        block_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
        records.append({
            "path": path,
            "line": lineno,
            "heading": active_heading,
            "text": stripped,
            "source_sha256": block_hash,
            "source_bytes": len(line.encode("utf-8")),
            "classification": category,
            "evidence_or_test_owner": owners,
            "intended_disposition": disposition(path, category),
        })
    return records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument(
        "--revision",
        default=None,
        help="read tracked files from this Git revision (default: working tree)",
    )
    args = parser.parse_args()
    root = args.root.resolve()
    tracked = set(tracked_paths(root))
    # Only tracked documents receive per-file and per-claim records. Ignored
    # local prose is summarized below so private deployment text never enters
    # a committed artifact.
    all_paths = sorted(tracked)
    records = []
    files = []
    per_file_totals = {}
    for rel in all_paths:
        path = root / rel
        raw = source_bytes(root, rel, args.revision)
        text = raw.decode("utf-8", errors="replace")
        recs = claim_records(root, rel, text)
        records.extend(recs)
        per_file_totals[rel] = dict(Counter(record["classification"] for record in recs))
        files.append({
            "path": rel,
            "tracked": rel in tracked,
            "byte_size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "claim_count": len(recs),
            "claim_classifications": per_file_totals[rel],
            "scope": "operator_reference" if rel in OPERATOR else ("historical_record" if rel in HISTORY else "developer_facing"),
        })
    revision = git(root, "rev-parse", args.revision).decode().strip() if args.revision else "working-tree"
    ledger = {
        "schema": 1,
        "generated_at": "",
        "git_revision": revision,
        "hash_input": "UTF-8 bytes of the original source line, excluding its line terminator",
        "root": ".",
        "exclusions": sorted(EXCLUDE_PARTS),
        "agent_instruction_discovery": {
            "agent_instruction_files": sorted(path for path in all_paths if Path(path).name in AGENT_NAMES),
            "skill_files": sorted(path for path in all_paths if Path(path).name == "SKILL.md"),
            "cursor_rule_files": sorted(
                path for path in all_paths
                if Path(path).name in CURSOR_NAMES or path.startswith(".cursor/rules/")
                or Path(path).suffix.lower() == ".mdc"
            ),
            "note": "Discovery is based on tracked repository paths at the selected revision; ignored local prose is summarized separately without paths or contents.",
        },
        "tracked_file_count": len(files),
        "local_file_count": len(files),
        "classification_totals": dict(Counter(record["classification"] for record in records)),
        "claim_count": len(records),
        "nontracked_local_summary": ignored_local_summary(root, tracked),
        "files": files,
        "claims": records,
        "classification_counts": dict(Counter(r["classification"] for r in records)),
        "notes": [
            "Non-tracked local prose is represented by metadata only; its source text and paths are never emitted.",
            "Each source_sha256 is the exact UTF-8 line block at git_revision; tracked claim text is included for review.",
            "The classifier is a conservative review aid. Human review must resolve ambiguous claims before deletion.",
        ],
    }
    output = args.output or root / "evals/context_audit/inventory.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output)
    print(json.dumps(ledger["classification_counts"], ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
