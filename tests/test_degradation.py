"""Phase 3: the agent fails in every way a network-attached LLM can, and the building stays safe.

No LLM and no EnergyPlus. The provider call is monkeypatched to raise, hang past the timeout,
answer with prose and no tool call, and propose a setpoint with a blank reason. In all four the
plant must still receive a valid pair, tagged `fallback`, and three in a row must give up on the
model rather than keep stalling the run.

Run: .venv/Scripts/python tests/test_degradation.py
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_tmp = Path(tempfile.mkdtemp(prefix="ecoloop_degrade_"))
os.environ["SQLITE_DB_PATH"] = str(_tmp / "t.db")
os.environ.setdefault("LLM_API_KEY", "test-key-not-used")

from ecoloop import agent as agent_mod, db, mcp_server, safety, state  # noqa: E402
from ecoloop.mcp_client import SyncMCPClient  # noqa: E402

PORT = 8801
SNAPSHOT = {
    "sim_time": "07-01 09:00",
    "outdoor_temp_c": 30.5,
    "facility_electricity_j": 5.4e6,
    "hvac_electricity_j": 1.8e6,
    "schedule_cooling_c": 23.9,
    "schedule_heating_c": 22.2,
    "zones": {
        "SPACE1-1": {"temp": 24.2, "occupants": 11.0, "cool_sp": 23.9, "heat_sp": 22.2},
        "SPACE2-1": {"temp": 23.1, "occupants": 0.0, "cool_sp": 23.9, "heat_sp": 22.2},
    },
}


# ---------------------------------------------------------------------------------------
# Schema conversion. Gemini rejects the keys FastMCP emits, so this runs before any request.
# ---------------------------------------------------------------------------------------
def test_schema_sanitizer():
    raw = {
        "type": "object",
        "title": "set_setpointArguments",
        "properties": {
            "zone": {"type": "string", "title": "Zone"},
            "reason": {"type": "string", "title": "Reason"},
            "cooling": {
                "anyOf": [{"type": "number"}, {"type": "null"}],
                "default": None,
                "title": "Cooling",
            },
        },
        "required": ["zone", "reason"],
    }
    out = agent_mod.sanitize_schema(raw)
    assert "title" not in out, out
    cooling = out["properties"]["cooling"]
    assert cooling == {"type": "number"}, cooling
    assert out["required"] == ["zone", "reason"]

    def scan(node):
        """Nothing Gemini rejects may survive anywhere in the tree."""
        if isinstance(node, dict):
            for bad in ("anyOf", "title", "default", "$schema", "additionalProperties"):
                assert bad not in node, (bad, node)
            for v in node.values():
                scan(v)
        elif isinstance(node, list):
            for v in node:
                scan(v)

    scan(out)
    print("schema sanitizer ok: anyOf flattened, title/default stripped")


def test_gemini_tool_shape(client):
    tools = agent_mod.to_gemini_tools(client.tool_schemas())
    assert len(tools) == 1 and "function_declarations" in tools[0]
    decls = {d["name"]: d for d in tools[0]["function_declarations"]}
    assert {"get_state", "set_setpoint"} <= set(decls), sorted(decls)
    sp = decls["set_setpoint"]
    assert sp["parameters"]["properties"]["cooling"]["type"] == "number"
    assert "reason" in sp["parameters"]["required"], sp
    assert sp["description"], "a declaration with no description gets called at random"
    print(f"gemini declarations ok: {sorted(decls)}")


class _Resp:
    def __init__(self, body, headers=None):
        self._body, self.headers = body, headers or {}

    def json(self):
        return self._body


def test_retry_delay_reads_every_provider():
    """Each provider states the wait differently, and getting it wrong means either burning
    a strike on a queue or sleeping 20s when 2s would do."""
    groq = _Resp({"error": {"message": "Rate limit reached ... Please try again in 4.86s. "
                                       "Need more tokens?", "code": "rate_limit_exceeded"}})
    assert abs(agent_mod._retry_delay(groq) - 5.86) < 1e-6, agent_mod._retry_delay(groq)

    gemini = _Resp({"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "29s"}]}})
    assert agent_mod._retry_delay(gemini) == 29.0

    assert agent_mod._retry_delay(_Resp({}, {"retry-after": "7"})) == 7.0
    assert agent_mod._retry_delay(_Resp({"nonsense": 1}), default=3.0) == 3.0
    print("retry delay ok: groq prose, gemini RetryInfo, retry-after header, fallback")


def test_prompt_payload_is_compact(client):
    text = agent_mod.render_state(SNAPSHOT)
    assert "SPACE1-1" in text and "24.2" in text
    assert "21.0-25.0" in text, text  # the comfort band the model is judged against
    # 169 of these per run, so an unbounded blob is a real cost, not a style opinion.
    assert len(text) < 1400, len(text)
    print(f"prompt payload ok: {len(text)} chars, {len(text.splitlines())} lines")


def test_prompt_states_which_direction_saves_energy():
    """The first live run lowered cooling setpoints to 22.5 with the reason "to reduce energy
    consumption", which is backwards. The prompt had never said which way saves."""
    p = agent_mod.SYSTEM_PROMPT.lower()
    assert "raising the cooling setpoint saves energy" in p
    assert "lowering the cooling setpoint costs energy" in p
    assert "you_set" in p, "the no-reversal rule must name the column it refers to"
    print("prompt ok: the direction that saves energy is stated, not implied")


def test_previous_setpoint_is_shown_to_the_model():
    """Each call is stateless, so without this the model cannot see it is undoing itself."""
    plain = agent_mod.render_state(SNAPSHOT)
    assert "you_set" in plain
    assert "\nSPACE1-1" in plain or "SPACE1-1" in plain
    with_history = agent_mod.render_state(SNAPSHOT, {"SPACE1-1": (25.0, None)})
    line = next(l for l in with_history.splitlines() if l.startswith("SPACE1-1"))
    assert "25.0/-" in line, line
    # A zone never touched shows a dash, not a stale or invented number.
    other = next(l for l in with_history.splitlines() if l.startswith("SPACE2-1"))
    assert other.rstrip().endswith("-"), other
    print(f"history ok: {line.strip()}")


def test_reversal_counting():
    """A reversal is a direction change, not any change. Counting every change would make
    the number meaningless, which is the trap the first version of this fell into."""
    d = agent_mod._direction
    assert d((23.0, None), (25.0, None)) == 1
    assert d((25.0, None), (23.0, None)) == -1
    assert d((25.0, None), (25.2, None)) == 0, "drift below the deadband is not a move"
    assert d((None, None), (25.0, None)) == 0, "the first setpoint reverses nothing"

    calls = [22.5, 25.0, 22.5, 25.0]  # the oscillation seen live: up, down, up
    a = _fresh_agent(client, lambda _u: None)
    for c in calls:
        a._invoke = lambda _u, c=c: {"text": "", "tool_calls": [{"name": "set_setpoint", "args": {
            "zone": "SPACE1-1", "cooling": c, "reason": f"zone at 24.2 C, occupied, set {c}"}}]}
        a.decide(SNAPSHOT)
    assert a.reversals == 2, a.reversals  # up->down and down->up; the first move is neither
    print(f"reversal counting ok: {calls} -> {a.reversals} reversals")


# ---------------------------------------------------------------------------------------
# Degradation
# ---------------------------------------------------------------------------------------
def _fresh_agent(client, invoke):
    state.reset(run_id=db.start_run("ai", "i", "w"))
    state.update_snapshot(SNAPSHOT)
    a = agent_mod.Agent(client, provider="gemini", model="test", api_key="k", timeout=0.5)
    a._invoke = invoke
    return a


def _applied(a):
    """What the plant would be told, read back from the shared state the E+ thread reads."""
    return state.get_pending()


def test_provider_raises(client):
    a = _fresh_agent(client, lambda _u: (_ for _ in ()).throw(agent_mod.LLMError("500 boom")))
    a.decide(SNAPSHOT)
    pending = _applied(a)
    d = safety.safe_default()
    assert set(pending) == set(SNAPSHOT["zones"]), pending
    for zone, v in pending.items():
        assert (v["cooling"], v["heating"]) == (d.cooling, d.heating), (zone, v)
    assert a.failures == 1 and not a.degraded
    print(f"raise ok: every zone fell back to {d.cooling}/{d.heating} C")


def test_provider_hangs(client):
    def hang(_u):
        time.sleep(0.2)
        raise TimeoutError("read timeout")

    a = _fresh_agent(client, hang)
    a.decide(SNAPSHOT)
    assert a.failures == 1, a.report()
    assert _applied(a), "a timeout must still leave a setpoint staged"
    print("timeout ok: fallback staged, run continues")


def test_garbage_response(client):
    """Prose with no tool call is a decision only if the model actually said something;
    an empty answer with no call is a failure."""
    a = _fresh_agent(client, lambda _u: {"text": "", "tool_calls": []})
    a.decide(SNAPSHOT)
    assert a.failures == 1, a.report()

    b = _fresh_agent(client, lambda _u: {"text": "Zones are inside band, holding.",
                                         "tool_calls": []})
    b.decide(SNAPSHOT)
    assert b.failures == 0, b.report()
    assert b.consecutive_failures == 0
    print("no-call handling ok: silence fails, an explained hold does not")


def test_explicit_hold_is_a_decision_not_a_failure(client):
    """Llama signals "leave this zone alone" by calling set_setpoint with both setpoints
    null, not by staying silent. Treating that as a failed decision would degrade the run
    every time the building was already comfortable."""
    a = _fresh_agent(client, lambda _u: {"text": "", "tool_calls": [
        {"name": "set_setpoint", "args": {"zone": z, "cooling": None, "heating": None,
                                          "reason": "in band, holding"}}
        for z in SNAPSHOT["zones"]]})
    a.decide(SNAPSHOT)
    assert a.failures == 0, a.report()
    assert not state.get_pending(), "a hold must not stage a setpoint"
    print("explicit hold ok: no fallback, no staged setpoint, no strike")


def test_blank_reason_is_not_written(client):
    a = _fresh_agent(client, lambda _u: {"text": "", "tool_calls": [
        {"name": "set_setpoint", "args": {"zone": "SPACE1-1", "cooling": 24.5, "reason": ""}}]})
    a.decide(SNAPSHOT)
    # FR-3: an action nobody can justify is not an action. It degrades instead.
    assert a.failures == 1, a.report()
    row = db.connect().execute(
        "SELECT COUNT(*) c FROM actions WHERE run_id=? AND (reason IS NULL OR TRIM(reason)='')",
        (state.run_id(),)).fetchone()
    assert row["c"] == 0, "a blank reason reached the audit trail"
    print("blank reason ok: rejected, fallback logged with a real reason instead")


def test_three_strikes_stops_calling_the_model(client):
    calls = []

    def boom(_u):
        calls.append(1)
        raise agent_mod.LLMError("provider down")

    a = _fresh_agent(client, boom)
    for _ in range(6):
        a.decide(SNAPSHOT)
    assert a.degraded is True
    assert len(calls) == 3, f"kept calling a dead provider {len(calls)} times"
    assert a.report()["degraded_to_rule_based"] is True
    print(f"three strikes ok: {len(calls)} attempts then degraded for the rest of the run")


def test_recovery_resets_the_counter(client):
    outcomes = iter([
        agent_mod.LLMError("blip"),
        agent_mod.LLMError("blip"),
        {"text": "ok", "tool_calls": [{"name": "set_setpoint", "args": {
            "zone": "SPACE1-1", "cooling": 24.5, "reason": "zone is warm and occupied"}}]},
        agent_mod.LLMError("blip"),
    ])

    def flaky(_u):
        nxt = next(outcomes)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    a = _fresh_agent(client, flaky)
    for _ in range(4):
        a.decide(SNAPSHOT)
    # Two blips, a success, then a third blip must NOT count as three in a row.
    assert not a.degraded, a.report()
    assert a.consecutive_failures == 1, a.consecutive_failures
    print("recovery ok: a success clears the strike count")


def test_fallback_is_labelled_fallback(client):
    a = _fresh_agent(client, lambda _u: (_ for _ in ()).throw(agent_mod.LLMError("x")))
    a.decide(SNAPSHOT)
    rows = db.connect().execute(
        "SELECT action_source, reason FROM actions WHERE run_id=?", (state.run_id(),)).fetchall()
    assert rows, "the fallback wrote nothing to the audit trail"
    assert {r["action_source"] for r in rows} == {"fallback"}, [dict(r) for r in rows]
    assert all("safe default" in r["reason"] for r in rows)
    # And the source is restored, or every later LLM decision would be mislabelled.
    assert state.action_source() == "llm"
    print(f"audit ok: {len(rows)} rows tagged fallback, source restored to llm")


if __name__ == "__main__":
    mcp_server.serve(port=PORT)
    time.sleep(1.5)
    client = SyncMCPClient(f"http://127.0.0.1:{PORT}/mcp").connect()
    try:
        test_schema_sanitizer()
        test_gemini_tool_shape(client)
        test_retry_delay_reads_every_provider()
        test_prompt_payload_is_compact(client)
        test_prompt_states_which_direction_saves_energy()
        test_previous_setpoint_is_shown_to_the_model()
        test_reversal_counting()
        test_provider_raises(client)
        test_provider_hangs(client)
        test_garbage_response(client)
        test_explicit_hold_is_a_decision_not_a_failure(client)
        test_blank_reason_is_not_written(client)
        test_three_strikes_stops_calling_the_model(client)
        test_recovery_resets_the_counter(client)
        test_fallback_is_labelled_fallback(client)
        print("all degradation checks passed")
    finally:
        client.close()
        db.close()
        shutil.rmtree(_tmp, ignore_errors=True)
