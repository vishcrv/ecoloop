"""Phase 0 — live EnergyPlus EMS loop.

One sensor -> one hardcoded setpoint, over a multi-day run, with per-callback timing.
The timing number this produces sets the LLM cadence for every later phase.

No LLM, no MCP, no DB here on purpose: prove the bridge works before anything sits on it.
"""

import csv
import os
import statistics
import sys
import time
from pathlib import Path


def load_api(eplus_path: str):
    """pyenergyplus ships with the EnergyPlus binary, not PyPI — put it on sys.path."""
    if eplus_path not in sys.path:
        sys.path.insert(0, eplus_path)
    from pyenergyplus.api import EnergyPlusAPI

    return EnergyPlusAPI()


class Phase0Loop:
    """Reads one zone's air temperature, writes one cooling setpoint, every timestep."""

    def __init__(self, api, zone: str, cool_schedule: str, out_dir: Path):
        self.api = api
        self.ex = api.exchange
        self.zone = zone
        self.cool_schedule = cool_schedule
        self.out_dir = out_dir

        self.handles = None
        self.probe: dict = {}
        self.actuator_route = None
        self.timings: list[float] = []
        self.rows: list[dict] = []
        self.errors = 0

    # Facility electricity, summed from its three constituent meters rather than read from
    # Electricity:Facility directly. Two reasons, both found the hard way in Phase 0:
    #   1. EnergyPlus 26.1.0 returns -1 for Electricity:Facility while all 117 other meters
    #      resolve — meter handles are 0-based list indices and Facility is index 0, colliding
    #      with the API's not-found sentinel.
    #   2. Reading the equivalent *variable* at the zone timestep undercounts by ~50%, because
    #      it reports per HVAC sub-timestep. Meters accumulate over the zone timestep; variables
    #      do not. eplusout.mtd confirms Facility == Building + HVAC + Plant for this IDF.
    POWER_METERS = ("Electricity:Building", "Electricity:HVAC", "Electricity:Plant")

    def request_variables(self, state):
        """Must run before run_energyplus: variables not in the IDF's Output:Variable list
        are not computed at all unless explicitly requested."""
        self.ex.request_variable(state, "Zone Mean Air Temperature", self.zone)
        self.ex.request_variable(state, "Site Outdoor Air Drybulb Temperature", "Environment")

    def _resolve(self, state) -> bool:
        """Resolve handles once, after the data is ready. -1 means 'not found'.

        Two actuator routes are probed deliberately:
          - `Zone Temperature Control` is *per zone* — what later phases need, because all
            five zones in this IDF share one Clg-SetP-Sch schedule.
          - `Schedule:Compact` moves every zone at once — fine for Phase 0, a dead end after.
        Probing both here means Phase 2 doesn't discover the difference the hard way.
        """
        ex = self.ex
        h = {
            "temp": ex.get_variable_handle(state, "Zone Mean Air Temperature", self.zone),
            "oat": ex.get_variable_handle(
                state, "Site Outdoor Air Drybulb Temperature", "Environment"
            ),
            **{f"meter:{m}": ex.get_meter_handle(state, m) for m in self.POWER_METERS},
            "cool_sp": ex.get_actuator_handle(
                state, "Zone Temperature Control", "Cooling Setpoint", self.zone
            ),
        }
        self.probe = {
            "per_zone_cooling": h["cool_sp"],
            "per_zone_heating": ex.get_actuator_handle(
                state, "Zone Temperature Control", "Heating Setpoint", self.zone
            ),
            "schedule_wide_cooling": ex.get_actuator_handle(
                state, "Schedule:Compact", "Schedule Value", self.cool_schedule
            ),
        }
        if h["cool_sp"] == -1:  # fall back to the building-wide schedule actuator
            h["cool_sp"] = self.probe["schedule_wide_cooling"]
            self.actuator_route = "schedule_wide"
        else:
            self.actuator_route = "per_zone"
        missing = [k for k, v in h.items() if v == -1]
        if missing:
            print(f"[handles] not resolvable yet / wrong name: {missing}", flush=True)
            if self.ex.api_data_fully_ready(state):
                # Data is ready and they still don't resolve -> the names are wrong, not early.
                raise RuntimeError(f"handles never resolved: {missing}")
            return False
        self.handles = h
        print(f"[handles] resolved {h}", flush=True)
        print(f"[actuator probe] route={self.actuator_route} {self.probe}", flush=True)
        return True

    def _stamp(self, state) -> str:
        """Sim-clock label for the *end* of the current zone timestep.

        Deliberately not built from `ex.minutes()`: that reflects the HVAC system sub-timestep,
        which varies with convergence and produces nonsense like 09:65. The zone timestep index
        is stable, so derive minutes from it instead.
        """
        ex = self.ex
        per_hour = ex.num_time_steps_in_hour(state)
        minute = int(round(ex.zone_time_step_number(state) * 60 / per_hour))
        hour = int(ex.hour(state))
        if minute >= 60:  # end-of-hour tick belongs to the next hour's :00
            hour, minute = hour + 1, 0
        return (
            f"{int(ex.month(state)):02d}-{int(ex.day_of_month(state)):02d} "
            f"{hour % 24:02d}:{minute:02d}"
        )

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
            if self.handles is None and not self._resolve(state):
                return

            temp = ex.get_variable_value(state, self.handles["temp"])
            oat = ex.get_variable_value(state, self.handles["oat"])
            power_j = sum(
                ex.get_meter_value(state, self.handles[f"meter:{m}"]) for m in self.POWER_METERS
            )

            # Phase 0 control law: deliberately dumb. Proves the write lands, nothing more.
            setpoint = 23.0 if temp > 24.0 else 26.0
            ex.set_actuator_value(state, self.handles["cool_sp"], setpoint)

            stamp = self._stamp(state)
            self.rows.append(
                {
                    "sim_time": stamp,
                    "zone": self.zone,
                    "zone_temp_c": round(temp, 3),
                    "outdoor_temp_c": round(oat, 3),
                    "cooling_setpoint_c": setpoint,
                    "facility_electricity_j": round(power_j, 1),
                }
            )
            if len(self.rows) % 4 == 0:  # hourly at 15-min timesteps
                print(
                    f"[{stamp}] {self.zone} temp={temp:6.2f}C oat={oat:6.2f}C "
                    f"-> cooling_sp={setpoint:.1f}C  elec={power_j / 3.6e6:8.3f} kWh",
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
        med = statistics.median(active) if active else 0.0
        return {
            "callbacks": len(self.timings),
            "logged_timesteps": len(self.rows),
            "callback_median_ms": round(med * 1000, 4),
            "callback_max_ms": round(max(active) * 1000, 4) if active else 0.0,
            "callback_total_s": round(sum(self.timings), 3),
            "errors": self.errors,
            "actuator_route": self.actuator_route,
            "actuator_probe": self.probe,
        }

    def write_trace(self):
        if not self.rows:
            return None
        path = self.out_dir / "phase0_trace.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(self.rows[0]))
            w.writeheader()
            w.writerows(self.rows)
        return path


def run(eplus_path: str, idf: str, epw: str, out_dir: str, zone: str, cool_schedule: str) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    api = load_api(eplus_path)
    state = api.state_manager.new_state()
    loop = Phase0Loop(api, zone, cool_schedule, out)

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
    return report
