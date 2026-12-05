"""Stable research/holding identities without rewriting option contracts."""
from __future__ import annotations

import re
from typing import Any


def canonical_symbol(value: Any) -> str:
    """Normalize numeric HK equity aliases only; preserve every other ticker."""
    symbol = str(value or "").strip().upper()
    match = re.fullmatch(r"([0-9]+)\.HK", symbol)
    if match:
        return (match[1].lstrip("0") or "0") + ".HK"
    return symbol
