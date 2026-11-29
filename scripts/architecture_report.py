#!/usr/bin/env python3
"""Report architecture guardrail signals without enforcing a gate."""

from __future__ import annotations

import argparse
import ast
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_JSON = Path("reports/architecture/latest.json")
DEFAULT_BASELINE_JSON = Path("docs/architecture-debt-baseline.json")
DEFAULT_SCAN_PATHS = (
    "src/focus_agent",
    "scripts",
    "apps/web/src",
    "frontend-sdk/src",
    "tests",
)
DEFAULT_LARGE_FILE_THRESHOLD = 800
DEFAULT_LARGE_FILE_WARNING_RATIO = 0.95
DEFAULT_LINE_COUNT_TOP_N = 10
SCANNED_SUFFIXES = {".css", ".js", ".jsx", ".md", ".mjs", ".py", ".ts", ".tsx"}
GENERATED_FILE_MARKERS = (
    "This file was auto-generated",
    "Do not make direct changes",
)
GENERATED_FILE_PATHS = {
    "frontend-sdk/src/types/__generated__.ts",
}
IGNORED_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "dist",
    "node_modules",
    "reports",
}


@dataclass(frozen=True)
class ImportBoundaryRule:
    source_prefix: str
    forbidden_imports: tuple[str, ...]
    reason: str
    excluded_paths: tuple[str, ...] = ()


PYTHON_IMPORT_RULES: tuple[ImportBoundaryRule, ...] = (
    ImportBoundaryRule(
        "src/focus_agent",
        ("scripts", "tests", "apps", "frontend_sdk", "frontend-sdk"),
        "production package code must not depend on scripts, tests, or frontend workspaces",
    ),
    ImportBoundaryRule(
        "src/focus_agent/core",
        (
            "api",
            "services",
            "repositories",
            "focus_agent.api",
            "focus_agent.services",
            "focus_agent.repositories",
        ),
        "core domain code must not depend on API, service, or repository adapters",
    ),
    ImportBoundaryRule(
        "src/focus_agent/repositories",
        ("api", "services", "focus_agent.api", "focus_agent.services"),
        "repository adapters must not depend on API or application services",
    ),
    ImportBoundaryRule(
        "src/focus_agent/services",
        ("api", "focus_agent.api"),
        "application services must not depend on API transport or contract adapters",
    ),
    ImportBoundaryRule(
        "src/focus_agent/services/chat",
        (".service", "focus_agent.services.chat.service"),
        "chat implementation modules must use dependencies directly, not the ChatService facade",
        (
            "src/focus_agent/services/chat/__init__.py",
            "src/focus_agent/services/chat/service.py",
        ),
    ),
    ImportBoundaryRule(
        "scripts",
        ("apps", "frontend_sdk", "frontend-sdk"),
        "automation scripts must not depend on frontend implementation modules",
    ),
)
TEXT_IMPORT_RULES: tuple[ImportBoundaryRule, ...] = (
    ImportBoundaryRule(
        "apps/web/src/shared",
        ("features", "pages", "@/features", "@/pages"),
        "shared Web code must not depend on feature or page modules",
    ),
    ImportBoundaryRule(
        "apps/web/src/entities",
        ("features", "pages", "@/features", "@/pages"),
        "Web entities must not depend on feature or page modules",
    ),
    ImportBoundaryRule(
        "apps/web/src",
        ("src/focus_agent", "scripts"),
        "web source must use API/SDK contracts instead of importing backend or script code",
    ),
    ImportBoundaryRule(
        "frontend-sdk/src",
        ("apps/web", "src/focus_agent", "scripts"),
        "SDK source must stay independent of app, backend, and script internals",
    ),
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _resolve(path: str | Path, *, root: Path) -> Path:
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = root / target
    return target


def _relative(path: Path, *, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _is_ignored(path: Path) -> bool:
    return any(part in IGNORED_DIRS for part in path.parts)


def _iter_files(paths: Sequence[str | Path], *, root: Path) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw_path in paths:
        target = _resolve(raw_path, root=root)
        if not target.exists():
            continue
        candidates = [target] if target.is_file() else target.rglob("*")
        for path in candidates:
            if not path.is_file() or path.suffix not in SCANNED_SUFFIXES or _is_ignored(path):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(path)
    return sorted(files, key=lambda path: _relative(path, root=root))


def _source_text(path: Path, *, texts: dict[Path, str] | None = None) -> str:
    if texts is not None:
        return texts[path]
    return path.read_text(encoding="utf-8", errors="replace")


def _line_count(
    path: Path,
    *,
    texts: dict[Path, str] | None = None,
    line_counts: dict[Path, int] | None = None,
) -> int:
    if line_counts is not None:
        return line_counts[path]
    return len(_source_text(path, texts=texts).splitlines())


def _is_generated_file(path: Path, *, root: Path, texts: dict[Path, str] | None = None) -> bool:
    if _relative(path, root=root) not in GENERATED_FILE_PATHS:
        return False
    header = "\n".join(_source_text(path, texts=texts).splitlines()[:8])
    return all(marker in header for marker in GENERATED_FILE_MARKERS)


def collect_large_files(
    files: Iterable[Path],
    *,
    root: Path,
    threshold: int,
    texts: dict[Path, str] | None = None,
    line_counts: dict[Path, int] | None = None,
) -> list[dict[str, Any]]:
    large_files: list[dict[str, Any]] = []
    for path in files:
        if _is_generated_file(path, root=root, texts=texts):
            continue
        lines = _line_count(path, texts=texts, line_counts=line_counts)
        if lines <= threshold:
            continue
        large_files.append(
            {
                "lines": lines,
                "path": _relative(path, root=root),
                "threshold": threshold,
            }
        )
    return large_files


def collect_near_large_files(
    files: Iterable[Path],
    *,
    root: Path,
    threshold: int,
    warning_ratio: float,
    texts: dict[Path, str] | None = None,
    line_counts: dict[Path, int] | None = None,
) -> list[dict[str, Any]]:
    warning_at = max(1, math.ceil(threshold * warning_ratio))
    near_large_files: list[dict[str, Any]] = []
    for path in files:
        if _is_generated_file(path, root=root, texts=texts):
            continue
        lines = _line_count(path, texts=texts, line_counts=line_counts)
        if lines < warning_at or lines > threshold:
            continue
        near_large_files.append(
            {
                "lines": lines,
                "path": _relative(path, root=root),
                "threshold": threshold,
                "warning_at": warning_at,
            }
        )
    return sorted(near_large_files, key=lambda item: (-item["lines"], item["path"]))


def collect_line_count_top(
    files: Iterable[Path],
    *,
    root: Path,
    limit: int = DEFAULT_LINE_COUNT_TOP_N,
    texts: dict[Path, str] | None = None,
    line_counts: dict[Path, int] | None = None,
) -> list[dict[str, Any]]:
    counts = line_counts or {path: _line_count(path, texts=texts) for path in files}
    items = [
        {"lines": counts[path], "path": _relative(path, root=root)}
        for path in files
        if not _is_generated_file(path, root=root, texts=texts)
    ]
    return sorted(items, key=lambda item: (-item["lines"], item["path"]))[:limit]


def _resolve_relative_import_target(module_name: str, package: str) -> str | None:
    level = len(module_name) - len(module_name.lstrip("."))
    remainder = module_name[level:]
    parts = [part for part in package.split(".") if part]
    if level > 1:
        trim = level - 1
        parts = parts[:-trim] if trim < len(parts) else []
    if remainder:
        parts.append(remainder)
    return ".".join(parts) if parts else None


def _importlib_targets(
    node: ast.Call,
    *,
    importlib_aliases: set[str],
    import_module_aliases: set[str],
) -> list[str]:
    is_importlib_call = (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "import_module"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in importlib_aliases
    ) or (isinstance(node.func, ast.Name) and node.func.id in import_module_aliases)
    if not is_importlib_call:
        return []

    name_arg: ast.expr | None = node.args[0] if node.args else None
    package_arg: ast.expr | None = node.args[1] if len(node.args) >= 2 else None
    for keyword in node.keywords:
        if keyword.arg == "name":
            name_arg = keyword.value
        elif keyword.arg == "package":
            package_arg = keyword.value

    if not (isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str)):
        return []
    module_name = name_arg.value.strip()
    if not module_name:
        return []
    if (
        module_name.startswith(".")
        and isinstance(package_arg, ast.Constant)
        and isinstance(package_arg.value, str)
        and package_arg.value.strip()
    ):
        resolved = _resolve_relative_import_target(module_name, package_arg.value.strip())
        return [resolved or module_name]
    return [module_name]


def _python_package(path: Path, *, root: Path) -> str:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return ""
    parts = list(relative.parent.parts)
    if parts[:1] == ["src"]:
        parts.pop(0)
    return ".".join(parts)


def _python_imports(
    path: Path, *, root: Path, texts: dict[Path, str] | None = None
) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(_source_text(path, texts=texts))
    except SyntaxError as exc:
        return [(exc.lineno or 1, "<syntax-error>")]
    nodes = list(ast.walk(tree))
    package = _python_package(path, root=root)
    importlib_aliases: set[str] = set()
    import_module_aliases: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
            for alias in node.names:
                if alias.name == "import_module":
                    import_module_aliases.add(alias.asname or "import_module")

    imports: list[tuple[int, str]] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            imports.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                imported_names = (
                    (node.module,)
                    if node.module
                    else tuple(alias.name for alias in node.names if alias.name != "*")
                )
                for imported_name in imported_names:
                    relative_name = "." * node.level + imported_name
                    resolved = _resolve_relative_import_target(relative_name, package)
                    imports.append((node.lineno, resolved or relative_name))
            elif node.module:
                imports.append((node.lineno, node.module))
                if node.module == "focus_agent":
                    imports.extend(
                        (node.lineno, f"{node.module}.{alias.name}")
                        for alias in node.names
                        if alias.name != "*"
                    )
        elif isinstance(node, ast.Call):
            for target in _importlib_targets(
                node,
                importlib_aliases=importlib_aliases,
                import_module_aliases=import_module_aliases,
            ):
                imports.append((node.lineno, target))
    return imports


def _text_imports(path: Path, *, texts: dict[Path, str] | None = None) -> list[tuple[int, str]]:
    imports: list[tuple[int, str]] = []
    for line_no, line in enumerate(_source_text(path, texts=texts).splitlines(), start=1):
        stripped = line.strip()
        if " from " not in stripped and not stripped.startswith("import "):
            continue
        for quote in ("'", '"'):
            parts = stripped.split(quote)
            if len(parts) >= 3:
                imports.append((line_no, parts[-2]))
                break
    return imports


def _matches_prefix(path: Path, *, root: Path, prefix: str) -> bool:
    relative = _relative(path, root=root)
    return relative == prefix or relative.startswith(f"{prefix}/")


def _violates(import_name: str, forbidden_import: str) -> bool:
    if (
        import_name.startswith(".")
        and not import_name.startswith(("..", "./"))
        and not forbidden_import.startswith(".")
    ):
        return False
    normalized = import_name.lstrip("./")
    normalized_forbidden = forbidden_import.lstrip("./")
    return (
        normalized == normalized_forbidden
        or normalized.startswith(f"{normalized_forbidden}.")
        or normalized.startswith(f"{normalized_forbidden}/")
    )


def _boundary_issues_for_file(
    path: Path, *, root: Path, texts: dict[Path, str] | None = None
) -> list[dict[str, Any]]:
    rules = PYTHON_IMPORT_RULES if path.suffix == ".py" else TEXT_IMPORT_RULES
    imports = (
        _python_imports(path, root=root, texts=texts)
        if path.suffix == ".py"
        else _text_imports(path, texts=texts)
    )
    issues: list[dict[str, Any]] = []
    relative = _relative(path, root=root)
    for rule in rules:
        if relative in rule.excluded_paths:
            continue
        if not _matches_prefix(path, root=root, prefix=rule.source_prefix):
            continue
        for line_no, import_name in imports:
            for forbidden in rule.forbidden_imports:
                if _violates(import_name, forbidden):
                    issues.append(
                        {
                            "forbidden_import": forbidden,
                            "import_name": import_name,
                            "line": line_no,
                            "path": relative,
                            "reason": rule.reason,
                            "source_prefix": rule.source_prefix,
                        }
                    )
    return issues


def collect_import_boundary_issues(
    files: Iterable[Path], *, root: Path, texts: dict[Path, str] | None = None
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for path in files:
        if path.suffix not in {".js", ".jsx", ".mjs", ".py", ".ts", ".tsx"}:
            continue
        issues.extend(_boundary_issues_for_file(path, root=root, texts=texts))
    return issues


def build_architecture_report(
    *,
    root: str | Path = REPO_ROOT,
    scan_paths: Sequence[str | Path] = DEFAULT_SCAN_PATHS,
    large_file_threshold: int = DEFAULT_LARGE_FILE_THRESHOLD,
    large_file_warning_ratio: float = DEFAULT_LARGE_FILE_WARNING_RATIO,
) -> dict[str, Any]:
    root_path = Path(root).resolve()
    files = _iter_files(scan_paths, root=root_path)
    texts = {path: _source_text(path) for path in files}
    line_counts = {path: len(texts[path].splitlines()) for path in files}
    large_files = collect_large_files(
        files,
        root=root_path,
        threshold=large_file_threshold,
        texts=texts,
        line_counts=line_counts,
    )
    near_large_files = collect_near_large_files(
        files,
        root=root_path,
        threshold=large_file_threshold,
        warning_ratio=large_file_warning_ratio,
        texts=texts,
        line_counts=line_counts,
    )
    line_count_top10 = collect_line_count_top(
        files, root=root_path, texts=texts, line_counts=line_counts
    )
    boundary_issues = collect_import_boundary_issues(files, root=root_path, texts=texts)
    issue_count = len(large_files) + len(boundary_issues)
    return {
        "meta": {
            "generated_at": _now_iso(),
            "root": str(root_path),
            "suite": "architecture_guardrails",
        },
        "config": {
            "large_file_threshold": large_file_threshold,
            "large_file_warning_ratio": large_file_warning_ratio,
            "scan_paths": [str(path) for path in scan_paths],
        },
        "summary": {
            "status": "issues" if issue_count else "ok",
            "issue_count": issue_count,
            "large_file_count": len(large_files),
            "near_large_file_count": len(near_large_files),
            "import_boundary_issue_count": len(boundary_issues),
            "scanned_file_count": len(files),
            "blocking": False,
        },
        "line_count_top10": line_count_top10,
        "near_large_files": near_large_files,
        "large_files": large_files,
        "import_boundary_issues": boundary_issues,
    }


def write_architecture_report(
    path: str | Path, report: dict[str, Any], *, root: Path = REPO_ROOT
) -> Path:
    target = _resolve(path, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return target


def architecture_regressions(
    report: dict[str, Any],
    baseline: dict[str, Any],
) -> list[str]:
    allowed_files = {
        str(path): int(config["max_lines"])
        for path, config in dict(baseline.get("large_files") or {}).items()
    }
    regressions: list[str] = []
    for item in report["large_files"]:
        path = str(item["path"])
        lines = int(item["lines"])
        maximum = allowed_files.get(path)
        if maximum is None:
            regressions.append(f"new large file: {path} ({lines} lines)")
        elif lines > maximum:
            regressions.append(f"large file grew: {path} ({lines} > {maximum})")
    current_large_paths = {str(item["path"]) for item in report["large_files"]}
    for path in sorted(allowed_files.keys() - current_large_paths):
        regressions.append(f"resolved baseline path must be removed: {path}")
    if report["import_boundary_issues"]:
        regressions.append(f"import boundary issues: {len(report['import_boundary_issues'])}")
    return regressions


def load_architecture_baseline(path: str | Path, *, root: Path) -> dict[str, Any]:
    target = _resolve(path, root=root)
    return json.loads(target.read_text(encoding="utf-8"))


def _canonical_gate_configuration(
    args: argparse.Namespace,
) -> tuple[Path, tuple[str, ...], int, Path]:
    root = Path(args.root).resolve()
    canonical_root = REPO_ROOT.resolve()
    canonical_baseline = (canonical_root / DEFAULT_BASELINE_JSON).resolve()
    requested_baseline = _resolve(args.baseline_json, root=root).resolve()
    invalid_options: list[str] = []
    if root != canonical_root:
        invalid_options.append("--root")
    if args.path:
        invalid_options.append("--path")
    if requested_baseline != canonical_baseline:
        invalid_options.append("--baseline-json")
    if int(args.large_file_threshold) != DEFAULT_LARGE_FILE_THRESHOLD:
        invalid_options.append("--large-file-threshold")
    if invalid_options:
        joined = ", ".join(invalid_options)
        raise ValueError(
            "architecture regression gate uses the repository's canonical policy; "
            f"the following override(s) are not allowed: {joined}"
        )
    baseline = load_architecture_baseline(canonical_baseline, root=canonical_root)
    threshold = int(baseline["large_file_threshold"])
    if threshold != DEFAULT_LARGE_FILE_THRESHOLD:
        raise ValueError(
            "architecture baseline threshold must match the canonical "
            f"{DEFAULT_LARGE_FILE_THRESHOLD}-line policy"
        )
    return canonical_root, DEFAULT_SCAN_PATHS, threshold, canonical_baseline


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--report-json", default=str(DEFAULT_REPORT_JSON), help="Structured JSON report path."
    )
    parser.add_argument("--root", default=str(REPO_ROOT), help="Repository root to scan.")
    parser.add_argument(
        "--path",
        action="append",
        default=[],
        help="Path to scan relative to --root. Repeatable; defaults to core architecture paths.",
    )
    parser.add_argument(
        "--large-file-threshold",
        type=int,
        default=DEFAULT_LARGE_FILE_THRESHOLD,
        help="Line count above which a scanned file is reported as large.",
    )
    parser.add_argument(
        "--large-file-warning-ratio",
        type=float,
        default=DEFAULT_LARGE_FILE_WARNING_RATIO,
        help="Report files at or above this fraction of --large-file-threshold.",
    )
    parser.add_argument(
        "--baseline-json",
        default=str(DEFAULT_BASELINE_JSON),
        help="Versioned architecture debt baseline used by --fail-on-regression.",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Fail when a new large file, file growth, or boundary violation exceeds baseline.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.fail_on_regression:
        try:
            root, scan_paths, large_file_threshold, baseline_path = _canonical_gate_configuration(
                args
            )
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"blocking": True, "error": str(exc), "status": "invalid"}))
            return 2
    else:
        root = Path(args.root).resolve()
        scan_paths = tuple(args.path) or DEFAULT_SCAN_PATHS
        large_file_threshold = int(args.large_file_threshold)
        baseline_path = _resolve(args.baseline_json, root=root)
    report = build_architecture_report(
        root=root,
        scan_paths=scan_paths,
        large_file_threshold=large_file_threshold,
        large_file_warning_ratio=float(args.large_file_warning_ratio),
    )
    regressions = (
        architecture_regressions(
            report,
            load_architecture_baseline(baseline_path, root=root),
        )
        if args.fail_on_regression
        else []
    )
    report["regressions"] = regressions
    report["summary"]["blocking"] = bool(regressions)
    target = write_architecture_report(args.report_json, report, root=root)
    print(
        json.dumps(
            {
                "blocking": bool(regressions),
                "issue_count": report["summary"]["issue_count"],
                "line_count_top10": report["line_count_top10"],
                "near_large_file_count": report["summary"]["near_large_file_count"],
                "near_large_files": report["near_large_files"][:10],
                "report_json": str(target),
                "regressions": regressions,
                "status": report["summary"]["status"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if regressions else 0


if __name__ == "__main__":
    raise SystemExit(main())
