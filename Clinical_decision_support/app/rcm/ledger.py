"""Append-only, hash-chained revenue-cycle event ledger: one chain per patient account.

Every status change and money movement on an account (sent to RCM, scrubbed, submitted, 277CA,
835 posted, underpayment found, corrected claim, appeal, write-off, patient payment) is one event.
Each event stores the hash of the previous event on the same account, so editing or deleting history
breaks the chain and ``verify()`` reports exactly where.

Storage: BILLING.RCM_EVENTS in Snowflake (migration V007); a JSON-lines file in local mode
(``RCM_LEDGER_PATH``, default data/rcm_ledger.jsonl). The hash is computed over the exact canonical
JSON text that is stored, so a VARIANT round trip can never make a valid chain look broken.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

from app.db.settings import use_snowflake

LEDGER_ENV = "RCM_LEDGER_PATH"
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "data" / "rcm_ledger.jsonl"
GENESIS = "GENESIS"
_LOCK = threading.RLock()


def ledger_path() -> Path:
    return Path(os.environ.get(LEDGER_ENV) or DEFAULT_PATH)


def _default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (set, tuple)):
        return list(value)
    if hasattr(value, "item"):  # numpy scalars
        return value.item()
    return str(value)


def canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=_default, ensure_ascii=False)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- stores
@contextmanager
def _file_lock(path: Path, timeout: float = 10.0) -> Iterator[None]:
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            handle = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30:  # stale lock left by a crashed writer
                    lock.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() > deadline:
                raise TimeoutError("The RCM ledger is busy; try again.") from None
            time.sleep(0.02)
    try:
        yield
    finally:
        os.close(handle)
        lock.unlink(missing_ok=True)


class JsonlStore:
    """Local mode: one JSON object per line, append-only."""

    def __init__(self, path: Path | None = None):
        self.path = path or ledger_path()

    @contextmanager
    def locked(self) -> Iterator[None]:
        with _file_lock(self.path):
            yield

    def all(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                stored = json.loads(line)
            except json.JSONDecodeError:
                rows.append({"_corrupt": line[:200]})
                continue
            rows.append(stored)
        return rows

    def for_account(self, account_id: str) -> list[dict[str, Any]]:
        return [row for row in self.all() if str(row.get("account_id")) == str(account_id)]

    def last(self, account_id: str) -> dict[str, Any] | None:
        rows = self.for_account(account_id)
        return max(rows, key=lambda row: int(row.get("seq") or 0)) if rows else None

    def append(self, body: dict[str, Any], text: str, digest: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**json.loads(text), "hash": digest}, ensure_ascii=False) + "\n")


class SnowflakeStore:
    """BILLING.RCM_EVENTS: one row per event; EVENT_TEXT is the exact hashed text."""

    @contextmanager
    def locked(self) -> Iterator[None]:
        yield  # single writer per account in practice; the chain still detects a lost race

    @staticmethod
    def _rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        from app.db import client

        out = []
        for row in client.query(sql, params):
            body = json.loads(row["EVENT_TEXT"])
            out.append({**body, "hash": row["HASH"]})
        return out

    def all(self) -> list[dict[str, Any]]:
        return self._rows("SELECT EVENT_TEXT, HASH FROM BILLING.RCM_EVENTS ORDER BY OCCURRED_AT, ACCOUNT_ID, SEQ")

    def for_account(self, account_id: str) -> list[dict[str, Any]]:
        return self._rows("SELECT EVENT_TEXT, HASH FROM BILLING.RCM_EVENTS WHERE ACCOUNT_ID = %s ORDER BY SEQ", (str(account_id),))

    def last(self, account_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT EVENT_TEXT, HASH FROM BILLING.RCM_EVENTS WHERE ACCOUNT_ID = %s ORDER BY SEQ DESC LIMIT 1",
                          (str(account_id),))
        return rows[0] if rows else None

    def append(self, body: dict[str, Any], text: str, digest: str) -> None:
        from app.db import client

        client.execute(
            "INSERT INTO BILLING.RCM_EVENTS (EVENT_ID, ACCOUNT_ID, SEQ, ENCOUNTER_ID, PATIENT_ID, EVENT_TYPE, FROM_STATUS, "
            "  TO_STATUS, ACTOR, OCCURRED_AT, EVENT_TEXT, EVENT_JSON, PREV_HASH, HASH) "
            "SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, TRY_TO_TIMESTAMP_TZ(%s), %s, PARSE_JSON(%s), %s, %s",
            (body["event_id"], body["account_id"], body["seq"], body.get("encounter_id") or "", body.get("patient_id") or "",
             body["type"], body.get("from_status") or "", body.get("to_status") or "", body.get("actor") or "system",
             body["at"], text, text, body["prev"], digest),
        )


def store() -> JsonlStore | SnowflakeStore:
    return SnowflakeStore() if use_snowflake() else JsonlStore()


# ---------------------------------------------------------------- API
def append(
    account: dict[str, Any],
    event_type: str,
    *,
    actor: str = "system",
    label: str = "",
    from_status: str = "",
    to_status: str = "",
    from_denial: str = "",
    to_denial: str = "",
    detail: str = "",
    payload: dict[str, Any] | None = None,
    at: datetime | None = None,
    backend: JsonlStore | SnowflakeStore | None = None,
) -> dict[str, Any]:
    """Append one event to the account's chain and return it (with its hash)."""
    account_id = str(account.get("Account_ID") or account.get("Encounter_ID") or "").strip()
    if not account_id:
        raise ValueError("A ledger event needs an account ID.")
    backend = backend or store()
    with _LOCK, backend.locked():
        last = backend.last(account_id)
        body = {
            "event_id": f"EVT-{uuid.uuid4().hex[:12].upper()}",
            "account_id": account_id,
            "seq": int(last.get("seq") or 0) + 1 if last else 1,
            "encounter_id": str(account.get("Encounter_ID") or account_id),
            "patient_id": str(account.get("Patient_ID") or ""),
            "claim_ids": [item for item in str(account.get("Claim_IDs") or "").split(";") if item],
            "type": event_type,
            "label": label or event_type,
            "from_status": from_status,
            "to_status": to_status,
            "from_denial": from_denial,
            "to_denial": to_denial,
            "actor": actor or "system",
            "at": (at or datetime.now()).isoformat(timespec="seconds"),
            "detail": detail,
            "payload": payload or {},
            "prev": (last or {}).get("hash") or GENESIS,
        }
        text = canonical(body)
        digest = _digest(text)
        backend.append(body, text, digest)
    return {**body, "hash": digest}


def events(account_id: str | None = None, backend: JsonlStore | SnowflakeStore | None = None) -> list[dict[str, Any]]:
    backend = backend or store()
    rows = backend.for_account(account_id) if account_id else backend.all()
    return sorted((row for row in rows if "_corrupt" not in row),
                  key=lambda row: (str(row.get("at") or ""), str(row.get("account_id")), int(row.get("seq") or 0)))


def verify(rows: list[dict[str, Any]] | None = None, backend: JsonlStore | SnowflakeStore | None = None) -> dict[str, Any]:
    """Recompute every hash and link. Any edit, deletion or reordering shows up as a broken link."""
    rows = rows if rows is not None else (backend or store()).all()
    broken = [{"account_id": "", "seq": 0, "reason": "Unreadable ledger line: " + row["_corrupt"][:80]}
              for row in rows if "_corrupt" in row]
    chains: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if "_corrupt" not in row:
            chains.setdefault(str(row.get("account_id")), []).append(row)
    for account_id, chain in chains.items():
        previous = GENESIS
        for expected_seq, row in enumerate(sorted(chain, key=lambda item: int(item.get("seq") or 0)), start=1):
            body = {key: value for key, value in row.items() if key != "hash"}
            if int(row.get("seq") or 0) != expected_seq:
                broken.append({"account_id": account_id, "seq": row.get("seq"), "reason": f"Event {expected_seq} is missing"})
                break
            if row.get("prev") != previous:
                broken.append({"account_id": account_id, "seq": row.get("seq"), "reason": "Link to the previous event does not match"})
                break
            if _digest(canonical(body)) != row.get("hash"):
                broken.append({"account_id": account_id, "seq": row.get("seq"), "reason": "Event content was changed after it was written"})
                break
            previous = row["hash"]
    return {"ok": not broken, "accounts": len(chains), "events": sum(len(chain) for chain in chains.values()), "broken": broken}
