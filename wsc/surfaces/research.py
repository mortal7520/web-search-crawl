"""Bind the optional document reader without making search import the store layer."""
from __future__ import annotations

from wsc.search.deep_research import deep_research


def _read_paper(version, phrase, column):
    from wsc.store.paper import read_paper

    return read_paper(version, phrase, column)


def research_result(query, *, find=None, column="full", **options):
    return deep_research(query, find=find, column=column, paper_reader=_read_paper, **options)
