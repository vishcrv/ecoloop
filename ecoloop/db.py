"""FR-3 — SQLite audit trail. Schema follows spec.md.

Single writer (the E+ thread) plus the MCP server thread inserting action rows, so one
connection with check_same_thread=False and a lock is sufficient and an ORM would be overhead.

`reason` is NOT NULL on purpose: an action the LLM cannot justify in one line is an action that
does not get written. The explainability requirement is enforced by the schema, not by hoping
the prompt is obeyed.
"""

import os
import sqlite3
import threading
from datetime import datetime, timezone

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type     TEXT NOT NULL,           -- baseline | ai | hardcoded
    idf_file     TEXT NOT NULL,
    weather_file TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    ended_at     TEXT,
    notes        TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER NOT NULL REFERENCES runs(run_id),
    timestamp         TEXT NOT NULL,      -- sim clock, not wall clock
    zone              TEXT NOT NULL,
    proposed_cooling  REAL,
    proposed_heating  REAL,
    final_cooling     REAL,
    final_heating     REAL,
    was_clamped       INTEGER NOT NULL DEFAULT 0,
    clamp_note        TEXT,
    reason            TEXT NOT NULL,
    energy_delta      REAL,
    comfort_delta     REAL,
    action_source     TEXT NOT NULL,      -- llm | fallback | watchdog_fallback | scripted
    -- What EnergyPlus actually received. The decision-time clamp above records intent; the
    -- write-time clamp runs again against the live schedule and can change the pair before it
    -- reaches the plant, so without these columns the log can contradict the building.
    applied_cooling   REAL,
    applied_heating   REAL,
    applied_note      TEXT,
    applied_at        TEXT                -- sim clock at which this pair took effect
);

CREATE TABLE IF NOT EXISTS timeseries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES runs(run_id),
    sim_time      TEXT NOT NULL,
    zone          TEXT NOT NULL,
    zone_temp_c   REAL NOT NULL,
    occupants     REAL,
    cooling_sp_c  REAL,
    heating_sp_c  REAL,
    outdoor_temp_c REAL,
    facility_electricity_j REAL,
    hvac_electricity_j     REAL
);

CREATE TABLE IF NOT EXISTS anomalies (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             INTEGER NOT NULL REFERENCES runs(run_id),
    zone               TEXT NOT NULL,
    detected_at        TEXT NOT NULL,
    description        TEXT NOT NULL,
    fallback_triggered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS eplus_errors (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER REFERENCES runs(run_id),
    timestamp    TEXT NOT NULL,
    severity     TEXT,
    error_text   TEXT NOT NULL,
    proposed_fix TEXT,
    applied      INTEGER NOT NULL DEFAULT 0
);

-- The dashboard's two hot queries. Cheap to add now, and the timeseries table is the one
-- that actually grows (672 timesteps x 5 zones per run).
CREATE INDEX IF NOT EXISTS idx_timeseries_run ON timeseries(run_id, sim_time);
CREATE INDEX IF NOT EXISTS idx_actions_run ON actions(run_id, timestamp);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            path = path or os.environ.get("SQLITE_DB_PATH", "./ecoloop.db")
            _conn = sqlite3.connect(path, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.executescript(SCHEMA)
            _migrate(_conn)
            _conn.commit()
        return _conn


def _migrate(conn: sqlite3.Connection):
    """CREATE TABLE IF NOT EXISTS does not add columns to a table that already exists, so a
    database written by an earlier build keeps its old shape. Add what is missing."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(actions)")}
    for column, decl in (
        ("applied_cooling", "REAL"),
        ("applied_heating", "REAL"),
        ("applied_note", "TEXT"),
        ("applied_at", "TEXT"),
    ):
        if column not in have:
            conn.execute(f"ALTER TABLE actions ADD COLUMN {column} {decl}")


def close():
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def start_run(run_type: str, idf_file: str, weather_file: str, notes: str | None = None) -> int:
    with _lock:
        cur = connect().execute(
            "INSERT INTO runs (run_type, idf_file, weather_file, started_at, notes)"
            " VALUES (?,?,?,?,?)",
            (run_type, idf_file, weather_file, _now(), notes),
        )
        connect().commit()
        return cur.lastrowid


def end_run(run_id: int):
    with _lock:
        connect().execute("UPDATE runs SET ended_at=? WHERE run_id=?", (_now(), run_id))
        connect().commit()


def log_action(
    run_id: int,
    timestamp: str,
    zone: str,
    reason: str,
    action_source: str,
    proposed_cooling=None,
    proposed_heating=None,
    final_cooling=None,
    final_heating=None,
    was_clamped: bool = False,
    clamp_note: str | None = None,
) -> int:
    if not reason or not reason.strip():
        raise ValueError("reason is required (FR-3): an unexplained action is not logged")
    with _lock:
        cur = connect().execute(
            "INSERT INTO actions (run_id, timestamp, zone, proposed_cooling, proposed_heating,"
            " final_cooling, final_heating, was_clamped, clamp_note, reason, action_source)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, timestamp, zone, proposed_cooling, proposed_heating, final_cooling,
             final_heating, int(was_clamped), clamp_note, reason.strip(), action_source),
        )
        connect().commit()
        return cur.lastrowid


def record_applied(run_id, sim_time, zone, cooling, heating, note, source="write_time_clamp"):
    """Record the pair EnergyPlus actually received.

    Attaches to the most recent decision for this zone that has not yet been marked applied,
    so one row still represents one decision and the dashboard table keeps its shape. When a
    change originates from the write-time guard rather than from a decision, there is no such
    row, so a standalone row is inserted instead with its own reason.
    """
    with _lock:
        conn = connect()
        row = conn.execute(
            "SELECT id FROM actions WHERE run_id=? AND zone=? AND applied_at IS NULL"
            " ORDER BY id DESC LIMIT 1",
            (run_id, zone),
        ).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE actions SET applied_cooling=?, applied_heating=?, applied_note=?,"
                " applied_at=? WHERE id=?",
                (cooling, heating, note, sim_time, row["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO actions (run_id, timestamp, zone, final_cooling, final_heating,"
                " was_clamped, clamp_note, reason, action_source, applied_cooling,"
                " applied_heating, applied_note, applied_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, sim_time, zone, cooling, heating, 1, note,
                 f"safety guard changed the setpoint pair: {note}", source,
                 cooling, heating, note, sim_time),
            )
        conn.commit()


def log_timeseries(run_id: int, rows: list[dict]):
    """Batched: called once at end of run rather than 3360 times mid-callback."""
    with _lock:
        connect().executemany(
            "INSERT INTO timeseries (run_id, sim_time, zone, zone_temp_c, occupants,"
            " cooling_sp_c, heating_sp_c, outdoor_temp_c, facility_electricity_j,"
            " hvac_electricity_j) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (run_id, r["sim_time"], r["zone"], r["zone_temp_c"], r["occupants"],
                 r["cooling_setpoint_c"], r["heating_setpoint_c"], r["outdoor_temp_c"],
                 r["facility_electricity_j"], r["hvac_electricity_j"])
                for r in rows
            ],
        )
        connect().commit()


def log_anomaly(run_id: int, zone: str, detected_at: str, description: str, fallback: bool):
    with _lock:
        connect().execute(
            "INSERT INTO anomalies (run_id, zone, detected_at, description, fallback_triggered)"
            " VALUES (?,?,?,?,?)",
            (run_id, zone, detected_at, description, int(fallback)),
        )
        connect().commit()


def log_eplus_error(run_id, severity: str, error_text: str, proposed_fix=None, applied=False):
    with _lock:
        connect().execute(
            "INSERT INTO eplus_errors (run_id, timestamp, severity, error_text, proposed_fix,"
            " applied) VALUES (?,?,?,?,?,?)",
            (run_id, _now(), severity, error_text, proposed_fix, int(applied)),
        )
        connect().commit()
