# -*- coding: utf-8 -*-
"""Dedicated tests for Xueqiu #664 public identity isolation and fallback.

Verifies:
1. Stale configured cookie encountering 400016 triggers at most ONE in-memory
   anonymous fallback via /hq within the operation deadline budget.
2. Non-400016 errors (403, 429, WAF challenge) fail fast without retry.
3. Persistent config is never mutated by identity isolation.
4. Total time budget/deadline is shared and strictly bounded.
5. Doctor check accurately diagnoses 400016 and provides clear config file
   cleanup guidance without fabricating non-existent CLI commands.
"""

import io
import json
import time
import urllib.error
import urllib.request
import pytest

from agent_reach.channels import xueqiu as xq
from agent_reach.channels.xueqiu import XueqiuChannel


class FakeHTTPResponse:
    def __init__(self, data: dict, status: int = 200):
        self._raw = json.dumps(data).encode("utf-8")
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self, *args):
        return self._raw


def _make_http_error(code: int, body_dict: dict) -> urllib.error.HTTPError:
    raw = json.dumps(body_dict).encode("utf-8")
    fp = io.BytesIO(raw)
    return urllib.error.HTTPError(
        url="https://stock.xueqiu.com/v5/stock/quote.json",
        code=code,
        msg="Error",
        hdrs={},
        fp=fp,
    )


class MockConfig:
    def __init__(self, cookie_val="xq_a_token=expired_token"):
        self.data = {"xueqiu_cookie": cookie_val}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, val):
        self.data[key] = val


def test_stale_cookie_400016_isolates_and_retries_via_hq_once(monkeypatch):
    """When configured cookie yields 400016, memory cookie is discarded and /hq is fetched."""
    cfg = MockConfig("xq_a_token=old_stale_token")
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)
    xq._cookie_jar.clear()

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        if req.full_url == "https://xueqiu.com/hq":
            return FakeHTTPResponse({"status": "ok"})
        if req.full_url.startswith("https://stock.xueqiu.com/v5/stock/quote.json"):
            # First attempt with stale cookie -> 400016
            if len(calls) == 1:
                raise _make_http_error(400, {"error_code": "400016", "error_description": "获取 Token 失败"})
            # Second attempt after anonymous bootstrap -> success
            return FakeHTTPResponse({
                "data": {"quote": {"symbol": "SH600519", "name": "贵州茅台", "current": 1700.0}}
            })
        return FakeHTTPResponse({})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    result = xq._get_json(
        "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519&extend=detail",
        config=cfg,
        is_public=True,
    )
    assert result["data"]["quote"]["symbol"] == "SH600519"
    # Exactly 3 calls:
    # 1. First API call (fails with 400016)
    # 2. Anonymous bootstrap to /hq
    # 3. Retried API call
    assert len(calls) == 3
    assert calls[0].startswith("https://stock.xueqiu.com")
    assert calls[1] == "https://xueqiu.com/hq"
    assert calls[2].startswith("https://stock.xueqiu.com")
    # Config object remains completely unmutated
    assert cfg.data["xueqiu_cookie"] == "xq_a_token=old_stale_token"


def test_403_forbidden_does_not_retry_or_fallback(monkeypatch):
    """HTTP 403 (e.g. WAF, anti-bot challenge) must fail immediately without anonymous retry."""
    cfg = MockConfig("xq_a_token=some_token")
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)
    xq._cookie_jar.clear()

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        raise _make_http_error(403, {"message": "Access Denied by WAF"})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
            is_public=True,
        )
    assert exc_info.value.code == 403
    # Exactly 1 call, NO anonymous fallback
    assert len(calls) == 1


def test_429_rate_limited_does_not_retry(monkeypatch):
    """HTTP 429 rate limit must fail fast without retry."""
    cfg = MockConfig("xq_a_token=some_token")
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)
    xq._cookie_jar.clear()

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        raise _make_http_error(429, {"message": "Too Many Requests"})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
            is_public=True,
        )
    assert exc_info.value.code == 429
    assert len(calls) == 1


def test_deadline_budget_exhaustion_prevents_retry(monkeypatch):
    """If remaining deadline is zero or exceeded, operation fails fast with TimeoutError."""
    cfg = MockConfig("xq_a_token=old_token")
    monkeypatch.setattr(xq, "_cookies_initialized", True)
    monkeypatch.setattr(xq, "_cookie_mode", "config")

    past_deadline = time.monotonic() - 1.0

    with pytest.raises(TimeoutError, match="time budget"):
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
            deadline=past_deadline,
            is_public=True,
        )


def test_anonymous_fallback_failure_does_not_loop(monkeypatch):
    """If /hq fallback itself fails, original 400016 is chained and preserved in RuntimeError."""
    cfg = MockConfig("xq_a_token=old_token")
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        if "stock.xueqiu.com" in req.full_url:
            raise _make_http_error(400, {"error_code": "400016"})
        if "xueqiu.com/hq" in req.full_url:
            raise urllib.error.URLError("Network unreachable")
        return FakeHTTPResponse({})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(RuntimeError) as exc_info:
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
            is_public=True,
        )
    assert "400016" in str(exc_info.value)
    assert "anonymous fallback failed" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, urllib.error.HTTPError)
    assert exc_info.value.__cause__.code == 400
    # Calls: 1 for API + 1 for /hq anonymous bootstrap (NO home page fallback)
    assert len(calls) == 2
    assert calls[1] == "https://xueqiu.com/hq"


def test_is_public_default_false_does_not_fallback_on_400016(monkeypatch):
    """Non-public requests (is_public=False default) must never attempt anonymous fallback."""
    cfg = MockConfig("xq_a_token=old_token")
    monkeypatch.setattr(xq, "_cookies_initialized", True)
    monkeypatch.setattr(xq, "_cookie_mode", "config")

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        raise _make_http_error(400, {"error_code": 400016})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        # Default is_public is False
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
        )
    assert exc_info.value.code == 400
    assert len(calls) == 1


def test_strict_400016_json_parsing_rejects_non_json_or_other_codes(monkeypatch):
    """Fallback must only trigger when JSON error_code is strictly 400016."""
    cfg = MockConfig("xq_a_token=old_token")
    monkeypatch.setattr(xq, "_cookies_initialized", True)
    monkeypatch.setattr(xq, "_cookie_mode", "config")

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        # Body contains '400016' substring in text, but JSON error_code is 400099
        raise _make_http_error(400, {"error_code": 400099, "message": "other error mention 400016"})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
            is_public=True,
        )
    assert exc_info.value.code == 400
    assert len(calls) == 1  # No anonymous fallback triggered


def test_bootstrap_anonymous_fails_fast_without_home_fallback(monkeypatch):
    """If /hq fails, _bootstrap_anonymous raises immediately without hitting xueqiu.com home."""
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(urllib.error.HTTPError):
        xq._bootstrap_anonymous()

    assert calls == ["https://xueqiu.com/hq"]
    assert xq._cookies_initialized is False
    assert xq._cookie_mode is None


def test_401_unauthorized_fails_fast_without_retry(monkeypatch):
    """HTTP 401 Unauthorized fails fast without retry."""
    cfg = MockConfig("xq_a_token=some_token")
    monkeypatch.setattr(xq, "_cookies_initialized", True)
    monkeypatch.setattr(xq, "_cookie_mode", "config")

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        raise _make_http_error(401, {"message": "Unauthorized"})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        xq._get_json(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            config=cfg,
            is_public=True,
        )
    assert exc_info.value.code == 401
    assert len(calls) == 1


def test_doctor_check_reports_400016_fallback_with_config_file_guidance(monkeypatch):
    """Doctor check indicates warning when fallback was used and directs to ~/.agent-reach/config.yaml."""
    cfg = MockConfig("xq_a_token=expired_token")
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)

    def fake_open(req, timeout=None):
        if req.full_url == "https://xueqiu.com/hq":
            return FakeHTTPResponse({"status": "ok"})
        if "stock.xueqiu.com" in req.full_url:
            # First attempt fails 400016, second succeeds
            if xq._cookie_mode == "config":
                raise _make_http_error(400, {"error_code": "400016"})
            return FakeHTTPResponse({"data": {"quote": {"symbol": "SH601138"}}})
        return FakeHTTPResponse({})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    status, message = XueqiuChannel().check(config=cfg)
    assert status == "warn"
    assert "400016" in message
    assert "降级为公开匿名模式" in message
    assert "~/.agent-reach/config.yaml" in message
    assert "--unset" not in message


def test_doctor_check_403_diagnosed_as_waf_forbidden_not_expired(monkeypatch):
    """Doctor check on 403 Forbidden must report WAF/Forbidden without claiming cookie expiration."""
    def fake_open(req, timeout=None):
        raise _make_http_error(403, {"message": "Forbidden"})

    monkeypatch.setattr(xq._opener, "open", fake_open)
    status, message = XueqiuChannel().check()
    assert status == "warn"
    assert "403" in message
    assert "非配置过期" in message
    assert "--from-browser" not in message


def test_xueqiu_channel_backends_and_scope():
    """Verify backend name reflects public anonymous capability and check scope is single sample."""
    ch = XueqiuChannel()
    assert ch.backends == ["Xueqiu API (公开匿名访问与可选会话)"]
    assert ch.tier == 1


def test_config_identity_isolation_switches_jar_per_config(monkeypatch):
    """Different Config instances must not leak cookies across identities."""
    monkeypatch.setattr(xq, "_cookies_initialized", False)
    monkeypatch.setattr(xq, "_cookie_mode", None)
    monkeypatch.setattr(xq, "_current_identity", None)
    xq._cookie_jar.clear()

    cfg1 = MockConfig("xq_a_token=user_token_1")
    cfg2 = MockConfig("xq_a_token=user_token_2")
    cfg_empty = MockConfig(None)

    def fake_open(req, timeout=None):
        if req.full_url == "https://xueqiu.com/hq":
            return FakeHTTPResponse({"status": "ok"})
        return FakeHTTPResponse({"data": {"quote": {"symbol": "SH601138"}}})

    monkeypatch.setattr(xq._opener, "open", fake_open)

    # First call with cfg1
    xq._get_json("https://stock.xueqiu.com/v5/stock/quote.json", config=cfg1, is_public=True)
    cookies_cfg1 = {c.value for c in xq._cookie_jar if c.name == "xq_a_token"}
    assert "user_token_1" in cookies_cfg1
    assert "user_token_2" not in cookies_cfg1

    # Second call with cfg2: identity must switch, user_token_1 must be purged
    xq._get_json("https://stock.xueqiu.com/v5/stock/quote.json", config=cfg2, is_public=True)
    cookies_cfg2 = {c.value for c in xq._cookie_jar if c.name == "xq_a_token"}
    assert "user_token_2" in cookies_cfg2
    assert "user_token_1" not in cookies_cfg2

    # Third call with cfg_empty: switches to anonymous, user tokens purged
    xq._get_json("https://stock.xueqiu.com/v5/stock/quote.json", config=cfg_empty, is_public=True)
    assert xq._cookie_mode == "anonymous"
    cookies_anon = {c.value for c in xq._cookie_jar if c.name == "xq_a_token"}
    assert "user_token_1" not in cookies_anon
    assert "user_token_2" not in cookies_anon

def test_public_method_and_doctor_never_repeat_internal_type_error(monkeypatch):
    calls = []
    def broken(url, **kwargs):
        calls.append(kwargs)
        raise TypeError('internal parser failure')
    monkeypatch.setattr(xq, '_get_json', broken)
    with pytest.raises(TypeError):
        xq.XueqiuChannel().get_stock_quote('SH600519')
    assert len(calls) == 1
    assert calls[0]['is_public'] is True
    state, _ = xq.XueqiuChannel().check(config=MockConfig())
    assert state == 'warn'
    assert len(calls) == 2


def test_identity_lock_wait_consumes_deadline_without_network(monkeypatch):
    import threading
    lock = threading.Lock()
    lock.acquire()
    monkeypatch.setattr(xq, '_transaction_lock', lock)
    monkeypatch.setattr(xq, '_ensure_cookies', lambda **kw: pytest.fail('network after lock timeout'))
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            xq._get_json('https://stock.xueqiu.com/v5/stock/quote.json', timeout=.02)
        assert time.monotonic() - started < .5
    finally:
        lock.release()
