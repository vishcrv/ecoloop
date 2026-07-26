"""Eco-Loop entry point.

  python main.py run --mode baseline
  python main.py run --mode hardcoded
  python main.py metrics runs/baseline --against runs/baseline
"""

import argparse
import json
import logging
import os
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# httpx logs a line per request and the MCP server one per tool call, both at INFO. At 85
# decisions that is several hundred lines of "HTTP/1.1 200 OK" burying the actual run output.
# Warnings and errors still come through.
for _noisy in ("httpx", "mcp.server.lowlevel.server", "mcp.server.streamable_http",
               "mcp.server.streamable_http_manager", "sse_starlette", "uvicorn.access"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def require(name: str) -> str:
    """Fail fast before EnergyPlus launches, not halfway through a run."""
    val = os.environ.get(name)
    if not val:
        raise SystemExit(f"missing required env var: {name} (see .env.example)")
    return val


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run a simulation")
    r.add_argument("--mode", choices=["baseline", "hardcoded", "ai"], default="baseline")
    r.add_argument("--out", default=None)
    r.add_argument("--cadence", type=int, default=None,
                   help="supervisory decision interval in simulated minutes "
                        "(default: LLM_CADENCE_MINUTES, set from the Phase 0 timing run)")

    m = sub.add_parser("metrics", help="summarize a run directory")
    m.add_argument("run_dir")
    m.add_argument("--against")

    b = sub.add_parser("backfill", help="fill energy_delta/comfort_delta on an AI run's actions")
    b.add_argument("run_id", type=int)
    b.add_argument("baseline_run_id", type=int)

    rp = sub.add_parser("replay", help="replay a finished run's decision loop from the audit "
                                       "trail, at a speed you can film")
    rp.add_argument("run_id", type=int)
    rp.add_argument("--baseline-run-id", type=int, default=None,
                    help="run whose setpoints give the schedule's own intent")
    rp.add_argument("--speed", type=float, default=2.5, help="seconds between blocks")
    rp.add_argument("--cadence", type=int, default=120)
    rp.add_argument("--limit", type=int, default=None, help="stop after N decision points")

    a = sub.add_parser("actions", help="print a run's decision log (the FR-3 audit trail)")
    a.add_argument("run_id", type=int)
    a.add_argument("--limit", type=int, default=12)
    a.add_argument("--source", default="llm", help="llm | fallback | all")

    d = sub.add_parser("dashboard", help="write the savings dashboard as one HTML file")
    d.add_argument("run_dir")
    d.add_argument("--against", required=True, help="baseline run directory")
    d.add_argument("--run-id", type=int, default=None, help="audit run_id for the decision log")
    d.add_argument("--out", default=None)

    args = p.parse_args()

    if args.command == "backfill":
        from ecoloop import db

        n = db.backfill_deltas(args.run_id, args.baseline_run_id)
        print(f"updated {n} action rows in run {args.run_id} against baseline "
              f"{args.baseline_run_id}")
        return

    if args.command == "replay":
        from ecoloop import replay

        replay.run(args.run_id, args.baseline_run_id, args.speed, args.cadence, args.limit)
        return

    if args.command == "actions":
        # Exists so the audit trail can be shown without a sqlite3 CLI, which is not on a
        # stock Windows box and would fail live in a demo.
        from ecoloop import db

        where = "run_id=?"
        params = [args.run_id]
        if args.source != "all":
            where += " AND action_source=?"
            params.append(args.source)
        rows = db.connect().execute(
            f"SELECT timestamp, zone, proposed_cooling, applied_cooling, was_clamped,"
            f" action_source, reason FROM actions WHERE {where} ORDER BY id LIMIT ?",
            (*params, args.limit)).fetchall()
        if not rows:
            print(f"no actions for run {args.run_id} (source={args.source})")
            return
        print(f"{'sim time':<13}{'zone':<10}{'asked':>7}{'applied':>9}{'clamp':>7}  reason")
        print("-" * 118)
        for r in rows:
            ask = "  -  " if r["proposed_cooling"] is None else f"{r['proposed_cooling']:5.1f}"
            got = "  -  " if r["applied_cooling"] is None else f"{r['applied_cooling']:5.1f}"
            print(f"{r['timestamp']:<13}{r['zone']:<10}{ask:>7}{got:>9}"
                  f"{('YES' if r['was_clamped'] else 'no'):>7}  {r['reason'][:62]}")
        print(f"\n{len(rows)} shown. `reason` is NOT NULL in the schema: an action the model "
              f"cannot justify is never written.")
        return

    if args.command == "dashboard":
        from ecoloop import dashboard

        run_id = args.run_id
        if run_id is None:
            report = Path(args.run_dir, "run_report.json")
            if report.exists():
                run_id = json.loads(report.read_text()).get("run_id")
        out = dashboard.build(args.run_dir, args.against, args.out, run_id=run_id,
                              meta={"run": Path(args.run_dir).name})
        print(f"wrote {out}")
        return

    if args.command == "metrics":
        from ecoloop import metrics

        summary = metrics.summarize(metrics.load_trace(args.run_dir))
        out = {"run": summary}
        if args.against:
            base = metrics.summarize(metrics.load_trace(args.against))
            out = {"baseline": base, "run": summary,
                   "comparison": metrics.compare(base, summary)}
        print(json.dumps(out, indent=2))
        return

    from ecoloop import runner

    out = args.out or f"runs/{args.mode}_{time.strftime('%Y%m%d_%H%M%S')}"
    cadence = args.cadence or int(os.environ.get("LLM_CADENCE_MINUTES", 60))

    decide, agent = None, None
    if args.mode == "ai":
        # Server, client and agent all live in this process; the server thread is what the
        # agent's tool calls come back into. Started before EnergyPlus so a bad key or an
        # unreachable provider fails now rather than 40 simulated hours in.
        from ecoloop import mcp_client, mcp_server
        from ecoloop.agent import Agent

        port = int(os.environ.get("MCP_PORT", 8765))
        mcp_server.serve(port=port)
        client = mcp_client.SyncMCPClient(f"http://127.0.0.1:{port}/mcp").connect()
        agent = Agent(client, cadence_minutes=cadence)
        decide = agent.decide
        print(f"[agent] {agent.provider}/{agent.model}, {len(agent.tools)} tools", flush=True)

    report = runner.run(
        eplus_path=require("EPLUS_INSTALL_PATH"),
        idf=require("IDF_PATH"),
        epw=require("WEATHER_FILE_PATH"),
        out_dir=out,
        mode=args.mode,
        decide=decide,
        cadence_minutes=cadence,
    )
    if agent is not None:
        report.update(agent.report())
    print(json.dumps(report, indent=2))
    Path(out, "run_report.json").write_text(json.dumps(report, indent=2))
    if report.get("failed"):
        # Never exit 0 on a run that produced no usable data. A silent empty run is worse
        # than a crash, because the next step happily computes metrics over nothing.
        raise SystemExit(f"run failed: {report.get('failure_reason')}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Ctrl+C is how you stop a replay or a long run once you have seen enough. Python's
        # default is a traceback, which reads as a crash on a demo recording. 130 is the
        # conventional exit code for terminated-by-SIGINT.
        print("\n  stopped.", flush=True)
        raise SystemExit(130) from None
