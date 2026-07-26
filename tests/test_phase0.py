"""Phase 0 checks. Run: .venv/Scripts/python tests/test_phase0.py

Two things worth guarding, both found by being wrong first:
  - the sim-clock label (ex.minutes() lies; the zone timestep index doesn't)
  - the energy total (a variable read undercounted facility electricity by ~50%)
The second one is the savings number, so it gets checked against EnergyPlus's own report.
"""

import csv
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ecoloop.runner import Phase0Loop  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "runs" / "phase0"


class FakeExchange:
    """Only the four calls _stamp uses."""

    def __init__(self, month, day, hour, ts_num, per_hour=4):
        self._v = (month, day, hour, ts_num, per_hour)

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
    loop = Phase0Loop.__new__(Phase0Loop)
    loop.ex = FakeExchange(month, day, hour, ts_num)
    return loop._stamp(None)


def test_stamp():
    assert stamp(7, 1, 0, 1) == "07-01 00:15"
    assert stamp(7, 1, 0, 3) == "07-01 00:45"
    # 4th timestep of hour 0 is the end of that hour -> 01:00, not 00:60
    assert stamp(7, 1, 0, 4) == "07-01 01:00"
    # last timestep of the day wraps to 00:00 rather than 24:00
    assert stamp(7, 1, 23, 4) == "07-01 00:00"
    print("stamp ok")


def eplus_electricity_gj() -> float:
    """Total electricity from EnergyPlus's own End Uses table."""
    html = (RUN / "eplustbl.htm").read_text(encoding="utf-8", errors="replace")
    seg = html[html.find("End Uses") :][:6000]
    total = 0.0
    for row in re.findall(r"<tr>(.*?)</tr>", seg, re.S):
        cells = [re.sub("<[^>]+>", "", c).strip() for c in re.findall(r"<td.*?>(.*?)</td>", row, re.S)]
        if len(cells) > 1 and cells[0] and cells[0] != "Total End Uses":
            try:
                total += float(cells[1])
            except ValueError:
                pass
    return total


def test_energy_reconciles():
    """The trace's summed meters must equal what EnergyPlus reports, or every later
    savings percentage is measured against a wrong denominator."""
    if not (RUN / "phase0_trace.csv").exists():
        print("skip energy check: run `python main.py phase0 --out runs/phase0` first")
        return
    with open(RUN / "phase0_trace.csv", encoding="utf-8") as f:
        trace_gj = sum(float(r["facility_electricity_j"]) for r in csv.DictReader(f)) / 1e9
    eplus_gj = eplus_electricity_gj()
    err = abs(trace_gj - eplus_gj) / eplus_gj
    assert err < 0.01, f"trace {trace_gj:.4f} GJ vs E+ {eplus_gj:.4f} GJ ({err:.2%} off)"
    print(f"energy ok: {trace_gj:.4f} GJ vs E+ {eplus_gj:.4f} GJ ({err:.2%})")


def test_run_shape():
    if not (RUN / "phase0_trace.csv").exists():
        return
    with open(RUN / "phase0_trace.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 7 * 24 * 4, f"expected 672 timesteps, got {len(rows)}"
    setpoints = {r["cooling_setpoint_c"] for r in rows}
    assert len(setpoints) > 1, "setpoint never changed — the actuator write is not landing"
    print(f"run shape ok: {len(rows)} timesteps, setpoints {sorted(setpoints)}")


if __name__ == "__main__":
    test_stamp()
    test_run_shape()
    test_energy_reconciles()
    print("all phase 0 checks passed")
