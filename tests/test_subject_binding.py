"""Identity is textual, including after a redirect. Mere routing information is not a mention."""

import pytest

from wsc.search.aliases import locate_title
from wsc.search.fusion import candidate_key
from wsc.search.observation import EvidenceGraph, mentions_subject


@pytest.mark.parametrize("address", [
    "shorebookui.example", "docs.shorebookui.example", "shorebookui@books.example",
    "abc-shorebookui.example", "https://docs.shorebookui.example", "library.example/ShoreBookUI/",
    "mailto:team@ShoreBookUI.net", "[manual](/ShoreBookUI/start)",
])
def test_bare_machine_addresses_do_not_establish_the_subject(address):
    assert not mentions_subject("Shore BookUI", f"More information at {address} now.")


@pytest.mark.parametrize("sentence", [
    "用ShoreBookUI管理文献", "How to use Shore BookUI.", "Manual — ShoreBookUI: download",
    "shorebookui.pro unrelated. Read the ShoreBookUI guide.", "New for ShoreBookUI — offline mode",
    "ShoreBookUI. An overview.", "Shore\nBookUI overview",
])
def test_visible_spelling_still_works_after_an_address(sentence):
    assert mentions_subject("Shore BookUI", sentence)


def test_literal_conditions_still_find_dotted_text():
    assert locate_title("The manual uses 3.12.1.", "3.12", whole=True, exact=True)
    assert locate_title("See docs.shorebookui.example manually.", "docs.shorebookui.example", whole=True, exact=True)


def test_rejected_landing_keeps_the_unfinished_probe_and_records_both_addresses():
    g = EvidenceGraph("ShoreBookUI offline library")
    g.named_subject = g.frontier.project_probe = "ShoreBookUI"
    requested = 'https://books.example/release'
    final = 'https://publisher.example/index'
    row = dict(url=final, input_url=requested, title="Another", markdown="A locally stored offline library.")
    for _ in range(2):
        g.observe(row.copy())
    assert g.frontier.project_probe == "ShoreBookUI"
    assert not g.originals and not g.profiles
    assert g.unmatched == [requested]
    assert g.seen == {candidate_key(requested), candidate_key(final)}


def test_observation_without_transport_metadata_uses_its_only_address():
    g = EvidenceGraph("ShoreBookUI offline library")
    g.frontier.project_probe = "ShoreBookUI"
    url = "https://public.example/page"
    g.observe(dict(url=url, markdown="Unrelated notice only."))
    assert g.unmatched == [url]
