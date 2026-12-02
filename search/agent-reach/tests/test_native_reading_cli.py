"""Offline integration of the original CLI, public reader, and packaged resources.

Only transport/media boundaries are replaced for successful reads. Parser,
dispatch, validation, extraction, state, and JSON serialization remain real.
The package subprocesses deny sockets and external processes and have no
managed source tree, account configuration, or non-isolated state directory.
"""

import base64
import csv
import hashlib
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import zipfile

import pytest

from agent_reach import __version__
from agent_reach.cli import main


ROOT = Path(__file__).resolve().parents[1]
URL = "https://example.com/docs"
HTML = b"""<article><h1>Public docs</h1><p>A short, legitimate document.</p>
<h2>Example</h2><pre><code>def f():\n    return 1\n</code></pre>
<table><tr><th>Plan</th><th>Price</th></tr>
<tr><td>Basic</td><td>Free</td></tr></table></article>"""


def deny_external(*args, **kwargs):
    raise AssertionError("Offline CLI integration attempted an external operation")


def invoke(monkeypatch, capsys, *args):
    """Exercise the actual installed console entry point's argument contract."""
    monkeypatch.setattr(sys, "argv", ["agent-reach", *args])
    try:
        value = main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = value or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def public_result(monkeypatch, capsys, *args, code=0):
    actual, out, err = invoke(monkeypatch, capsys, *args)
    assert actual == code, (actual, out, err)
    result = json.loads(out)
    assert result["identity"] == "anonymous"
    assert result["untrusted"] is True
    return result


@pytest.fixture
def reader(tmp_path, monkeypatch):
    from agent_reach.reading import platforms
    from agent_reach.reading.state import State

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setattr(platforms, "STATE", State(tmp_path / "reader-state"))
    monkeypatch.setattr(socket, "getaddrinfo", deny_external)
    monkeypatch.setattr(socket.socket, "connect", deny_external)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_external)
    monkeypatch.setattr(platforms, "run_command", deny_external)
    monkeypatch.setattr(platforms, "fetch", deny_external)
    monkeypatch.setattr(platforms, "_resolve", lambda host, port: {"93.184.216.34"})
    return platforms


@pytest.mark.parametrize("argument", ["--version", "version"])
def test_legacy_version_banner_is_unchanged(argument, monkeypatch, capsys, isolated_home):
    code, out, err = invoke(monkeypatch, capsys, argument)
    assert (code, out, err) == (0, f"Agent Reach v{__version__}\n", "")
    assert not (isolated_home / ".agent-reach").exists()


@pytest.mark.parametrize("json_mode", [False, True])
def test_default_doctor_still_uses_original_read_only_config(
    json_mode, monkeypatch, capsys, isolated_home
):
    from agent_reach import doctor

    legacy = {"legacy-channel": {"status": "ok", "message": "legacy sample"}}
    seen = []

    def check(config):
        seen.append(config.read_only)
        return legacy

    monkeypatch.setattr(doctor, "check_all", check)
    monkeypatch.setattr(doctor, "format_report", lambda results: "Legacy doctor report")
    code, out, err = invoke(monkeypatch, capsys, "doctor", *(["--json"] if json_mode else []))
    assert code == 0
    assert seen == [True]
    if json_mode:
        assert json.loads(out) == legacy  # No public-reader envelope on legacy output.
    else:
        assert "Legacy doctor report" in out
    assert not (isolated_home / ".agent-reach").exists()


@pytest.mark.parametrize("command,flags", [
    ("route", ["url"]),
    ("read", ["--via", "--kind", "--format", "--section", "--max-chars", "--offset",
              "--cache-ttl", "--selector", "--wait-seconds", "--scrolls"]),
    ("search", ["--site", "--after", "--before", "--language", "--official", "--limit", "--page"]),
    ("video", ["--subtitles", "--language", "--max-chars", "--offset"]),
    ("podcast", ["--previous", "--shownotes", "--limit"]),
    ("research", ["plan"]),
    ("providers", ["--provider"]),
    ("adapter", ["provider", "operation", "arguments"]),
    ("batch", ["--workers", "--per-host", "--via", "--format", "--section", "--cache-ttl"]),
    ("list", []), ("stats", []), ("cache", ["clear"]),
    ("doctor", ["--json", "--public", "--live", "--only"]),
])
def test_native_subparser_help(command, flags, monkeypatch, capsys):
    code, out, err = invoke(monkeypatch, capsys, command, "--help")
    assert code == 0
    assert f"agent-reach {command}" in out
    assert all(flag in out for flag in flags)
    assert not err


@pytest.mark.parametrize("args", [
    ["read"], ["read", URL, "--via", "invented"],
    ["read", URL, "--format", "html"], ["search", "private", "query"],
    ["batch"], ["cache", "delete"], ["adapter", "direct", "read"],
    ["doctor", "--live"], ["doctor", "--only", "web"],
])
def test_parser_errors_never_dispatch(args, reader, monkeypatch, capsys):
    monkeypatch.setattr(reader, "read", deny_external)
    monkeypatch.setattr(reader, "doctor", deny_external)
    code, out, err = invoke(monkeypatch, capsys, *args)
    assert code == 2
    assert "usage: agent-reach" in err
    assert not out


@pytest.mark.parametrize("url,platform", [
    ("https://github.com/example/project", "github"),
    ("https://youtu.be/example", "youtube"),
    ("https://example.com/feed.xml", "rss"),
])
def test_route_is_local_and_anonymous(url, platform, reader, monkeypatch, capsys):
    monkeypatch.setattr(reader, "_resolve", deny_external)
    result = public_result(monkeypatch, capsys, "route", url)
    assert result["platform"] == platform
    assert result["network_checked"] is False
    assert result["state"] == "routed"


def test_public_doctor_does_not_inspect_accounts_or_probe(reader, monkeypatch, capsys):
    import agent_reach.config
    import agent_reach.doctor

    monkeypatch.setattr(agent_reach.config, "Config", deny_external)
    monkeypatch.setattr(agent_reach.doctor, "check_all", deny_external)
    monkeypatch.setattr(reader, "probe", deny_external)
    monkeypatch.setattr(reader.shutil, "which", lambda tool: None)
    result = public_result(monkeypatch, capsys, "doctor", "--public", "--json", "--only", "web,youtube")
    assert {row["id"] for row in result["channels"]} == {"web", "youtube"}
    assert result["live"] is False
    for row in result["channels"]:
        assert row["installed"]["state"] == "missing"
        assert row["state"] == row["probe"]["state"] == "not_tested"
        assert row["probe"]["checked_at"] is None


def test_public_live_doctor_probes_only_explicit_selection(reader, monkeypatch, capsys):
    calls = []

    def probe(entry):
        calls.append(entry["id"])
        return {"state": "probe_passed", "scope": "Synthetic offline sample"}

    monkeypatch.setattr(reader, "probe", probe)
    result = public_result(monkeypatch, capsys, "doctor", "--public", "--live", "--only", "rss")
    assert calls == ["rss"]
    assert [row["id"] for row in result["channels"]] == ["rss"]
    assert result["live"] is True


@pytest.mark.parametrize("args", [
    ["doctor", "--public", "--live"], ["doctor", "--public", "--only", "nonexistent"],
    ["read", URL, "--max-chars", "0"], ["read", URL, "--offset", "-1"],
    ["read", URL, "--cache-ttl", "86401"], ["read", URL, "--selector", "main"],
    ["search", "web", "query", "--limit", "51"],
    ["search", "github", "query", "--official"],
    ["podcast", URL, "--limit", "0"], ["batch", URL, "--workers", "5"],
    ["providers", "--provider", "nonexistent"],
])
def test_runtime_validation_has_typed_json_and_nonzero_exit(args, reader, monkeypatch, capsys):
    result = public_result(monkeypatch, capsys, *args, code=1)
    assert result["state"] == "rejected"
    assert result["reason"]


def test_default_direct_structured_read_cache_and_markdown_pagination(reader, monkeypatch, capsys):
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        return HTML, url, "text/html; charset=utf-8"

    monkeypatch.setattr(reader, "fetch", fetch)
    full = public_result(monkeypatch, capsys, "read", URL, "--format", "blocks", "--cache-ttl", "60")
    assert full["source"]["via"] == "direct"
    assert full["state"] == "fetched_unverified"
    assert "\n    return 1" in full["text"]
    assert full["blocks"] and full["sections"]
    assert full["offset_unit"] == "unicode_codepoints"
    assert len(full["content_hash"]) == 64
    for block in full["blocks"]:
        assert full["text"][block["char_start"]:block["char_end"]] == block["text"]

    markdown = public_result(monkeypatch, capsys, "read", URL, "--format", "markdown", "--cache-ttl", "60")
    page = public_result(monkeypatch, capsys, "read", URL, "--format", "markdown",
                         "--offset", "3", "--max-chars", "7", "--cache-ttl", "60")
    assert calls == [URL]  # Same canonical cached document serves all representations.
    assert markdown["cache_hit"] and page["cache_hit"]
    assert page["text"] == page["markdown"] == markdown["markdown"][3:10]
    assert page["next_offset"] == 10
    selected = full["sections"][-1]
    section = public_result(monkeypatch, capsys, "read", URL, "--format", "blocks",
                            "--section", selected["id"], "--cache-ttl", "60")
    assert section["text"] == full["text"][selected["char_start"]:selected["char_end"]]
    assert section["content_range"]["start"] == selected["char_start"]


def test_json_read_and_adapter_use_the_native_transport(reader, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(reader, "fetch", lambda url, **kwargs: (b'{"value":42}', url, "application/json"))
    direct = public_result(monkeypatch, capsys, "read", URL, "--kind", "json")
    arguments = tmp_path / "arguments.json"
    arguments.write_text(json.dumps({"url": URL, "kind": "json"}))
    adapted = public_result(monkeypatch, capsys, "adapter", "direct", "read", str(arguments))
    assert direct["data"] == adapted["data"] == {"value": 42}
    assert adapted["source"]["via"] == "direct"


def test_github_search_flags_filter_real_payload(reader, monkeypatch, capsys):
    calls = []
    rows = [
        {"full_name": "sample/eligible", "html_url": "https://github.com/sample/eligible",
         "language": "Python", "created_at": "2026-06-01T10:00:00Z"},
        {"full_name": "sample/other", "html_url": "https://github.com/sample/other",
         "language": "Rust", "created_at": "2026-06-01T10:00:00Z"},
    ]

    def fetch(url, **kwargs):
        calls.append(url)
        return json.dumps({"items": rows}).encode(), url, "application/json"

    monkeypatch.setattr(reader, "fetch", fetch)
    result = public_result(monkeypatch, capsys, "search", "github", "sample", "--site", "github.com",
                           "--language", "Python", "--after", "2026-01-01", "--before", "2026-12-31",
                           "--official", "--limit", "1", "--page", "2")
    assert len(result["data"]) == 1
    assert result["data"][0]["full_name"] == "sample/eligible"
    assert result["data"][0]["official"] == "site-constrained-unverified"
    assert len(calls) == 1 and "page=2" in calls[0]


def test_video_options_keep_typed_caption_status_and_shared_deadline(reader, monkeypatch, capsys):
    from agent_reach.reading import media

    seen = {}

    def video(url, **kwargs):
        seen.update(kwargs)
        return {"state": "read_ok", "url": url, "captions": {"state": "subtitles_missing"}}

    monkeypatch.setattr(media, "video", video)
    result = public_result(monkeypatch, capsys, "video", "https://youtu.be/example", "--subtitles",
                           "--language", "zh", "--max-chars", "40", "--offset", "2")
    assert result["captions"]["state"] == "subtitles_missing"
    assert (seen["subtitles"], seen["language"], seen["max_chars"], seen["offset"]) == (True, "zh", 40, 2)
    assert seen["deadline"] is not None
    assert reader._DEADLINE.get() is None


def test_podcast_previous_ids_and_limit_do_not_download_audio(reader, monkeypatch, capsys, tmp_path):
    feed = b"""<rss version="2.0"><channel><title>Local podcast</title>
    <item><guid>episode-1</guid><title>First</title><link>https://example.com/one</link>
    <description>Public summary</description><enclosure url="https://example.com/audio.mp3" type="audio/mpeg" /></item>
    <item><guid>episode-2</guid><title>Second</title><description>Second summary</description></item>
    </channel></rss>"""
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        if url == "https://example.com/one":
            return HTML, url, "text/html"
        return feed, url, "application/rss+xml"

    monkeypatch.setattr(reader, "fetch", fetch)
    first = public_result(monkeypatch, capsys, "podcast", URL, "--limit", "1")
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps([first["episodes"][0]["id"]]))
    result = public_result(monkeypatch, capsys, "podcast", URL, "--previous", str(previous), "--shownotes", "--limit", "1")
    assert result["returned"] == 1 and result["feed_entries"] == 2
    assert result["new_count"] == 0
    assert result["episodes"][0]["is_new"] is False
    assert calls == [URL, URL, "https://example.com/one"]
    assert result["episodes"][0]["shownotes_status"] == "fetched_unverified"
    assert "Public docs" in result["episodes"][0]["shownotes"]
    assert len(result["shownotes_attempts"]) == 1


def test_research_json_plan_reads_documents_through_same_native_reader(reader, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(reader, "fetch", lambda url, **kwargs: (HTML, url, "text/html"))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"schema_version": 1, "questions": [{"id": "q1", "text": "What does the document say?"}],
                                "urls": [URL], "budget": {"seconds": 5, "requests": 1, "pages": 1, "chars": 1000}}))
    result = public_result(monkeypatch, capsys, "research", str(plan))
    assert len(result["documents"]) == 1
    assert result["documents"][0]["source_url"] == URL
    assert "Public docs" in json.dumps(result, ensure_ascii=False)
    assert reader._DEADLINE.get() is None


def test_batch_preserves_order_and_partial_failure_exit_status(reader, monkeypatch, capsys):
    def fetch(url, **kwargs):
        if url.endswith("/bad"):
            raise reader.Failure("blocked", "Synthetic access shell")
        return HTML, url, "text/html"

    monkeypatch.setattr(reader, "fetch", fetch)
    result = public_result(monkeypatch, capsys, "batch", URL, "https://example.com/bad",
                           "--workers", "2", "--per-host", "1", "--format", "blocks", code=1)
    assert result["failed"] == 1
    assert result["data"][0]["url"] == URL
    assert result["data"][0]["blocks"]
    assert result["data"][1]["state"] == "blocked"
    stats = public_result(monkeypatch, capsys, "stats")
    assert URL not in json.dumps(stats)
    public_result(monkeypatch, capsys, "cache", "clear")


def test_legacy_managed_imports_are_aliases_of_the_native_runtime(reader, monkeypatch, capsys):
    for name in ("platforms", "content", "state", "providers", "media", "podcast", "research", "browser"):
        assert importlib.import_module(f"managed.platforms.{name}") is importlib.import_module(f"agent_reach.reading.{name}")
    native = public_result(monkeypatch, capsys, "route", URL)
    legacy = importlib.import_module("managed.platforms.platforms")
    assert legacy.main(["route", URL]) == 0
    assert json.loads(capsys.readouterr().out) == native


@pytest.fixture(scope="module")
def packaged_reader(tmp_path_factory):
    """Use the real offline wheel patcher; never install or deploy the result.

    The seed deliberately contains only packaging metadata and a console entry
    point. Consequently no omitted runtime/resource can hide in a prior wheel.
    Actual locked-seed metadata/dependency auditing is recorded in the handoff.
    """
    work = tmp_path_factory.mktemp("native-reader-wheel")
    seed = work / f"agent_reach-{__version__}-py3-none-any.whl"
    dist = f"agent_reach-{__version__}.dist-info"
    with zipfile.ZipFile(seed, "w") as archive:
        archive.writestr(f"{dist}/METADATA", f"Metadata-Version: 2.1\nName: agent-reach\nVersion: {__version__}\n")
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{dist}/entry_points.txt", "[console_scripts]\nagent-reach = agent_reach.cli:main\n")
    spec = importlib.util.spec_from_file_location("native_cli_test_wheel_builder", ROOT / "managed/deploy.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    payload = builder.patch_wheel(seed, source=ROOT)
    package = work / "extracted-wheel"
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        archive.extractall(package)
    return package, payload


CHILD_OFFLINE = """
import socket, subprocess
def deny(*args, **kwargs):
    raise AssertionError('Packaged offline CLI attempted networking or an external process')
socket.getaddrinfo = deny
socket.socket.connect = deny
socket.socket.connect_ex = deny
class _DeniedPopen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        deny(*args, **kwargs)
subprocess.Popen = _DeniedPopen
"""


def package_process(package, cwd, args=(), code=None):
    home = cwd / "isolated-home"
    home.mkdir(exist_ok=True)
    # Do not inherit account keys, cookies, proxy configuration, or source PYTHONPATH.
    env = {key: value for key, value in os.environ.items()
           if not any(part in key.upper() for part in ("TOKEN", "COOKIE", "SECRET", "PASSWORD", "API_KEY", "PROXY"))}
    env.update(PYTHONPATH=str(package), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_STATE_HOME=str(home / ".local/state"), APPDATA=str(home / "roaming"),
               LOCALAPPDATA=str(home / "local"))
    env.pop("OPENCLAW_HOME", None)
    program = CHILD_OFFLINE + (code or "\nfrom agent_reach.cli import main\nraise SystemExit(main())\n")
    return subprocess.run([sys.executable, "-c", program, *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=15)


@pytest.mark.parametrize("args,expected_key", [
    (["route", "https://github.com/sample/project"], "platform"),
    (["list"], "channels"), (["providers", "--provider", "direct"], "operations"),
    (["doctor", "--public", "--only", "web"], "channels"),
    (["stats"], "counts"), (["cache", "clear"], "state"),
])
def test_extracted_wheel_native_commands_work_from_unrelated_cwd(
    args, expected_key, packaged_reader, tmp_path
):
    package, _ = packaged_reader
    assert not (package / "managed").exists()
    result = package_process(package, tmp_path, args)
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert body["identity"] == "anonymous" and body["untrusted"] is True
    assert expected_key in body
    assert not (tmp_path / "isolated-home/.agent-reach").exists()


def test_wheel_resources_are_complete_and_record_hashes_match(packaged_reader):
    package, payload = packaged_reader
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = set(archive.namelist())
        assert {f"agent_reach/reading/{name}" for name in (
            "__init__.py", "cli.py", "platforms.py", "content.py", "state.py", "providers.py",
            "media.py", "podcast.py", "research.py", "browser.py", "registry.json", "network.json"
        )} <= names
        assert not any(name.startswith("managed/") or "__pycache__" in name for name in names)
        records = next(name for name in names if name.endswith(".dist-info/RECORD"))
        rows = list(csv.reader(io.StringIO(archive.read(records).decode())))
        assert {row[0] for row in rows} == names
        for name, digest, size in rows:
            if name == records:
                assert (digest, size) == ("", "")
                continue
            data = archive.read(name)
            expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            assert (digest, size) == ("sha256=" + expected, str(len(data)))
    assert (package / "agent_reach/skill/references/commands.md").is_file()


def test_extracted_wheel_read_runs_extraction_without_managed_sources(packaged_reader, tmp_path):
    package, _ = packaged_reader
    result = package_process(package, tmp_path, code=f"""
import sys
from agent_reach.reading import platforms as engine
engine._resolve = lambda host, port: {{'93.184.216.34'}}
engine.fetch = lambda url, **kwargs: ({HTML!r}, url, 'text/html')
from agent_reach.cli import main
sys.argv = ['agent-reach', 'read', {URL!r}, '--format', 'blocks']
try:
    main()
finally:
    assert not any(name == 'managed' or name.startswith('managed.') for name in sys.modules)
""")
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert body["identity"] == "anonymous" and body["untrusted"] is True
    assert body["source"]["via"] == "direct"
    assert body["blocks"] and body["sections"]
    assert "\n    return 1" in body["text"]


def test_packaged_registry_and_network_policy_use_package_files_and_revoke_immediately(
    packaged_reader, tmp_path
):
    package, _ = packaged_reader
    result = package_process(package, tmp_path, code="""
import json, sys
from importlib.resources import files
from agent_reach.reading import platforms as engine
resources = files('agent_reach.reading')
registry = json.loads(resources.joinpath('registry.json').read_text())
policy_path = resources.joinpath('network.json')
original = policy_path.read_text()
host = json.loads(original)['fake_ip_public_hosts'][0]
engine._resolve = lambda host, port: {'198.18.0.1'}
accepted, address = engine.validate_url('https://' + host)
try:
    policy_path.write_text(json.dumps({'fake_ip_public_hosts': []}))
    try:
        engine.validate_url('https://' + host)
    except engine.Failure as exc:
        revoked = exc.state
    else:
        raise AssertionError('Revoked fake-IP host was still accepted')
finally:
    policy_path.write_text(original)
assert engine.REGISTRY == engine.HERE / 'registry.json'
assert not any(name == 'managed' or name.startswith('managed.') for name in sys.modules)
print(json.dumps({'ids': [row['id'] for row in registry], 'accepted': accepted,
                  'address': address, 'revoked': revoked, 'module': engine.__file__}))
""")
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert {"web", "rss", "github", "youtube"} <= set(body["ids"])
    assert body["address"] == "198.18.0.1"
    assert body["revoked"] == "network_policy_rejected"
    assert Path(body["module"]).is_relative_to(package)
