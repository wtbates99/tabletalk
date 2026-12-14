"""Incident state per (monitor, slice): a small state machine and a compare-and-swap store.

Two tracks per slice. The breach track opens, repeats after the cooldown, escalates
after N consecutive breached windows, and recovers on an ``ok`` window. The data
track does the same for data problems, so stale data never closes or opens a
breach. Suppressed and not-evaluated windows leave the breach track unchanged.

IDs are content digests of the monitor, the slice, and the window that opened the
incident, so every worker computes the same ID with no coordination.
"""

from __future__ import annotations

import json
import sqlite3
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from tabletalk.agentic.library import Outcome
from tabletalk.schemas import content_digest

EventKind = Literal[
    "opened", "repeated", "escalated", "recovered", "data_problem", "data_recovered"
]


class IncidentState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    incident_id: str | None = None
    consecutive: int = 0
    escalated: bool = False
    last_notified: str | None = None
    data_incident_id: str | None = None
    data_last_notified: str | None = None
    last_window_end: str | None = None


class Event(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EventKind
    incident_id: str


def incident_key(monitor: str, slice_: dict[str, str]) -> str:
    return monitor + "|" + json.dumps(slice_, sort_keys=True, separators=(",", ":"))


def _id(prefix: str, monitor: str, slice_: dict[str, str], window_end: str) -> str:
    digest = content_digest({"monitor": monitor, "slice": slice_, "opened": window_end})
    return prefix + digest.removeprefix("sha256:")[:16]


def _elapsed(since: str | None, now: datetime) -> timedelta:
    return timedelta.max if since is None else now - datetime.fromisoformat(since)


def transition(
    state: IncidentState,
    outcome: Outcome,
    *,
    monitor: str,
    slice_: dict[str, str],
    window_end: datetime,
    cooldown: timedelta,
    escalate_after: int | None,
) -> tuple[IncidentState, list[Event]]:
    """Return the next state and the events this window produces."""
    stamp = window_end.isoformat()
    events: list[Event] = []
    update: dict[str, object] = {"last_window_end": stamp}

    if outcome == "data_problem":
        if state.data_incident_id is None:
            data_id = _id("dat_", monitor, slice_, stamp)
            update.update(data_incident_id=data_id, data_last_notified=stamp)
            events.append(Event(kind="data_problem", incident_id=data_id))
        elif _elapsed(state.data_last_notified, window_end) >= cooldown:
            update["data_last_notified"] = stamp
            events.append(Event(kind="data_problem", incident_id=state.data_incident_id))
    elif state.data_incident_id is not None:
        events.append(Event(kind="data_recovered", incident_id=state.data_incident_id))
        update.update(data_incident_id=None, data_last_notified=None)

    if outcome == "breach":
        if state.incident_id is None:
            incident = _id("inc_", monitor, slice_, stamp)
            update.update(incident_id=incident, consecutive=1, escalated=False, last_notified=stamp)
            events.append(Event(kind="opened", incident_id=incident))
        else:
            consecutive = state.consecutive + 1
            update["consecutive"] = consecutive
            if escalate_after and consecutive >= escalate_after and not state.escalated:
                update.update(escalated=True, last_notified=stamp)
                events.append(Event(kind="escalated", incident_id=state.incident_id))
            elif _elapsed(state.last_notified, window_end) >= cooldown:
                update["last_notified"] = stamp
                events.append(Event(kind="repeated", incident_id=state.incident_id))
    elif outcome == "ok" and state.incident_id is not None:
        events.append(Event(kind="recovered", incident_id=state.incident_id))
        update.update(incident_id=None, consecutive=0, escalated=False, last_notified=None)

    return state.model_copy(update=update), events


class ConflictError(RuntimeError):
    """Another worker changed this incident since it was read. Retry the run."""


class IncidentStore(ABC):
    """Incident states with compare-and-swap. Version 0 means 'no state yet'."""

    @abstractmethod
    def get(self, namespace: str, key: str) -> tuple[IncidentState | None, int]: ...

    @abstractmethod
    def put(self, namespace: str, key: str, state: IncidentState, expected_version: int) -> None:
        """Write ``state`` only if the stored version still equals ``expected_version``."""


class SqliteIncidentStore(IncidentStore):
    """Safe across processes on one host. Not for several hosts or network filesystems."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                "create table if not exists incidents (namespace text not null, key text not "
                "null, version integer not null, state text not null, primary key "
                "(namespace, key))"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30, isolation_level="IMMEDIATE")

    def get(self, namespace: str, key: str) -> tuple[IncidentState | None, int]:
        with self._connect() as connection:
            row = connection.execute(
                "select state, version from incidents where namespace = ? and key = ?",
                (namespace, key),
            ).fetchone()
        if row is None:
            return None, 0
        return IncidentState.model_validate_json(row[0]), int(row[1])

    def put(self, namespace: str, key: str, state: IncidentState, expected_version: int) -> None:
        payload = state.model_dump_json()
        with self._connect() as connection:
            if expected_version == 0:
                cursor = connection.execute(
                    "insert or ignore into incidents values (?, ?, 1, ?)",
                    (namespace, key, payload),
                )
            else:
                cursor = connection.execute(
                    "update incidents set state = ?, version = version + 1 "
                    "where namespace = ? and key = ? and version = ?",
                    (payload, namespace, key, expected_version),
                )
            if cursor.rowcount != 1:
                raise ConflictError(f"Incident {key} changed in another run; retry this run")
