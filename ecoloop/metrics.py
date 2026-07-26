"""Run metrics and the baseline-vs-AI comparison.

Every number the submission claims comes from here, so the two things that matter are:
  - energy is summed over ONE zone's rows (the facility figure is repeated per zone row)
  - comfort is only judged during occupied hours; nobody is uncomfortable in an empty room

Operates on a list of row dicts. Phase 1 loads them from trace.csv; Phase 2 will load the same
shape from SQLite without touching the maths.
"""

import argparse
import csv
import json
from pathlib import Path

# Comfort envelope for occupied hours. Set in Phase 1 from the baseline run's own occupied
# temperature distribution (see docs/architecture.md) — not a guessed placeholder, and wide
# enough that the baseline itself complies, so a violation always means the controller caused it.
COMFORT_MIN_C = 21.0
COMFORT_MAX_C = 25.0


def load_trace(run_dir: Path) -> list[dict]:
    with open(Path(run_dir) / "trace.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in (
            "zone_temp_c",
            "occupants",
            "cooling_setpoint_c",
            "heating_setpoint_c",
            "outdoor_temp_c",
            "facility_electricity_j",
            "hvac_electricity_j",
        ):
            r[k] = float(r[k])
    return rows


def summarize(rows: list[dict], exclude_zones=()) -> dict:
    zones = sorted({r["zone"] for r in rows})
    if not zones:
        raise ValueError("no rows")

    # Facility electricity is repeated on every zone's row for a timestep. Summing all rows
    # would multiply the building's consumption by the zone count.
    anchor = zones[0]
    facility_rows = [r for r in rows if r["zone"] == anchor]
    energy_j = sum(r["facility_electricity_j"] for r in facility_rows)
    hvac_j = sum(r["hvac_electricity_j"] for r in facility_rows)
    n_steps = len(facility_rows)
    hours = n_steps * 0.25  # 15-minute zone timestep

    peak_kw = max(
        (r["facility_electricity_j"] / 900.0 / 1000.0 for r in rows if r["zone"] == anchor),
        default=0.0,
    )

    scored = [r for r in rows if r["zone"] not in exclude_zones]
    occupied = [r for r in scored if r["occupants"] > 0]
    violations = [
        r for r in occupied if not (COMFORT_MIN_C <= r["zone_temp_c"] <= COMFORT_MAX_C)
    ]
    # Degree-hours outside the band: severity, not just a count. 0.25 h per timestep.
    degree_hours = sum(
        max(COMFORT_MIN_C - r["zone_temp_c"], r["zone_temp_c"] - COMFORT_MAX_C, 0.0) * 0.25
        for r in occupied
    )

    return {
        "zones": zones,
        "excluded_zones": list(exclude_zones),
        "timesteps": n_steps,
        "simulated_hours": hours,
        "total_kwh": round(energy_j / 3.6e6, 2),
        # The controllable share: fan + chiller + boiler ancillary + pumps. Lights and plug
        # loads are schedule-driven and identical across runs.
        "hvac_kwh": round(hvac_j / 3.6e6, 2),
        "hvac_share_pct": round(100 * hvac_j / energy_j, 1) if energy_j else 0.0,
        "peak_demand_kw": round(peak_kw, 3),
        "occupied_zone_timesteps": len(occupied),
        "comfort_violations": len(violations),
        "comfort_violation_pct": round(100 * len(violations) / max(len(occupied), 1), 2),
        "comfort_degree_hours": round(degree_hours, 3),
        "occupied_temp_min_c": round(min((r["zone_temp_c"] for r in occupied), default=0), 2),
        "occupied_temp_max_c": round(max((r["zone_temp_c"] for r in occupied), default=0), 2),
    }


def compare(baseline: dict, ai: dict) -> dict:
    """% kWh reduction plus the comfort check that makes it a legitimate claim."""
    saved = baseline["total_kwh"] - ai["total_kwh"]
    hvac_saved = baseline["hvac_kwh"] - ai["hvac_kwh"]
    return {
        "baseline_kwh": baseline["total_kwh"],
        "ai_kwh": ai["total_kwh"],
        "kwh_saved": round(saved, 2),
        "pct_reduction": round(100 * saved / baseline["total_kwh"], 2),
        # Reported alongside the facility number, never instead of it: the facility figure is
        # what the problem statement asks for, the HVAC figure is what the controller touched.
        "baseline_hvac_kwh": baseline["hvac_kwh"],
        "ai_hvac_kwh": ai["hvac_kwh"],
        "hvac_pct_reduction": round(100 * hvac_saved / baseline["hvac_kwh"], 2)
        if baseline["hvac_kwh"]
        else 0.0,
        "peak_kw_baseline": baseline["peak_demand_kw"],
        "peak_kw_ai": ai["peak_demand_kw"],
        "comfort_violations_baseline": baseline["comfort_violations"],
        "comfort_violations_ai": ai["comfort_violations"],
        "comfort_degree_hours_baseline": baseline["comfort_degree_hours"],
        "comfort_degree_hours_ai": ai["comfort_degree_hours"],
        # A savings number is only honest alongside the zones it excludes (FR-5 watchdog
        # fallbacks) and the comfort cost it did or didn't incur.
        "zones_excluded_from_ai_claim": ai["excluded_zones"],
    }


def main():
    p = argparse.ArgumentParser(description="Summarize a run, or compare two")
    p.add_argument("run_dir")
    p.add_argument("--against", help="baseline run dir; prints the comparison")
    args = p.parse_args()

    summary = summarize(load_trace(args.run_dir))
    if args.against:
        base = summarize(load_trace(args.against))
        print(json.dumps({"baseline": base, "run": summary,
                          "comparison": compare(base, summary)}, indent=2))
    else:
        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
