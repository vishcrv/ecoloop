# 1. Getting started

From nothing to a verified baseline run in about fifteen minutes, most of which is the
EnergyPlus download.

## Prerequisites

| | |
|---|---|
| Python | 3.11 or newer |
| EnergyPlus | 26.1.0 |
| Disk | ~2 GB for EnergyPlus, a few MB for runs |
| Network | Only for the LLM provider. Baseline runs are fully offline. |
| OS | Developed on Windows 11. Nothing is Windows-specific except path examples. |

You do **not** need administrator rights. EnergyPlus ships a portable zip.

## Install EnergyPlus

Download the 26.1.0 zip for your platform from
[github.com/NREL/EnergyPlus/releases](https://github.com/NREL/EnergyPlus/releases) and extract
it anywhere, for example `C:\EnergyPlus\EnergyPlus-26.1.0-6f2e40d102-Windows-x86_64`.

Verify the extracted folder contains a `pyenergyplus` directory. That package is the real-time
EMS API and it ships with the binary. **It is not on PyPI and `pip install pyenergyplus` will
not give you it.** Eco-Loop adds this directory to `sys.path` at runtime.

The bundled Python version inside EnergyPlus is irrelevant. The API is ctypes over a shared
library, so your own interpreter drives it.

## Install Eco-Loop

```powershell
git clone <your-repo-url> honeywell
cd honeywell

python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Dependencies are deliberately few: `mcp` for the protocol, `python-dotenv` for config, `httpx`
for provider calls, and `truststore` so TLS validates against the OS certificate store, which
matters behind a corporate proxy.

## Configure

```powershell
copy .env.example .env
```

Edit `.env` and set one line:

```ini
EPLUS_INSTALL_PATH=C:\EnergyPlus\EnergyPlus-26.1.0-6f2e40d102-Windows-x86_64
```

Everything else has a working default. [Configuration](03-configuration.md) explains all of
them.

## Weather file

Put a `.epw` at `models/weather.epw`. The measured results use Chicago O'Hare TMY3, available
from the [EnergyPlus weather database](https://energyplus.net/weather). The building model
`models/base.idf` is already in the repository: it is the stock `5ZoneAirCooled.idf` with the
run period narrowed to 1 to 7 July and the output variables Eco-Loop needs added.

## First run

```powershell
.venv\Scripts\python.exe main.py run --mode baseline --out runs/baseline
```

This takes under a second of wall clock for seven simulated days. Expect:

```json
{
  "mode": "baseline",
  "logged_timesteps": 672,
  "logged_rows": 3360,
  "callback_median_ms": 0.0016,
  "errors": 0,
  "failed": false,
  "actuator_route": "per_zone",
  "exit_code": 0
}
```

`logged_timesteps: 672` is the number that matters: 7 days at 15-minute timesteps. If it is 0,
see [Troubleshooting](08-troubleshooting.md).

## Confirm the numbers

```powershell
.venv\Scripts\python.exe main.py metrics runs/baseline
```

You should see `total_kwh: 920.23`, `hvac_kwh: 233.85` and `comfort_violations: 0`. That figure
is a fixed reference point. Every code change in this project is checked against it, and a
baseline that moves means something has changed that should not have.

## Verify the write path without an LLM

```powershell
.venv\Scripts\python.exe main.py run --mode hardcoded --out runs/hardcoded
.venv\Scripts\python.exe main.py metrics runs/hardcoded --against runs/baseline
```

`hardcoded` runs a six-line bang-bang rule through the full actuator path. If this produces a
different energy figure from the baseline, writes are reaching EnergyPlus.

## Add a language model

Get a free API key from [console.groq.com](https://console.groq.com), then in `.env`:

```ini
LLM_PROVIDER=openai
LLM_MODEL=llama-3.3-70b-versatile
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=gsk_your_key_here
LLM_MIN_INTERVAL_S=9
```

`LLM_PROVIDER=openai` means "any OpenAI-compatible endpoint", which is how Groq, Together,
OpenRouter and a local vLLM are all reached. Then:

```powershell
.venv\Scripts\python.exe main.py run --mode ai --cadence 120 --out runs/ai_7day
```

Budget roughly 20 minutes. Free tiers meter this loop hard, so read
[the token budget section](03-configuration.md#token-budget-and-cadence) before choosing a
cadence: picking the wrong one causes the run to exhaust its quota partway and degrade to
rule-based control.

## See the result

```powershell
.venv\Scripts\python.exe main.py metrics runs/ai_7day --against runs/baseline
.venv\Scripts\python.exe main.py dashboard runs/ai_7day --against runs/baseline
start runs\ai_7day\dashboard.html
```

## Run the tests

```powershell
.venv\Scripts\python.exe tests\test_safety.py
.venv\Scripts\python.exe tests\test_config_and_audit.py
.venv\Scripts\python.exe tests\test_degradation.py
.venv\Scripts\python.exe tests\test_mcp_roundtrip.py
.venv\Scripts\python.exe tests\test_runner.py
```

The first three need neither EnergyPlus nor an API key. The last two need EnergyPlus.
[Development](09-development.md) explains what each one guards.
