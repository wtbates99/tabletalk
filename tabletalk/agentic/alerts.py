"""Alert messages (``tabletalk.alert/v1``) and publishers.

A message ID is a digest of the incident, the event, and the window, so publishing
the same run twice is a no-op: the local publisher keeps the first file, and a
broker with duplicate detection drops the second copy.
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tabletalk.agentic.incidents import EventKind
from tabletalk.agentic.library import Numbers, Outcome
from tabletalk.schemas import content_digest


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Cause(_Frozen):
    cause: str
    confidence: Literal["low", "medium", "high"]
    evidence: list[dict[str, Any]]


class Investigation(_Frozen):
    """What the agent concluded. 'Cause unknown' is a valid conclusion."""

    status: Literal["ok", "failed", "skipped"]
    summary: str
    cause_known: bool = False
    likely_causes: list[Cause] = []
    dropped_causes: list[str] = []
    unknowns: list[str] = []
    next_step: str = ""
    error: str | None = None


class MonitorRef(_Frozen):
    name: str
    digest: str
    library: str


class WindowRef(_Frozen):
    start: str
    end: str
    timezone: str


class AlertMessage(_Frozen):
    schema_version: Literal["tabletalk.alert/v1"] = "tabletalk.alert/v1"
    message_id: str
    incident_id: str
    event: EventKind
    monitor: MonitorRef
    window: WindowRef
    slice: dict[str, str]
    severity: str
    route: str
    owner: str
    outcome: Outcome
    reason: str
    detail: str
    numbers: Numbers
    investigation: Investigation | None = None
    run_id: str
    shadow: bool


def message_id(incident_id: str, event: str, window_end: str) -> str:
    digest = content_digest({"incident": incident_id, "event": event, "window_end": window_end})
    return "msg_" + digest.removeprefix("sha256:")[:16]


class PublishResult(_Frozen):
    message_id: str
    status: Literal["sent", "duplicate"]
    location: str


class Publisher(ABC):
    @abstractmethod
    def publish(self, message: AlertMessage) -> PublishResult:
        """Deliver once per message ID; a repeat returns status ``duplicate``."""


class LocalPublisher(Publisher):
    """One JSON file per message under ``<directory>/<route>/``; optional echo to stdout.

    Locations are reported relative to ``root`` when given, so receipts carry no
    machine-specific paths.
    """

    def __init__(self, directory: Path, *, root: Path | None = None, echo: bool = False) -> None:
        self.directory = directory
        self.root = root
        self.echo = echo

    def _location(self, path: Path) -> str:
        if self.root is not None and path.is_relative_to(self.root):
            return path.relative_to(self.root).as_posix()
        return str(path)

    def publish(self, message: AlertMessage) -> PublishResult:
        route = "".join(c if c.isalnum() or c in "-_." else "_" for c in message.route)
        folder = self.directory / route
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{message.message_id}.json"
        body = message.model_dump_json(indent=2) + "\n"
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            return PublishResult(
                message_id=message.message_id, status="duplicate", location=self._location(path)
            )
        with os.fdopen(descriptor, "w") as handle:
            handle.write(body)
        if self.echo:
            print(json.dumps(json.loads(body)))
        return PublishResult(
            message_id=message.message_id, status="sent", location=self._location(path)
        )
