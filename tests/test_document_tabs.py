"""Public documentation panels are useful only with their matching control and context."""

import pytest

from wsc.fetch.distill import distill_response


def convert(fragment):
    return distill_response(
        f"<html><head><title>Guide</title></head><body><main><p>{'Intro. ' * 24}</p>{fragment}</main></body></html>",
        content_type="text/html",
        base_url="https://manual.example/install/",
    )


GROUP = """<div class="tabs-container">
 <ul role="tablist">
   <li role="tab" aria-selected="true">Container</li>
   <li role="tab" aria-selected="false">Python</li>
 </ul>
 <div>
   <div role="tabpanel"><p>USE_CONTAINER</p></div>
   <div role="tabpanel" hidden><p>USE_PYTHON</p></div>
 </div>
</div>"""
LABELED = """<section>
 <div role="tablist">
    <button id="w" role="tab" aria-controls="p1" aria-selected="true">Windows</button>
    <button id="l" role="tab" aria-controls="p2" aria-selected="false">Linux</button>
 </div>
 <div role="tabpanel" id="p1" aria-labelledby="w"><p>USE_WINDOWS</p></div>
 <div role="tabpanel" id="p2" aria-labelledby="l" hidden><p>USE_LINUX</p></div>
</section>"""


@pytest.mark.parametrize("html,labels", [
    (GROUP, ("Container", "USE_CONTAINER", "Python", "USE_PYTHON")),
    (LABELED, ("Windows", "USE_WINDOWS", "Linux", "USE_LINUX")),
    (GROUP.replace("USE_PYTHON</p>", "USE_PYTHON</p>" + LABELED),
     ("Container", "USE_CONTAINER", "Python", "USE_PYTHON", "Windows", "USE_WINDOWS", "Linux", "USE_LINUX")),
])
def test_distill_reachable_alternatives_with_original_labels(html, labels):
    title, md, _, _ = convert(html)
    assert title == "Guide"
    positions = [md.index(token) for token in labels]
    assert positions == sorted(positions)
    for token in labels:
        assert md.count(token) == 1


@pytest.mark.parametrize("html", [
    GROUP.replace('class="tabs-container"', ""),
    GROUP.replace('class="tabs-container"', 'class="tabs-container" aria-hidden="true"'),
    '<section inert>' + GROUP + '</section>',
    GROUP.replace('role="tablist"', 'role="tablist" aria-disabled="TRUE"'),
    LABELED.replace('p2', 'p1'),
    LABELED.replace('id="l"', 'id="w"').replace('aria-labelledby="l"', 'aria-labelledby="w"'),
    GROUP.replace('role="tablist"', 'role="tablist" hidden'),
    GROUP.replace('role="tablist"', 'role="tablist" aria-hidden="true"'),
    GROUP.replace('aria-selected="false"', 'aria-selected="false" aria-disabled="true"'),
    GROUP.replace('aria-selected="false"', 'aria-selected="false" disabled'),
    GROUP.replace('aria-selected="false"', 'aria-selected="true"'),
    GROUP.replace('aria-selected="false"', 'aria-selected="false" hidden'),
    GROUP.replace('<li role="tab" aria-selected="false">Python</li>', ""),
    GROUP.replace('role="tabpanel" hidden', 'role="tabpanel" hidden aria-hidden="true"'),
    GROUP.replace('role="tabpanel" hidden', 'role="tabpanel" hidden="until-found"'),
    GROUP.replace('role="tabpanel" hidden', 'role="tabpanel" hidden style="display:none"'),
    GROUP.replace("Python</li>", "Python<span hidden>PRIVATE</span></li>"),
    LABELED.replace('aria-controls="p2"', 'aria-controls="bad"'),
    LABELED.replace('aria-controls="p2"', 'aria-controls="p1"'),
    LABELED.replace('aria-labelledby="l"', 'aria-labelledby="w"'),
    LABELED.replace('aria-selected="false"', 'aria-selected="false" style="display:none"'),
    LABELED.replace('id="p2"', 'id="p1"'),
    '<div hidden>' + GROUP + '</div>',
    '<div hidden role="tabpanel">USE_LINUX</div>',
])
def test_do_not_surface_unbound_or_inactive_content(html):
    _, md, _, _ = convert(html)
    assert all(token not in md for token in ("USE_PYTHON", "USE_LINUX", "PRIVATE"))


def test_no_global_hidden_content_switch_or_link_synthesis():
    decoys = """<div hidden>BLOCK1</div><div style="display:none">BLOCK2</div>
        <script>BLOCK3</script><template>BLOCK4</template><div role="tabpanel" hidden>BLOCK5</div>"""
    inner = '<pre><code>pip install demo</code></pre><a href="../check">Cross-check</a>'
    title, md, links, _ = convert(GROUP.replace("USE_PYTHON</p>", "USE_PYTHON</p>" + inner + decoys) + decoys)
    assert title == "Guide"
    assert "pip install demo" in md and "BLOCK" not in md
    assert links == ["https://manual.example/check"]

def test_labels_do_not_turn_into_html_or_new_links():
    _, md, links, _ = convert(GROUP.replace("Python</li>", "B &amp; C &lt;a href='/'&gt;ok&lt;/a&gt;</li>"))
    assert "USE_PYTHON" in md and "B & C" in md
    assert not links and "[ok](" not in md


@pytest.mark.parametrize("element,attr", [
    ("html", "hidden"), ("html", "inert"), ("html", 'aria-hidden="true"'),
    ("fieldset", "disabled"), ("section", 'aria-disabled="true"'),
])
def test_disabled_ancestor_is_not_an_interactive_tab_set(element, attr):
    body = f"<p>{'Visible preamble. ' * 10}</p>" + LABELED
    if element == "html":
        body = f"<body>{body}</body>"
    _, text, _, _ = distill_response(f"<{element} {attr}>{body}</{element}>", content_type="text/html")
    assert "USE_LINUX" not in text


def test_control_row_text_is_not_discarded():
    _, text, _, _ = convert(LABELED.replace('role="tablist">', 'role="tablist">Choose the correct release: '))
    assert "Choose the correct release:" in text and "USE_WINDOWS" in text
