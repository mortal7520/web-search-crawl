#!/usr/bin/env python3
"""gh-recon — Quota-aware 3-channel GitHub deep research engine (Windows native).

Channels:
  api   api.github.com (search/repos) — consumes quota (tracked via /rate_limit)
  raw   raw.githubusercontent.com       — free (README / docs)
  html  github.com web page           — free (root file tree)
"""

from __future__ import annotations

import contextlib
import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_HERE_NORM = os.path.normcase(os.path.abspath(os.path.dirname(__file__)))
_ROOT_STR = str(_ROOT)
sys.path[:] = [_ROOT_STR] + [
    p for p in sys.path
    if os.path.normcase(os.path.abspath(p or ".")) != _HERE_NORM and p != _ROOT_STR
]

from core.env import APP_ROOT, CONFIG_DIR, WORK_DIR, ensure_utf8_stdio  # noqa: E402

ensure_utf8_stdio()

HOME = pathlib.Path.home()
DEFAULT_OUT = pathlib.Path(os.environ.get("GH_RECON_OUT", str(WORK_DIR / "gh-recon")))
UA = "gh-recon/2.0 (+local Windows research tool)"
RESERVE_CORE = 3
RESERVE_SEARCH = 2


def _read_dotenv_token(path: pathlib.Path) -> str | None:
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("GH_TOKEN=") or line.startswith("GITHUB_TOKEN="):
            val = line.split("=", 1)[1].strip().strip("\"'")
            if val:
                return val
    return None


def load_token() -> str | None:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and token.strip():
        return token.strip()
    for env_cand in (CONFIG_DIR / ".env", HOME / ".dsh" / ".env"):
        t = _read_dotenv_token(env_cand)
        if t:
            return t
    shared = HOME / ".agent-reach" / "config.yaml"
    if shared.is_file():
        for line in shared.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("github_token:"):
                val = line.split(":", 1)[1].strip().strip("\"'")
                if val:
                    return val
    gh_cli = os.environ.get("GH_CLI")
    if not gh_cli or not pathlib.Path(gh_cli).is_file():
        if os.name == "nt":
            cand = pathlib.Path(r"C:\Program Files\GitHub CLI\gh.exe")
            gh_cli = str(cand) if cand.is_file() else None
        if not gh_cli:
            path_parts = [
                p for p in os.environ.get("PATH", "").split(os.pathsep)
                if p.strip() and os.path.normcase(os.path.abspath(p.strip('"'))) != os.path.normcase(os.getcwd())
            ]
            gh_cli = shutil.which("gh", path=os.pathsep.join(path_parts))
    if gh_cli and pathlib.Path(gh_cli).is_file():
        with contextlib.suppress(Exception):
            r = subprocess.run([gh_cli, "auth", "token"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
    return None


class Quota:
    def __init__(self):
        self.data = {}
        self.checked_at = 0.0

    def refresh(self, force=False):
        if not force and time.time() - self.checked_at < 30:
            return self.data
        req = urllib.request.Request("https://api.github.com/rate_limit", headers=self.headers())
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                self.data = json.loads(resp.read().decode("utf-8", "replace"))["resources"]
                self.checked_at = time.time()
        except (urllib.error.URLError, ValueError) as exc:
            self.data = {"error": str(exc)[:200]}
        return self.data

    @staticmethod
    def headers():
        token = load_token()
        headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        return headers

    def remaining(self, bucket):
        entry = self.refresh().get(bucket)
        return entry.get("remaining") if isinstance(entry, dict) else None

    def wait_for(self, bucket, reserve):
        waited = 0.0
        while True:
            entry = self.refresh(force=True).get(bucket)
            if not isinstance(entry, dict):
                return waited
            if entry.get("remaining", 0) > reserve:
                return waited
            reset_in = max(1.0, entry.get("reset", time.time()) - time.time())
            if reset_in > 3600:
                raise RuntimeError(
                    f"{bucket} quota exhausted, resets in {reset_in:.0f}s (>1h); set GH_TOKEN or resume later"
                )
            print(
                f"  [wait] {bucket} remaining={entry.get('remaining')} (reserve {reserve}), sleeping {reset_in:.0f}s...",
                file=sys.stderr,
            )
            time.sleep(min(reset_in + 2, 65))
            waited += reset_in + 2


def http_get(url, headers=None, timeout=30, max_bytes=8 * 1024 * 1024):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        chunks = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"GitHub HTTP response exceeded {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)


def api_get(path_or_url, quota, bucket="core", reserve=None):
    url = path_or_url if path_or_url.startswith("http") else "https://api.github.com" + path_or_url
    reserve = RESERVE_CORE if reserve is None else reserve
    quota.wait_for(bucket, reserve)
    try:
        body = http_get(url, headers=quota.headers())
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            quota.refresh(force=True)
            quota.wait_for(bucket, reserve)
            body = http_get(url, headers=quota.headers())
        elif exc.code == 404:
            raise FileNotFoundError(url) from None
        else:
            raise
    quota.checked_at = 0
    return json.loads(body.decode("utf-8", "replace"))


def channel_api_search(query, limit, quota, sort="stars"):
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
        {"q": query, "sort": sort, "order": "desc", "per_page": min(limit, 100)}
    )
    payload = api_get(url, quota, bucket="search", reserve=RESERVE_SEARCH)
    return payload.get("items") or [], {
        "total_count": payload.get("total_count"),
        "incomplete_results": payload.get("incomplete_results"),
        "channel": "api",
        "query": query,
    }


def channel_api_repo(full_name, quota):
    return api_get("/repos/" + full_name, quota)


def repo_row(item, extra=None):
    row = {
        "repo": item.get("full_name"),
        "stars": item.get("stargazers_count"),
        "forks": item.get("forks_count"),
        "language": item.get("language"),
        "license": ((item.get("license") or {}) or {}).get("spdx_id"),
        "created_at": (item.get("created_at") or "")[:10],
        "pushed_at": (item.get("pushed_at") or "")[:10],
        "archived": item.get("archived"),
        "topics": ",".join(item.get("topics") or [])[:120],
        "description": re.sub(r"\s+", " ", (item.get("description") or ""))[:200],
        "html_url": item.get("html_url"),
        "source": "api",
    }
    if extra:
        row.update(extra)
    return row


def channel_raw_readme(full_name, branch=None, quota=None):
    for name in ("README.md", "README.rst", "readme.md", "README.MD", "README"):
        for ref in ([branch] if branch else ["HEAD", "main", "master"]):
            if not ref:
                continue
            url = f"https://raw.githubusercontent.com/{full_name}/{ref}/{name}"
            try:
                return http_get(url, timeout=25).decode("utf-8", "replace"), url
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
                continue
    return None, None


def channel_html_tree(full_name, quota=None):
    url = f"https://github.com/{full_name}"
    try:
        html_text = http_get(url, timeout=30).decode("utf-8", "replace")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    names = sorted(set(re.findall(r'"name":"([^"]{1,80})","path":"[^"]*","contentType":"(?:file|directory)"', html_text)))
    if not names:
        names = sorted(set(re.findall(r'title="([^"]{1,80})"\s+class="[^"]*js-navigation-open', html_text)))
    return names, url


def write_tsv(rows, path):
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields = sorted(rows[0])
    with path.open("w", encoding="utf-8") as fh:
        fh.write("\t".join(fields) + "\n")
        for row in rows:
            fh.write("\t".join(str(row.get(f) if row.get(f) is not None else "") for f in fields) + "\n")


def _as_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def write_md(rows, path, title):
    with path.open("w", encoding="utf-8") as fh:
        fh.write(f"# {title}\n\n")
        fh.write(
            f"> Generated {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} | "
            f"{len(rows)} rows\n\n"
        )
        fh.write("| Stars | Repo | Language | License | Pushed | Description |\n")
        fh.write("|---:|---|---|---|---|---|\n")
        for row in sorted(rows, key=lambda r: -_as_int(r.get("stars"))):
            fh.write(
                f"| {row.get('stars') or ''} | [{row.get('repo')}]({row.get('html_url')}) | "
                f"{row.get('language') or ''} | {row.get('license') or ''} | {row.get('pushed_at') or ''} | "
                f"{(row.get('description') or '')[:110]} |\n"
            )


def classify_token(token):
    if not token:
        return "missing"
    if re.fullmatch(r"(?i)gh[a-z]*_?x{4,}", token.strip()) or token.strip().lower() in {
        "ghp_xxx", "ghp_xxxxxxxx", "your_token_here", "token", "xxx"
    }:
        return "placeholder"
    if not re.match(r"^(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})$", token.strip()):
        return "unrecognised_shape"
    return "present"


def probe_token(token):
    result = {}
    for label, use_token in (("anonymous", False), ("configured", True)):
        headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
        if use_token and token:
            headers["Authorization"] = "Bearer " + token
        try:
            req = urllib.request.Request("https://api.github.com/rate_limit", headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                core = json.loads(resp.read().decode("utf-8"))["resources"]["core"]
            result[label] = {"limit": core.get("limit"), "remaining": core.get("remaining")}
        except urllib.error.HTTPError as exc:
            result[label] = {"error": f"HTTP {exc.code}"}
        except Exception as exc:
            result[label] = {"error": f"{type(exc).__name__}: {exc}"[:120]}
    effective = (
        "token"
        if (result.get("configured", {}).get("limit") or 0) > (result.get("anonymous", {}).get("limit") or 0)
        else "anonymous"
    )
    result["effective"] = effective
    return result


def cmd_doctor(args):
    quota = Quota()
    token = load_token()
    state = classify_token(token)
    result = {
        "token_state": state,
        "env_file": str(CONFIG_DIR / ".env"),
        "out_dir": str(DEFAULT_OUT),
        "quota": quota.refresh(force=True),
        "probe": probe_token(token if state in {"present", "unrecognised_shape"} else None),
    }
    raw_ok, _ = channel_raw_readme("torvalds/linux", branch="master")
    result["channel_raw"] = {"ok": bool(raw_ok), "bytes": len(raw_ok) if raw_ok else 0}
    names, tree_note = channel_html_tree("Panniantong/Agent-Reach")
    result["channel_html"] = {"ok": bool(names), "entries": len(names or []), "sample": (names or [])[:8], "note": tree_note}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_plan(args):
    quota = Quota()
    q = quota.refresh(force=True)
    token = load_token()
    print(json.dumps({
        "token": "present" if token else "MISSING",
        "quota": q,
        "recommended_order": [
            "1. raw channel: README (0 quota)",
            "2. html channel: root file tree (0 quota)",
            "3. api search: discovery (batch up to 50/page)",
            "4. api repos: selected candidates only",
        ],
        "guardrails": {"reserve_core": RESERVE_CORE, "reserve_search": RESERVE_SEARCH},
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_search(args):
    quota = Quota()
    out = pathlib.Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    items, meta = channel_api_search(args.query, args.limit, quota)
    slug = re.sub(r"[^a-z0-9]+", "-", args.query.casefold()).strip("-")[:60] or "query"
    (out / f"search-{slug}.json").write_text(
        json.dumps({"meta": meta, "items": items}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    rows = [repo_row(i, {"found_by": args.query}) for i in items]
    write_tsv(rows, out / f"search-{slug}.tsv")
    print(json.dumps({
        "ok": True,
        "query": args.query,
        "returned": len(rows),
        "total_count": meta.get("total_count"),
        "files": [str(out / f"search-{slug}.json"), str(out / f"search-{slug}.tsv")],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_repos(args):
    quota = Quota()
    out = pathlib.Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    rows, missing = [], []
    for name in args.repos:
        try:
            rows.append(repo_row(channel_api_repo(name, quota)))
        except FileNotFoundError:
            missing.append(name)
        except Exception as exc:
            missing.append(f"{name} ({type(exc).__name__})")
    (out / "repos.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    write_tsv(rows, out / "repos.tsv")
    print(json.dumps({"ok": True, "rows": len(rows), "missing": missing, "out": str(out)}, ensure_ascii=False, indent=2))
    return 0


def _safe_repo_artifact(root_dir: pathlib.Path, name: str, suffix: str) -> pathlib.Path:
    base = root_dir.resolve()
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name).replace("/", "__")).strip("._-")[:80] or "repo"
    dest = (base / f"{safe_stem}{suffix}").resolve()
    if not dest.is_relative_to(base):
        raise ValueError(f"Unsafe repo artifact path: {name!r}")
    return dest


def cmd_readme(args):
    out = pathlib.Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    readmes_dir = out / "readmes"
    readmes_dir.mkdir(exist_ok=True)
    ok, fail = [], []
    for name in args.repos:
        text, url = channel_raw_readme(name)
        if text:
            dest = _safe_repo_artifact(readmes_dir, name, ".md")
            dest.write_text(text, encoding="utf-8")
            ok.append({"repo": name, "bytes": len(text), "path": str(dest), "url": url})
        else:
            fail.append(name)
    (out / "readmes-index.json").write_text(
        json.dumps({"ok": ok, "failed": fail}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(json.dumps({"ok": True, "fetched": len(ok), "failed": fail, "out": str(readmes_dir)}, ensure_ascii=False, indent=2))
    return 0


def cmd_tree(args):
    out = pathlib.Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    trees_dir = out / "trees"
    trees_dir.mkdir(exist_ok=True)
    result = {}
    for name in args.repos:
        names, note = channel_html_tree(name)
        result[name] = {"url": note, "entries": names or []}
        if names:
            _safe_repo_artifact(trees_dir, name, ".txt").write_text("\n".join(names), encoding="utf-8")
    (out / "trees.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: (len(v["entries"]), v["url"]) for k, v in result.items()}, ensure_ascii=False, indent=2))
    return 0


def cmd_merge(args):
    out = pathlib.Path(args.out).expanduser()
    rows, by_repo = [], {}
    for tsv in sorted(out.glob("search-*.tsv")):
        lines = tsv.read_text(encoding="utf-8").splitlines()
        if len(lines) < 2:
            continue
        fields = lines[0].split("\t")
        for line in lines[1:]:
            row = dict(zip(fields, line.split("\t")))
            repo = row.get("repo")
            if not repo:
                continue
            hit = by_repo.get(repo)
            if hit is None:
                by_repo[repo] = row
                rows.append(row)
            else:
                found = {x for x in (hit.get("found_by", "") + ";" + row.get("found_by", "")).split(";") if x}
                hit["found_by"] = ";".join(sorted(found))
    write_tsv(rows, out / "merged.tsv")
    write_md(rows, out / "merged.md", f"gh-recon merged ({out.name})")
    print(json.dumps({"ok": True, "rows": len(rows), "files": [str(out / "merged.tsv"), str(out / "merged.md")]}, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gh-recon", description="Quota-aware 3-channel GitHub research CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor").set_defaults(func=cmd_doctor)
    sub.add_parser("plan").set_defaults(func=cmd_plan)
    p = sub.add_parser("search"); p.add_argument("query"); p.add_argument("--limit", type=int, default=50)
    p.add_argument("--out", default=str(DEFAULT_OUT)); p.set_defaults(func=cmd_search)
    p = sub.add_parser("repos"); p.add_argument("repos", nargs="+")
    p.add_argument("--out", default=str(DEFAULT_OUT)); p.set_defaults(func=cmd_repos)
    p = sub.add_parser("readme"); p.add_argument("repos", nargs="+")
    p.add_argument("--out", default=str(DEFAULT_OUT)); p.set_defaults(func=cmd_readme)
    p = sub.add_parser("tree"); p.add_argument("repos", nargs="+")
    p.add_argument("--out", default=str(DEFAULT_OUT)); p.set_defaults(func=cmd_tree)
    p = sub.add_parser("merge"); p.add_argument("--out", default=str(DEFAULT_OUT)); p.set_defaults(func=cmd_merge)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RuntimeError as exc:
        print(json.dumps({"ok": False, "state": "quota", "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    except urllib.error.HTTPError as exc:
        print(json.dumps({"ok": False, "state": "http", "code": exc.code, "url": exc.url}, ensure_ascii=False, indent=2))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
