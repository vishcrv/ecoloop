"""FR-1 — the LLM supervisor, plus the FR-2 degradation path around it.

Provider support is deliberately three small functions rather than a class hierarchy, because
the only thing that differs is request shape. `LLM_PROVIDER` switches between them.

  gemini   Google Generative Language API
  openai   any OpenAI-compatible endpoint (Groq, Together, OpenRouter, vLLM)
  ollama   local Ollama

NOTE ON THE HACKATHON REQUIREMENT: the problem statement asks for an open-source LLM. Gemini is
proprietary, so a submission run driven by it does not meet that requirement. The provider layer
exists so switching to Llama 3.3 via Groq, or a local Ollama model, is a change to two lines in
`.env` and nothing else. See docs/project/phase-record.md.

The agent never talks to EnergyPlus. It reads state and proposes setpoints through MCP tools;
the tool clamps and stages, and the EnergyPlus callback writes. Every failure mode here degrades
to a safe setpoint rather than to no write at all.
"""

import json
import os
import re
import time

import httpx

try:
    # This machine sits behind a TLS-inspecting proxy, so the certificate chain validates
    # against the Windows certificate store but not against certifi's bundle, and every
    # provider call died with CERTIFICATE_VERIFY_FAILED. truststore hands verification to the
    # OS. Optional: on a machine without the proxy, certifi already works.
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

from ecoloop import safety, state
from ecoloop.config import CADENCE_MINUTES, VERBOSE, comfort_band, setpoint_bounds

BAR = "=" * 78

SYSTEM_PROMPT = """You are the supervisory controller for a five-zone office building running \
in a live EnergyPlus simulation. You are called once per simulated hour. The setpoints you send \
stay in force until your next call.

HOW SETPOINTS MOVE ENERGY. This is the whole job, so get the direction right:
- RAISING the cooling setpoint SAVES energy. The chiller runs less.
- LOWERING the cooling setpoint COSTS energy. Never lower a cooling setpoint "to save energy" \
or "to reduce consumption". That is backwards and it is the most expensive mistake you can make.
- The only reason to lower a cooling setpoint is comfort: the zone is above the band now, or it \
will be soon and you are deliberately pre-cooling.
- This is a July cooling week. Heating barely runs. Leave heating alone unless a zone is \
actually below the comfort floor.

Priorities:
1. Occupied zones stay inside the comfort band. An empty zone has no comfort requirement, so \
park it at the top of the cooling envelope.
2. Minimise HVAC electricity, which means holding the cooling setpoint as HIGH as comfort allows.
3. Shift load off the hot afternoon where it is free to do so. Pre-cooling one to three hours \
before people arrive uses cooler outside air; pre-cooling in the middle of the night is waste.

Occupancy is in the state payload. Trust it over the clock.

Rules:
- Do not reverse yourself. Your previous setpoint for each zone is shown as `you_set`. If you \
set 25.0 last hour and nothing has changed, keep 25.0 and call nothing. Oscillating between \
setpoints burns energy and comfort at the same time.
- Only call set_setpoint for zones you are actually changing. Leave the others alone.
- Every call needs a one-line `reason` citing that zone's own numbers, its temperature and its \
occupancy. The same sentence pasted across five zones is not a reason. A call without one is \
rejected outright.
- Your proposals pass a deterministic validator before reaching the building. If a result says \
was_clamped, you went outside the safe envelope: correct it, do not repeat it."""


class LLMError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------------
# Schema conversion
# --------------------------------------------------------------------------------------------
_DROP = {"title", "default", "$schema", "additionalProperties", "examples"}


def sanitize_schema(schema: dict) -> dict:
    """Turn FastMCP's JSON Schema into the OpenAPI subset Gemini accepts.

    FastMCP derives schemas from type hints, so `float | None` becomes
    `anyOf: [{type: number}, {type: null}]` with a `title` and a `default`. Gemini rejects the
    unknown keys and cannot read the anyOf, so an optional argument has to be collapsed to its
    non-null type and simply left out of `required`.
    """
    if not isinstance(schema, dict):
        return schema

    out = {k: v for k, v in schema.items() if k not in _DROP}

    if "anyOf" in out:
        variants = [v for v in out.pop("anyOf") if v.get("type") != "null"]
        if variants:
            merged = sanitize_schema(variants[0])
            merged.update({k: v for k, v in out.items() if k != "anyOf"})
            return merged

    if "properties" in out:
        out["properties"] = {k: sanitize_schema(v) for k, v in out["properties"].items()}
    if "items" in out:
        out["items"] = sanitize_schema(out["items"])
    return out


def to_gemini_tools(openai_tools: list[dict]) -> list[dict]:
    decls = []
    for t in openai_tools:
        fn = t["function"]
        params = sanitize_schema(fn.get("parameters") or {})
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        decls.append({
            "name": fn["name"],
            "description": (fn.get("description") or "").strip()[:1024],
            "parameters": params,
        })
    return [{"function_declarations": decls}]


# --------------------------------------------------------------------------------------------
# Providers. Each returns {"text": str, "tool_calls": [{"name":..., "args": {...}}]}
# --------------------------------------------------------------------------------------------
RATE_LIMIT_RETRIES = 6
# Seconds to leave between provider requests. Free tiers meter this loop hard and the binding
# limit differs by provider: Gemini counts requests per minute, Groq counts *tokens* per minute
# (12000, against roughly 1650 per decision, so about 7 decisions a minute). Waiting is cheaper
# than spending a request to discover the window is shut. Set per provider in .env.
MIN_REQUEST_INTERVAL_S = float(os.environ.get("LLM_MIN_INTERVAL_S", 13))
_last_request = 0.0
_paced = 0.0  # cumulative deliberate wait, excluded from latency reporting


def paced_seconds() -> float:
    """Total time deliberately spent waiting on rate limits, so it can be subtracted from
    measured latency. Without this the reported per-decision latency is the pacing floor
    rather than the model, which overstates it by an order of magnitude."""
    return _paced


def _pace():
    global _last_request, _paced
    gap = MIN_REQUEST_INTERVAL_S - (time.monotonic() - _last_request)
    if gap > 0:
        time.sleep(gap)
        _paced += gap
    _last_request = time.monotonic()


def _retry_delay(response, default: float = 20.0) -> float:
    """How long the provider asked us to wait. Every provider says it differently."""
    header = response.headers.get("retry-after")
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    try:
        err = response.json()["error"]
    except (ValueError, KeyError, TypeError):
        return default
    if isinstance(err, dict):
        for d in err.get("details", []) or []:  # Gemini: a RetryInfo detail
            if isinstance(d, dict) and d.get("@type", "").endswith("RetryInfo"):
                return float(str(d.get("retryDelay", "")).rstrip("s") or default)
        # Groq: only prose. "Please try again in 4.86s".
        match = re.search(r"try again in ([\d.]+)s", str(err.get("message", "")))
        if match:
            return float(match.group(1)) + 1.0  # a second of slack; the window is not exact
    return default


def _post_retrying(url, body, headers, timeout, label):
    """POST, honouring 429 rather than treating a queue as a model failure.

    Rate limits are the normal case on a free tier: one run makes 169 decisions. Three
    refusals in a row would trip the three-strikes rule and degrade a run that had nothing
    wrong with it, which is exactly what happened on the first Groq attempt.
    """
    for attempt in range(RATE_LIMIT_RETRIES):
        _pace()
        r = httpx.post(url, json=body, timeout=timeout, headers=headers)
        if r.status_code != 429:
            return r
        wait = min(_retry_delay(r), 65.0)
        print(f"[llm] {label} rate limited ({attempt + 1}/{RATE_LIMIT_RETRIES}), "
              f"waiting {wait:.0f}s", flush=True)
        time.sleep(wait)
    return r


def call_gemini(system: str, user: str, tools: list[dict], model: str, key: str,
                timeout: float) -> dict:
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent")
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "tools": to_gemini_tools(tools),
        # Thinking tokens count against maxOutputTokens on this model. A measured decision
        # spends ~550 of them before writing anything, so a 1024 budget left some responses
        # with no room for an answer at all: finishReason MAX_TOKENS, zero parts, which the
        # agent correctly read as a failure. The output itself is five short tool calls.
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096},
    }
    headers = {"x-goog-api-key": key, "content-type": "application/json"}
    r = _post_retrying(url, body, headers, timeout, "gemini")
    if r.status_code != 200:
        raise LLMError(f"gemini {r.status_code}: {r.text[:400]}")
    data = r.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise LLMError(f"gemini returned no candidates: {json.dumps(data)[:300]}")
    parts = candidates[0].get("content", {}).get("parts") or []
    if not parts:
        # Say why. An empty candidate is MAX_TOKENS, SAFETY or RECITATION, and they call for
        # different fixes; "no tool call and no explanation" in the log said none of them.
        raise LLMError(
            f"gemini returned no parts, finishReason={candidates[0].get('finishReason')}, "
            f"usage={data.get('usageMetadata')}"
        )
    calls, text = [], []
    for p in parts:
        if "functionCall" in p:
            fc = p["functionCall"]
            calls.append({"name": fc.get("name"), "args": fc.get("args") or {}})
        elif "text" in p:
            text.append(p["text"])
    return {"text": "\n".join(text).strip(), "tool_calls": calls}


def call_openai_compatible(system: str, user: str, tools: list[dict], model: str, key: str,
                           timeout: float, base_url: str) -> dict:
    r = _post_retrying(
        f"{base_url.rstrip('/')}/chat/completions",
        {
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "tools": tools,
            "temperature": 0.2,
        },
        {"Authorization": f"Bearer {key}", "content-type": "application/json"},
        timeout,
        base_url,
    )
    if r.status_code != 200:
        raise LLMError(f"{base_url} {r.status_code}: {r.text[:400]}")
    msg = r.json()["choices"][0]["message"]
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc["function"]
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError as exc:
            raise LLMError(f"malformed tool arguments: {fn.get('arguments')!r}") from exc
        calls.append({"name": fn["name"], "args": args})
    return {"text": (msg.get("content") or "").strip(), "tool_calls": calls}


def call_ollama(system: str, user: str, tools: list[dict], model: str, timeout: float,
                host: str) -> dict:
    r = httpx.post(
        f"{host.rstrip('/')}/api/chat",
        json={
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "tools": tools,
            "stream": False,
            "options": {"temperature": 0.2},
        },
        timeout=timeout,
    )
    if r.status_code != 200:
        raise LLMError(f"ollama {r.status_code}: {r.text[:400]}")
    msg = r.json().get("message", {})
    calls = [{"name": tc["function"]["name"], "args": tc["function"].get("arguments") or {}}
             for tc in msg.get("tool_calls") or []]
    return {"text": (msg.get("content") or "").strip(), "tool_calls": calls}


# --------------------------------------------------------------------------------------------
# Prompt payload
# --------------------------------------------------------------------------------------------
def render_state(snapshot: dict, last_sent: dict | None = None,
                 cadence_minutes: int | None = None) -> str:
    """Compact rendering of the snapshot.

    This string is sent 169 times per run, so it is a table rather than JSON: floats to one
    decimal, no repeated keys, no punctuation the model has to parse past. The full structured
    payload is still available to the model through the get_state tool if it wants it.

    `last_sent` is what this agent asked for on its previous turn. Each call is otherwise
    stateless, and a controller that cannot see its own last move oscillates: the first live
    run reversed direction six times in six simulated hours, each reversal confidently argued.
    """
    band = comfort_band()
    bounds = setpoint_bounds()
    last_sent = last_sent or {}
    lines = [
        f"sim time: {snapshot.get('sim_time')}   outdoor: "
        f"{snapshot.get('outdoor_temp_c', 0):.1f} C",
        f"facility power this timestep: {snapshot.get('facility_electricity_j', 0) / 3.6e6:.2f} "
        f"kWh, of which HVAC {snapshot.get('hvac_electricity_j', 0) / 3.6e6:.2f} kWh",
        f"building schedule right now: cooling {snapshot.get('schedule_cooling_c')} C, "
        f"heating {snapshot.get('schedule_heating_c')} C",
        "",
        "zone       temp  occupants  cooling_sp  heating_sp  you_set",
    ]
    for z, d in snapshot.get("zones", {}).items():
        prev = last_sent.get(z)
        prev_txt = "-" if not prev else "/".join(
            "-" if v is None else f"{v:.1f}" for v in prev)
        lines.append(
            f"{z:<10} {d['temp']:5.1f} {d['occupants']:10.0f} {d['cool_sp']:11.1f} "
            f"{d['heat_sp']:11.1f}  {prev_txt}"
        )
    lines += [
        "",
        f"comfort band (occupied only): {band['min']}-{band['max']} C",
        f"cooling setpoint envelope: {bounds['cooling_setpoint_min_c']}"
        f"-{bounds['cooling_setpoint_max_c']} C",
        f"heating setpoint envelope: {bounds['heating_setpoint_min_c']}"
        f"-{bounds['heating_setpoint_max_c']} C",
        # The real cadence, not the configured default. --cadence overrides it at runtime, and
        # telling the model it decides again in an hour when it actually decides in four
        # changes how far ahead it should be planning.
        f"your next decision is in {cadence_minutes or CADENCE_MINUTES} simulated minutes.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
def _fmt(v) -> str:
    return "  -  " if v is None else f"{v:5.1f}"


def _direction(prev: tuple, now: tuple, deadband: float = 0.4) -> int:
    """Which way the cooling setpoint just moved: +1 up, -1 down, 0 no meaningful move.

    Only cooling is considered; in this weather it is the setpoint that moves energy. Moves
    below the deadband are drift rather than a decision.
    """
    a, b = prev[0], now[0]
    if a is None or b is None or abs(b - a) < deadband:
        return 0
    return 1 if b > a else -1


class Agent:
    """Called by the control loop on the supervisory cadence.

    Everything about this class is arranged so that a failure produces a safe setpoint rather
    than an exception or, worse, silence. Three consecutive failures give up on the model for
    the rest of the run.
    """

    MAX_CONSECUTIVE_FAILURES = 3

    def __init__(self, mcp_client, provider=None, model=None, api_key=None, timeout=None,
                 zones=None, cadence_minutes=None):
        self.client = mcp_client
        self.provider = (provider or os.environ.get("LLM_PROVIDER", "gemini")).lower()
        self.model = model or os.environ.get("LLM_MODEL", "gemini-2.0-flash")
        self.api_key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", "")
        self.timeout = float(timeout or os.environ.get("LLM_TIMEOUT_S", 30))
        self.base_url = os.environ.get("LLM_BASE_URL", "https://api.groq.com/openai/v1")
        self.ollama_host = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
        self.zones = tuple(zones) if zones else None
        self.cadence_minutes = cadence_minutes or CADENCE_MINUTES

        self.tools = self.client.tool_schemas()
        self.calls = 0
        self.failures = 0
        self.consecutive_failures = 0
        self.degraded = False
        self.latencies: list[float] = []
        self.last_text = ""
        # {zone: (cooling, heating)} last asked for, fed back into the next prompt.
        self.last_sent: dict = {}
        self._last_dir: dict = {}
        self.reversals = 0

        if self.provider in ("gemini", "openai", "groq", "together") and not self.api_key:
            raise SystemExit(
                f"LLM_PROVIDER={self.provider} needs LLM_API_KEY. Set it in .env, or use "
                "LLM_PROVIDER=ollama for a local model."
            )

    # -- provider dispatch ---------------------------------------------------------------
    def _invoke(self, user: str) -> dict:
        if self.provider == "gemini":
            return call_gemini(SYSTEM_PROMPT, user, self.tools, self.model, self.api_key,
                               self.timeout)
        if self.provider == "ollama":
            return call_ollama(SYSTEM_PROMPT, user, self.tools, self.model, self.timeout,
                               self.ollama_host)
        return call_openai_compatible(SYSTEM_PROMPT, user, self.tools, self.model,
                                      self.api_key, self.timeout, self.base_url)

    # -- degradation ---------------------------------------------------------------------
    def _apply_safe_default(self, snapshot: dict, why: str):
        """FR-2: never a silent no-write. Falls back to the baseline schedule's own occupied
        values, so a total agent failure degrades to the behaviour being benchmarked against."""
        state.set_action_source("fallback")
        default = safety.safe_default()
        for zone in snapshot.get("zones", {}):
            self.client.call("set_setpoint", {
                "zone": zone,
                "cooling": default.cooling,
                "heating": default.heating,
                "reason": f"safe default applied: {why}",
            })
        state.set_action_source("llm")

    # -- the entry point the control loop calls ------------------------------------------
    def decide(self, snapshot: dict):
        if self.degraded:
            # Already given up on the model. Hold the safe default rather than retrying a
            # provider that has failed three times in a row; a completed degraded run is
            # worth more than a run that keeps stalling on timeouts.
            return

        user = render_state(snapshot, self.last_sent, self.cadence_minutes)
        if VERBOSE:
            # This block is the demo's evidence that state moves from the simulation to the
            # model. It prints the exact bytes sent, not a summary of them.
            print(f"\n{BAR}\n  ENERGYPLUS  ->  LLM     sim clock {snapshot.get('sim_time')}"
                  f"\n{BAR}\n{user}\n{'-' * 78}", flush=True)
        t0, paced0 = time.perf_counter(), paced_seconds()
        try:
            result = self._invoke(user)
        except Exception as exc:  # noqa: BLE001 - every failure degrades, none propagate
            self._on_failure(snapshot, f"{type(exc).__name__}: {exc}")
            return
        finally:
            # Net of deliberate rate-limit waiting: this number is meant to answer "how slow is
            # the model", not "how long did we choose to sleep".
            self.latencies.append(time.perf_counter() - t0 - (paced_seconds() - paced0))

        self.calls += 1
        self.last_text = result.get("text", "")
        calls = [c for c in result.get("tool_calls", []) if c.get("name") == "set_setpoint"]
        if VERBOSE:
            print(f"  LLM  ->  ENERGYPLUS   {self.model}   {self.latencies[-1]:.2f}s   "
                  f"{len(calls)} tool call(s)", flush=True)
            if not calls and result.get("text"):
                print(f"      holding: {result['text'][:110]}", flush=True)

        if not calls:
            # A deliberate no-change is legitimate, but only if the model said something.
            # Silence with no tool call is a failure, not a decision.
            if result.get("text"):
                self.consecutive_failures = 0
                return
            self._on_failure(snapshot, "no tool call and no explanation")
            return

        applied, proposed, unjustified = 0, 0, 0
        for call in calls:
            args = dict(call.get("args") or {})
            if not args.get("reason"):
                # The tool would reject it anyway; drop it rather than send a blank. Counted,
                # because an unexplained proposal is a failed decision, not a decision to hold.
                unjustified += 1
                continue
            if args.get("cooling") is None and args.get("heating") is None:
                # Llama says "no change" by calling the tool with both setpoints null rather
                # than by not calling it. That is a decision, not a malformed call, so it is
                # dropped here instead of being sent to be rejected five times a decision.
                continue
            proposed += 1
            out = self.client.call("set_setpoint", args)
            if VERBOSE:
                if out.get("error"):
                    print(f"      REJECTED {args.get('zone')}: {out['error']}", flush=True)
                else:
                    mark = "  CLAMPED" if out.get("was_clamped") else ""
                    print(f"      {str(args.get('zone')):<9} "
                          f"cool={_fmt(out.get('cooling'))} heat={_fmt(out.get('heating'))}"
                          f"{mark}\n        reason: {args['reason'][:96]}", flush=True)
            if not out.get("error"):
                applied += 1
                zone = args.get("zone")
                prev = self.last_sent.get(zone, (None, None))
                self.last_sent[zone] = (out.get("cooling"), out.get("heating"))
                # Count reversals rather than forbid them. One can be correct; a run full of
                # them is the oscillation the first live run showed, six in six simulated
                # hours. Counting makes it a number in the report instead of a log to read.
                moved = _direction(prev, self.last_sent[zone])
                if moved and self._last_dir.get(zone, 0) == -moved:
                    self.reversals += 1
                if moved:
                    self._last_dir[zone] = moved

        if applied:
            self.consecutive_failures = 0
        elif proposed or unjustified:
            self._on_failure(snapshot, f"{proposed} proposals rejected, "
                                       f"{unjustified} sent without a reason")
        else:
            # Every call was an explicit hold. Degrading over a model that correctly decided
            # to change nothing would be the fallback causing the disruption it exists to
            # prevent.
            self.consecutive_failures = 0

    def _on_failure(self, snapshot: dict, why: str):
        self.failures += 1
        self.consecutive_failures += 1
        print(f"[agent failure {self.consecutive_failures}] {why}", flush=True)
        self._apply_safe_default(snapshot, why)
        if self.consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
            self.degraded = True
            print(
                f"[agent degraded] {self.consecutive_failures} consecutive failures; "
                "falling back to rule-based control for the rest of the run",
                flush=True,
            )

    def report(self) -> dict:
        lat = sorted(self.latencies)
        return {
            "provider": self.provider,
            "model": self.model,
            "llm_calls": self.calls,
            "llm_failures": self.failures,
            "setpoint_reversals": self.reversals,
            "degraded_to_rule_based": self.degraded,
            "llm_median_s": round(lat[len(lat) // 2], 3) if lat else 0.0,
            "llm_max_s": round(lat[-1], 3) if lat else 0.0,
            "rate_limit_wait_s": round(paced_seconds(), 1),
        }
