"""What the two scripts remember outside the vault, where sync can't replace it.

  <state>/days/YYYY-MM-DD.json    every recording of that day, in the order it was added
  <state>/deliveries/<id>.json    a webhook delivery not yet dealt with
  <state>/deliveries/done/<id>    one that is, so that a retry isn't taken for a new one

<state> is $XDG_STATE_HOME/pebble-index (default ~/.local/state/pebble-index).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "pebble-index"


def atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp-index")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())  # a power cut must not leave an empty file behind
    os.replace(tmp, path)


class Days:
    """The recordings of each day. The vault's daily files are generated from these."""

    def __init__(self, state: Path):
        self.dir = state / "days"

    def load(self, day: str) -> list[dict]:
        path = self.dir / f"{day}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def save(self, day: str, entries: list[dict]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        atomic_write(self.dir / f"{day}.json", json.dumps(entries, ensure_ascii=False, indent=1))

    def since(self, day: str = "") -> list[str]:
        return sorted(p.stem for p in self.dir.glob("????-??-??.json") if p.stem >= day)


class Deliveries:
    """Webhook deliveries. The webhook server adds them; the watcher finishes them."""

    def __init__(self, state: Path):
        self.dir = state / "deliveries"
        self.done = self.dir / "done"

    def add(self, delivery_id: str, recorded: float, text: str, now: float | None = None) -> bool:
        """Store a delivery. False if this ID was stored before (the app retries)."""
        key = hashlib.sha256(delivery_id.encode()).hexdigest()[:32]
        self.done.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{key}.json"
        if path.exists() or (self.done / key).exists():
            return False
        received = time.time() if now is None else now
        atomic_write(path, json.dumps({"recorded": recorded, "received": received, "text": text}, ensure_ascii=False))
        return True

    def waiting(self) -> list[tuple[str, dict]]:
        found = [(p.stem, json.loads(p.read_text(encoding="utf-8"))) for p in self.dir.glob("*.json")]
        return sorted(found, key=lambda item: item[1]["recorded"])

    def finish(self, key: str) -> None:
        (self.done / key).touch()  # first, so that add() always finds one of the two
        (self.dir / f"{key}.json").unlink()
