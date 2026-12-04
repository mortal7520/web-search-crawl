# -*- coding: utf-8 -*-
"""Shared channel helper for OpenCLI browser-session-only platforms."""

from agent_reach.utils.url import host_matches

from .base import Channel


def opencli_candidate(ready_prefix: str, login_hint: str = ""):
    """Report bridge readiness without inferring a verified platform session."""
    from agent_reach.backends import opencli_status

    st = opencli_status()
    if not st.installed:
        return None
    if st.broken:
        return "error", st.hint
    if st.ready:
        return "warn", (
            f"{ready_prefix}登录态和实际命令未实时验证；Doctor 不执行平台命令，"
            f"因此当前不标记为可用。{login_hint}"
        )
    return "warn", st.hint


class OpenCLISiteChannel(Channel):
    """A platform served directly by OpenCLI.

    These channels are intentionally thin: Agent Reach only installs,
    health-checks, and routes. Agents call `opencli <site> ...` directly.
    """

    site: str = ""
    domains: tuple[str, ...] = ()
    usage: str = ""
    login_hint: str = ""

    backends = ["OpenCLI"]
    tier = 1

    def can_handle(self, url: str) -> bool:
        return host_matches(url, *self.domains)

    def check(self, config=None):
        self.active_backend = None
        return opencli_candidate(
            f"OpenCLI 桥接已连接，但 {self.description} 的",
            f"需要时请先在 Chrome 里登录 {self.login_hint}",
        ) or (
            "off",
            f"未安装 {self.description} 后端。安装：\n"
            "  agent-reach install --system --channels opencli\n"
            f"然后在 Chrome 里登录 {self.login_hint}"
        )
