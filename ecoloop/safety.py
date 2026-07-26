"""FR-2 — the deterministic clamp every proposed setpoint passes through.

This module is the hard guarantee behind the comfort score, so it is pure: no EnergyPlus, no
database, no network. That makes it exhaustively testable, and it means it still works when the
LLM has timed out, returned prose instead of JSON, or proposed 900 degrees.

What the clamp does and does not promise:
  - guarantees: the setpoint COMMANDED to EnergyPlus is always inside the safe envelope
  - does not guarantee: zone temperature never leaves the comfort band. Physics overshoots, and
    equipment can be capacity-limited on a hot afternoon. That residual is measured honestly as
    degree-hours in metrics.py rather than papered over here.
"""

import math
import os

# Setpoint envelope, distinct from the comfort band on zone *temperature* ([21, 25] °C).
# The cooling floor is 22.5 rather than 22.0 for a specific reason: enforcing MIN_DEADBAND_C
# can force the heating setpoint down to (cooling - 1.5), and 22.5 - 1.5 = 21.0 is exactly the
# comfort floor. A lower cooling bound would let the deadband guard push heating below the band
# it is supposed to protect.
COOL_MIN_C = float(os.environ.get("SETPOINT_COOL_MIN_C", 22.5))
COOL_MAX_C = float(os.environ.get("SETPOINT_COOL_MAX_C", 25.0))
HEAT_MIN_C = float(os.environ.get("SETPOINT_HEAT_MIN_C", 20.0))
HEAT_MAX_C = float(os.environ.get("SETPOINT_HEAT_MAX_C", 23.0))

# Minimum gap between heating and cooling setpoints. Without it a controller can command
# simultaneous heating and cooling, which burns energy in both directions at once.
MIN_DEADBAND_C = 1.5

# Applied when the LLM fails entirely. These are the baseline schedule's own occupied values,
# so a total agent failure degrades to exactly the behaviour we are benchmarking against —
# never to "no write happened silently".
SAFE_COOL_C = 23.9
SAFE_HEAT_C = 22.2


class ClampResult:
    __slots__ = ("cooling", "heating", "was_clamped", "notes")

    def __init__(self, cooling, heating, was_clamped, notes):
        self.cooling = cooling
        self.heating = heating
        self.was_clamped = was_clamped
        self.notes = notes

    def as_dict(self) -> dict:
        return {
            "cooling": self.cooling,
            "heating": self.heating,
            "was_clamped": self.was_clamped,
            "note": "; ".join(self.notes) if self.notes else "accepted as proposed",
        }


def _coerce(value, name: str, notes: list):
    """Anything that isn't a finite number is not a setpoint."""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        notes.append(f"{name}: {value!r} is not a number, ignored")
        return None
    if math.isnan(num) or math.isinf(num):
        notes.append(f"{name}: {value!r} is not finite, ignored")
        return None
    return num


def clamp(cooling=None, heating=None, current_cooling=None, current_heating=None) -> ClampResult:
    """Validate a proposed pair. Returns what will actually be written.

    `current_*` are the zone's setpoints right now — whatever the thermostat schedule or a
    previous decision left in place. They matter because a proposal usually names only one
    side: lowering cooling to 22.0 looks safe in isolation, but if the occupied schedule
    raises heating to 22.2 an hour later the two cross and EnergyPlus terminates with
    "Effective heating set-point higher than effective cooling set-point". The deadband must
    therefore be enforced against the *effective* pair, not just the proposed one.
    """
    notes: list[str] = []
    cool = _coerce(cooling, "cooling", notes)
    heat = _coerce(heating, "heating", notes)
    clamped = bool(notes)

    # Fill in the side that wasn't proposed, so the deadband check below sees the real pair.
    effective_cool = cool if cool is not None else _coerce(current_cooling, "current_cooling", [])
    effective_heat = heat if heat is not None else _coerce(current_heating, "current_heating", [])

    if cool is not None:
        bounded = min(max(cool, COOL_MIN_C), COOL_MAX_C)
        if bounded != cool:
            notes.append(f"cooling {cool:.2f} -> {bounded:.2f} (bounds {COOL_MIN_C}-{COOL_MAX_C})")
            clamped = True
        cool = bounded

    if heat is not None:
        bounded = min(max(heat, HEAT_MIN_C), HEAT_MAX_C)
        if bounded != heat:
            notes.append(f"heating {heat:.2f} -> {bounded:.2f} (bounds {HEAT_MIN_C}-{HEAT_MAX_C})")
            clamped = True
        heat = bounded

    # Deadband last, so it operates on already-bounded values. Cooling wins: pushing the
    # heating setpoint down can only ever save energy, whereas pushing cooling up risks
    # the comfort ceiling we just enforced.
    if cool is not None:
        effective_cool = cool
    if heat is not None:
        effective_heat = heat

    if (
        effective_cool is not None
        and effective_heat is not None
        and effective_cool - effective_heat < MIN_DEADBAND_C
    ):
        new_heat = max(HEAT_MIN_C, effective_cool - MIN_DEADBAND_C)
        if new_heat < effective_heat:
            notes.append(
                f"deadband {effective_cool - effective_heat:.2f} < {MIN_DEADBAND_C}: "
                f"heating {effective_heat:.2f} -> {new_heat:.2f}"
            )
            # Written even when the caller never proposed a heating setpoint: moving cooling
            # down safely REQUIRES moving heating with it, or EnergyPlus fatals.
            heat = new_heat
            clamped = True
        else:
            # Heating can't go low enough (it's at its floor), so raise cooling instead.
            new_cool = min(COOL_MAX_C, effective_heat + MIN_DEADBAND_C)
            if effective_cool != new_cool:
                notes.append(
                    f"deadband {effective_cool - effective_heat:.2f} < {MIN_DEADBAND_C} and "
                    f"heating at floor: cooling {effective_cool:.2f} -> {new_cool:.2f}"
                )
                cool = new_cool
                clamped = True

    return ClampResult(cool, heat, clamped, notes)


def safe_default() -> ClampResult:
    """Used when the agent fails, times out, or returns nothing usable."""
    return ClampResult(SAFE_COOL_C, SAFE_HEAT_C, True, ["agent unavailable: safe default applied"])


def bounds() -> dict:
    """Handed to the LLM in the state payload, so it can aim inside the envelope rather than
    discover it by being clamped."""
    return {
        "cooling_setpoint_min_c": COOL_MIN_C,
        "cooling_setpoint_max_c": COOL_MAX_C,
        "heating_setpoint_min_c": HEAT_MIN_C,
        "heating_setpoint_max_c": HEAT_MAX_C,
        "min_deadband_c": MIN_DEADBAND_C,
    }
