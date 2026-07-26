"""Live EnergyPlus EMS loop.

Phase 0 proved the bridge (1 sensor -> 1 hardcoded setpoint, timed).
Phase 1 generalises it to all five zones and adds the `baseline` mode that the whole savings
claim rests on: identical IDF, identical weather, identical schedules, the *only* difference
being that baseline never writes an actuator.

Modes:
  baseline  — read and log, never actuate. EnergyPlus's native schedules run the building.
  hardcoded — Phase 0's dumb control law. Kept as a smoke test of the write path.
  ai        — Phase 3. Setpoints come from `decide`, refreshed on a supervisory cadence.
"""

import csv
import os
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from ecoloop import safety
from ecoloop import state as shared_state
from ecoloop.config import (COOL_MAX_C, COOL_MIN_C, SCHEDULE_COOL, SCHEDULE_HEAT, VERBOSE,
                            ZONES)

# Facility electricity, summed from its three constituent meters rather than read from
# Electricity:Facility directly. Two reasons, both found the hard way in Phase 0:
#   1. EnergyPlus 26.1.0 returns -1 for Electricity:Facility while all 117 other meters
#      resolve — meter handles are 0-based list indices and Facility is index 0, colliding
#      with the API's not-found sentinel.
#   2. Reading the equivalent *variable* at the zone timestep undercounts by ~50%, because
#      it reports per HVAC sub-timestep. Meters accumulate over the zone timestep; variables
#      do not. eplusout.mtd confirms Facility == Building + HVAC + Plant for this IDF.
POWER_METERS = ("Electricity:Building", "Electricity:HVAC", "Electricity:Plant")

ZONE_VARS = {
    "temp": "Zone Mean Air Temperature",
    "occupants": "Zone People Occupant Count",
    "cool_sp": "Zone Thermostat Cooling Setpoint Temperature",
    "heat_sp": "Zone Thermostat Heating Setpoint Temperature",
}

# SCHEDULE_COOL / SCHEDULE_HEAT name the thermostat schedules the building would follow with no
# controller attached. They are read through the `Schedule Value` variable rather than the zone
# thermostat variables, because those report the *effective* setpoint and so reflect our own
# actuator writes. Clamping against a value we produced last timestep makes the guard oscillate;
# the schedule's intent is stable and is the honest definition of what the baseline would do.
# Fixed reference point for cadence bucketing. Any constant would do; what matters is that it
# is not the local-time epoch, so the result does not move with the host's UTC offset.
_EPOCH = datetime(1970, 1, 1)


def load_api(eplus_path: str):
    """pyenergyplus ships with the EnergyPlus binary, not PyPI — put it on sys.path."""
    if eplus_path not in sys.path:
        sys.path.insert(0, eplus_path)
    from pyenergyplus.api import EnergyPlusAPI

    return EnergyPlusAPI()


class ControlLoop:
    """One callback per zone timestep: read every zone, optionally write setpoints, log."""

    def __init__(self, api, mode: str, out_dir: Path, decide=None, zones=ZONES,
                 cadence_minutes: int = 60):
        self.api = api
        self.ex = api.exchange
        self.mode = mode
        self.out_dir = out_dir
        self.zones = zones
        # decide(snapshot) stages setpoints via the MCP tools; only called in `ai` mode, and
        # only on the supervisory cadence.
        self.decide = decide
        self.cadence_minutes = cadence_minutes

        self.handles = None
        self.actuator_route = None
        self.timings: list[float] = []
        self.rows: list[dict] = []
        self.errors = 0
        self._last_bucket = None
        self.decisions = 0
        self.decision_failures = 0
        self.decision_seconds = 0.0
        self.clamp_events = 0
        self.overrides = 0
        self.releases = 0
        self.ticks = 0
        self.failure_reason = None
        self._last_applied: dict = {}

    def request_variables(self, state):
        """Must run before run_energyplus: variables not in the IDF's Output:Variable list
        are not computed at all unless explicitly requested."""
        for zone in self.zones:
            for var in ZONE_VARS.values():
                self.ex.request_variable(state, var, zone)
        self.ex.request_variable(state, "Site Outdoor Air Drybulb Temperature", "Environment")
        for sched in (SCHEDULE_COOL, SCHEDULE_HEAT):
            self.ex.request_variable(state, "Schedule Value", sched)

    def _resolve(self, state) -> bool:
        """Resolve handles once, after the data is ready. -1 means 'not found'.

        Actuation goes through `Zone Temperature Control`, which is keyed per zone. The
        `Schedule:Compact` route would move all five zones together, since they share one
        Clg-SetP-Sch — proven in Phase 0, which is why it isn't used here.
        """
        ex = self.ex
        h = {
            "oat": ex.get_variable_handle(
                state, "Site Outdoor Air Drybulb Temperature", "Environment"
            ),
            "sched_cool": ex.get_variable_handle(state, "Schedule Value", SCHEDULE_COOL),
            "sched_heat": ex.get_variable_handle(state, "Schedule Value", SCHEDULE_HEAT),
            **{f"meter:{m}": ex.get_meter_handle(state, m) for m in POWER_METERS},
        }
        for zone in self.zones:
            for key, var in ZONE_VARS.items():
                h[f"{zone}/{key}"] = ex.get_variable_handle(state, var, zone)
            h[f"{zone}/act_cool"] = ex.get_actuator_handle(
                state, "Zone Temperature Control", "Cooling Setpoint", zone
            )
            h[f"{zone}/act_heat"] = ex.get_actuator_handle(
                state, "Zone Temperature Control", "Heating Setpoint", zone
            )

        missing = [k for k, v in h.items() if v == -1]
        if missing:
            if ex.api_data_fully_ready(state):
                # Data is ready and they still don't resolve, so the names are wrong rather
                # than early. Retrying a wrong name 672 times produces noise, not resilience,
                # and used to leave the run reporting exit code 0 with an empty trace.
                self.failure_reason = (
                    f"handles never resolved (check IDF zone/schedule names): {missing}"
                )
                print(f"[fatal] {self.failure_reason}", flush=True)
                self.api.runtime.issue_severe(state, f"Eco-Loop: {self.failure_reason}")
                self.api.runtime.stop_simulation(state)
            return False
        self.handles = h
        self.actuator_route = "per_zone"
        print(f"[handles] resolved {len(h)} handles for {len(self.zones)} zones", flush=True)
        return True

    def _stamp_dt(self, state) -> datetime:
        """Sim clock for the *end* of the current zone timestep, as a real datetime.

        Two traps, both hit in practice:
          - `ex.minutes()` reports the HVAC system sub-timestep, which varies with convergence
            and yields nonsense like 09:65. The zone timestep index is stable, so minutes are
            derived from it instead.
          - the final timestep of a day is hour 24, and EnergyPlus still reports the *old* date
            for it. Formatting `hour % 24` by hand therefore labels midnight-of-the-next-day as
            00:00 of the day that just ended — which puts the row out of order and, at hourly
            cadence, looks like a fresh decision window. Letting timedelta carry the rollover
            fixes the label and the cadence in one place.
        """
        ex = self.ex
        per_hour = ex.num_time_steps_in_hour(state)
        minutes = int(round(ex.zone_time_step_number(state) * 60 / per_hour))
        year = int(ex.year(state)) or 2013
        base = datetime(year, int(ex.month(state)), int(ex.day_of_month(state)))
        return base + timedelta(hours=int(ex.hour(state)), minutes=minutes)

    def _stamp(self, state) -> str:
        return self._stamp_dt(state).strftime("%m-%d %H:%M")

    def _control(self, state, snapshot: dict, dt=None) -> dict:
        """Return {zone: (cool_sp, heat_sp)} to write, or {} to leave the schedules alone."""
        if self.mode == "baseline":
            return {}  # the entire difference between the two runs lives on this line
        if self.mode == "hardcoded":
            # Phase 0's bang-bang law, expressed inside the setpoint envelope. The original
            # used 26.0, above the 25.0 ceiling, so every proposal was silently clamped and
            # the mode no longer ran the law its docstring described.
            return {
                z: (COOL_MIN_C if snapshot["zones"][z]["temp"] > 24.0 else COOL_MAX_C, None)
                for z in self.zones
            }
        if self.mode == "ai":
            # Publish state, let the agent decide on its cadence, then read back what it
            # staged. The lock is never held across the agent call — see state.py.
            shared_state.update_snapshot(snapshot)
            if self.decide is not None and self._due(dt):
                self.decisions += 1
                t0 = time.perf_counter()
                try:
                    self.decide(snapshot)
                except Exception as exc:  # noqa: BLE001
                    # A failing agent must never stop the simulation (NFR robustness). The
                    # previously staged setpoints stay in force; Phase 3 adds the explicit
                    # safe-default fallback and consecutive-failure counting.
                    self.decision_failures += 1
                    if self.decision_failures <= 5:
                        print(f"[agent error] {type(exc).__name__}: {exc}", flush=True)
                self.decision_seconds += time.perf_counter() - t0
            pending = shared_state.get_pending()
            return {z: (v["cooling"], v["heating"]) for z, v in pending.items()}
        return {}

    def _due(self, dt: datetime) -> bool:
        """Supervisory cadence: the LLM re-decides every N simulated minutes, not every
        timestep. Phase 0 measured why — the sim is free, so LLM latency is the whole budget.

        Bucketed on elapsed simulated time from a fixed epoch. Two things this must not do:
        double-fire at a day boundary, and depend on where the machine is. `dt.timestamp()`
        does the latter, because a naive datetime is interpreted as local time — on a host at
        UTC+05:30 the hourly buckets broke at :30 past the hour, so decisions landed half an
        hour late and a policy written for 04:00-06:00 actually ran 04:30-06:30. The sim clock
        is a simulated wall clock with no real timezone, so it must never be routed through one.
        """
        if self.cadence_minutes <= 0:
            return True
        bucket = int((dt - _EPOCH).total_seconds()) // (self.cadence_minutes * 60)
        if bucket == self._last_bucket:
            return False
        self._last_bucket = bucket
        return True

    def _record_applied(self, zone, sim_time, cooling, heating, note):
        """Persist the applied pair when it changes. Baseline never actuates, so it has
        nothing to record and stays out of the actions table entirely."""
        if self.mode == "baseline":
            return
        if cooling is None and heating is None:
            # Nothing was written: the actuator is released and the IDF schedule is in charge.
            # Recording that as an action produced rows reading "safety guard changed the
            # setpoint pair" for zones where no guard ran and no setpoint changed. The absence
            # of an override is not an action, and the timeseries already carries the
            # resulting setpoints.
            return
        pair = (cooling, heating)
        if self._last_applied.get(zone) == pair:
            return
        self._last_applied[zone] = pair
        if VERBOSE:
            # The third leg of the loop: what the plant received, on the timestep it received
            # it. Printed only when the applied pair changes, not on all 672 timesteps.
            cool_s = "  -  " if cooling is None else f"{cooling:5.1f}"
            heat_s = "  -  " if heating is None else f"{heating:5.1f}"
            print(f"  [actuator write] {sim_time}  {zone:<9} "
                  f"cooling={cool_s} heating={heat_s}  -> EnergyPlus", flush=True)
        run_id = shared_state.run_id()
        if run_id is None:
            return
        from ecoloop import db

        db.record_applied(run_id, sim_time, zone, cooling, heating, note,
                          source=f"{self.mode}_write")

    def on_timestep(self, state):
        """E+ calls this synchronously — the sim clock is stopped while we're in here.
        Nothing may raise out of this function; an exception here kills the run."""
        t0 = time.perf_counter()
        try:
            ex = self.ex
            if not ex.api_data_fully_ready(state):
                return
            if ex.warmup_flag(state):
                return  # warmup timesteps are not real simulated time
            if self.failure_reason is not None:
                return  # already fatal; stop_simulation was requested
            if self.handles is None and not self._resolve(state):
                return

            h = self.handles
            meters = {m: ex.get_meter_value(state, h[f"meter:{m}"]) for m in POWER_METERS}
            power_j = sum(meters.values())
            # HVAC + Plant is the share this controller can actually move. Lights and plug
            # loads (Electricity:Building) are schedule-driven and identical in both runs, so
            # they dilute any facility-level percentage — report both, claim neither alone.
            hvac_j = meters["Electricity:HVAC"] + meters["Electricity:Plant"]
            dt = self._stamp_dt(state)
            snapshot = {
                "sim_time": dt.strftime("%m-%d %H:%M"),
                "outdoor_temp_c": round(ex.get_variable_value(state, h["oat"]), 3),
                "facility_electricity_j": round(power_j, 1),
                "hvac_electricity_j": round(hvac_j, 1),
                # What the thermostat schedule would do right now with no controller attached.
                "schedule_cooling_c": round(ex.get_variable_value(state, h["sched_cool"]), 3),
                "schedule_heating_c": round(ex.get_variable_value(state, h["sched_heat"]), 3),
                "zones": {
                    z: {
                        k: round(ex.get_variable_value(state, h[f"{z}/{k}"]), 3)
                        for k in ZONE_VARS
                    }
                    for z in self.zones
                },
            }

            # Final safety gate, applied on EVERY timestep rather than only when a decision is
            # made. A setpoint staged at 05:00 is still in force at 06:00, when the occupied
            # schedule raises the *heating* setpoint underneath it. If the two cross,
            # EnergyPlus terminates with a fatal error, so this is the one place the guarantee
            # can hold.
            #
            # Every actuator is put into an explicit state on every timestep: either overridden
            # with a validated value, or released back to the IDF schedule. There is no third
            # "whatever was written earlier" state, because these actuators LATCH. A single
            # write persists for the rest of the run, which previously left one deadband
            # correction holding the building at 21 C every night for six days.
            controls = self._control(state, snapshot, dt)
            for zone in self.zones:
                if self.mode == "baseline":
                    cool = heat = None  # provably identical to running with no callback
                else:
                    want_cool, want_heat = controls.get(zone, (None, None))
                    final = safety.clamp(
                        want_cool,
                        want_heat,
                        current_cooling=snapshot["schedule_cooling_c"],
                        current_heating=snapshot["schedule_heating_c"],
                    )
                    cool, heat = final.cooling, final.heating
                    if final.was_clamped and (want_cool is not None or want_heat is not None):
                        self.clamp_events += 1

                for key, value in (("act_cool", cool), ("act_heat", heat)):
                    handle = h[f"{zone}/{key}"]
                    if value is None:
                        ex.reset_actuator(state, handle)  # ~2.6 us, no-op if never set
                        self.releases += 1
                    else:
                        ex.set_actuator_value(state, handle, value)
                        self.overrides += 1

                # Close the loop on the audit trail. The decision-time row records what the
                # model asked for; this records what the plant received, which can differ
                # because the write-time clamp runs again against the live schedule. Written
                # only when the applied pair changes, not on all 672 timesteps.
                self._record_applied(zone, snapshot["sim_time"], cool, heat,
                                     final.as_dict()["note"] if self.mode != "baseline" else None)

            for zone, z in snapshot["zones"].items():
                self.rows.append(
                    {
                        "sim_time": snapshot["sim_time"],
                        "zone": zone,
                        "zone_temp_c": z["temp"],
                        "occupants": z["occupants"],
                        "cooling_setpoint_c": z["cool_sp"],
                        "heating_setpoint_c": z["heat_sp"],
                        "outdoor_temp_c": snapshot["outdoor_temp_c"],
                        # Facility-wide, repeated per zone row. Sum over ONE zone to get the
                        # run total, never over all rows.
                        "facility_electricity_j": snapshot["facility_electricity_j"],
                        "hvac_electricity_j": snapshot["hvac_electricity_j"],
                    }
                )

            self.ticks += 1
            if self.ticks % 4 == 0:  # hourly at 15-min timesteps
                temps = " ".join(f"{z['temp']:5.1f}" for z in snapshot["zones"].values())
                print(
                    f"[{snapshot['sim_time']}] temps {temps}  "
                    f"oat={snapshot['outdoor_temp_c']:5.1f}C  "
                    f"elec={power_j / 3.6e6:7.3f} kWh",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - must never propagate into EnergyPlus
            self.errors += 1
            if self.errors <= 5:
                print(f"[callback error] {type(exc).__name__}: {exc}", flush=True)
        finally:
            self.timings.append(time.perf_counter() - t0)

    def report(self) -> dict:
        active = [t for t in self.timings if t > 0]
        return {
            "mode": self.mode,
            "callbacks": len(self.timings),
            "logged_timesteps": len(self.rows) // max(len(self.zones), 1),
            "logged_rows": len(self.rows),
            "callback_median_ms": round(statistics.median(active) * 1000, 4) if active else 0.0,
            "callback_max_ms": round(max(active) * 1000, 4) if active else 0.0,
            "callback_total_s": round(sum(self.timings), 3),
            "errors": self.errors,
            "failed": self.failure_reason is not None,
            "failure_reason": self.failure_reason,
            "actuator_route": self.actuator_route,
            "agent_decisions": self.decisions,
            "agent_failures": self.decision_failures,
            "agent_total_s": round(self.decision_seconds, 2),
            "write_time_clamp_events": self.clamp_events,
            "actuator_overrides": self.overrides,
            "actuator_releases": self.releases,
            "agent_median_s": round(self.decision_seconds / self.decisions, 3)
            if self.decisions
            else 0.0,
        }

    def write_trace(self):
        if not self.rows:
            return None
        path = self.out_dir / "trace.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(self.rows[0]))
            w.writeheader()
            w.writerows(self.rows)
        return path


def run(eplus_path, idf, epw, out_dir, mode="baseline", decide=None, zones=ZONES,
        cadence_minutes: int = 60, log_to_db: bool = True) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    run_id = None
    if log_to_db:
        from ecoloop import db

        run_id = db.start_run(mode, idf, epw)
    shared_state.reset(run_id)
    # The audit trail must be able to tell an LLM decision from a scripted or degraded one.
    shared_state.set_action_source({"ai": "llm"}.get(mode, mode))

    api = load_api(eplus_path)
    state = api.state_manager.new_state()
    loop = ControlLoop(api, mode, out, decide=decide, zones=zones,
                       cadence_minutes=cadence_minutes)

    loop.request_variables(state)
    api.runtime.callback_end_zone_timestep_after_zone_reporting(state, loop.on_timestep)

    wall0 = time.perf_counter()
    exit_code = api.runtime.run_energyplus(state, ["-d", str(out), "-w", epw, idf])
    wall = time.perf_counter() - wall0
    api.state_manager.delete_state(state)

    report = loop.report()
    report["exit_code"] = exit_code
    report["wall_clock_s"] = round(wall, 2)
    report["trace_csv"] = str(loop.write_trace())
    report["idf"] = idf
    report["weather"] = epw
    report["run_id"] = run_id

    # A run that logged nothing is a failed run, whatever EnergyPlus's exit code says.
    # EnergyPlus can complete happily while our callback never resolved a single handle.
    if not loop.rows and not report["failed"]:
        report["failed"] = True
        report["failure_reason"] = (
            "no timesteps were logged; the callback never produced data"
        )
    if report["failed"]:
        print(f"[run failed] {report['failure_reason']}", flush=True)

    if log_to_db and run_id is not None:
        from ecoloop import db

        db.log_timeseries(run_id, loop.rows)  # batched, not 3360 mid-callback inserts
        db.end_run(run_id)
    return report
