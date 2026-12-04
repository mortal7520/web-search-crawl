"""AST checks for module boundaries, sibling isolation, and file size limits in `tach.toml`.

Enforces cleanly in pure Python stdlib (`ast` + `tomllib`) with zero external binary requirement:
1. Strict `max_capsule_loc` (`250` lines) across `wsc/capsules/*.py` and `wsc/governance/*.py`.
2. Zero sibling imports (`wsc.capsules.A` MUST NEVER import `wsc.capsules.B`).
3. Layer-0 purity (`wsc.contracts` imports Python stdlib ONLY).
4. Zero `sys.path` mutations inside `wsc/` and zero runtime imports of `scripts.*`.
5. Zero circular imports across `wsc.*`.
"""

from __future__ import annotations

import ast
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

from core.env import SRC_ROOT

_RUNTIME_DIRS = ("wsc", "core", "crawl", "browser", "daemon", "extract", "gpu", "media", "memory", "telemetry", "watch")


def _module_name_for_path(py_path: Path, root: Path) -> str:
    rel = py_path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_sys_path_expr(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Subscript):
        expr = expr.value
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == "path"
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "sys"
    )


def _extract_imports_and_flags(tree: ast.AST, current_mod: str, is_pkg_init: bool) -> tuple[set[str], bool]:
    imports: set[str] = set()
    mutates_sys_path = False
    cur_parts = current_mod.split(".") if current_mod else []
    base_parts = cur_parts if is_pkg_init else cur_parts[:-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                up = node.level - 1
                prefix = base_parts[: max(0, len(base_parts) - up)]
                target = ".".join([*prefix, node.module] if node.module else prefix)
                if target:
                    imports.add(target)
            elif node.module:
                imports.add(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("insert", "append", "extend", "remove", "pop", "clear") and _is_sys_path_expr(node.func.value):
                mutates_sys_path = True
        elif isinstance(node, ast.Assign):
            if any(_is_sys_path_expr(t) for t in node.targets):
                mutates_sys_path = True
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and _is_sys_path_expr(node.target):
            mutates_sys_path = True
    return imports, mutates_sys_path


def _find_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    visited: set[str] = set()
    active: list[str] = []
    active_set: set[str] = set()
    cycles: list[list[str]] = []

    def _dfs(node: str) -> None:
        visited.add(node)
        active.append(node)
        active_set.add(node)
        for nxt in sorted(graph.get(node, ())):
            if nxt not in graph:
                continue
            if nxt in active_set:
                idx = active.index(nxt)
                cycles.append([*active[idx:], nxt])
            elif nxt not in visited:
                _dfs(nxt)
        active.pop()
        active_set.remove(node)

    for n in sorted(graph):
        if n not in visited:
            _dfs(n)
    return cycles


def run_boundary_audit(root: str | Path | None = None) -> dict[str, Any]:
    """Audit repository module boundaries against `tach.toml` and report elapsed time."""
    t0 = time.perf_counter()
    repo = Path(root).resolve() if root else SRC_ROOT.resolve()
    tach_path = repo / "tach.toml"
    cfg = tomllib.loads(tach_path.read_text(encoding="utf-8")) if tach_path.is_file() else {}
    max_loc = int(cfg.get("max_capsule_loc", 250))
    rules = cfg.get("rules") or {}
    forbid_sys_path = bool(rules.get("forbid_sys_path_mutation_in_wsc", True))
    forbid_scripts = bool(rules.get("forbid_runtime_to_scripts_imports", True))
    tach_mods = cfg.get("modules") or []

    def _matches_pat(mod: str, pat: str) -> bool:
        if pat.endswith(".*"):
            pref = pat[:-2]
            return mod.startswith(pref + ".")
        return mod == pat or mod.startswith(pat + ".")

    violations: list[dict[str, Any]] = []
    wsc_graph: dict[str, set[str]] = {}
    scanned_files = 0
    capsule_locs: dict[str, int] = {}
    stdlib_top = set(sys.stdlib_module_names)

    for dname in _RUNTIME_DIRS:
        base = repo / dname
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            scanned_files += 1
            src = py_file.read_text(encoding="utf-8", errors="replace")
            loc = len(src.splitlines())
            mod_name = _module_name_for_path(py_file, repo)
            rel_str = py_file.relative_to(repo).as_posix()

            if (mod_name.startswith("wsc.capsules.") or mod_name.startswith("wsc.governance.")) and py_file.name != "__init__.py":
                capsule_locs[rel_str] = loc
                if loc > max_loc:
                    violations.append({"kind": "capsule_loc_exceeded", "file": rel_str, "loc": loc, "max_loc": max_loc})

            try:
                tree = ast.parse(src, filename=rel_str)
            except SyntaxError as exc:
                violations.append({"kind": "syntax_error", "file": rel_str, "detail": str(exc)})
                continue

            imps, mutates_path = _extract_imports_and_flags(tree, mod_name, py_file.name == "__init__.py")
            if forbid_sys_path and dname == "wsc" and mutates_path:
                violations.append({"kind": "forbidden_sys_path_mutation", "file": rel_str})

            if forbid_scripts:
                for imp in imps:
                    if imp == "scripts" or imp.startswith("scripts."):
                        violations.append({"kind": "runtime_imports_scripts", "file": rel_str, "import": imp})

            if mod_name == "wsc.contracts":
                for imp in imps:
                    top = imp.split(".")[0]
                    if top not in stdlib_top and top != "__future__":
                        violations.append({"kind": "contracts_non_stdlib_import", "file": rel_str, "import": imp})

            if mod_name.startswith("wsc.capsules.") and py_file.name != "__init__.py":
                for imp in imps:
                    if imp.startswith("wsc.capsules.") and imp != mod_name:
                        violations.append({"kind": "cross_capsule_coupling", "file": rel_str, "import": imp})
                    if imp.startswith(("wsc.pipeline", "daemon.")):
                        violations.append({"kind": "upward_layer_import", "file": rel_str, "import": imp})

            for tmod in tach_mods:
                tpath = str(tmod.get("path") or "")
                if tpath and _matches_pat(mod_name, tpath):
                    for forbidden in tmod.get("cannot_depend_on") or ():
                        for imp in imps:
                            if imp != mod_name and _matches_pat(imp, str(forbidden)):
                                violations.append({"kind": "tach_cannot_depend_on", "file": rel_str, "import": imp, "rule": forbidden})

            if mod_name.startswith("wsc"):
                wsc_edges: set[str] = set()
                for imp in imps:
                    if imp.startswith("wsc."):
                        parts = imp.split(".")
                        wsc_edges.add(".".join(parts[:3]) if len(parts) >= 3 and parts[1] in ("capsules", "governance") else ".".join(parts[:2]))
                wsc_graph[mod_name] = wsc_edges

    cycles = _find_cycles(wsc_graph)
    for cyc in cycles:
        violations.append({"kind": "circular_dependency", "cycle": cyc})

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "scanned_files": scanned_files,
        "max_capsule_loc": max_loc,
        "capsule_locs": capsule_locs,
        "violations": violations,
        "elapsed_ms": elapsed_ms,
    }


if __name__ == "__main__":
    import json

    res = run_boundary_audit()
    print(json.dumps(res, indent=2, ensure_ascii=False))
    raise SystemExit(0 if res["ok"] else 1)
