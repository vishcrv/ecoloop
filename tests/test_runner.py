"""Checks for the EMS loop and the metrics that every savings claim rests on.

Run: .venv/Scripts/python tests/test_runner.py   (after `main.py run --mode baseline`)

Each of these guards a mistake already made once:
  - ex.minutes() reports the HVAC sub-timestep, so the clock label came out as 09:65
  - reading energy from a variable instead of a meter undercounted the total by ~55%
  - the facility figure is repeated on all five zone rows, so summing every row 5x's it
"""

import csv
from datetime import datetime
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ecoloop import metrics  # noqa: E402
from ecoloop.runner import ControlLoop  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "runs" / "baseline"


class FakeExchange:
    """Only the four calls _stamp uses."""

    def __init__(self, month, day, hour, ts_num, per_hour=4, year=2013):
        self._v = (month, day, hour, ts_num, per_hour, year)

    def year(self, _):
        return self._v[5]

    def month(self, _):
        return self._v[0]

    def day_of_month(self, _):
        return self._v[1]

    def hour(self, _):
        return self._v[2]

    def zone_time_step_number(self, _):
        return self._v[3]

    def num_time_steps_in_hour(self, _):
        return self._v[4]


def stamp(month, day, hour, ts_num):
    loop = ControlLoop.__new__(ControlLoop)
    loop.ex = FakeExchange(month, day, hour, ts_num)
    return loop._stamp(None)


def test_stamp():
    assert stamp(7, 1, 0, 1) == "07-01 00:15"
    assert stamp(7, 1, 0, 3) == "07-01 00:45"
    # 4th timestep of hour 0 is the end of that hour -> 01:00, not 00:60
    assert stamp(7, 1, 0, 4) == "07-01 01:00"
    # The last timestep of the day is hour 24 and EnergyPlus still reports the old date for
    # it. It must advance to the NEXT day's 00:00 — labelling it 07-01 00:00 puts the row out
    # of order and makes the hourly cadence fire an extra time at every day boundary.
    assert stamp(7, 1, 23, 4) == "07-02 00:00"
    assert stamp(7, 31, 23, 4) == "08-01 00:00", "month rollover"
    print("stamp ok")


def test_baseline_never_actuates():
    """The whole savings claim depends on baseline differing from AI *only* in control
    source. If baseline ever returned a setpoint to write, the comparison is meaningless."""
    loop = ControlLoop.__new__(ControlLoop)
    loop.mode, loop.zones, loop.decide = "baseline", ("SPACE1-1",), None
    snap = {"zones": {"SPACE1-1": {"temp": 30.0, "occupants": 5}}}
    assert loop._control(None, snap) == {}, "baseline mode proposed a setpoint write"
    print("baseline mode ok: no actuation")


def eplus_electricity_gj(run_dir: Path) -> float:
    """Total electricity from EnergyPlus's own End Uses table."""
    html = (run_dir / "eplustbl.htm").read_text(encoding="utf-8", errors="replace")
    seg = html[html.find("End Uses") :][:6000]
    total = 0.0
    for row in re.findall(r"<tr>(.*?)</tr>", seg, re.S):
        cells = [
            re.sub("<[^>]+>", "", c).strip() for c in re.findall(r"<td.*?>(.*?)</td>", row, re.S)
        ]
        if len(cells) > 1 and cells[0] and cells[0] != "Total End Uses":
            try:
                total += float(cells[1])
            except ValueError:
                pass
    return total


def test_energy_reconciles():
    """Summed meters must equal what EnergyPlus reports, or every savings percentage is
    measured against a wrong denominator."""
    if not (BASELINE / "trace.csv").exists():
        print("skip: run `python main.py run --mode baseline --out runs/baseline` first")
        return
    summary = metrics.summarize(metrics.load_trace(BASELINE))
    trace_gj = summary["total_kwh"] * 3.6e6 / 1e9
    eplus_gj = eplus_electricity_gj(BASELINE)
    err = abs(trace_gj - eplus_gj) / eplus_gj
    assert err < 0.01, f"trace {trace_gj:.4f} GJ vs E+ {eplus_gj:.4f} GJ ({err:.2%} off)"
    print(f"energy ok: {trace_gj:.4f} GJ vs E+ {eplus_gj:.4f} GJ ({err:.2%})")


def test_facility_energy_not_multiplied_by_zone_count():
    """trace.csv repeats the facility figure on every zone row. Summing all rows would
    report 5x the building's actual consumption."""
    if not (BASELINE / "trace.csv").exists():
        return
    with open(BASELINE / "trace.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    naive_kwh = sum(float(r["facility_electricity_j"]) for r in rows) / 3.6e6
    correct_kwh = metrics.summarize(metrics.load_trace(BASELINE))["total_kwh"]
    n_zones = len({r["zone"] for r in rows})
    assert abs(naive_kwh / correct_kwh - n_zones) < 0.01, "row layout changed; recheck summarize()"
    print(f"facility sum ok: {correct_kwh:.1f} kWh, not {naive_kwh:.1f} kWh")


def test_baseline_shape_and_comfort():
    if not (BASELINE / "trace.csv").exists():
        return
    s = metrics.summarize(metrics.load_trace(BASELINE))
    assert s["timesteps"] == 7 * 24 * 4, f"expected 672 timesteps, got {s['timesteps']}"
    assert len(s["zones"]) == 5
    # The comfort band is only a legitimate yardstick if the baseline itself passes it —
    # otherwise every AI violation is inherited, not caused.
    assert s["comfort_violations"] == 0, "baseline breaches its own comfort band; band is wrong"
    print(
        f"baseline ok: {s['timesteps']} timesteps, {s['total_kwh']} kWh "
        f"({s['hvac_kwh']} kWh HVAC = {s['hvac_share_pct']}%), "
        f"occupied {s['occupied_temp_min_c']}-{s['occupied_temp_max_c']}C, 0 violations"
    )


def test_cadence_is_timezone_independent():
    """The sim clock is a simulated wall clock with no real timezone, so bucketing must never
    route it through local time. `dt.timestamp()` did, which on a UTC+05:30 host fired every
    hourly decision at :30 past the hour, half an hour after the policy intended.
    """
    import os
    import time as _time
    from datetime import timedelta

    def fire_times(cadence=60):
        loop = ControlLoop.__new__(ControlLoop)
        loop.cadence_minutes, loop._last_bucket = cadence, None
        t, out = datetime(2013, 7, 1, 0, 15), []
        for _ in range(96):  # one simulated day at 15-minute steps
            if loop._due(t):
                out.append(t.strftime("%H:%M"))
            t += timedelta(minutes=15)
        return out

    baseline_tz = fire_times()
    # Every decision after the first must land exactly on a cadence boundary.
    offenders = [f for f in baseline_tz[1:] if int(f.split(":")[1]) % 60 != 0]
    assert not offenders, f"decisions off the hour: {offenders}"

    # And the result must not move when the host timezone does.
    original = os.environ.get("TZ")
    results = {}
    for tz in ("UTC", "Asia/Kolkata", "America/Denver"):
        os.environ["TZ"] = tz
        if hasattr(_time, "tzset"):
            _time.tzset()
        results[tz] = fire_times()
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    if hasattr(_time, "tzset"):
        _time.tzset()

    assert len(set(map(tuple, results.values()))) == 1, (
        f"fire times differ by timezone: { {k: v[:4] for k, v in results.items()} }"
    )
    print(f"cadence ok: {len(baseline_tz)} decisions/day, on the hour, identical across "
          f"{', '.join(results)}")


def test_bad_handle_fails_loudly():
    """A wrong zone or schedule name used to produce exit code 0 with an empty trace, so a
    typo looked like a clean run. It must now report failure."""
    import os
    import shutil

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    if not os.environ.get("EPLUS_INSTALL_PATH"):
        print("skip bad-handle test: EPLUS_INSTALL_PATH not set")
        return

    from ecoloop import runner

    out = ROOT / "runs" / "_test_badhandle"
    shutil.rmtree(out, ignore_errors=True)
    rep = runner.run(os.environ["EPLUS_INSTALL_PATH"], "models/base.idf", "models/weather.epw",
                     str(out), mode="baseline", zones=("NO-SUCH-ZONE",), log_to_db=False)
    assert rep["failed"] is True, rep
    assert "NO-SUCH-ZONE" in rep["failure_reason"], rep["failure_reason"]
    assert rep["logged_rows"] == 0
    # And it must give up rather than retry the same wrong name for every timestep.
    assert rep["errors"] == 0, f"still retrying: {rep['errors']} errors"
    print(f"bad handle ok: failed={rep['failed']}, gave up after "
          f"{rep['callbacks']} callbacks instead of 672 retries")
    shutil.rmtree(out, ignore_errors=True)


def test_actuators_are_released_not_latched():
    """Regression for the worst bug found so far.

    `Zone Temperature Control` actuators latch: a value written once holds until
    reset_actuator() is called. The FR-2 deadband guard writes the heating setpoint only when
    it needs to resolve a collision, so one correction on day 1 used to hold the building at
    21 C every night for the rest of the week, costing 18.8% extra HVAC energy while looking
    like a safety feature.

    The fixed loop puts every actuator into an explicit state on every timestep, so the
    unoccupied setback must still appear after the controller has written a heating value.
    """
    import os

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    if not os.environ.get("EPLUS_INSTALL_PATH"):
        print("skip latch test: EPLUS_INSTALL_PATH not set")
        return

    import shutil

    from ecoloop import runner, state

    out = ROOT / "runs" / "_test_latch"
    shutil.rmtree(out, ignore_errors=True)

    def decide(snap):
        # Collides with the occupied heating schedule (22.2), forcing the deadband guard to
        # move heating. That single move is what used to latch.
        for z in snap["zones"]:
            state.stage_setpoint(z, cooling=22.5)

    rep = runner.run(os.environ["EPLUS_INSTALL_PATH"], "models/base.idf", "models/weather.epw",
                     str(out), mode="ai", decide=decide, cadence_minutes=60, log_to_db=False)
    assert rep["exit_code"] == 0 and rep["errors"] == 0, rep

    rows = [r for r in metrics.load_trace(out) if r["zone"] == "SPACE1-1"]
    seen = sorted({r["heating_setpoint_c"] for r in rows})
    setback = 16.7
    assert setback in seen, (
        f"heating setpoints seen: {seen}. The unoccupied setback {setback} never returns, "
        "so an actuator is latched and the night setback is gone."
    )
    # And it must still be there in the last day, not just before the first override.
    late = [r for r in rows if r["sim_time"].startswith("07-07")]
    assert any(r["heating_setpoint_c"] == setback for r in late), (
        "setback present early but absent on the final day: actuator latched partway through"
    )
    assert rep["actuator_releases"] > 0, "no actuator was ever released"
    print(f"latch regression ok: heating setpoints {seen}, "
          f"{rep['actuator_overrides']} overrides / {rep['actuator_releases']} releases")
    shutil.rmtree(out, ignore_errors=True)


def test_baseline_setpoints_match_the_schedule_exactly():
    """The strongest available statement that baseline is untouched: with the controller
    attached in baseline mode, every logged setpoint equals the schedule's own value."""
    if not (BASELINE / "trace.csv").exists():
        return
    rows = metrics.load_trace(BASELINE)
    cool = sorted({r["cooling_setpoint_c"] for r in rows})
    heat = sorted({r["heating_setpoint_c"] for r in rows})
    assert cool == [23.9, 29.4], f"baseline cooling setpoints drifted: {cool}"
    assert heat == [16.7, 22.2], f"baseline heating setpoints drifted: {heat}"
    print(f"baseline untouched ok: cooling {cool}, heating {heat}")


if __name__ == "__main__":
    test_stamp()
    test_baseline_never_actuates()
    test_baseline_shape_and_comfort()
    test_facility_energy_not_multiplied_by_zone_count()
    test_energy_reconciles()
    test_baseline_setpoints_match_the_schedule_exactly()
    test_cadence_is_timezone_independent()
    test_bad_handle_fails_loudly()
    test_actuators_are_released_not_latched()
    print("all checks passed")
