"""Drift variants: the same site after a redesign (doc §24.3, study C.9).

Flags compose: ``classes`` renames every class and id, ``relabel`` rewords controls,
``reorder`` changes the order of fields and columns, ``moved`` relocates a control,
``removed`` drops one, ``banner`` adds a consent overlay.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

DRIFT_FLAGS = frozenset({"classes", "relabel", "reorder", "moved", "removed", "banner"})


@dataclass(frozen=True)
class Theme:
    flags: frozenset[str]
    salt: str

    def has(self, flag: str) -> bool:
        return flag in self.flags

    def cls(self, name: str) -> str:
        if "classes" not in self.flags:
            return name
        return "x" + hashlib.sha1(f"{self.salt}:{name}".encode()).hexdigest()[:7]

    def label(self, original: str, drifted: str) -> str:
        return drifted if "relabel" in self.flags else original

    def ordered(self, items: list) -> list:
        return list(reversed(items)) if "reorder" in self.flags else list(items)


def banner_html(theme: Theme) -> str:
    """A consent overlay that covers the lower part of the page until answered."""
    if not theme.has("banner"):
        return ""
    return (
        f'<div class="{theme.cls("consent")}" id="{theme.cls("consent-banner")}" '
        'style="position:fixed;left:0;right:0;bottom:0;height:45%;background:#fff8e1;'
        'border-top:2px solid #333;padding:16px;z-index:1000">'
        "<p>We use cookies to improve your experience and for marketing.</p>"
        '<button type="button" onclick="this.parentNode.remove()">Accept all</button> '
        '<button type="button" onclick="this.parentNode.remove()">Necessary only</button>'
        "</div>"
    )
