"""Write the invented seed data for this example. Re-run after changing a scenario.

All names and numbers are made up. Timestamps are stored in UTC without an offset.
Production is recorded on Tuesdays only, the weekday the scenarios use, for the
four weeks the baseline reads plus the scenario day.

Scenarios on Tuesday 2026-03-10 (America/Chicago, CDT; earlier weeks are CST):

- L1 10:00-11:00  healthy hour
- L1 14:00-17:00  output drops while the line has unplanned downtime; recovers at 17:00
- L2 13:00-16:00  planned maintenance, so the low output is expected
- L2 2026-02-24 14:00  planned maintenance in a baseline week, so that week is not used
- L2 19:00-20:00  no row at all: missing data, not a drop
- L3              a new line that produced nothing in earlier weeks: zero baseline
- after 21:00     no data loaded yet: stale
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PLANT = ZoneInfo("America/Chicago")
DAYS = ("2026-02-17", "2026-02-24", "2026-03-03", "2026-03-10")
HOURS = range(6, 21)  # local hour starts; the last window is 20:00-21:00
BASE = {"L1": 120, "L2": 100, "L3": 0}
SCENARIO_DAY = "2026-03-10"
OVERRIDES = {
    (SCENARIO_DAY, "L1", 14): 40,
    (SCENARIO_DAY, "L1", 15): 52,
    (SCENARIO_DAY, "L1", 16): 48,
    (SCENARIO_DAY, "L1", 17): 119,
    (SCENARIO_DAY, "L2", 13): 55,
    (SCENARIO_DAY, "L2", 14): 0,
    (SCENARIO_DAY, "L2", 15): 0,
    ("2026-02-24", "L2", 14): 0,
}
MISSING = {(SCENARIO_DAY, "L2", 19)}
NEW_LINE_OUTPUT = 30  # L3 on the scenario day


def utc(day: str, hour: int, minute: int = 0) -> datetime:
    local = datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}").replace(tzinfo=PLANT)
    return local.astimezone(UTC).replace(tzinfo=None)


def stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def line_output() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for week, day in enumerate(DAYS):
        for line, base in BASE.items():
            for hour in HOURS:
                if (day, line, hour) in MISSING:
                    continue
                if line == "L3":
                    units = NEW_LINE_OUTPUT if day == SCENARIO_DAY else 0
                else:
                    units = OVERRIDES.get((day, line, hour), base + (hour * 7 + week * 3) % 9 - 4)
                start = utc(day, hour)
                rows.append(
                    {
                        "line_id": line,
                        "produced_at": stamp(start + timedelta(minutes=30)),
                        "units_good": units,
                        "units_scrap": 0 if units == 0 else 2 + (hour + week) % 3,
                        "loaded_at": stamp(start + timedelta(minutes=65)),
                    }
                )
    return rows


def downtime_events() -> list[dict[str, object]]:
    events = [
        ("D-1001", "L2", "2026-03-03", (10, 0), (10, 5), "SENSOR_FAULT"),
        ("D-1002", "L1", SCENARIO_DAY, (14, 5), (14, 47), "CONVEYOR_JAM"),
        ("D-1003", "L1", SCENARIO_DAY, (15, 10), (15, 35), "CONVEYOR_JAM"),
        ("D-1004", "L1", SCENARIO_DAY, (16, 0), (16, 30), "MATERIAL_SHORTAGE"),
    ]
    return [
        {
            "event_id": event_id,
            "line_id": line,
            "started_at": stamp(utc(day, *start)),
            "ended_at": stamp(utc(day, *end)),
            "reason_code": reason,
            "downtime_minutes": (end[0] - start[0]) * 60 + end[1] - start[1],
        }
        for event_id, line, day, start, end, reason in events
    ]


def planned_downtime() -> list[dict[str, object]]:
    windows = [
        ("P-201", "L2", "2026-02-24", (14, 0), (15, 0), "PREVENTIVE_MAINTENANCE"),
        ("P-202", "L2", SCENARIO_DAY, (13, 30), (15, 30), "PREVENTIVE_MAINTENANCE"),
    ]
    return [
        {
            "plan_id": plan_id,
            "line_id": line,
            "starts_at": stamp(utc(day, *start)),
            "ends_at": stamp(utc(day, *end)),
            "activity": activity,
        }
        for plan_id, line, day, start, end, activity in windows
    ]


def write(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    seeds = Path(__file__).parent / "seeds"
    write(seeds / "raw_line_output.csv", line_output())
    write(seeds / "raw_downtime_events.csv", downtime_events())
    write(seeds / "raw_planned_downtime.csv", planned_downtime())
