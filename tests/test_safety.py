"""FR-2 clamp tests. Run: .venv/Scripts/python tests/test_safety.py

This is the hard guarantee behind the comfort score, and the only thing standing between a
hallucinated number and the building, so it gets the malformed inputs an LLM actually produces:
strings, nulls, NaN, absurd magnitudes, and inverted setpoint pairs.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ecoloop import safety  # noqa: E402


def test_in_range_passes_untouched():
    r = safety.clamp(cooling=24.0, heating=21.5)
    assert (r.cooling, r.heating) == (24.0, 21.5)
    assert not r.was_clamped
    print("in-range ok")


def test_out_of_range_is_clamped_not_rejected():
    """Clamping beats rejecting: a rejected proposal leaves the building on whatever was set
    before, which may be worse than the nearest safe value."""
    assert safety.clamp(cooling=900).cooling == safety.COOL_MAX_C
    assert safety.clamp(cooling=-40).cooling == safety.COOL_MIN_C
    assert safety.clamp(heating=99).heating == safety.HEAT_MAX_C
    assert safety.clamp(heating=-99).heating == safety.HEAT_MIN_C
    assert safety.clamp(cooling=900).was_clamped
    print("out-of-range ok")


def test_malformed_input_never_reaches_energyplus():
    for junk in (None, "twenty", "", [], {}, float("nan"), float("inf"), float("-inf")):
        r = safety.clamp(cooling=junk)
        assert r.cooling is None, f"{junk!r} produced a setpoint of {r.cooling}"
    # A number in a string is still a number; models emit these constantly.
    assert safety.clamp(cooling="23.5").cooling == 23.5
    print("malformed input ok")


def test_deadband_prevents_simultaneous_heating_and_cooling():
    r = safety.clamp(cooling=23.0, heating=22.9)
    assert r.cooling - r.heating >= safety.MIN_DEADBAND_C
    assert r.was_clamped
    # Inverted pair: heating above cooling would fight itself all day.
    r = safety.clamp(cooling=22.5, heating=23.0)
    assert r.cooling - r.heating >= safety.MIN_DEADBAND_C
    print("deadband ok")


def test_one_sided_proposal_cannot_cross_the_schedule():
    """Regression: EnergyPlus terminates with a fatal error when the effective heating
    setpoint exceeds the effective cooling setpoint. A proposal naming only cooling used to
    slip past the deadband check and collide with the occupied heating schedule an hour later.
    """
    r = safety.clamp(cooling=22.5, current_heating=22.2)
    assert r.heating is not None, "clamp must move heating even though none was proposed"
    assert r.cooling - r.heating >= safety.MIN_DEADBAND_C
    assert r.was_clamped
    # And the forced heating value must not fall below the comfort floor it exists to protect.
    assert r.heating >= 21.0, r.heating
    print(f"one-sided proposal ok: cooling 22.5 vs live heating 22.2 -> heating {r.heating}")


def test_deadband_holds_against_any_live_pair():
    """Property check with live setpoints in play — this is the write-time path."""
    for live_heat in (16.7, 20.0, 21.0, 22.2, 23.0):
        for proposed_cool in (22.5, 23.0, 24.0, 25.0):
            r = safety.clamp(cooling=proposed_cool, current_heating=live_heat)
            eff_heat = r.heating if r.heating is not None else live_heat
            assert r.cooling - eff_heat >= safety.MIN_DEADBAND_C - 1e-9, (proposed_cool, live_heat)
    print("live-pair deadband ok")


def test_clamp_output_is_always_within_bounds():
    """Property check over the whole grid: no input produces an out-of-envelope output."""
    values = [None, "x", float("nan"), -1e9, 1e9, -40, 0, 18, 21, 23, 25, 30, 60]
    for c in values:
        for h in values:
            r = safety.clamp(cooling=c, heating=h)
            if r.cooling is not None:
                assert safety.COOL_MIN_C <= r.cooling <= safety.COOL_MAX_C, (c, h, r.cooling)
            if r.heating is not None:
                assert safety.HEAT_MIN_C <= r.heating <= safety.HEAT_MAX_C, (c, h, r.heating)
            if r.cooling is not None and r.heating is not None:
                assert r.cooling - r.heating >= safety.MIN_DEADBAND_C - 1e-9, (c, h)
    print(f"property check ok: {len(values) ** 2} input pairs, all outputs in bounds")


def test_safe_default_is_the_baseline_schedule():
    """Total agent failure must degrade to the benchmark behaviour, not to something novel."""
    r = safety.safe_default()
    assert (r.cooling, r.heating) == (23.9, 22.2)
    assert r.was_clamped and r.notes
    print("safe default ok")


if __name__ == "__main__":
    test_in_range_passes_untouched()
    test_out_of_range_is_clamped_not_rejected()
    test_malformed_input_never_reaches_energyplus()
    test_deadband_prevents_simultaneous_heating_and_cooling()
    test_one_sided_proposal_cannot_cross_the_schedule()
    test_deadband_holds_against_any_live_pair()
    test_clamp_output_is_always_within_bounds()
    test_safe_default_is_the_baseline_schedule()
    print("all safety checks passed")
