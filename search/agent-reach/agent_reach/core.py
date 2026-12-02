# -*- coding: utf-8 -*-
"""
AgentReach — installer, doctor, and unified reading interface.

Agent Reach helps AI agents see and read the entire internet using standard,
public, and anonymous reading channels (web, papers, github, bilibili, youtube, podcasts).

Usage:
    from agent_reach.core import AgentReach

    reach = AgentReach()
    reach.doctor()                  # Channel installer health check
    reach.route("https://...")      # Route URL to provider
    reach.read("https://...")       # Read page content
    reach.search("web", "query")    # Search public web
    reach.research(plan)            # Multi-source deep research
"""

from typing import Any, Dict, List, Optional

from agent_reach.config import Config


def _get_reading_platforms():
    """Lazy-load the reading platforms implementation."""
    from agent_reach.reading import platforms
    return platforms


def _get_reading_providers():
    """Lazy-load the reading providers module."""
    from agent_reach.reading import providers
    return providers


class AgentReach:
    """Give your AI Agent eyes to see the entire internet.

    Provides channel health-check functionality, URL routing, document reading,
    public search, deep research synthesis, multimedia metadata/subtitles,
    podcast feeds, and batch retrieval.
    """

    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config()

    # ------------------------------------------------------------------ #
    # Channel doctor (original health checks)
    # ------------------------------------------------------------------ #

    def doctor(self) -> Dict[str, dict]:
        """Check all channel availability (native channel check)."""
        from agent_reach.doctor import check_all
        return check_all(self.config)

    def doctor_report(self) -> str:
        """Get formatted health report."""
        from agent_reach.doctor import check_all, format_report
        return format_report(check_all(self.config))

    # ------------------------------------------------------------------ #
    # Enhanced reading & public search interfaces (lazy-loaded)
    # ------------------------------------------------------------------ #

    def route(self, url: str) -> Dict[str, Any]:
        """Inspect which reading provider and policy handles a given URL."""
        return _get_reading_platforms().route(url)

    def read(
        self,
        url: str,
        via: str = "direct",
        kind: str = "auto",
        **options: Any,
    ) -> Dict[str, Any]:
        """Fetch and extract clean document text or markdown from a public URL."""
        return _get_reading_platforms().read(url, via=via, kind=kind, **options)

    def search(
        self,
        platform: str,
        query: str,
        **options: Any,
    ) -> Dict[str, Any]:
        """Search public web or specialized repositories (papers, github, etc.)."""
        return _get_reading_platforms().search(platform, query, **options)

    def research(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a structured deep research plan across multiple sources."""
        return _get_reading_platforms().run_research(plan)

    def run_research(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        """Alias for research()."""
        return self.research(plan)

    def video(self, url: str, **options: Any) -> Dict[str, Any]:
        """Extract public metadata or subtitles from supported video platforms."""
        return _get_reading_platforms().video(url, **options)

    def podcast(self, url: str, **options: Any) -> Dict[str, Any]:
        """Parse podcast RSS feeds and normalize episode summaries."""
        return _get_reading_platforms().read_podcast(url, **options)

    def read_podcast(self, url: str, **options: Any) -> Dict[str, Any]:
        """Alias for podcast()."""
        return self.podcast(url, **options)

    def batch(self, urls: List[str], **options: Any) -> Dict[str, Any]:
        """Read multiple public URLs with bounded concurrency."""
        return _get_reading_platforms().batch(urls, **options)

    def providers(
        self,
        provider: Optional[str] = None,
        operation: Optional[str] = None,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Describe provider capabilities or execute an operation via platforms.adapter."""
        if operation is None:
            return _get_reading_providers().describe(provider)
        if provider is None:
            raise ValueError("Provider name is required when executing an operation")
        return _get_reading_platforms().adapter(
            provider, operation, {} if arguments is None else arguments
        )

    def public_doctor(
        self,
        live: bool = False,
        only: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Probe public reading provider health and connectivity.

        Args:
            live: Whether to perform live sample network probes.
            only: Optional comma-separated channel IDs (e.g. 'github,web').
        """
        return _get_reading_platforms().doctor(live=live, only=only)
