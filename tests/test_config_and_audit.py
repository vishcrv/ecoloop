"""P1 checks: configuration is single-sourced and the audit trail is complete.

No EnergyPlus needed. Run: .venv/Scripts/python tests/test_config_and_audit.py

Each guards something that was silently wrong:
  - COMFORT_TEMP_MIN_C/MAX_C existed in .env and nothing read them
  - action_source was a dict lookup on a key nobody wrote, so every row said "llm"
  - energy_delta and comfort_delta were always NULL
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_tmp = Path(tempfile.mkdtemp(prefix="ecoloop_cfg_"))
os.environ["SQLITE_DB_PATH"] = str(_tmp / "t.db")

from ecoloop import config, db, safety, state  # noqa: E402


def test_env_actually_drives_config():
    """A tunable that .env declares must be one the code reads. Re-import config with an
    override and confirm the value moves."""
    import importlib

    os.environ["COMFORT_TEMP_MAX_C"] = "26.5"
    os.environ["SETPOINT_COOL_MAX_C"] = "24.0"
    importlib.reload(config)
    assert config.COMFORT_MAX_C == 26.5, config.COMFORT_MAX_C
    assert config.comfort_band()["max"] == 26.5
    assert config.setpoint_bounds()["cooling_setpoint_max_c"] == 24.0

    del os.environ["COMFORT_TEMP_MAX_C"], os.environ["SETPOINT_COOL_MAX_C"]
    importlib.reload(config)
    importlib.reload(safety)
    assert config.COMFORT_MAX_C == 25.0
    print("config ok: env overrides reach comfort band and setpoint envelope")


def test_comfort_band_has_one_definition():
    """It used to be hardcoded in metrics.py, hardcoded again in the get_state payload, and
    declared a third time in .env where nothing read it."""
    from ecoloop import metrics

    assert metrics.COMFORT_MIN_C is config.COMFORT_MIN_C or (
        metrics.COMFORT_MIN_C == config.COMFORT_MIN_C)
    src = Path(__file__).resolve().parents[1] / "ecoloop" / "mcp_server.py"
    text = src.read_text(encoding="utf-8")
    assert "config.comfort_band()" in text, "get_state must not re-declare the band"
    assert '"min": 21.0' not in text, "hardcoded band literal is back in mcp_server"
    print("single-source ok: metrics and mcp_server both defer to config")


def test_action_source_is_real():
    """Every row used to say 'llm' because the lookup key was never written."""
    state.reset(None)
    assert state.action_source() == "llm"
    state.set_action_source("watchdog_fallback")
    assert state.action_source() == "watchdog_fallback"
    state.reset(None)
    assert state.action_source() == "llm", "reset must restore the default"
    print("action_source ok: settable and distinguishable")


def _seed(run_id, zone, hvac_j_per_step, temp):
    """Six timesteps of synthetic timeseries for one zone."""
    rows = []
    for i in range(6):
        rows.append({
            "sim_time": f"07-01 {9 + i // 4:02d}:{15 * (i % 4):02d}",
            "zone": zone, "zone_temp_c": temp, "occupants": 11.0,
            "cooling_setpoint_c": 24.0, "heating_setpoint_c": 22.0,
            "outdoor_temp_c": 28.0, "facility_electricity_j": hvac_j_per_step * 4,
            "hvac_electricity_j": hvac_j_per_step,
        })
    db.log_timeseries(run_id, rows)
    return rows


def test_deltas_are_backfilled():
    """energy_delta and comfort_delta were spec'd and always NULL."""
    base_id = db.start_run("baseline", "i", "w")
    ai_id = db.start_run("ai", "i", "w")

    # Baseline: 10 MJ per timestep, comfortable at 23 C.
    _seed(base_id, "SPACE1-1", 10e6, 23.0)
    # AI run: less energy (8 MJ) but drifts to 26 C, outside the 25 C band.
    rows = _seed(ai_id, "SPACE1-1", 8e6, 26.0)

    db.log_action(ai_id, rows[0]["sim_time"], "SPACE1-1", "widen band to save", "llm",
                  proposed_cooling=25.0, final_cooling=25.0)
    updated = db.backfill_deltas(ai_id, base_id, window_minutes=60)
    assert updated == 1, updated

    a = db.connect().execute(
        "SELECT energy_delta, comfort_delta FROM actions WHERE run_id=?", (ai_id,)).fetchone()
    assert a["energy_delta"] is not None and a["comfort_delta"] is not None, dict(a)
    # 4 timesteps x 2 MJ saved = 8 MJ = 2.222 kWh less than baseline -> negative delta.
    assert a["energy_delta"] < 0, a["energy_delta"]
    assert abs(a["energy_delta"] - (-8e6 / 3.6e6)) < 1e-3, a["energy_delta"]
    # 1 K outside the band for 4 x 15 min = 1.0 degree-hour, baseline contributes 0.
    assert abs(a["comfort_delta"] - 1.0) < 1e-6, a["comfort_delta"]
    print(f"deltas ok: energy {a['energy_delta']:.3f} kWh vs baseline, "
          f"comfort +{a['comfort_delta']:.2f} degree-hours")


def test_hardcoded_mode_stays_inside_its_own_envelope():
    """It proposed 26.0 against a 25.0 ceiling, so every value was silently clamped and the
    mode no longer ran the law its docstring described."""
    from ecoloop.runner import ControlLoop

    loop = ControlLoop.__new__(ControlLoop)
    loop.mode, loop.zones, loop.decide = "hardcoded", ("SPACE1-1",), None
    for temp, expect in ((26.0, config.COOL_MIN_C), (20.0, config.COOL_MAX_C)):
        out = loop._control(None, {"zones": {"SPACE1-1": {"temp": temp}}})
        cool = out["SPACE1-1"][0]
        assert cool == expect, (temp, cool, expect)
        assert config.COOL_MIN_C <= cool <= config.COOL_MAX_C
    print("hardcoded mode ok: proposals inside the envelope, not clamped away")


if __name__ == "__main__":
    import shutil

    try:
        test_env_actually_drives_config()
        test_comfort_band_has_one_definition()
        test_action_source_is_real()
        test_deltas_are_backfilled()
        test_hardcoded_mode_stays_inside_its_own_envelope()
        print("all config/audit checks passed")
    finally:
        db.close()
        shutil.rmtree(_tmp, ignore_errors=True)
