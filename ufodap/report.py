"""Session report: one self-contained HTML page written when a session ends."""
import html
import os
from collections import Counter

from .recorder import utc_iso

CSS = """
body{background:#04070b;color:#d3e4ef;font:14px "Bahnschrift","Segoe UI",sans-serif;margin:0;padding:32px 40px}
h1{font-size:30px;letter-spacing:6px;margin:0}h2{font-size:12px;letter-spacing:3px;color:#3cc8f5;margin:30px 0 10px}
.sub{color:#6d879b;letter-spacing:2px;font-size:12px}.mono{font-family:Consolas,monospace}
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-top:20px}
.kpi{background:#08111a;border:1px solid #15293a;border-radius:4px;padding:10px 12px}
.kpi small{display:block;color:#6d879b;font-size:10px;letter-spacing:1.5px}.kpi b{font:500 24px Consolas,monospace}
.kpi.hot b{color:#ff4d5e}
table{width:100%;border-collapse:collapse;font:12.5px Consolas,monospace}
th{text-align:left;font:10px "Bahnschrift",sans-serif;letter-spacing:1.5px;color:#6d879b;padding:6px;border-bottom:1px solid #1f3d55}
td{padding:6px;border-bottom:1px solid #0e1d29;vertical-align:middle}
td img{width:150px;border:1px solid #1f3d55;border-radius:3px;display:block}
.tag{font-size:10px;padding:2px 6px;border:1px solid currentColor;border-radius:2px;margin-right:4px;color:#6d879b}
.tag.UNID,.tag.SHARPTURN{color:#ff4d5e}.tag.TRI{color:#e06cff}.tag.ADSB{color:#3ddc84}.tag.SIM{color:#ffb020}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:24px}.row{display:grid;grid-template-columns:170px 1fr;padding:3px 0;border-bottom:1px solid #0e1d29}
.row span:first-child{color:#6d879b;font-size:11px;letter-spacing:1px}.bar{height:8px;background:#3cc8f5;border-radius:2px;display:inline-block;vertical-align:middle;margin-right:8px}
.foot{margin-top:36px;color:#3c5366;font-size:11px}
@media print{body{background:#fff;color:#000}.kpi,td img{border-color:#999}.kpi{background:#fff}.sub,.kpi small,th,.row span:first-child{color:#444}}
"""


def build(data_dir, slug, project, session, events, cfg, mode, log_lines, simulated):
    """Write the report and return its path relative to data_dir."""
    e = html.escape
    out_dir = os.path.join(data_dir, "projects", slug, "reports")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, session["id"] + ".html")
    dur = session["end"] - session["start"]
    classes = Counter()
    for ev in events:
        for t in ev.get("targets", []):
            classes[(t.get("classification") or "UNKNOWN").split(" ")[0]] += 1
    unid = sum(1 for ev in events if "UNID" in ev.get("tags", []))
    tri = sum(1 for ev in events if "TRI" in ev.get("tags", []))
    turns = sum(1 for ev in events if "SHARPTURN" in ev.get("tags", []))
    rec_s = sum(ev.get("duration_s", 0) for ev in events)
    kpi = lambda label, val, hot=False: f'<div class="kpi {"hot" if hot else ""}"><small>{label}</small><b>{val}</b></div>'
    rows = []
    for ev in events:
        rel = os.path.relpath(os.path.join(data_dir, ev["dir"]), out_dir).replace(os.sep, "/")
        thumb = f'<a href="{rel}/{e(ev["video"])}"><img src="{rel}/thumb.jpg" alt=""></a>' if ev.get("thumb") and ev.get("video") \
            else (f'<img src="{rel}/thumb.jpg" alt="">' if ev.get("thumb") else "")
        tg = "".join(f'<span class="tag {e(t)}">{e(t)}</span>' for t in ev.get("tags", []))
        cls = ", ".join(sorted({t.get("classification") or "?" for t in ev.get("targets", [])})) or "—"
        tr = ev.get("triangulation")
        rows.append(f"<tr><td>{thumb}</td><td>{e(ev['id'])}<br><span style='color:#6d879b'>{e(ev['start_utc'][11:19])}Z · "
                    f"{ev.get('duration_s', 0):.0f}s</span></td><td>{tg}</td><td>{e(cls)}</td>"
                    f"<td>{(str(tr['alt_msl_m'][0]) + '–' + str(tr['alt_msl_m'][1]) + ' m') if tr else '—'}</td>"
                    f"<td>{(str(tr['max_speed_mps']) + ' m/s') if tr else '—'}</td><td>{e(ev.get('reason', ''))}</td></tr>")
    maxc = max(classes.values()) if classes else 1
    cls_html = "".join(f'<div class="row"><span>{e(k)}</span><span><i class="bar" style="width:{int(180 * v / maxc)}px"></i>{v}</span></div>'
                       for k, v in classes.most_common()) or '<div class="sub">No targets tracked.</div>'
    sites = "".join(f'<div class="row"><span>SITE {e(k)} · {e(s["name"])}</span><span class="mono">{s["lat"]:.5f}, {s["lon"]:.5f} · {s["alt_m"]:.0f} m</span></div>'
                    for k, s in cfg["sites"].items() if mode != "single" or k == cfg["cameras"][0]["site"])
    notes = "".join(f'<div class="row"><span>{e(l["utc"][11:19])}Z</span><span>{e(l["msg"])}</span></div>'
                    for l in log_lines if l["src"] == "OPERATOR")
    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{e(session['id'])} · {e(project.get('name', ''))}</title>
<style>{CSS}</style></head><body>
<div class="sub">UFO DAP · SESSION REPORT{' · SIMULATED DATA' if simulated else ''}</div>
<h1>{e(project.get('name', 'Untitled Project')).upper()}</h1>
<div class="sub mono">{e(session['id'])} · {utc_iso(session['start'])[:19]}Z → {utc_iso(session['end'])[11:19]}Z ·
 {'SINGLE CAMERA' if mode == 'single' else 'TWO-SITE TRIANGULATION'}</div>
<div class="kpis">{kpi('DURATION', f'{int(dur // 3600):02d}:{int(dur // 60) % 60:02d}:{int(dur) % 60:02d}')}{kpi('EVENTS', len(events))}
{kpi('UNIDENTIFIED', unid, unid > 0)}{kpi('TRIANGULATED', tri)}{kpi('SHARP TURNS', turns, turns > 0)}{kpi('RECORDED', f'{rec_s / 60:.1f} min')}</div>
<h2>EVENTS</h2>
{'<table><thead><tr><th></th><th>EVENT</th><th>TAGS</th><th>CLASSIFICATION</th><th>ALTITUDE</th><th>MAX SPEED</th><th>TRIGGER</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>' if rows else '<div class="sub">No events were recorded in this session.</div>'}
<div class="grid2"><div><h2>WHAT WAS TRACKED</h2>{cls_html}</div>
<div><h2>SITE</h2><div class="row"><span>OPERATOR</span><span>{e(project.get('operator') or '—')}</span></div>
<div class="row"><span>LOCATION</span><span>{e(project.get('location') or '—')}</span></div>{sites}
<div class="row"><span>NOTES</span><span>{e(project.get('notes') or '—')}</span></div></div></div>
{'<h2>OPERATOR NOTES</h2>' + notes if notes else ''}
<div class="foot">Generated by UFO DAP {utc_iso(session['end'])[:19]}Z. Thumbnails link to the recorded video; full data for every event is in its folder.</div>
</body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return os.path.relpath(path, data_dir).replace(os.sep, "/")
