"""Every tunable, read from the environment once, in one place.

Before this existed the comfort band was hardcoded in `metrics.py`, hardcoded again in the
`get_state` payload, and declared a third time in `.env` as `COMFORT_TEMP_MIN_C` /
`COMFORT_TEMP_MAX_C`, which nothing read. Editing the env file changed nothing and editing one
literal desynchronised the bounds the model is told from the bounds it is scored against.

Import from here. Do not re-declare a constant at its point of use.
"""

import os


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


# --- Zones under control -------------------------------------------------------------------
# PLENUM-1 is deliberately absent: it is unoccupied and has its own setpoint schedules.
ZONES = tuple(
    z.strip() for z in os.environ.get(
        "ZONES", "SPACE1-1,SPACE2-1,SPACE3-1,SPACE4-1,SPACE5-1"
    ).split(",") if z.strip()
)

# --- Comfort band on zone TEMPERATURE, scored during occupied hours only --------------------
# Derived from the baseline's own occupied range (22.2 to 23.9 C), so the baseline passes it
# with zero violations and any AI violation is caused rather than inherited.
COMFORT_MIN_C = _f("COMFORT_TEMP_MIN_C", 21.0)
COMFORT_MAX_C = _f("COMFORT_TEMP_MAX_C", 25.0)

# --- Setpoint envelope, distinct from the comfort band --------------------------------------
# The cooling floor is 22.5 rather than 22.0 for a specific reason: enforcing MIN_DEADBAND_C can
# force the heating setpoint down to (cooling - deadband), and 22.5 - 1.5 = 21.0 is exactly the
# comfort floor. A lower cooling bound would let the guard push heating below the band it exists
# to protect.
COOL_MIN_C = _f("SETPOINT_COOL_MIN_C", 22.5)
COOL_MAX_C = _f("SETPOINT_COOL_MAX_C", 25.0)
HEAT_MIN_C = _f("SETPOINT_HEAT_MIN_C", 20.0)
HEAT_MAX_C = _f("SETPOINT_HEAT_MAX_C", 23.0)

# Minimum gap between heating and cooling setpoints. Below this EnergyPlus can be asked to heat
# and cool at once, and if the pair actually crosses it terminates with a fatal error.
MIN_DEADBAND_C = _f("MIN_DEADBAND_C", 1.5)

# Applied when the agent fails entirely: the baseline schedule's own occupied values, so a total
# failure degrades to exactly the behaviour being benchmarked against.
SAFE_COOL_C = _f("SAFE_COOL_C", 23.9)
SAFE_HEAT_C = _f("SAFE_HEAT_C", 22.2)

# --- Supervisory cadence --------------------------------------------------------------------
# Set from the Phase 0 timing run: the simulation is effectively free, so LLM latency is the
# entire per-timestep budget. See docs/project/phase-record.md.
CADENCE_MINUTES = int(os.environ.get("LLM_CADENCE_MINUTES", 60))

# ECOLOOP_VERBOSE=1 prints the payload EnergyPlus hands the model, the tool calls that come
# back with their reasons, and each actuator write. Off by default because it is ~25 lines per
# decision; on, it is the only view of the loop that a demo recording can actually point at.
VERBOSE = os.environ.get("ECOLOOP_VERBOSE", "").strip().lower() in ("1", "true", "yes", "on")

# --- Storage ---------------------------------------------------------------------------------
SQLITE_PATH = os.environ.get("SQLITE_DB_PATH", "./ecoloop.db")

# --- Thermostat schedules in the IDF ----------------------------------------------------------
SCHEDULE_COOL = os.environ.get("COOL_SETPOINT_SCHEDULE", "Clg-SetP-Sch")
SCHEDULE_HEAT = os.environ.get("HEAT_SETPOINT_SCHEDULE", "Htg-SetP-Sch")


def comfort_band() -> dict:
    return {"min": COMFORT_MIN_C, "max": COMFORT_MAX_C, "applies": "occupied hours"}


def setpoint_bounds() -> dict:
    """Handed to the LLM in the state payload, so it can aim inside the envelope rather than
    discover it by being clamped."""
    return {
        "cooling_setpoint_min_c": COOL_MIN_C,
        "cooling_setpoint_max_c": COOL_MAX_C,
        "heating_setpoint_min_c": HEAT_MIN_C,
        "heating_setpoint_max_c": HEAT_MAX_C,
        "min_deadband_c": MIN_DEADBAND_C,
    }
