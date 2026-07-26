# 6. Data model

SQLite, one file, five tables. Default location `./ecoloop.db`, overridable with
`SQLITE_DB_PATH`.

There is a single writer, the EnergyPlus thread, plus the MCP server thread inserting action
rows. One connection with `check_same_thread=False` behind an `RLock` is sufficient, and an ORM
would be overhead on a schema this size.

```mermaid
erDiagram
    runs ||--o{ actions : "decisions"
    runs ||--o{ timeseries : "per timestep per zone"
    runs ||--o{ anomalies : "detected"
    runs ||--o{ eplus_errors : "captured"

    runs {
        int run_id PK
        text run_type "baseline | ai | hardcoded"
        text idf_file
        text weather_file
        text started_at
        text ended_at
        text notes
    }
    actions {
        int id PK
        int run_id FK
        text timestamp "sim clock"
        text zone
        real proposed_cooling
        real proposed_heating
        real final_cooling
        real final_heating
        int was_clamped
        text clamp_note
        text reason "NOT NULL"
        real energy_delta
        real comfort_delta
        text action_source
        real applied_cooling
        real applied_heating
        text applied_note
        text applied_at
    }
    timeseries {
        int id PK
        int run_id FK
        text sim_time
        text zone
        real zone_temp_c
        real occupants
        real cooling_sp_c
        real heating_sp_c
        real outdoor_temp_c
        real facility_electricity_j
        real hvac_electricity_j
    }
    anomalies {
        int id PK
        int run_id FK
        text zone
        text detected_at
        text description
        int fallback_triggered
    }
    eplus_errors {
        int id PK
        int run_id FK
        text timestamp
        text severity
        text error_text
        text proposed_fix
        int applied
    }
```

---

## `runs`

One row per simulation. `run_type` is `baseline`, `ai` or `hardcoded`.

A savings comparison is only valid between runs whose `idf_file` and `weather_file` match. This
is enforced by the orchestration rather than by a database constraint, because the honest
comparison is "identical inputs, one writes setpoints", and that is a property of how the runs
were launched.

---

## `actions`

One row per decision per zone. This is the explainability record.

**Three setpoint pairs, and they mean different things.**

| Columns | Meaning |
|---|---|
| `proposed_*` | What the model asked for |
| `final_*` | What the decision-time clamp produced |
| `applied_*` | What EnergyPlus actually received |

`applied_*` exists because the write-time clamp runs again, later, against the live schedule and
can change the pair after the decision was logged. Without these columns the audit trail can
contradict the building. `applied_at` is the simulated time the pair took effect.

`reason` is `NOT NULL` and blank values raise at the application layer.

`action_source` distinguishes who is responsible:

| Value | Meaning |
|---|---|
| `llm` | The model decided |
| `fallback` | The degradation path decided after a failure |
| `watchdog_fallback` | Reserved for FR-5 |
| `scripted` | A scripted controller, used in tests |
| `hardcoded` | The fixed rule mode |
| `<mode>_write` | Written by the write-time path with no matching decision row |

`energy_delta` and `comfort_delta` are null until `main.py backfill` is run. Neither is knowable
at decision time.

- `energy_delta`: HVAC kWh over the hour after the action, minus the baseline's over the same
  window. Negative means the action period used less. **This is a whole-building figure
  repeated on each zone's row**, because HVAC electricity is metered at the plant and cannot be
  honestly attributed to a single zone.
- `comfort_delta`: degree-hours outside the band for that zone, minus the baseline's. This one
  is genuinely per zone. Positive means the action cost comfort.

---

## `timeseries`

One row per timestep per zone. A 7-day run at 15-minute timesteps over five zones is 3360 rows.
Inserted batched at end of run, not 3360 times inside the callback.

> **`facility_electricity_j` and `hvac_electricity_j` are building-wide values repeated on every
> zone's row.** Summing them across all rows multiplies the building by the zone count. Sum over
> a single zone. Everything in `metrics.py` and `dashboard.py` does this, and a test exists
> specifically to catch a regression: `test_facility_energy_not_multiplied_by_zone_count`.

`cooling_sp_c` and `heating_sp_c` are the *effective* thermostat setpoints, so in an AI run they
reflect our writes. In a baseline run, which never actuates, they are the schedule's own intent.
That property is what lets `replay` reconstruct the schedule column from a baseline run.

---

## `anomalies` and `eplus_errors`

Both tables are created and written by helper functions. `anomalies` is reserved for FR-5, the
sensor watchdog. `eplus_errors` captures EnergyPlus severity and text, with `proposed_fix` and
`applied` reserved for FR-6, where the model would read extracted error text and propose an
IDF-level fix.

---

## Migrations

`CREATE TABLE IF NOT EXISTS` does not add columns to a table that already exists, so a database
written by an earlier build keeps its old shape. `_migrate()` runs on connect and adds anything
missing with `ALTER TABLE`. This is why `applied_cooling` and friends exist on databases created
before those columns did.

---

## Useful queries

Run health at a glance:

```sql
SELECT r.run_id, r.run_type,
       (SELECT COUNT(*) FROM actions a WHERE a.run_id=r.run_id AND a.action_source='llm') AS llm,
       (SELECT COUNT(*) FROM actions a WHERE a.run_id=r.run_id AND a.action_source='fallback') AS fallback,
       (SELECT COUNT(DISTINCT sim_time) FROM timeseries t WHERE t.run_id=r.run_id) AS timesteps
FROM runs r ORDER BY r.run_id DESC LIMIT 10;
```

A high `fallback` count relative to `llm` means the run was largely not driven by the model.

Everything the validator had to correct:

```sql
SELECT timestamp, zone, proposed_cooling, final_cooling, clamp_note
FROM actions WHERE run_id = ? AND was_clamped = 1 ORDER BY id;
```

Energy against the baseline, from the trace rather than the deltas:

```sql
SELECT SUM(hvac_electricity_j)/3.6e6 AS hvac_kwh
FROM timeseries WHERE run_id = ? AND zone = 'SPACE1-1';
```

Note the `zone` filter. Without it the answer is five times too large.

Occupied comfort excursions:

```sql
SELECT sim_time, zone, zone_temp_c FROM timeseries
WHERE run_id = ? AND occupants > 0 AND (zone_temp_c < 21.0 OR zone_temp_c > 25.0)
ORDER BY sim_time;
```

There is no `sqlite3` CLI on a stock Windows box. Use `main.py actions` for the common case, or
`sqlite3` from Python.
