# -*- coding: utf-8 -*-
"""Xueqiu (雪球) — stock quotes, search, trending posts & hot stocks."""

import http.cookiejar
import contextlib
import json
import math
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from .base import Channel

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
_REFERER = "https://xueqiu.com/"
_TIMEOUT = 10
_XUEQIU_HOME = "https://xueqiu.com"
_XUEQIU_HQ = "https://xueqiu.com/hq"
_XUEQIU_ANON_ENTRY = _XUEQIU_HQ

# --------------- cookie-aware HTTP helpers --------------- #

_transaction_lock = threading.Lock()
_cookie_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(_cookie_jar),
)
_cookies_initialized = False
_cookie_mode = None  # None | "config" | "anonymous"
_current_identity = None  # None | "anonymous" | ("config", raw_cookie_str)


def _inject_cookie_string(cookie_str: str) -> None:
    """Parse a 'name=value; name2=value2' string and inject into the cookie jar."""
    for pair in cookie_str.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        name, _, value = pair.partition("=")
        cookie = http.cookiejar.Cookie(
            version=0,
            name=name.strip(),
            value=value.strip(),
            port=None,
            port_specified=False,
            domain=".xueqiu.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
        )
        _cookie_jar.set_cookie(cookie)


def _load_cookies_from_config(config=None) -> bool:
    """Try to load Xueqiu cookies from agent-reach config file (xueqiu_cookie key)."""
    try:
        from ..config import Config

        cfg = config if config is not None else Config(read_only=True)
        cookie_str = cfg.get("xueqiu_cookie")
        if not cookie_str:
            return False
        _inject_cookie_string(cookie_str)
        return True
    except Exception:
        return False


def _bootstrap_anonymous(timeout: float = _TIMEOUT) -> None:
    """Acquire anonymous public cookies via /hq (which supplies xq_a_token)."""
    global _cookies_initialized, _cookie_mode, _current_identity
    _cookie_jar.clear()
    _cookies_initialized = False
    _cookie_mode = None
    _current_identity = None
    req = urllib.request.Request(_XUEQIU_ANON_ENTRY, headers={"User-Agent": _UA})
    with _opener.open(req, timeout=timeout):
        pass
    _cookies_initialized = True
    _cookie_mode = "anonymous"
    _current_identity = "anonymous"


def _ensure_cookies(config=None, timeout: float = _TIMEOUT) -> None:
    """Populate session cookies without touching browser credential stores.

    Enforces per-config identity isolation: if target config differs from
    active session cookies, reinitializes the jar.
    """
    global _cookies_initialized, _cookie_mode, _current_identity

    cookie_str = None
    try:
        from ..config import Config

        cfg = config if config is not None else Config(read_only=True)
        cookie_str = cfg.get("xueqiu_cookie")
    except Exception:
        pass

    target_identity = ("config", cookie_str) if cookie_str else "anonymous"

    if _cookies_initialized:
        if _current_identity is None:
            _current_identity = target_identity
        if _current_identity == target_identity:
            return

    _cookie_jar.clear()
    _cookies_initialized = False
    _cookie_mode = None
    _current_identity = None

    if _load_cookies_from_config(config):
        _cookies_initialized = True
        _cookie_mode = "config"
        _current_identity = target_identity
    else:
        _bootstrap_anonymous(timeout=timeout)
        _current_identity = "anonymous"


@contextlib.contextmanager
def _locked_until(deadline):
    left = deadline - time.monotonic()
    if left <= 0 or not _transaction_lock.acquire(timeout=left):
        raise TimeoutError('Xueqiu identity lock exhausted the operation time budget')
    try:
        yield
    finally:
        _transaction_lock.release()


def _get_json(
    url: str,
    config=None,
    *,
    timeout: float = _TIMEOUT,
    deadline: Any = None,
    is_public: bool = False,
) -> Any:
    """Fetch *url* with Xueqiu session cookies and return parsed JSON.

    Locks the full request-and-fallback transaction to prevent concurrent identity
    leakage across threads or different config scopes.

    If a configured cookie fails with business error 400016 on a public endpoint,
    isolates the failure in-memory, attempts anonymous fallback via /hq at most
    once within the remaining deadline budget, and retries.
    """
    global _cookies_initialized, _cookie_mode, _current_identity

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Xueqiu timeout must be finite and positive')
    eff_deadline = time.monotonic() + timeout
    if deadline is not None:
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
            raise ValueError('Xueqiu deadline must be finite')
        eff_deadline = min(eff_deadline, deadline)

    def _remaining_timeout() -> float:
        rem = eff_deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("Xueqiu operation exceeded its time budget")
        return rem

    with _locked_until(eff_deadline):
        cur_timeout = _remaining_timeout()
        _ensure_cookies(config, timeout=cur_timeout)

        req = urllib.request.Request(
            url, headers={"User-Agent": _UA, "Referer": _REFERER}
        )

        try:
            cur_timeout = _remaining_timeout()
            with _opener.open(req, timeout=cur_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            err_body = ""
            try:
                err_body = err.read(4096).decode("utf-8", errors="replace")
            except Exception:
                pass

            is_400016 = False
            if err.code == 400 and err_body:
                try:
                    err_payload = json.loads(err_body)
                    if isinstance(err_payload, dict):
                        code_val = err_payload.get("error_code")
                        if code_val in (400016, "400016"):
                            is_400016 = True
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                    pass

            # Failure isolation condition:
            # - must be a public operation
            # - currently using configured cookie (_cookie_mode == "config")
            # - specific business error code 400016 (auth token invalid/expired)
            # - at most once within remaining deadline budget
            # - 401/403/WAF/429 never retry
            if is_public and _cookie_mode == "config" and is_400016:
                try:
                    rem1 = _remaining_timeout()
                    _bootstrap_anonymous(timeout=rem1)
                    rem2 = _remaining_timeout()
                    retry_req = urllib.request.Request(
                        url, headers={"User-Agent": _UA, "Referer": _REFERER}
                    )
                    with _opener.open(retry_req, timeout=rem2) as resp2:
                        return json.loads(resp2.read().decode("utf-8"))
                except Exception as fallback_exc:
                    _cookie_jar.clear()
                    _cookies_initialized = False
                    _cookie_mode = None
                    _current_identity = None
                    raise RuntimeError(
                        f"Xueqiu configured cookie failed with 400016; anonymous fallback failed: {fallback_exc}"
                    ) from err

            raise


def _strip_html(text: str) -> str:
    """Remove HTML tags and decode common entities."""
    text = re.sub(r"<[^>]+>", "", text)
    for entity, char in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">")):
        text = text.replace(entity, char)
    return text.strip()


class XueqiuChannel(Channel):
    name = "xueqiu"
    description = "雪球股票行情与社区动态"
    backends = ["Xueqiu API (公开匿名访问与可选会话)"]
    tier = 1

    # ------------------------------------------------------------------ #
    # URL routing
    # ------------------------------------------------------------------ #

    def can_handle(self, url: str) -> bool:
        from agent_reach.utils.url import host_matches

        return host_matches(url, "xueqiu.com")

    # ------------------------------------------------------------------ #
    # Health check
    # ------------------------------------------------------------------ #

    def check(self, config=None, timeout: float = _TIMEOUT, deadline: Any = None):
        self.active_backend = None
        had_config_cookie = False
        try:
            from ..config import Config

            cfg = config if config is not None else Config(read_only=True)
            had_config_cookie = bool(cfg.get("xueqiu_cookie"))
        except Exception:
            pass

        try:
            url = (
                "https://stock.xueqiu.com/v5/stock/quote.json"
                "?symbol=SH601138&extend=detail"
            )
            data = _get_json(url, config=config, timeout=timeout,
                             deadline=deadline, is_public=True)

            quote = (data.get("data") or {}).get("quote") or {}
            if quote:
                self.active_backend = self.backends[0]
                if had_config_cookie and _cookie_mode == "anonymous":
                    return "warn", (
                        "公开 API 可用（SH601138 单点行情 quote 样本；警告：配置的 xueqiu_cookie 已失效[400016]，当前已自动降级为公开匿名模式；"
                        "请在 ~/.agent-reach/config.yaml 中移除失效的 xueqiu_cookie 以消除此警告，或重新配置有效凭据）"
                    )
                return "ok", "公开 API 可用（只限 SH601138 单点行情 quote 样本探测，不代表全站搜索/热帖/热股及私域操作）"
            return "warn", "API 响应异常（SH601138 样本返回数据为空）"
        except Exception as e:
            from agent_reach.utils.text import scrub_url_credentials

            detail = scrub_url_credentials(e).rstrip(": ")
            status_code = getattr(e, "code", None)
            if status_code == 403 or "403" in str(e):
                return "warn", (
                    f"Xueqiu API 请求受阻（HTTP 403 Forbidden / 风控拦截），非配置过期；"
                    f"未授权不尝试私域操作。详情: {detail}"
                )
            if "400016" in str(e) or "400016" in detail:
                return "warn", (
                    f"Xueqiu API 连接失败（400016）：配置的 Cookie 已失效且公开匿名兜底未成功。详情: {detail}。"
                    "请检查 ~/.agent-reach/config.yaml 中的 xueqiu_cookie 配置；"
                    "doctor 不会自动读取浏览器 Cookie。"
                )
            return "warn", (
                f"Xueqiu API 连接失败（SH601138 样本）：{detail}。"
                "doctor 不会自动读取浏览器 Cookie。"
            )

    # ------------------------------------------------------------------ #
    # Data-fetching methods
    # ------------------------------------------------------------------ #

    def _call_get_json_public(self, url: str) -> Any:
        return _get_json(url, is_public=True)

    def get_stock_quote(self, symbol: str) -> dict:
        """获取实时股票行情。

        Args:
            symbol: 股票代码，如 SH600519（沪）、SZ000858（深）、AAPL（美）、00700（港）

        Returns a dict with keys:
          symbol, name, current, percent, chg, high, low, open, last_close,
          volume, amount, market_capital, turnover_rate, pe_ttm, pe_forecast,
          pb, eps, timestamp
        """
        encoded_symbol = urllib.parse.quote(symbol, safe="")
        data = self._call_get_json_public(
            "https://stock.xueqiu.com/v5/stock/quote.json"
            f"?symbol={encoded_symbol}&extend=detail"
        )
        q = (data.get("data") or {}).get("quote") or {}
        return {
            "symbol": q.get("symbol", symbol),
            "name": q.get("name", ""),
            "current": q.get("current"),
            "percent": q.get("percent"),
            "chg": q.get("chg"),
            "high": q.get("high"),
            "low": q.get("low"),
            "open": q.get("open"),
            "last_close": q.get("last_close"),
            "volume": q.get("volume"),
            "amount": q.get("amount"),
            "market_capital": q.get("market_capital"),
            "turnover_rate": q.get("turnover_rate"),
            "pe_ttm": q.get("pe_ttm"),
            "pe_forecast": q.get("pe_forecast"),
            "pb": q.get("pb"),
            "eps": q.get("eps"),
            "timestamp": q.get("timestamp"),
        }

    def search_stock(self, query: str, limit: int = 10) -> list:
        """搜索股票。

        Args:
            query: 股票代码或中文名称，如 "茅台"、"600519"
            limit: 最多返回条数

        Returns a list of dicts with keys:
          symbol, name, exchange
        """
        data = self._call_get_json_public(
            f"https://xueqiu.com/stock/search.json"
            f"?code={urllib.parse.quote(query)}&size={limit}"
        )
        stocks = data.get("stocks") or []
        results = []
        for s in stocks[:limit]:
            results.append(
                {
                    "symbol": s.get("code", ""),
                    "name": s.get("name", ""),
                    "exchange": s.get("exchange", ""),
                }
            )
        return results

    def get_hot_posts(self, limit: int = 20) -> list:
        """获取雪球热门帖子。

        Uses the v4 public timeline endpoint which returns posts in a `list`
        array.  Each item carries a JSON-encoded `data` field containing the
        actual post payload (title, description, user, like_count, target).

        Args:
            limit: 最多返回条数（上限 50）

        Returns a list of dicts with keys:
          id, title, text, author, likes, url
        """
        if limit < 0:
            raise ValueError("limit must be non-negative")
        limit = min(limit, 50)
        if limit == 0:
            return []
        data = self._call_get_json_public(
            "https://xueqiu.com/v4/statuses/public_timeline_by_category.json"
            f"?since_id=-1&max_id=-1&count={limit}&category=-1"
        )
        items = data.get("list") or []
        results = []
        for item in items[:limit]:
            # Each item.data is a JSON string containing the real post payload
            try:
                post = (
                    json.loads(item["data"])
                    if isinstance(item.get("data"), str)
                    else {}
                )
            except (json.JSONDecodeError, KeyError):
                post = {}
            user = post.get("user") or {}
            text = _strip_html(
                post.get("text") or post.get("description") or ""
            )
            target = post.get("target", "")
            results.append(
                {
                    "id": post.get("id", 0),
                    "title": post.get("title") or "",
                    "text": text[:200],
                    "author": user.get("screen_name", ""),
                    "likes": post.get("like_count", 0),
                    "url": f"https://xueqiu.com{target}" if target else "",
                }
            )
        return results

    def get_hot_stocks(self, limit: int = 10, stock_type: int = 10) -> list:
        """获取热门股票排行。

        Args:
            limit:      最多返回条数（上限 50）
            stock_type: 10=人气榜（默认），12=关注榜

        Returns a list of dicts with keys:
          symbol, name, current, percent, rank
        """
        data = self._call_get_json_public(
            f"https://stock.xueqiu.com/v5/stock/hot_stock/list.json"
            f"?size={limit}&type={stock_type}"
        )
        items = (data.get("data") or {}).get("items") or []
        results = []
        for idx, item in enumerate(items[:limit], 1):
            results.append(
                {
                    "symbol": item.get("code") or item.get("symbol", ""),
                    "name": item.get("name", ""),
                    "current": item.get("current"),
                    "percent": item.get("percent"),
                    "rank": idx,
                }
            )
        return results
