#
# Copyright (C) 2026 Intel Corporation / Pinterest
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""Summarize an nsys SQLite export inside the agent process.

``nsys stats --report=cuda_gpu_kern_sum`` joins every kernel row to its name
and sorts that result to compute median and quartiles. A report with millions
of launches grows that process to several GB. The flamegraph reads only the
name and the total GPU time, so this module scans the event table once and
keeps one running total per name id.

The scan uses the stdlib ``sqlite3`` module in the agent. Nothing is installed
into the pod where ``nsys launch`` is already running, and that process is not
restarted. ``nsys export`` is a separate invocation, through the same nsenter
attachment the agent uses for ``nsys start``.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# Event tables store a StringIds id, not the display name.
KERNEL_TABLE = "CUPTI_ACTIVITY_KIND_KERNEL"
KERNEL_NAME_ID_COLUMN = "demangledName"
RUNTIME_TABLE = "CUPTI_ACTIVITY_KIND_RUNTIME"
RUNTIME_NAME_ID_COLUMN = "nameId"
STRING_TABLE = "StringIds"
STRING_ID_COLUMN = "id"
STRING_VALUE_COLUMN = "value"
START_COLUMN = "start"
END_COLUMN = "end"
# Rows that carry a callchain id are omitted by cuda_api_sum. Kernel rows have
# no such column.
RUNTIME_SKIP_COLUMN = "callchainId"

# Tables passed to ``nsys export --tables``. StringIds is required because the
# event tables do not contain the name text.
KERNEL_EXPORT_TABLES: Tuple[str, ...] = (KERNEL_TABLE, STRING_TABLE)
RUNTIME_EXPORT_TABLES: Tuple[str, ...] = (RUNTIME_TABLE, STRING_TABLE)

CSV_TOTAL_COLUMN = "Total Time (ns)"
CSV_COUNT_COLUMN = "Instances"
CSV_NAME_COLUMN = "Name"

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"refusing SQL identifier {name!r}")
    return name


def _columns(con: sqlite3.Connection, table: str) -> set:
    rows = con.execute(f"PRAGMA table_info({_ident(table)})").fetchall()
    return {row[1] for row in rows}


def summarize_event_csv(
    sqlite_path: Path,
    event_table: str,
    name_id_column: str,
    *,
    string_table: str = STRING_TABLE,
    string_id_column: str = STRING_ID_COLUMN,
    string_value_column: str = STRING_VALUE_COLUMN,
    start_column: str = START_COLUMN,
    end_column: str = END_COLUMN,
    skip_when_set_column: Optional[str] = None,
) -> Optional[str]:
    """Return a CSV of total duration, count, and name, or None when the table is absent.

    Names that share a display string are merged, matching ``GROUP BY`` on the
    string rather than on the id.
    """
    try:
        con = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        logger.warning("nsys sqlite %s could not be opened: %s", sqlite_path, exc)
        return None
    try:
        con.execute("PRAGMA query_only=ON")
        try:
            columns = _columns(con, event_table)
        except sqlite3.Error as exc:
            logger.warning("nsys sqlite %s has no readable %s: %s", sqlite_path, event_table, exc)
            return None
        if not columns:
            logger.info("nsys sqlite %s has no %s table", sqlite_path, event_table)
            return None
        required = {name_id_column, start_column, end_column}
        missing = required - columns
        if missing:
            logger.warning("nsys table %s is missing columns %s", event_table, sorted(missing))
            return None

        where = ""
        if skip_when_set_column and skip_when_set_column in columns:
            where = f" WHERE {_ident(skip_when_set_column)} IS NULL"
        query = (
            f"SELECT {_ident(name_id_column)}, {_ident(end_column)} - {_ident(start_column)} "
            f"FROM {_ident(event_table)}{where}"
        )
        totals: Dict[int, List[int]] = {}
        try:
            for name_id, duration in con.execute(query):
                if name_id is None or duration is None:
                    continue
                slot = totals.get(name_id)
                if slot is None:
                    totals[name_id] = [int(duration), 1]
                else:
                    slot[0] += int(duration)
                    slot[1] += 1
            names = dict(con.execute(
                f"SELECT {_ident(string_id_column)}, {_ident(string_value_column)} FROM {_ident(string_table)}"
            ))
        except sqlite3.Error as exc:
            logger.warning("nsys summary of %s failed: %s", event_table, exc)
            return None
    finally:
        con.close()

    if not totals:
        logger.info("nsys table %s produced no rows", event_table)
        return None

    merged: Dict[str, List[int]] = {}
    for name_id, (total, count) in totals.items():
        name = str(names.get(name_id, "") or "")
        slot = merged.get(name)
        if slot is None:
            merged[name] = [total, count]
        else:
            slot[0] += total
            slot[1] += count

    rows = sorted(
        ((total, count, name) for name, (total, count) in merged.items() if name),
        reverse=True,
    )
    if not rows:
        return None
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([CSV_TOTAL_COLUMN, CSV_COUNT_COLUMN, CSV_NAME_COLUMN])
    writer.writerows(rows)
    return buf.getvalue()


def export_tables_arg(tables: Sequence[str]) -> str:
    """Comma-separated ``--tables`` value. nsys rejects spaces in the list."""
    return ",".join(_ident(table) for table in tables)
