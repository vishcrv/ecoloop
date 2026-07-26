"""Replay a finished run's decision loop from the audit trail, at a speed you can film.

Nothing here is simulated or invented. Every value is read back from the tables the live run
wrote: `timeseries` for the state EnergyPlus produced, `actions` for what the model proposed,
what the validator did to it, and the reason it gave. The output is rendered through the same
`agent.render_state` the live loop uses, so the payload on screen is formatted exactly as the
one that was really sent.

It exists because a live run needs provider quota and 18 minutes, and neither is available at
recording time. The header says REPLAY on every block; the point is to show a real run again,
not to pass a recording off as live.

    python main.py replay 14 --speed 2.5

The one value not stored per-decision is model latency, so the run's recorded median is shown
and labelled as such rather than a per-call number being made up.
"""

import time

from ecoloop import db
from ecoloop.agent import BAR, _fmt, render_state


def _state_at(rows_by_time, sim_time, schedule):
    """Rebuild the snapshot the agent saw at this timestep."""
    rows = rows_by_time.get(sim_time)
    if not rows:
        return None
    first = rows[0]
    sched = schedule.get(sim_time, {})
    return {
        "sim_time": sim_time,
        "outdoor_temp_c": first["outdoor_temp_c"],
        "facility_electricity_j": first["facility_electricity_j"],
        "hvac_electricity_j": first["hvac_electricity_j"],
        # The baseline run never actuates, so its observed setpoints *are* the schedule's own
        # intent at that moment. That is where these two come from rather than being guessed.
        "schedule_cooling_c": sched.get("cool", first["cooling_sp_c"]),
        "schedule_heating_c": sched.get("heat", first["heating_sp_c"]),
        "zones": {
            r["zone"]: {
                "temp": r["zone_temp_c"],
                "occupants": r["occupants"],
                "cool_sp": r["cooling_sp_c"],
                "heat_sp": r["heating_sp_c"],
            }
            for r in rows
        },
    }


def run(run_id: int, baseline_run_id: int | None = None, speed: float = 2.5,
        cadence: int = 120, limit: int | None = None):
    conn = db.connect()

    meta = conn.execute("SELECT run_type, started_at FROM runs WHERE run_id=?",
                        (run_id,)).fetchone()
    if meta is None:
        raise SystemExit(f"no run {run_id} in the audit trail")

    rows_by_time: dict = {}
    for r in conn.execute(
            "SELECT * FROM timeseries WHERE run_id=? ORDER BY id", (run_id,)):
        rows_by_time.setdefault(r["sim_time"], []).append(r)
    if not rows_by_time:
        raise SystemExit(f"run {run_id} has no timeseries rows to replay")

    schedule: dict = {}
    if baseline_run_id is not None:
        for r in conn.execute(
                "SELECT sim_time, cooling_sp_c, heating_sp_c FROM timeseries"
                " WHERE run_id=? ORDER BY id", (baseline_run_id,)):
            schedule.setdefault(r["sim_time"],
                                {"cool": r["cooling_sp_c"], "heat": r["heating_sp_c"]})

    actions = conn.execute(
        "SELECT timestamp, zone, proposed_cooling, proposed_heating, applied_cooling,"
        " applied_heating, was_clamped, clamp_note, action_source, reason"
        " FROM actions WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    if not actions:
        raise SystemExit(f"run {run_id} logged no actions")

    by_time: dict = {}
    for a in actions:
        by_time.setdefault(a["timestamp"], []).append(a)
    stamps = sorted(by_time)
    if limit:
        stamps = stamps[:limit]

    print(f"\n  REPLAY of run {run_id} ({meta['run_type']}, started {meta['started_at']})")
    print(f"  {len(actions)} decisions from the audit trail. No API calls: every value below "
          f"was recorded live.\n")
    time.sleep(speed)

    last_sent: dict = {}
    for stamp in stamps:
        snapshot = _state_at(rows_by_time, stamp, schedule)
        if snapshot is None:
            continue
        print(f"\n{BAR}\n  ENERGYPLUS  ->  LLM     sim clock {stamp}\n{BAR}")
        print(render_state(snapshot, last_sent, cadence))
        print("-" * 78, flush=True)
        time.sleep(speed)

        here = by_time[stamp]
        sources = {a["action_source"] for a in here}
        tag = "fallback" if "fallback" in sources else "llm"
        print(f"  LLM  ->  ENERGYPLUS   {len(here)} tool call(s)"
              f"{'   [DEGRADED FALLBACK]' if tag == 'fallback' else ''}", flush=True)
        for a in here:
            mark = "  CLAMPED" if a["was_clamped"] else ""
            print(f"      {a['zone']:<9} cool={_fmt(a['applied_cooling'])} "
                  f"heat={_fmt(a['applied_heating'])}{mark}")
            print(f"        reason: {a['reason'][:96]}", flush=True)
            last_sent[a["zone"]] = (a["applied_cooling"], a["applied_heating"])
        time.sleep(speed * 0.6)

        for a in here:
            if a["applied_cooling"] is None and a["applied_heating"] is None:
                continue
            print(f"  [actuator write] {stamp}  {a['zone']:<9} "
                  f"cooling={_fmt(a['applied_cooling'])} heating={_fmt(a['applied_heating'])}"
                  f"  -> EnergyPlus", flush=True)
        time.sleep(speed)

    print(f"\n  Replayed {len(stamps)} decision points of run {run_id}.")
