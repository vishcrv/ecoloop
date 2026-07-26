"""End-to-end MCP test driven by a scripted client — deliberately no LLM.

Debugging MCP transport and LLM nondeterminism at the same time is how a night disappears.
This proves the whole path works (server -> tool -> clamp -> stage -> audit row -> EnergyPlus
actuator) with a controller whose every decision is known in advance.

Run: .venv/Scripts/python tests/test_mcp_roundtrip.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

# Point the audit log at a throwaway file so tests never touch the demo database.
_tmpdb = Path(tempfile.mkdtemp(prefix="ecoloop_test_")) / "test.db"
os.environ["SQLITE_DB_PATH"] = str(_tmpdb)

from ecoloop import db, mcp_server, metrics, state  # noqa: E402
from ecoloop.mcp_client import SyncMCPClient  # noqa: E402

PORT = 8799
URL = f"http://127.0.0.1:{PORT}/mcp"


def test_tools_are_exposed(client):
    names = {t.name for t in client.tools}
    assert {"get_state", "set_setpoint"} <= names, names
    schemas = client.tool_schemas()
    sp = next(s for s in schemas if s["function"]["name"] == "set_setpoint")
    props = sp["function"]["parameters"]["properties"]
    assert {"zone", "reason", "cooling", "heating"} <= set(props), props
    # reason must be advertised as required, or the model will omit it and FR-3 dies.
    assert "reason" in sp["function"]["parameters"].get("required", []), sp
    print(f"tools ok: {sorted(names)}, reason is required")


def test_get_state_before_simulation(client):
    state.reset(None)
    out = client.call("get_state", {})
    assert "error" in out, out
    print("empty-state guard ok")


def test_clamp_applies_through_the_tool(client):
    state.reset(run_id=None)
    state.update_snapshot({
        "sim_time": "07-01 09:00",
        "outdoor_temp_c": 28.0,
        "zones": {"SPACE1-1": {"temp": 24.0, "occupants": 11, "cool_sp": 23.9, "heat_sp": 22.2}},
    })

    out = client.call("set_setpoint", {"zone": "SPACE1-1", "cooling": 900, "reason": "test"})
    assert out["cooling"] == 25.0, out
    assert out["was_clamped"] is True, out
    # The model is told it was clamped, so it can correct rather than repeat the mistake.
    assert "bounds" in out["note"], out

    assert state.get_pending()["SPACE1-1"]["cooling"] == 25.0
    print(f"clamp through tool ok: 900 -> {out['cooling']} ({out['note']})")


def test_tool_rejects_missing_reason_and_unknown_zone(client):
    out = client.call("set_setpoint", {"zone": "SPACE1-1", "cooling": 24.0, "reason": "  "})
    assert "error" in out, out
    out = client.call("set_setpoint", {"zone": "NOPE", "cooling": 24.0, "reason": "x"})
    assert "error" in out and "known_zones" in out, out
    print("tool guards ok: blank reason and unknown zone both rejected")


def test_state_payload_carries_bounds(client):
    out = client.call("get_state", {"zone": "SPACE1-1"})
    assert out["setpoint_bounds"]["cooling_setpoint_max_c"] == 25.0, out
    assert out["comfort_band_c"]["max"] == 25.0, out
    assert set(out["zones"]) == {"SPACE1-1"}, out
    print("state payload ok: bounds and comfort band included")


def test_audit_row_is_written(client):
    run_id = db.start_run("test", "models/base.idf", "models/weather.epw")
    state.set_run_id(run_id)
    client.call("set_setpoint",
                {"zone": "SPACE1-1", "cooling": 24.2, "reason": "warm afternoon, widen band"})
    rows = db.connect().execute(
        "SELECT * FROM actions WHERE run_id=?", (run_id,)).fetchall()
    assert len(rows) == 1, rows
    assert rows[0]["reason"] == "warm afternoon, widen band"
    assert rows[0]["final_cooling"] == 24.2
    print("audit row ok:", dict(rows[0])["reason"])


def test_reason_is_enforced_by_the_schema():
    run_id = db.start_run("test", "a", "b")
    for blank in ("", "   ", None):
        try:
            db.log_action(run_id, "07-01 09:00", "SPACE1-1", blank, "llm")
        except ValueError:
            continue
        raise AssertionError(f"blank reason {blank!r} was accepted")
    print("reason enforcement ok")


def test_audit_trail_records_what_the_plant_received(client):
    """The decision-time clamp and the write-time clamp can disagree.

    Staging cooling at 22.5 is legal on its own, but it comes within 0.3 K of the occupied
    heating schedule (22.2), so the write-time guard moves heating to 21.0 before EnergyPlus
    sees it. The decision row alone says heating was untouched. Without the applied columns the
    audit trail contradicts the building, which defeats the point of having one.
    """
    import shutil

    run_out = ROOT / "runs" / "_test_applied"
    shutil.rmtree(run_out, ignore_errors=True)

    def scripted(snapshot):
        for zone in snapshot["zones"]:
            client.call("set_setpoint", {
                "zone": zone, "cooling": 22.5,
                "reason": "hold a tight band to test the write-time guard",
            })

    from ecoloop import runner

    report = runner.run(
        eplus_path=os.environ["EPLUS_INSTALL_PATH"],
        idf="models/base.idf", epw="models/weather.epw", out_dir=str(run_out),
        mode="ai", decide=scripted, cadence_minutes=60,
    )
    assert report["exit_code"] == 0 and not report["failed"], report

    rows = db.connect().execute(
        "SELECT * FROM actions WHERE run_id=? AND applied_heating IS NOT NULL"
        " AND applied_heating != 22.2 ORDER BY id LIMIT 5", (report["run_id"],)).fetchall()
    assert rows, "no audit row records the heating value the guard actually wrote"
    r = rows[0]
    assert r["applied_heating"] == 21.0, dict(r)
    assert "deadband" in (r["applied_note"] or ""), r["applied_note"]
    # The proposal itself never mentioned heating; the log must still show what happened.
    assert r["proposed_heating"] is None or r["proposed_heating"] != r["applied_heating"]
    print(f"applied audit ok: proposed cooling {r['proposed_cooling']}, "
          f"applied {r['applied_cooling']}/{r['applied_heating']} ({r['applied_note']})")
    shutil.rmtree(run_out, ignore_errors=True)


def test_full_run_through_mcp(client):
    """The real proof: 672 timesteps of EnergyPlus driven entirely through MCP tool calls."""
    run_out = ROOT / "runs" / "_test_mcp"
    shutil.rmtree(run_out, ignore_errors=True)

    def scripted(snapshot):
        """Stand-in for the LLM: widen the band when occupied, set back when not."""
        hour = int(snapshot["sim_time"].split()[1].split(":")[0])
        for zone, z in snapshot["zones"].items():
            if z["occupants"] > 0:
                cooling, why = 25.0, f"occupied ({z['occupants']:.0f} people), widen to save"
            elif 4 <= hour < 6:
                cooling, why = 22.5, "precool into the morning before arrivals"
            else:
                cooling, why = 25.0, "unoccupied, no cooling needed"
            client.call("set_setpoint",
                        {"zone": zone, "cooling": cooling, "reason": why})

    from ecoloop import runner

    report = runner.run(
        eplus_path=os.environ["EPLUS_INSTALL_PATH"],
        idf="models/base.idf",
        epw="models/weather.epw",
        out_dir=str(run_out),
        mode="ai",
        decide=scripted,
        cadence_minutes=60,
    )

    assert report["exit_code"] == 0, report
    assert report["errors"] == 0, f"{report['errors']} callback errors"
    assert report["agent_failures"] == 0, f"{report['agent_failures']} agent failures"
    # 169, not 168: timesteps are labelled by their END time, so the run spans 07-01 00:15
    # through 07-08 00:00 — 168 whole hours plus a final one-timestep bucket at midnight.
    expected = 169
    assert report["agent_decisions"] == expected, (
        f"expected {expected} hourly decisions, got {report['agent_decisions']}"
    )

    actions = db.connect().execute(
        "SELECT COUNT(*) c FROM actions WHERE run_id=?", (report["run_id"],)).fetchone()["c"]
    assert actions == expected * 5, f"expected {expected * 5} audit rows, got {actions}"

    series = db.connect().execute(
        "SELECT COUNT(*) c FROM timeseries WHERE run_id=?", (report["run_id"],)).fetchone()["c"]
    assert series == 672 * 5, f"expected 3360 timeseries rows, got {series}"

    base = metrics.summarize(metrics.load_trace(ROOT / "runs" / "baseline"))
    run = metrics.summarize(metrics.load_trace(run_out))
    cmp = metrics.compare(base, run)
    print(
        f"full MCP run ok: {report['agent_decisions']} decisions, {actions} audit rows, "
        f"{report['wall_clock_s']}s wall clock"
    )
    print(
        f"  scripted controller: {cmp['pct_reduction']:+.2f}% facility / "
        f"{cmp['hvac_pct_reduction']:+.2f}% HVAC, {run['comfort_violations']} violations"
    )
    return cmp


if __name__ == "__main__":
    mcp_server.serve(port=PORT)
    client = SyncMCPClient(URL).connect()
    try:
        test_tools_are_exposed(client)
        test_get_state_before_simulation(client)
        test_clamp_applies_through_the_tool(client)
        test_tool_rejects_missing_reason_and_unknown_zone(client)
        test_state_payload_carries_bounds(client)
        test_audit_row_is_written(client)
        test_reason_is_enforced_by_the_schema()
        test_audit_trail_records_what_the_plant_received(client)
        test_full_run_through_mcp(client)
        print("all MCP checks passed")
    finally:
        client.close()
        db.close()
        shutil.rmtree(_tmpdb.parent, ignore_errors=True)
