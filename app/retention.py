"""Aufbewahrung nach dem Großvater-Vater-Sohn-Prinzip.

Sicherungen sind Verzeichnisse mit Namen ``YYYY-MM-DDTHHMMSSZ``. Behalten werden
die neueste Sicherung je Tag/Woche/Monat/Jahr für die jeweils konfigurierte
Anzahl an Perioden, plus immer die ``keep_last`` neuesten.
"""
from __future__ import annotations

import re
from datetime import datetime

from .config import Retention

NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{6}Z$")
FMT = "%Y-%m-%dT%H%M%SZ"


def parse(name: str) -> datetime | None:
    if not NAME_RE.match(name):
        return None
    return datetime.strptime(name, FMT)


def select_keep(names: list[str], r: Retention) -> set[str]:
    dated = sorted(((parse(n), n) for n in names if parse(n)), reverse=True)
    keep: set[str] = {n for _, n in dated[: max(r.keep_last, 0)]}
    buckets = [
        (r.daily, lambda d: d.strftime("%Y-%m-%d")),
        (r.weekly, lambda d: "%d-W%02d" % d.isocalendar()[:2]),
        (r.monthly, lambda d: d.strftime("%Y-%m")),
        (r.yearly, lambda d: d.strftime("%Y")),
    ]
    for count, key in buckets:
        seen: list[str] = []
        for d, n in dated:  # neueste zuerst -> erste je Periode ist die neueste
            k = key(d)
            if k in seen:
                continue
            if len(seen) >= count:
                break
            seen.append(k)
            keep.add(n)
    return keep


def select_delete(names: list[str], r: Retention) -> list[str]:
    keep = select_keep(names, r)
    # nur Verzeichnisse mit gültigem Zeitstempel werden je gelöscht
    return sorted(n for n in names if parse(n) and n not in keep)
