"""Link naming. A link is (transmitter, receiver node): ``R->N1`` or ``N2->N1``."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .wire import SRC_AP, SRC_PEER, Frame

_LINK_RE = re.compile(r"^\s*(R|N\d+|[0-9a-f:]{17})\s*->\s*N(\d+)\s*$", re.I)


@dataclass(frozen=True, order=True, slots=True)
class LinkKey:
    tx: str  # "R" (router / AP), "N<id>" (peer node), or a MAC for unknown transmitters
    rx: int

    def __str__(self) -> str:
        return f"{self.tx}->N{self.rx}"

    @property
    def family(self) -> str:
        if self.tx == "R":
            return "router"
        if self.tx.startswith("N"):
            return "peer"
        return "other"

    @property
    def tx_node(self) -> int | None:
        return int(self.tx[1:]) if self.family == "peer" else None

    @property
    def pair(self) -> tuple[str, str]:
        """Undirected pair, e.g. N1->N2 and N2->N1 both give ("N1", "N2")."""
        a, b = self.tx, f"N{self.rx}"
        return (a, b) if a <= b else (b, a)

    @classmethod
    def from_frame(cls, f: Frame) -> "LinkKey":
        if f.src_kind == SRC_AP:
            return cls("R", f.rx_node)
        if f.src_kind == SRC_PEER:
            return cls(f"N{f.tx_node}", f.rx_node)
        return cls(f.mac_str, f.rx_node)

    @classmethod
    def parse(cls, s: str) -> "LinkKey":
        m = _LINK_RE.match(s)
        if not m:
            raise ValueError(f"bad link name {s!r} (expected e.g. R->N1 or N2->N3)")
        tx = m.group(1)
        tx = tx.upper() if len(tx) < 17 else tx.lower()
        return cls(tx, int(m.group(2)))


FAMILIES = ("router", "peer", "other")


def link_matches(key: LinkKey, spec) -> bool:
    """True if ``key`` is selected by ``spec``.

    ``spec`` is "all" (router + peer), a family ("router", "peer", "other"), a link
    name ("R->N1"), or a comma-separated string / list mixing those.
    """
    if spec is None or spec == "all":
        return key.family != "other"
    tokens = spec.split(",") if isinstance(spec, str) else list(spec)
    for tok in (t.strip() for t in tokens):
        if not tok:
            continue
        if tok == "all" and key.family != "other":
            return True
        if tok in FAMILIES:
            if key.family == tok:
                return True
        elif LinkKey.parse(tok) == key:
            return True
    return False


def select_links(keys, spec) -> list[LinkKey]:
    return [k for k in keys if link_matches(k, spec)]
