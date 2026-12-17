"""Locate versioned manual entries. A search hit only determines read order."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from wsc.kernel.net_guard import scrub_credentials

_NAME = r"[A-Za-z_]\w*"
_RELEASE = r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,2}"
_HEADING = re.compile(r'(?m)^(?P<label>[\w.]+)(?:\([^\n]{0,512}?\))?'
                      r'(?:\[\[source\]\]\(https?://[^)\n]{1,1024}\))?'
                      r'\[[¶#]\]\(#(?P<anchor>[\w.]+)(?: "[^"\n]*")?\)[ \t]*$')
_CHANGE = re.compile(r"(?im)^(?:Changed in version |Added in version |在[ \t]*)(\d+\.\d+(?:\.\d+)?)"
                     r"(?:[ \t]*版(?:本)?(?:更改|发生变更|加入))?[ \t]*[:：][^\n]+(?:\n(?!\s|#|Changed in version )[^\n]+){0,5}")


def later_change(entries):
    """One publisher's explicit change notice, not independent corroboration."""
    def number(value):
        return tuple(int(v) for v in value.split("."))

    for old in entries:
        if not old["pinned"]:
            continue
        for new in entries:
            if (new["pinned"] or not new.get("changed_in") or old["anchor"] != new["anchor"]
                    or urlsplit(old["url"]).hostname != urlsplit(new["url"]).hostname):
                continue
            before, change, after = map(number, (old["release"], new["changed_in"], new["release"]))
            # No patch-level claim from documentation identifying only a series.
            width = min(len(before), len(change), len(after))
            if before[:width] < change[:width] <= after[:width] and change <= after:
                return dict(requested=old["url"], comparison=new["url"], changed_in=new["changed_in"],
                            anchor=old["anchor"], excerpt=new["change"], start=new["change_start"])


@dataclass(frozen=True)
class ManualEntry:
    product: str
    series: str
    module: str
    name: str

    @classmethod
    def parse(cls, subject):
        if re.search("排除|不要|除了|不是|不查", subject):
            return
        # Sphinx autosummary uses a fully qualified name as the page key.
        full = re.fullmatch(rf"({_NAME}) v?({_RELEASE}) ({_NAME})\.({_NAME}(?:\.{_NAME})+)"
                            r"(?: [\u3400-\u9fff，。？? ]+)?", subject)
        if full and full[1].casefold() == full[3].casefold():
            return cls(*full.groups())
        m = re.fullmatch(rf"({_NAME}) v?({_RELEASE}) ({_NAME}(?:\.{_NAME})*) ({_NAME}(?:\.{_NAME})+)"
                         r"(?: [\u3400-\u9fff，。？? ]+)?", subject)
        if m:
            return cls(*m.groups())

    def routes(self, sites):
        """Only derive candidates for a known publisher explicitly selected by the user."""
        if sites == ("numpy.org",) and self.product.lower() == self.module == "numpy":
            base, alias = "https://numpy.org/doc/{}/reference/generated/" + self.module + "." + self.name, "stable"
        elif sites == ("docs.python.org",) and self.product.lower() == "python":
            base, alias = "https://docs.python.org/{}/library/" + self.module, self.series.split(".")[0]
        else:
            return ()
        return tuple(base.format(v) + ".html" for v in (self.series, alias))

    def priority(self, url):
        parts = urlsplit(url).path.strip("/").split("/")
        relevant = parts[-1].removesuffix(".html") in {self.module, self.module + "." + self.name}
        return (relevant, any(p.removeprefix("v") == self.series for p in parts))

    def companion(self, source, url):
        """A floating reference on the same host can explain a later change."""
        old, new = urlsplit(source), urlsplit(url)
        if new.hostname != old.hostname or not self.priority(url)[0] or self.priority(url)[1]:
            return False
        return bool(set(new.path.split("/")) & {"latest", "stable", self.series.split(".")[0]})

    def locate(self, page):
        path = urlsplit(page["url"]).path.split("/")
        releases = re.findall(rf"(?i)(?<!\w){re.escape(self.product)}\s+v?({_RELEASE})(?![\w.])",
                              page.get("title") or "")
        if len(releases) != 1:
            return
        release = releases[0]
        versions = [p.removeprefix("v") for p in path if re.fullmatch("v?" + _RELEASE, p)]
        pinned = (len(versions) == 1 and (versions[0] == self.series or versions[0] == release)
                  and (release == self.series or release.startswith(self.series + ".")))
        text = page["markdown"]
        anchor = self.module + "." + self.name
        for m in _HEADING.finditer(text):
            if m["anchor"] != anchor or m["label"] not in {anchor, self.name}:
                continue
            boundary = re.search(r'(?m)^[^\n]*\[[¶#]\]\(#|^#{1,6} ', text[m.end():m.end()+1800])
            end = m.end() + (boundary.start() if boundary else 1800)
            block = text[m.end():end].rstrip()
            if not block.strip():
                continue
            end = min(m.end() + len(block), m.end() + 500)
            point = dict(url=page["url"], release=release, pinned=pinned, anchor=anchor,
                         start=m.start(), end=end, excerpt=scrub_credentials(text[m.start():end]))
            if (change := _CHANGE.search(block)) and re.fullmatch(_RELEASE, change[1]):
                point.update(change=scrub_credentials(change[0]), change_start=m.end()+change.start(),
                             changed_in=change[1])
            return point
