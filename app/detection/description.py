"""Rendering and splicing of the Strava description block.

Non-destructive by construction: the athlete's own text is whatever sits above
our block, and we only ever rewrite what sits below.

The block is anchored by a zero-width space rather than a visible separator —
invisible to the reader, reliable for us. Two fallbacks cover the edge cases:
the historical `———` separator, and an exact match on the block we last wrote
(should Strava ever strip the invisible character).
"""
from __future__ import annotations

# Zero-width space: renders as nothing, survives a round-trip through Strava.
MARKER = "​"

# Format used before the marker existed; still recognised so old descriptions
# get cleaned up instead of accumulating a second block underneath.
LEGACY_SEPARATOR = "———"
LEGACY_PREFIX = f"\n\n{LEGACY_SEPARATOR}\n"

ICON = "⛰️"


def render_block(ascents: list[dict]) -> str:
    """A single line listing summits and passes in the order they were reached.

    One icon for everything: two lines opening on the same emoji would read as
    a formatting accident rather than a distinction.
    """
    if not ascents:
        return ""
    return f"{ICON} " + " · ".join(f"{a['name']} {a['ele']:.0f} m" for a in ascents)


def _block_start(description: str) -> int | None:
    """Index at which our block begins, or None when there is none."""
    idx = description.find(MARKER)
    if idx != -1:
        return idx
    idx = description.find(LEGACY_PREFIX)
    if idx != -1:
        return idx
    if description.startswith(f"{LEGACY_SEPARATOR}\n"):
        return 0
    return None


def splice(description: str | None, block: str, previous: str | None = None) -> str:
    """Return the description with our block replaced (removed if empty).

    A single newline separates the athlete's text from ours — no blank line,
    no visible separator.
    """
    base = description or ""

    idx = _block_start(base)
    if idx is not None:
        base = base[:idx].rstrip("\n")
    elif previous and previous in base:
        base = base.replace(previous, "", 1).rstrip("\n")
    else:
        base = base.rstrip()

    if not block:
        return base
    return f"{base}\n{MARKER}{block}" if base else f"{MARKER}{block}"


def extract(description: str | None) -> str | None:
    """The block currently present in a description, if any."""
    base = description or ""
    idx = _block_start(base)
    if idx is None:
        return None
    tail = base[idx:]
    if tail.startswith(MARKER):
        return tail[len(MARKER):]
    return tail.lstrip("\n").removeprefix(f"{LEGACY_SEPARATOR}\n")
