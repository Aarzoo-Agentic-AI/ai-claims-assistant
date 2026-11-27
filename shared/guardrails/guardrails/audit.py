"""POC append-only JSONL audit log. Records never contain PII values.

Fail closed: if a record can't be written, the caller must not return PII or
change data. Used by every service. Step 2.7 adds the hash chain (tamper
evidence) and the audit read API.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class AuditError(Exception):
    pass


class AuditLog:
    def __init__(self, path: str | Path, service: str) -> None:
        self.path = Path(path)
        self.service = service
        self._lock = threading.Lock()

    def record(self, event: str, **fields: Any) -> None:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "service": self.service, "event": event, **fields}
        line = json.dumps(entry, sort_keys=True, default=str) + "\n"
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
        except OSError as exc:
            raise AuditError(f"audit write failed: {type(exc).__name__}") from exc

    def vault_hook(self, event: Any) -> None:
        """TokenVault on_detokenize hook: one record per decrypted value (token, never value)."""
        self.record("detokenize", **(asdict(event) if is_dataclass(event) else dict(event)))
