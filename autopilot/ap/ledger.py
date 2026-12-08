"""Журнал .autopilot/ledger.jsonl: сессии, ревью, отказы, парковки, CI. Только дописывается."""
from __future__ import annotations

import datetime
import json
import threading
from pathlib import Path

_lock = threading.Lock()


class Ledger:
    def __init__(self, state: Path):
        self.path = state / "ledger.jsonl"

    def add(self, kind: str, **data) -> dict:
        rec = {"ts": datetime.datetime.now().isoformat(timespec="seconds"), "kind": kind, **data}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def all(self, kind: str | None = None, **match) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if kind and rec.get("kind") != kind:
                continue
            if all(rec.get(k) == v for k, v in match.items()):
                out.append(rec)
        return out

    def last(self, kind: str, **match) -> dict | None:
        recs = self.all(kind, **match)
        return recs[-1] if recs else None

    def count(self) -> int:
        return len(self.path.read_text(encoding="utf-8").splitlines()) if self.path.exists() else 0

    # --- производные ---------------------------------------------------------------------------
    def parked(self, plan: str) -> set[str]:
        """Задачи плана в парковке (park без последующего unpark)."""
        out: set[str] = set()
        for rec in self.all(plan=plan):
            if rec["kind"] == "park":
                out.add(rec["task"])
            elif rec["kind"] == "unpark":
                out.discard(rec["task"])
        return out

    def rejects(self, plan: str) -> list[dict]:
        return self.all("reject", plan=plan)

    def ci(self, sha: str) -> dict | None:
        return self.last("ci", sha=sha)

    def cost(self) -> float:
        return sum(float(r.get("cost") or 0) for r in self.all("session"))
