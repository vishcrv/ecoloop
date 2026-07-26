"""Deliverable 3 — the savings dashboard, as one self-contained HTML file.

Streamlit was the original plan and was dropped: a dashboard that needs a server running is a
liability in a three-minute demo video and cannot be committed as evidence. This writes a single
file with inline SVG and no scripts, so it opens from disk, survives being emailed, and renders
the same for a judge as it did here.

    python main.py dashboard runs/ai_7day --against runs/baseline

Charts are drawn by hand rather than with a plotting library. Three polylines and two axes did
not justify a dependency.
"""

import html
import sqlite3
from pathlib import Path

from ecoloop import metrics
from ecoloop.config import COMFORT_MAX_C, COMFORT_MIN_C

W, H, PAD = 900, 240, 44  # chart box; PAD leaves room for axis labels


def _hourly(rows, key):
    """Per-hour totals from 15-minute rows, taking the facility figure from ONE zone.

    Facility electricity is repeated on every zone's row, so summing all rows multiplies the
    building by five. This is the same trap the metrics module documents, and the reason the
    zone filter is here rather than in the caller.
    """
    zone = rows[0]["zone"]
    out = {}
    for r in rows:
        if r["zone"] != zone:
            continue
        out.setdefault(r["sim_time"][:8], 0.0)
        out[r["sim_time"][:8]] += float(r[key]) / 3.6e6
    return [out[k] for k in sorted(out)], sorted(out)


def _poly(values, lo, hi, colour, width=2):
    if not values or hi <= lo:
        return ""
    step = (W - 2 * PAD) / max(len(values) - 1, 1)
    pts = " ".join(
        f"{PAD + i * step:.1f},{H - PAD - (v - lo) / (hi - lo) * (H - 2 * PAD):.1f}"
        for i, v in enumerate(values)
    )
    return (f'<polyline points="{pts}" fill="none" stroke="{colour}" '
            f'stroke-width="{width}" stroke-linejoin="round"/>')


def _band(lo_v, hi_v, lo, hi, colour):
    """Shaded horizontal band, used for the comfort limits."""
    if hi <= lo:
        return ""
    y1 = H - PAD - (hi_v - lo) / (hi - lo) * (H - 2 * PAD)
    y2 = H - PAD - (lo_v - lo) / (hi - lo) * (H - 2 * PAD)
    return (f'<rect x="{PAD}" y="{y1:.1f}" width="{W - 2 * PAD}" height="{abs(y2 - y1):.1f}" '
            f'fill="{colour}" opacity="0.13"/>')


def _chart(title, series, labels, unit, extra=""):
    """series: [(name, values, colour)]"""
    flat = [v for _, vs, _ in series for v in vs]
    if not flat:
        return f"<section><h3>{html.escape(title)}</h3><p>no data</p></section>"
    lo, hi = min(flat), max(flat)
    span = hi - lo or 1.0
    lo, hi = lo - span * 0.08, hi + span * 0.08

    grid = ""
    for f in (0.0, 0.5, 1.0):
        y = H - PAD - f * (H - 2 * PAD)
        grid += (f'<line x1="{PAD}" y1="{y:.1f}" x2="{W - PAD}" y2="{y:.1f}" '
                 f'stroke="currentColor" opacity="0.14"/>'
                 f'<text x="6" y="{y + 4:.1f}" font-size="11" fill="currentColor" '
                 f'opacity="0.65">{lo + f * (hi - lo):.1f}</text>')

    # One label per simulated day, not per hour: 168 ticks is noise.
    ticks = ""
    step = (W - 2 * PAD) / max(len(labels) - 1, 1)
    for i, lab in enumerate(labels):
        if lab.endswith("00:00") or i == 0:
            x = PAD + i * step
            ticks += (f'<text x="{x:.1f}" y="{H - 14}" font-size="11" text-anchor="middle" '
                      f'fill="currentColor" opacity="0.65">{html.escape(lab[:5])}</text>')

    lines = "".join(_poly(vs, lo, hi, c) for _, vs, c in series)
    key = " ".join(
        f'<span class="k"><i style="background:{c}"></i>{html.escape(n)}</span>'
        for n, _, c in series
    )
    return f"""<section>
  <h3>{html.escape(title)} <small>{html.escape(unit)}</small></h3>
  <div class="key">{key}</div>
  <svg viewBox="0 0 {W} {H}" role="img" aria-label="{html.escape(title)}">
    {grid}{extra}{lines}{ticks}
  </svg>
</section>"""


def _decisions(db_path, run_id, limit=400):
    if run_id is None or not Path(db_path).exists():
        return "<p>No audit trail for this run.</p>"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT timestamp, zone, proposed_cooling, final_cooling, applied_cooling,"
        " was_clamped, action_source, reason FROM actions WHERE run_id=?"
        " ORDER BY id LIMIT ?", (run_id, limit)).fetchall()
    conn.close()
    if not rows:
        return "<p>No actions logged for this run.</p>"
    body = "".join(
        f"<tr class='{'clamped' if r['was_clamped'] else ''}'>"
        f"<td>{html.escape(r['timestamp'])}</td><td>{html.escape(r['zone'])}</td>"
        f"<td>{'-' if r['proposed_cooling'] is None else f'{r['proposed_cooling']:.1f}'}</td>"
        f"<td>{'-' if r['applied_cooling'] is None else f'{r['applied_cooling']:.1f}'}</td>"
        f"<td><span class='src {html.escape(r['action_source'])}'>"
        f"{html.escape(r['action_source'])}</span></td>"
        f"<td>{html.escape(r['reason'])}</td></tr>"
        for r in rows
    )
    return f"""<table>
  <thead><tr><th>sim time</th><th>zone</th><th>proposed</th><th>applied</th>
  <th>source</th><th>reason</th></tr></thead>
  <tbody>{body}</tbody></table>"""


def _cards(cmp_):
    def card(label, value, sub, good=None):
        cls = "" if good is None else (" good" if good else " bad")
        return (f'<div class="card{cls}"><div class="v">{html.escape(str(value))}</div>'
                f'<div class="l">{html.escape(label)}</div>'
                f'<div class="s">{html.escape(sub)}</div></div>')

    return "".join([
        card("total electricity saved", f"{cmp_['pct_reduction']:+.2f}%",
             f"{cmp_['kwh_saved']:.1f} kWh of {cmp_['baseline_kwh']:.0f}",
             cmp_["pct_reduction"] > 0),
        card("HVAC electricity saved", f"{cmp_['hvac_pct_reduction']:+.2f}%",
             f"{cmp_['baseline_hvac_kwh'] - cmp_['ai_hvac_kwh']:.1f} kWh of "
             f"{cmp_['baseline_hvac_kwh']:.0f}", cmp_["hvac_pct_reduction"] > 0),
        card("comfort violations", cmp_["comfort_violations_ai"],
             f"baseline {cmp_['comfort_violations_baseline']}",
             cmp_["comfort_violations_ai"] <= cmp_["comfort_violations_baseline"]),
        card("peak demand", f"{cmp_['peak_kw_ai']:.2f} kW",
             f"baseline {cmp_['peak_kw_baseline']:.2f} kW",
             cmp_["peak_kw_ai"] <= cmp_["peak_kw_baseline"]),
    ])


CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#16181d;--mut:#5c6370;--line:#e3e6ec;
--card:#f7f8fa;--good:#0a7d4a;--bad:#b3261e;--ai:#2563eb;--base:#8a8f98}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--fg:#e6e8ee;--mut:#9aa1ad;
--line:#252a33;--card:#171a21;--good:#3ecf8e;--bad:#ff6b6b;--ai:#6ea8fe;--base:#6b7280}}
*{box-sizing:border-box}
body{margin:0;padding:32px 24px 64px;background:var(--bg);color:var(--fg);
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
max-width:1000px;margin-inline:auto}
h1{font-size:23px;margin:0 0 4px} h3{font-size:15px;margin:0 0 10px;font-weight:600}
small{font-weight:400;color:var(--mut)}
.sub{color:var(--mut);margin:0 0 28px;font-size:14px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;
margin-bottom:34px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:15px}
.card .v{font-size:27px;font-weight:650;letter-spacing:-.02em}
.card.good .v{color:var(--good)} .card.bad .v{color:var(--bad)}
.card .l{font-size:13px;margin-top:3px} .card .s{font-size:12px;color:var(--mut);margin-top:2px}
section{margin-bottom:34px}
svg{width:100%;height:auto;border:1px solid var(--line);border-radius:10px;
background:var(--card);color:var(--fg)}
.key{display:flex;gap:16px;font-size:12.5px;color:var(--mut);margin-bottom:8px}
.key i{display:inline-block;width:11px;height:11px;border-radius:2px;margin-right:6px;
vertical-align:-1px}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:13px;min-width:720px}
th,td{text-align:left;padding:7px 11px;border-bottom:1px solid var(--line);
vertical-align:top;white-space:nowrap}
td:last-child{white-space:normal;color:var(--mut)}
th{font-weight:600;font-size:12px;color:var(--mut);position:sticky;top:0;background:var(--card)}
tr.clamped td{background:rgba(179,38,30,.09)}
.src{font-size:11px;padding:1px 7px;border-radius:99px;border:1px solid var(--line)}
.src.fallback,.src.watchdog_fallback{color:var(--bad);border-color:currentColor}
.src.llm{color:var(--ai);border-color:currentColor}
footer{color:var(--mut);font-size:12.5px;border-top:1px solid var(--line);padding-top:14px}
"""


def build(ai_dir, baseline_dir, out_path=None, db_path="ecoloop.db", run_id=None,
          meta: dict | None = None) -> Path:
    ai_rows = metrics.load_trace(ai_dir)
    base_rows = metrics.load_trace(baseline_dir)
    ai, base = metrics.summarize(ai_rows), metrics.summarize(base_rows)
    cmp_ = metrics.compare(base, ai)

    ai_kwh, labels = _hourly(ai_rows, "facility_electricity_j")
    base_kwh, _ = _hourly(base_rows, "facility_electricity_j")
    ai_hvac, _ = _hourly(ai_rows, "hvac_electricity_j")
    base_hvac, _ = _hourly(base_rows, "hvac_electricity_j")

    def cumulative(v):
        out, run = [], 0.0
        for x in v:
            run += x
            out.append(run)
        return out

    # Occupied-hours temperature for one representative zone, against the comfort band.
    zone = ai_rows[0]["zone"]
    ai_t = [float(r["zone_temp_c"]) for r in ai_rows if r["zone"] == zone]
    base_t = [float(r["zone_temp_c"]) for r in base_rows if r["zone"] == zone]
    t_labels = [r["sim_time"] for r in ai_rows if r["zone"] == zone]

    meta = meta or {}
    chips = " ".join(
        f"<b>{html.escape(str(k))}</b> {html.escape(str(v))}" for k, v in meta.items())

    body = f"""<h1>Eco-Loop — baseline vs AI closed-loop control</h1>
<p class="sub">EnergyPlus, {html.escape(str(ai['simulated_hours']))} simulated hours,
5 zones. Identical IDF and weather; the only difference is that the AI run writes setpoints.
{chips}</p>

<div class="cards">{_cards(cmp_)}</div>

{_chart("Cumulative building electricity", [
    ("baseline", cumulative(base_kwh), "var(--base)"),
    ("AI", cumulative(ai_kwh), "var(--ai)")], labels, "kWh, running total")}

{_chart("HVAC electricity per hour", [
    ("baseline", base_hvac, "var(--base)"),
    ("AI", ai_hvac, "var(--ai)")], labels, "kWh per hour")}

{_chart(f"Zone temperature ({zone}) against the comfort band", [
    ("baseline", base_t, "var(--base)"), ("AI", ai_t, "var(--ai)")], t_labels, "°C",
    extra=_band(COMFORT_MIN_C, COMFORT_MAX_C,
                min(ai_t + base_t) - 1, max(ai_t + base_t) + 1, "var(--good)"))}

<section><h3>Decision log <small>every setpoint the agent proposed, and why</small></h3>
<div class="wrap">{_decisions(db_path, run_id)}</div></section>

<footer>Comfort is scored only during occupied timesteps: an empty zone has no comfort
requirement. Facility electricity is recorded once per timestep and repeated on each zone's
row, so it is summed over a single zone. HVAC is the share this controller can actually move;
lights and plug loads are schedule-driven and identical in both runs.</footer>"""

    out = Path(out_path or Path(ai_dir) / "dashboard.html")
    out.write_text(
        f"<!doctype html><html lang=en><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Eco-Loop savings dashboard</title><style>{CSS}</style><body>{body}",
        encoding="utf-8",
    )
    return out
