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
import statistics
import sys
import time
from pathlib import Path

ZONES = ("SPACE1-1", "SPACE2-1", "SPACE3-1", "SPACE4-1", "SPACE5-1")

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


def load_api(eplus_path: str):
    """pyenergyplus ships with the EnergyPlus binary, not PyPI — put it on sys.path."""
    if eplus_path not in sys.path:
        sys.path.insert(0, eplus_path)
    from pyenergyplus.api import EnergyPlusAPI

    return EnergyPlusAPI()


class ControlLoop:
    """One callback per zone timestep: read every zone, optionally write setpoints, log."""

    def __init__(self, api, mode: str, out_dir: Path, decide=None, zones=ZONES):
        self.api = api
        self.ex = api.exchange
        self.mode = mode
        self.out_dir = out_dir
        self.zones = zones
        # decide(snapshot) -> {zone: (cool_sp, heat_sp)}; only consulted in `ai` mode.
        self.decide = decide

        self.handles = None
        self.actuator_route = None
        self.timings: list[float] = []
        self.rows: list[dict] = []
        self.errors = 0

    def request_variables(self, state):
        """Must run before run_energyplus: variables not in the IDF's Output:Variable list
        are not computed at all unless explicitly requested."""
        for zone in self.zones:
            for var in ZONE_VARS.values():
                self.ex.request_variable(state, var, zone)
        self.ex.request_variable(state, "Site Outdoor Air Drybulb Temperature", "Environment")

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
                # Data is ready and they still don't resolve -> the names are wrong, not early.
                raise RuntimeError(f"handles never resolved: {missing}")
            return False
        self.handles = h
        self.actuator_route = "per_zone"
        print(f"[handles] resolved {len(h)} handles for {len(self.zones)} zones", flush=True)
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

    def _control(self, state, snapshot: dict) -> dict:
        """Return {zone: (cool_sp, heat_sp)} to write, or {} to leave the schedules alone."""
        if self.mode == "baseline":
            return {}  # the entire difference between the two runs lives on this line
        if self.mode == "hardcoded":
            return {
                z: (23.0 if snapshot["zones"][z]["temp"] > 24.0 else 26.0, None)
                for z in self.zones
            }
        if self.mode == "ai" and self.decide is not None:
            return self.decide(snapshot)
        return {}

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

            h = self.handles
            meters = {m: ex.get_meter_value(state, h[f"meter:{m}"]) for m in POWER_METERS}
            power_j = sum(meters.values())
            # HVAC + Plant is the share this controller can actually move. Lights and plug
            # loads (Electricity:Building) are schedule-driven and identical in both runs, so
            # they dilute any facility-level percentage — report both, claim neither alone.
            hvac_j = meters["Electricity:HVAC"] + meters["Electricity:Plant"]
            snapshot = {
                "sim_time": self._stamp(state),
                "outdoor_temp_c": round(ex.get_variable_value(state, h["oat"]), 3),
                "facility_electricity_j": round(power_j, 1),
                "hvac_electricity_j": round(hvac_j, 1),
                "zones": {
                    z: {
                        k: round(ex.get_variable_value(state, h[f"{z}/{k}"]), 3)
                        for k in ZONE_VARS
                    }
                    for z in self.zones
                },
            }

            for zone, (cool, heat) in self._control(state, snapshot).items():
                if cool is not None:
                    ex.set_actuator_value(state, h[f"{zone}/act_cool"], cool)
                if heat is not None:
                    ex.set_actuator_value(state, h[f"{zone}/act_heat"], heat)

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

            self.ticks = getattr(self, "ticks", 0) + 1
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
            "actuator_route": self.actuator_route,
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


def run(eplus_path, idf, epw, out_dir, mode="baseline", decide=None, zones=ZONES) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    api = load_api(eplus_path)
    state = api.state_manager.new_state()
    loop = ControlLoop(api, mode, out, decide=decide, zones=zones)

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
    return report
