"""Screen size presets for ``cabildo browser serve --size`` and ``browser_resize(size=...)``.

Use ``parse`` to turn a preset name or ``WIDTHxHEIGHT`` spec into a ``Size``.
Use ``SIZES`` to list every preset. ``GROUPS`` maps group name to its presets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Size:
    """One named screen size."""

    name: str
    width: int
    height: int
    text: str


# Laptop sizes: CSS pixels at the display's default scaling.
# Source: Apple tech specs pages for each Mac model.
# MacBook Air 13" (M4): 2560x1664 retina at "More Space" default = 1470x956 CSS px.
# MacBook Pro 14": 3024x1964 retina at 2x = 1512x982 CSS px.
# 15.6" Windows laptop at 125% system scaling: 1920x1080 / 1.25 = 1536x864.
# MacBook Pro 16": 3456x2234 retina at 2x = 1728x1117 CSS px.
_LAPTOPS: tuple[Size, ...] = (
    Size("laptop-13", 1470, 956, "13-inch MacBook Air"),
    Size("laptop-14", 1512, 982, "14-inch MacBook Pro"),
    Size("laptop-15", 1536, 864, "15.6-inch Windows laptop (125% scaling)"),
    Size("laptop-16", 1728, 1117, "16-inch MacBook Pro"),
)

# Phone sizes: Playwright device registry viewport values.
# Source: playwright.sync_api devices dict (installed package, playwright 1.x).
# "iPhone SE (3rd gen)": 375x667, "iPhone 15": 393x659,
# "iPhone 15 Pro Max": 430x739, "Pixel 7": 412x839, "Galaxy S24": 360x780.
# Galaxy S23 and S24 share the same CSS viewport (360x780).
_PHONES: tuple[Size, ...] = (
    Size("iphone-se", 375, 667, "iPhone SE (3rd gen)"),
    Size("iphone-15", 393, 659, "iPhone 15"),
    Size("iphone-15-pro-max", 430, 739, "iPhone 15 Pro Max"),
    Size("pixel-7", 412, 839, "Pixel 7"),
    Size("galaxy-s23", 360, 780, "Galaxy S23 / S24"),
)

# Tablet sizes: Playwright device registry viewport values, portrait.
# Source: playwright.sync_api devices dict.
# "iPad Mini": 768x1024, "iPad (gen 6)": 768x1024, "iPad Pro 11": 834x1194.
# iPad Pro 13 (12.9"): 1024x1366 CSS px (2048x2732 physical at 2x).
_TABLETS: tuple[Size, ...] = (
    Size("ipad-mini", 768, 1024, "iPad Mini"),
    Size("ipad", 768, 1024, "iPad"),
    Size("ipad-pro-11", 834, 1194, "iPad Pro 11"),
    Size("ipad-pro-13", 1024, 1366, "iPad Pro 13"),
)

# Desktop and default sizes.
_DESKTOPS: tuple[Size, ...] = (
    Size("default", 1280, 800, "Default (current window size)"),
    Size("desktop", 1920, 1080, "Desktop 1080p"),
    Size("wide", 2560, 1440, "Wide 1440p"),
)

SIZES: tuple[Size, ...] = (*_LAPTOPS, *_PHONES, *_TABLETS, *_DESKTOPS)

# Groups for ``cabildo browser sizes`` output.
GROUPS: dict[str, tuple[Size, ...]] = {
    "laptops": _LAPTOPS,
    "phones": _PHONES,
    "tablets": _TABLETS,
    "desktop": _DESKTOPS,
}

# Short aliases -> canonical preset name.
_ALIASES: dict[str, str] = {
    "phone": "iphone-15",
    "tablet": "ipad",
    "laptop": "laptop-14",
}

_BY_NAME: dict[str, Size] = {s.name: s for s in SIZES}

#: The preset used when no ``--size`` is given: 1280x800.
DEFAULT_SIZE: Size = _BY_NAME["default"]
_WH = re.compile(r"^(\d+)x(\d+)$", re.IGNORECASE)
_MIN = 200
_MAX = 7680


def parse(spec: str) -> Size:
    """Return a ``Size`` for a preset name or ``WIDTHxHEIGHT`` string.

    Preset names are case-insensitive. A name ending in ``-landscape`` is accepted for
    any phone or tablet preset: the width and height are swapped.

    Args:
        spec: A preset name, a preset name with ``-landscape`` appended, or ``WIDTHxHEIGHT``.

    Returns:
        The matching ``Size``. For ``-landscape`` variants the name carries the ``-landscape``
        suffix and width/height are swapped.

    Raises:
        ValueError: When the spec does not match any preset or valid ``WIDTHxHEIGHT``.
            The message lists the preset names.
    """
    key = spec.strip().lower()

    # Resolve alias first.
    canonical = _ALIASES.get(key, key)

    # Direct match.
    if canonical in _BY_NAME:
        return _BY_NAME[canonical]

    # Landscape variant: strip the suffix and swap.
    if canonical.endswith("-landscape"):
        base = canonical[: -len("-landscape")]
        base = _ALIASES.get(base, base)
        if base in _BY_NAME:
            s = _BY_NAME[base]
            # Only phones and tablets support landscape.
            phone_tablet_names = {x.name for x in (*_PHONES, *_TABLETS)}
            if s.name in phone_tablet_names:
                return Size(f"{s.name}-landscape", s.height, s.width, f"{s.text} landscape")

    # WIDTHxHEIGHT literal.
    m = _WH.match(key)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if _MIN <= w <= _MAX and _MIN <= h <= _MAX:
            return Size(f"{w}x{h}", w, h, f"Custom {w}x{h}")
        msg = f"dimensions must each be between {_MIN} and {_MAX}; got {w}x{h}"
        raise ValueError(msg)

    names = ", ".join(s.name for s in SIZES)
    msg = f"unknown size {spec!r}. Presets: {names}"
    raise ValueError(msg)
