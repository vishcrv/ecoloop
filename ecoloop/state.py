"""The bridge between the EnergyPlus thread and the MCP server thread.

EnergyPlus owns the main thread and calls back synchronously; the MCP server runs in a daemon
thread and its tool handlers need to read the same live state. One module-level singleton with
one lock is the whole mechanism.

Locking discipline — the E+ callback must NOT hold the lock while it waits on the agent, or the
agent's own tool calls deadlock against it:

    with lock: write snapshot          # brief
    (no lock)  invoke agent -> tools acquire the lock themselves
    with lock: read pending setpoints  # brief
    (no lock)  write actuators         # E+ API, only ever from the E+ thread

ponytail: one global lock. At four reads per simulated hour it will never contend; per-zone
locks only if the cadence ever goes to per-timestep with parallel agents.
"""

import threading

_lock = threading.RLock()

_snapshot: dict = {}
# {zone: {"cooling": float|None, "heating": float|None}} — persists across timesteps, so a
# decision made at 09:00 keeps being applied until the next one replaces it.
_pending: dict = {}
_run_id: int | None = None
# Who is responsible for the setpoints being staged right now. The caller sets this before
# invoking the agent, so the audit trail can tell an LLM decision apart from a degraded
# fallback or a watchdog takeover. FR-2 and FR-5 both depend on that distinction, and it used
# to be a dict lookup on a key nobody ever wrote, so every row said "llm".
_action_source: str = "llm"


def reset(run_id: int | None = None):
    global _run_id, _action_source
    with _lock:
        _snapshot.clear()
        _pending.clear()
        _run_id = run_id
        _action_source = "llm"


def set_action_source(source: str):
    """One of: llm, scripted, fallback, watchdog_fallback, hardcoded."""
    global _action_source
    with _lock:
        _action_source = source


def action_source() -> str:
    with _lock:
        return _action_source


def set_run_id(run_id: int):
    global _run_id
    with _lock:
        _run_id = run_id


def run_id() -> int | None:
    with _lock:
        return _run_id


def update_snapshot(snapshot: dict):
    with _lock:
        _snapshot.clear()
        _snapshot.update(snapshot)


def get_snapshot() -> dict:
    """Deep-enough copy: callers must not see the live dict mutate mid-read."""
    with _lock:
        snap = dict(_snapshot)
        if "zones" in snap:
            snap["zones"] = {z: dict(v) for z, v in snap["zones"].items()}
        return snap


def stage_setpoint(zone: str, cooling: float | None = None, heating: float | None = None):
    """Record a setpoint for the E+ thread to write on its next timestep.

    Deliberately does not touch EnergyPlus: actuator writes happen only on the thread E+ owns.
    """
    with _lock:
        slot = _pending.setdefault(zone, {"cooling": None, "heating": None})
        if cooling is not None:
            slot["cooling"] = cooling
        if heating is not None:
            slot["heating"] = heating


def get_pending() -> dict:
    with _lock:
        return {z: dict(v) for z, v in _pending.items()}
