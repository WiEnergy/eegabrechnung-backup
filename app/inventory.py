"""Zuletzt gesehene Container je Instanz (für Übersichtszeichnung und Prüfungen)."""
from __future__ import annotations

import json
from typing import Optional

from .config import DATA_DIR
from .state import now

PATH = DATA_DIR / "inventory.json"


def load() -> dict:
    try:
        return json.loads(PATH.read_text())
    except Exception:
        return {}


def save(instance: str, health: dict) -> None:
    data = load()
    data[instance] = {"at": now(), "project": health.get("project"),
                      "containers": health.get("containers", []), "others": health.get("others", [])}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(PATH)


def get(instance: str) -> Optional[dict]:
    return load().get(instance)
