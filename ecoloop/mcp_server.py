"""The MCP tool surface the LLM drives the building through.

Runs in a daemon thread inside the same process as EnergyPlus. It cannot hold the E+ handle —
EnergyPlus owns the main thread — so `set_setpoint` *stages* a value into `state` and the E+
callback performs the actual actuator write on its own thread. That split is the whole reason
the design is safe: every EnergyPlus API call happens on exactly one thread.

The FR-2 clamp runs here, in the tool handler, not in the LLM's control. A model that proposes
900 °C gets 25 °C written and is told so in the tool result, so it can correct on the next tick.
"""

import threading

from mcp.server.fastmcp import FastMCP

from ecoloop import config, db, safety, state

mcp = FastMCP("eco-loop")


@mcp.tool()
def get_state(zone: str | None = None) -> dict:
    """Live snapshot from the running EnergyPlus simulation.

    Returns sim time, outdoor temperature, facility and HVAC electricity for the current
    timestep, and per-zone air temperature, occupancy and current thermostat setpoints —
    plus the setpoint bounds your proposals must stay inside.

    Args:
        zone: limit to one zone (e.g. "SPACE1-1"). Omit for all zones.
    """
    snap = state.get_snapshot()
    if not snap:
        return {"error": "simulation has not produced a timestep yet"}
    if zone:
        zones = snap.get("zones", {})
        if zone not in zones:
            return {"error": f"unknown zone {zone!r}", "known_zones": sorted(zones)}
        snap = {**snap, "zones": {zone: zones[zone]}}
    snap["setpoint_bounds"] = config.setpoint_bounds()
    snap["comfort_band_c"] = config.comfort_band()
    return snap


@mcp.tool()
def set_setpoint(zone: str, reason: str, cooling: float | None = None,
                 heating: float | None = None) -> dict:
    """Propose thermostat setpoints for one zone.

    Every proposal passes a deterministic validator before reaching EnergyPlus: out-of-range
    values are clamped to the safe envelope, non-numeric values are ignored, and the heating
    setpoint is pushed down if it would come within 1.5 °C of cooling. The result tells you
    exactly what was written and whether it differed from what you asked for.

    Args:
        zone: zone name, e.g. "SPACE1-1".
        reason: one line explaining why. Required — an action without a justification is
            rejected rather than logged blank.
        cooling: proposed cooling setpoint in °C. Omit to leave unchanged.
        heating: proposed heating setpoint in °C. Omit to leave unchanged.
    """
    if not reason or not reason.strip():
        return {"error": "reason is required: explain the change in one line"}

    snap = state.get_snapshot()
    known = snap.get("zones", {})
    if known and zone not in known:
        return {"error": f"unknown zone {zone!r}", "known_zones": sorted(known)}
    if cooling is None and heating is None:
        return {"error": "provide at least one of cooling or heating"}

    # Clamp against the zone's live setpoints, not the proposal in isolation: a proposal that
    # names only cooling can still cross the schedule's heating setpoint.
    live = known.get(zone, {})
    result = safety.clamp(
        cooling, heating,
        current_cooling=live.get("cool_sp"), current_heating=live.get("heat_sp"),
    )
    if result.cooling is None and result.heating is None:
        return {"error": "no usable setpoint after validation", "note": result.as_dict()["note"]}

    state.stage_setpoint(zone, result.cooling, result.heating)

    run_id = state.run_id()
    if run_id is not None:
        db.log_action(
            run_id=run_id,
            timestamp=snap.get("sim_time", ""),
            zone=zone,
            reason=reason,
            # Real, not a default that always wins. The caller sets this on the shared state
            # before invoking the agent, so a fallback or watchdog write is distinguishable
            # from an LLM decision in the log — which FR-2 and FR-5 both depend on.
            action_source=state.action_source(),
            proposed_cooling=cooling,
            proposed_heating=heating,
            final_cooling=result.cooling,
            final_heating=result.heating,
            was_clamped=result.was_clamped,
            clamp_note=result.as_dict()["note"],
        )

    return {
        "zone": zone,
        "applied_at": snap.get("sim_time"),
        **result.as_dict(),
    }


def serve(host: str = "127.0.0.1", port: int = 8765) -> threading.Thread:
    """Start the server in a daemon thread and return it. Dies with the process."""
    mcp.settings.host = host
    mcp.settings.port = port
    mcp.settings.log_level = "WARNING"
    t = threading.Thread(
        target=lambda: mcp.run(transport="streamable-http"), daemon=True, name="mcp-server"
    )
    t.start()
    return t


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
