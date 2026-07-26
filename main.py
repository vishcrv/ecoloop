"""Eco-Loop entry point. Phase 0: `python main.py phase0`."""

import argparse
import json
import os
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def require(name: str) -> str:
    """Fail fast before EnergyPlus launches, not halfway through a 7-day run."""
    val = os.environ.get(name)
    if not val:
        raise SystemExit(f"missing required env var: {name} (see .env.example)")
    return val


def main():
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["phase0"])
    p.add_argument("--out", default=None)
    args = p.parse_args()

    from ecoloop import runner

    out = args.out or f"runs/phase0_{time.strftime('%Y%m%d_%H%M%S')}"
    report = runner.run(
        eplus_path=require("EPLUS_INSTALL_PATH"),
        idf=require("IDF_PATH"),
        epw=require("WEATHER_FILE_PATH"),
        out_dir=out,
        zone=os.environ.get("PHASE0_ZONE", "SPACE1-1"),
        cool_schedule=require("COOL_SETPOINT_SCHEDULE"),
    )
    print(json.dumps(report, indent=2))
    Path(out, "phase0_report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
