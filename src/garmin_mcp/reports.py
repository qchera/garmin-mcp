"""The widget's stored daily reports (D11): one JSON file, at most today's and yesterday's record.

A record is `{"report": <the day's report, see REPORT_FIELDS>, "last_workout": {"name", "date"}
or None}`. `ReportStore` keeps the records in memory and mirrors them to
`<directory>/reports.json` (mode 600, temporary file + atomic replace), so they survive a restart;
without a directory they live in memory only. Records older than yesterday are neither returned
nor written again.

A missing, damaged or unwritable file never stops the server: it is logged by exception class
only (the file holds health data) and the store goes on from memory.
"""

import copy
import json
import logging
import os
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from garmin_mcp import dates

logger = logging.getLogger(__name__)

FILE_NAME = "reports.json"
# One process and one lock write it, so a fixed name is enough, and a crash cannot pile up copies.
_TEMP_NAME = f".{FILE_NAME}.part"

VERDICTS = ("hard", "moderate", "easy", None)
# Field -> the keys of its nested object, or () for a plain value.
REPORT_FIELDS: dict[str, tuple[str, ...]] = {
    "date": (),
    "generated_at": (),
    "verdict": (),
    "reasons": (),
    "readiness": ("score", "level"),
    "recovery_min": (),
    "sleep": ("total_min", "score"),
    "hrv": ("last_night", "low", "high"),
    "body_battery": (),
}

Record = dict[str, Any]


def _check(condition: bool) -> None:
    if not condition:
        raise ValueError("unexpected content")


def _check_number(value: Any) -> None:
    _check(value is None or (isinstance(value, int | float) and not isinstance(value, bool)))


def _checked(day: str, record: Any) -> Record:
    """`record` if it has exactly the stored shape; ValueError otherwise."""
    dates.parse(day)
    _check(isinstance(record, dict) and set(record) == {"report", "last_workout"})
    report, workout = record["report"], record["last_workout"]
    _check(isinstance(report, dict) and set(report) == set(REPORT_FIELDS))
    _check(report["date"] == day and report["verdict"] in VERDICTS)
    _check(isinstance(report["generated_at"], str))
    _check(datetime.fromisoformat(report["generated_at"]).tzinfo is not None)
    _check(isinstance(report["reasons"], list))
    _check(all(isinstance(reason, str) for reason in report["reasons"]))
    _check_number(report["recovery_min"])
    _check_number(report["body_battery"])
    for field, keys in REPORT_FIELDS.items():
        if not keys:
            continue
        _check(isinstance(report[field], dict) and set(report[field]) == set(keys))
        for key, value in report[field].items():
            if key == "level":
                _check(value is None or isinstance(value, str))
            else:
                _check_number(value)
    if workout is not None:
        _check(isinstance(workout, dict) and set(workout) == {"name", "date"})
        _check(isinstance(workout["name"], str))
        dates.parse(workout["date"])
    return record


class ReportStore:
    """Thread-safe records by day; see the module docstring."""

    def __init__(self, directory: Path | None) -> None:
        self._directory = directory
        self._lock = threading.Lock()
        self._records = self._load()

    def get(self, day: date) -> Record | None:
        """A copy of the record of `day`; None when there is none or `day` is too old."""
        with self._lock:
            return copy.deepcopy(self._current().get(day.isoformat()))

    def update(
        self, day: date, change: Callable[[Record | None, Record | None], Record | None]
    ) -> Record | None:
        """Replace the record of `day` with `change(its record, the previous day's record)`.

        Runs under the lock, so `change` must not use the store. None or an unchanged record
        writes nothing. Returns a copy of the record now stored.
        """
        key = day.isoformat()
        with self._lock:
            records = self._current()
            before = records.get(key)
            yesterday = records.get((day - timedelta(days=1)).isoformat())
            after = change(copy.deepcopy(before), copy.deepcopy(yesterday))
            if after is None or after == before:
                return copy.deepcopy(before)
            self._records = {**records, key: copy.deepcopy(after)}
            self._records = self._current()
            self._save()
            return copy.deepcopy(after)

    def _current(self) -> dict[str, Record]:
        today = dates.today()
        kept = {today.isoformat(), (today - timedelta(days=1)).isoformat()}
        return {day: record for day, record in self._records.items() if day in kept}

    def _load(self) -> dict[str, Record]:
        if self._directory is None:
            return {}
        try:
            raw = json.loads((self._directory / FILE_NAME).read_bytes())
            _check(isinstance(raw, dict) and isinstance(raw.get("records"), dict))
            return {day: _checked(day, record) for day, record in raw["records"].items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as error:
            logger.warning("Ignoring the stored reports: %s", type(error).__name__)
            return {}

    def _save(self) -> None:
        if self._directory is None:
            return
        temp = self._directory / _TEMP_NAME
        try:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
                with os.fdopen(os.open(temp, flags, 0o600), "w", encoding="utf-8") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    json.dump({"records": self._records}, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, self._directory / FILE_NAME)
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
        except OSError as error:
            logger.warning(
                "Could not save the reports, keeping them in memory: %s", type(error).__name__
            )
