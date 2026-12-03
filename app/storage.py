"""JSON-backed deduplication storage to prevent duplicate pushes on the same day."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


class SentHistoryStore:
    """Stores sent reminder keys with timestamps and prunes old entries."""

    def __init__(self, path: Path, retention_days: int = 90) -> None:
        self.path = path
        self.retention_days = retention_days
        self._records: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._records = {str(k): str(v) for k, v in raw.items()}
            except (OSError, json.JSONDecodeError):
                self._records = {}

    def has_sent(self, dedupe_key: str) -> bool:
        return dedupe_key in self._records

    def mark_sent(self, dedupe_keys: list[str], now: datetime | None = None) -> None:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        for key in dedupe_keys:
            self._records[key] = ts
        self._prune(now or datetime.now(timezone.utc))
        self.save()

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(days=self.retention_days)
        kept: dict[str, str] = {}
        for key, ts_str in self._records.items():
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    kept[key] = ts_str
            except ValueError:
                continue
        self._records = kept

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._records, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
