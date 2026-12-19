"""The backtest scoreboard: one HTML page (charts + tables) built from the `backtests` table.

`collect(con)` returns plain data (latest result per model / part / horizon, the experiment log, the split);
`render(data)` turns it into a self-contained page (inline SVG drawn by a small script, light and dark themes,
hover tooltips, a table view of every chart). scripts/backtest.py writes it to docs/private/ (private: it can sit
next to league notes). No league, team or manager names are in the data.
"""
import json
from datetime import datetime

# Section 5 targets of the rebuild brief, checked on the latest validation run.
TARGETS = {"bias_abs": 0.3, "coverage": (75.0, 85.0)}


def collect(con, split: dict | None = None, holdout_opened: dict | None = None, now: datetime | None = None) -> dict:
    has_bt = con.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtests'").fetchone()
    rows = [dict(r) for r in con.execute(
        "SELECT bt_id, at, label, model, params, part, horizon, seasons, weeks, baseline, n_games, metrics, note "
        "FROM backtests ORDER BY bt_id")] if has_bt else []
    for r in rows:
        r["metrics"] = json.loads(r["metrics"])
        r["params"] = json.loads(r["params"] or "{}")
        r["seasons"] = json.loads(r["seasons"] or "[]")
        r["weeks"] = json.loads(r["weeks"] or "[]")
    order = []
    for r in rows:
        if r["model"] not in order:
            order.append(r["model"])
    latest: dict = {}
    for r in rows:      # latest per (model, part, horizon, seasons)
        latest[(r["model"], r["part"], r["horizon"], tuple(r["seasons"]))] = r
    log = [{k: r[k] for k in ("bt_id", "at", "label", "model", "part", "horizon", "seasons", "n_games", "note",
                              "baseline")}
           | {"mae": r["metrics"].get("mae"), "weekly_err": r["metrics"].get("weekly_err"),
              "bias": r["metrics"].get("bias"), "ranking_pool": (r["metrics"].get("ranking") or {}).get("ranking_pool")}
           for r in rows]
    return {"built": (now or datetime.now()).isoformat(timespec="minutes"), "models": order,
            "latest": list(latest.values()), "log": log, "split": split or {}, "holdout_opened": holdout_opened or {},
            "targets": TARGETS, "replay": collect_replays(con), "moves": collect_move_replays(con)}


def collect_replays(con) -> dict:
    """Lineup replays (engine/replay.py): latest per (policy, part, team scope) and the log."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'lineup_replays'").fetchone():
        return {"latest": [], "log": []}
    rows = [dict(r) for r in con.execute(
        "SELECT rp_id, at, label, policy, params, part, season, weeks, teams, n_team_days, metrics, note "
        "FROM lineup_replays ORDER BY rp_id")]
    latest: dict = {}
    for r in rows:
        r["metrics"] = json.loads(r["metrics"])
        r["params"] = json.loads(r["params"] or "{}")
        r["weeks"] = json.loads(r["weeks"] or "[]")
        latest[(r["policy"], r["part"], r["teams"])] = r
    log = [{k: r[k] for k in ("rp_id", "at", "label", "policy", "part", "teams", "n_team_days", "note")}
           | {"fp": r["metrics"].get("fp"), "vs_actual": r["metrics"].get("vs_actual"),
              "vs_base": r["metrics"].get("vs_base"), "right_pct": r["metrics"].get("right_pct")}
           for r in rows if r["policy"] != "actual"]
    return {"latest": list(latest.values()), "log": log}


def collect_move_replays(con) -> dict:
    """Add/drop replays (engine/move_replay.py): latest per (policy, part, team scope) and the log."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'move_replays'").fetchone():
        return {"latest": [], "log": []}
    rows = [dict(r) for r in con.execute(
        "SELECT mr_id, at, label, policy, params, part, season, weeks, teams, n_team_weeks, metrics, note "
        "FROM move_replays ORDER BY mr_id")]
    latest: dict = {}
    for r in rows:
        r["metrics"] = json.loads(r["metrics"])
        r["params"] = json.loads(r["params"] or "{}")
        r["weeks"] = json.loads(r["weeks"] or "[]")
        latest[(r["policy"], r["part"], r["teams"])] = r
    log = [{k: r[k] for k in ("mr_id", "at", "label", "policy", "part", "teams", "n_team_weeks", "note")}
           | {"total": r["metrics"].get("total"), "vs_actual": r["metrics"].get("vs_actual"),
              "vs_base": r["metrics"].get("vs_base"), "adds": r["metrics"].get("adds")}
           for r in rows if r["policy"] != "actual"]
    return {"latest": list(latest.values()), "log": log}


def render(data: dict) -> str:
    return PAGE.replace("/*DATA*/null", json.dumps(data, separators=(",", ":"), default=str))


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Engine scoreboard</title>
<style>
.viz-root{color-scheme:light;--surface-1:#fff;--surface-2:#f6f6f6;--text-primary:#191919;--text-secondary:#666;--grid:#e6e6e6;
 --s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17;--s7:#6a4ce2;--s8:#ec4647;--band:#efefef}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;--surface-1:#191919;--surface-2:#222;
 --text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#333;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;
 --s7:#9887ef;--s8:#eb6263;--band:#2a2a2a}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;--surface-2:#222;--text-primary:#efefef;--text-secondary:#9c9c9c;
 --grid:#333;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--s7:#9887ef;--s8:#eb6263;--band:#2a2a2a}
body{margin:0}.viz-root{background:var(--surface-1);color:var(--text-primary);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;padding:24px;min-height:100vh}
main{max-width:1020px;margin:0 auto}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:36px 0 4px}
.sub{color:var(--text-secondary);margin:0 0 14px}.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:18px 0}
.tile{background:var(--surface-2);border-radius:10px;padding:14px}.tile .k{color:var(--text-secondary);font-size:12px}.tile .v{font-size:26px;font-weight:600}
.tile .d{font-size:12px;color:var(--text-secondary)}
svg text{fill:var(--text-primary);font-size:12px}svg .muted{fill:var(--text-secondary)}svg .grid{stroke:var(--grid)}
.legend{display:flex;flex-wrap:wrap;gap:16px;font-size:12px;color:var(--text-secondary);margin:6px 0}.legend i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px;vertical-align:-1px}
table{border-collapse:collapse;font-size:12px;width:100%}th,td{padding:4px 6px;text-align:right;border-bottom:1px solid var(--grid)}th:first-child,td:first-child{text-align:left}
th{color:var(--text-secondary);font-weight:500}th.l{text-align:left}td.l{text-align:left}
#tip{position:fixed;pointer-events:none;background:var(--surface-1);color:var(--text-primary);border:1px solid var(--grid);border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.15);display:none;max-width:300px}
details{margin-top:8px;color:var(--text-secondary)}.note{font-size:12px;color:var(--text-secondary)}
td .ci{display:block;font-size:11px}li .ci,.tile .ci{margin-left:4px}.ok::before{content:"\2713  ";}.no::before{content:"\2717  ";}
.controls{display:flex;gap:10px;align-items:center;font-size:12px;color:var(--text-secondary);margin:8px 0}
select{font:inherit;background:var(--surface-2);color:var(--text-primary);border:1px solid var(--grid);border-radius:6px;padding:3px 6px}
</style></head>
<body><div class="viz-root"><main id="app"></main><div id="tip"></div></div>
<script>
const D=/*DATA*/null;
const $=s=>document.querySelector(s), app=$("#app"), tip=$("#tip");
const COL=m=>`var(--s${(D.models.indexOf(m)%8)+1})`;
const f=(x,d=2)=>x==null||isNaN(x)?"–":(+x).toFixed(d);
const ci=(o,d=2,u="")=>o?`${f(o.v,d)}${u}<span class="note ci">[${f(o.lo,d)}, ${f(o.hi,d)}]</span>`:"–";
const sgn=(o,d=2,u="")=>o?`${o.v>=0?"+":""}${f(o.v,d)}${u}<span class="note ci">[${f(o.lo,d)}, ${f(o.hi,d)}]</span>`:"–";
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function showTip(e,html){tip.innerHTML=html;tip.style.display="block";const x=Math.min(e.clientX+14,innerWidth-310);tip.style.left=x+"px";tip.style.top=(e.clientY+14)+"px"}
function hideTip(){tip.style.display="none"}
const H=(t,a={},kids="")=>`<${t} ${Object.entries(a).map(([k,v])=>`${k}="${v}"`).join(" ")}>${kids}</${t}>`;
const sameSeasons=(r,s)=>JSON.stringify(r.seasons)===JSON.stringify(s);
const lat=(part,hz,seasons)=>D.latest.filter(r=>r.part===part&&r.horizon===hz&&(!seasons||sameSeasons(r,seasons)));
const seasonSets=[...new Set(D.latest.map(r=>JSON.stringify(r.seasons)))].map(JSON.parse);
let SEASONS=seasonSets.find(s=>s.length===1)||seasonSets[0]||[];

function header(){
  const sp=D.split||{}, ho=D.holdout_opened||{};
  const vr=lat("validation","next_day",SEASONS)[0];
  const v=vr?vr.weeks.map(w=>w.split(":")[1]):[], h=(sp.holdout||[]).map(w=>w[1]);
  return `<h1>Engine scoreboard</h1>
  <p class="sub">Walk-forward backtest: every game predicted from games of earlier days only (the decision window), scored on held-out
  matchup weeks. Built ${esc(D.built)}. Validation weeks: ${v.length?esc(v[0])+" to "+esc(v[v.length-1])+" ("+v.length+")":"–"};
  holdout (locked): ${h.map(esc).join(", ")||"–"}${Object.keys(ho).length?" · opened: "+Object.entries(ho).map(([k,t])=>esc(k)+" "+esc(t)).join(", "):" · never opened"}.</p>
  <div class="controls">Seasons scored <select id="seasonSel">${seasonSets.map(s=>`<option ${sameSeasons({seasons:s},SEASONS)?"selected":""} value='${JSON.stringify(s)}'>${s.join(" + ")}</option>`).join("")}</select>
  <span>Outcomes are conditional on playing; FP under the league's scoring as read from ESPN.</span></div>`;
}

function best(rows,key){ // lowest-error model, the baseline included
  return rows.filter(r=>r.metrics[key]).sort((x,y)=>x.metrics[key].v-y.metrics[key].v)[0]||rows[0];
}
function tiles(){
  const nd=lat("validation","next_day",SEASONS), wk=lat("validation","week",SEASONS);
  if(!nd.length) return "<p>No validation run yet.</p>";
  const base=nd.find(r=>r.model===r.baseline)||nd[0], b=best(nd,"mae");
  const bw=wk.find(r=>r.model===b.model), basew=wk.find(r=>r.model===(wk[0]||{}).baseline);
  const T=(k,v,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div></div>`;
  const m=b.metrics, bm=base.metrics, rk=bw&&bw.metrics.ranking?bw.metrics.ranking.ranking_pool:null;
  const dd=o=>o&&o.diff?`${o.diff.v>=0?"+":""}${f(o.diff.v)} vs ${esc(base.model)} [${f(o.diff.lo)}, ${f(o.diff.hi)}]`:"";
  return `<div class="tiles">
   ${T(`Per-game error · ${esc(b.model)}`,f(m.mae.v)+" FP",dd(m.mae))}
   ${T("Weekly-total error",f(m.weekly_err&&m.weekly_err.v,1)+"%",dd(m.weekly_err))}
   ${T("Ranking accuracy (pool, week ahead)",rk?f(rk.v,1)+"%":"–",rk?`pairs ordered right · ${rk.diff.v>=0?"+":""}${f(rk.diff.v,1)} pts vs baseline`:"")}
   ${T("Bias (actual − predicted), FP/game",(m.bias.v>=0?"+":"")+f(m.bias.v),Math.abs(m.bias.v)<=D.targets.bias_abs?"within ±0.3 target":"outside ±0.3 target")}
   ${T("80% range coverage",m.coverage80?f(m.coverage80.v,1)+"%":"–","target 75–85%")}
   ${T("Games scored",b.n_games.toLocaleString(),`${(m.n_player_weeks||0).toLocaleString()} player-weeks`)}
  </div>`;
}

function board(){
  const rows=D.latest.filter(r=>sameSeasons(r,SEASONS)).sort((a,b)=>b.part.localeCompare(a.part)||a.horizon.localeCompare(b.horizon)||a.metrics.mae.v-b.metrics.mae.v);
  return `<h2>Leaderboard</h2><p class="sub">Latest run of each model. Brackets: 90% bootstrap interval (players resampled; ranking: weeks resampled).
  Δ is the paired difference from the baseline on the same draws: an improvement counts only when its interval excludes 0.</p>
  <table><thead><tr><th class="l">Model</th><th class="l">Part</th><th class="l">Horizon</th><th>Games</th><th>Per-game MAE</th><th>Δ MAE</th><th>Weekly err %</th><th>Δ weekly</th>
  <th>Rank all %</th><th>Rank pool %</th><th>Bias</th><th>80% cover</th></tr></thead><tbody>
  ${rows.map(r=>{const m=r.metrics,rk=m.ranking||{};return `<tr><td><i style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${COL(r.model)};margin-right:6px"></i>${esc(r.model)}</td>
  <td class="l">${esc(r.part)}</td><td class="l">${esc(r.horizon)}</td><td>${r.n_games.toLocaleString()}</td><td>${ci(m.mae)}</td><td>${r.model===r.baseline?"base":sgn(m.mae.diff)}</td>
  <td>${ci(m.weekly_err,1)}</td><td>${r.model===r.baseline?"base":sgn(m.weekly_err&&m.weekly_err.diff,1)}</td>
  <td>${rk.ranking_all?f(rk.ranking_all.v,1):"–"}</td><td>${rk.ranking_pool?ci(rk.ranking_pool,1):"–"}</td><td>${sgn(m.bias)}</td><td>${m.coverage80?f(m.coverage80.v,1):"–"}</td></tr>`}).join("")}
  </tbody></table>`;
}

function weekChart(){
  const rows=lat("validation","next_day",SEASONS); if(!rows.length) return "";
  const W=980,Hh=280,L=48,R=16,T=14,B=46;
  const weeks=[...new Set(rows.flatMap(r=>r.metrics.per_week.map(w=>w.season+":"+w.week)))].sort();
  const vals=rows.flatMap(r=>r.metrics.per_week.map(w=>w.mae));
  const lo=Math.floor(Math.min(...vals)-0.5), hi=Math.ceil(Math.max(...vals)+0.5);
  const x=i=>L+(weeks.length<2?0:i*(W-L-R)/(weeks.length-1)), y=v=>T+(hi-v)*(Hh-T-B)/(hi-lo);
  let g="";
  for(let v=lo;v<=hi;v+=Math.max(1,Math.round((hi-lo)/5))) g+=`<line class="grid" x1="${L}" x2="${W-R}" y1="${y(v)}" y2="${y(v)}"/><text class="muted" x="${L-8}" y="${y(v)+4}" text-anchor="end">${v}</text>`;
  const step=Math.ceil(weeks.length/12);
  weeks.forEach((w,i)=>{if(i%step===0) g+=`<text class="muted" x="${x(i)}" y="${Hh-B+18}" text-anchor="middle">${w.split(":")[1].slice(5)}</text>`});
  g+=`<text class="muted" x="${L}" y="${Hh-6}">week starting (Monday)</text><text class="muted" x="${L}" y="${T-2}">FP per game, mean absolute error</text>`;
  rows.forEach(r=>{const pts=r.metrics.per_week.map(w=>[weeks.indexOf(w.season+":"+w.week),w.mae]);
    g+=`<polyline fill="none" stroke="${COL(r.model)}" stroke-width="2" points="${pts.map(([i,v])=>x(i)+","+y(v)).join(" ")}"/>`;
    pts.forEach(([i,v])=>g+=`<circle cx="${x(i)}" cy="${y(v)}" r="4" fill="${COL(r.model)}" stroke="var(--surface-1)" stroke-width="2"/>`)});
  weeks.forEach((w,i)=>g+=`<rect x="${x(i)-(W-L-R)/weeks.length/2}" y="${T}" width="${(W-L-R)/Math.max(1,weeks.length)}" height="${Hh-T-B}" fill="transparent" data-wk="${i}"/>`);
  const legend=`<div class="legend">${rows.map(r=>`<span><i style="background:${COL(r.model)}"></i>${esc(r.model)}</span>`).join("")}</div>`;
  const table=`<details><summary>Table</summary><table><tr><th>Week</th><th>Games</th>${rows.map(r=>`<th>${esc(r.model)} MAE</th><th>bias</th>`).join("")}</tr>
   ${weeks.map(w=>`<tr><td>${w}</td><td>${(rows[0].metrics.per_week.find(p=>p.season+":"+p.week===w)||{}).n||""}</td>${rows.map(r=>{const p=r.metrics.per_week.find(p=>p.season+":"+p.week===w)||{};return `<td>${f(p.mae)}</td><td>${f(p.bias)}</td>`}).join("")}</tr>`).join("")}</table></details>`;
  return `<h2>Per-game error by week</h2><p class="sub">Validation weeks, next-day horizon. Lower is better.</p>${legend}
   <svg id="wk" viewBox="0 0 ${W} ${Hh}" width="100%">${g}</svg>${table}`;
}
function wireWeek(){
  const svg=$("#wk"); if(!svg) return; const rows=lat("validation","next_day",SEASONS);
  const weeks=[...new Set(rows.flatMap(r=>r.metrics.per_week.map(w=>w.season+":"+w.week)))].sort();
  svg.querySelectorAll("rect[data-wk]").forEach(el=>{el.addEventListener("mousemove",e=>{const w=weeks[+el.dataset.wk];
    showTip(e,`<b>Week of ${w.split(":")[1]}</b><br>`+rows.map(r=>{const p=r.metrics.per_week.find(p=>p.season+":"+p.week===w);
      return p?`<i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${COL(r.model)}"></i> ${esc(r.model)}: ${f(p.mae)} MAE, bias ${p.bias>=0?"+":""}${f(p.bias)} (${p.n} games)`:""}).join("<br>"))});
    el.addEventListener("mouseleave",hideTip)});
}

const SG={all:"All games",return:"Back from absence (first 3)",teammate_out:"Teammate (30+ FP/G) out",traded:"Traded (first 10)",rookie:"Rookies",starter:"Starters",bench:"Bench"};
function biasChart(){
  const rows=lat("validation","next_day",SEASONS); if(!rows.length) return "";
  const groups=Object.keys(SG).filter(k=>rows.some(r=>(r.metrics.subgroups[k]||{})[r.model]));
  const W=980,rowH=34,L=210,R=20,T=24,Hh=T+groups.length*rowH+30;
  const all=rows.flatMap(r=>groups.map(g=>(r.metrics.subgroups[g]||{})[r.model]).filter(Boolean).flatMap(o=>[o.bias.lo,o.bias.hi]));
  const m=Math.max(1,...all.map(Math.abs))*1.1, x=v=>L+(v+m)*(W-L-R)/(2*m);
  let g=`<rect x="${x(-D.targets.bias_abs)}" y="${T-6}" width="${x(D.targets.bias_abs)-x(-D.targets.bias_abs)}" height="${groups.length*rowH+6}" fill="var(--band)"/>`;
  g+=`<line class="grid" x1="${x(0)}" x2="${x(0)}" y1="${T-6}" y2="${T+groups.length*rowH}"/>`;
  [-m,-m/2,0,m/2,m].forEach(v=>g+=`<text class="muted" x="${x(v)}" y="${T+groups.length*rowH+18}" text-anchor="middle">${v>0?"+":""}${f(v,1)}</text>`);
  g+=`<text class="muted" x="${L}" y="12">bias, FP/game (actual − predicted): right of 0 = under-predicted. Band: ±${D.targets.bias_abs} target</text>`;
  groups.forEach((k,i)=>{const yy=T+i*rowH+rowH/2; const n=(rows[0].metrics.subgroups[k]||{}).n;
    g+=`<text x="${L-10}" y="${yy+4}" text-anchor="end">${SG[k]} <tspan class="muted">(${n})</tspan></text>`;
    rows.forEach((r,j)=>{const o=(r.metrics.subgroups[k]||{})[r.model]; if(!o) return; const off=(j-(rows.length-1)/2)*8;
      g+=`<line x1="${x(o.bias.lo)}" x2="${x(o.bias.hi)}" y1="${yy+off}" y2="${yy+off}" stroke="${COL(r.model)}" stroke-width="2"/>
      <circle cx="${x(o.bias.v)}" cy="${yy+off}" r="5" fill="${COL(r.model)}" stroke="var(--surface-1)" stroke-width="2" data-t="${esc(`<b>${SG[k]}</b><br>${r.model}: bias ${o.bias.v>=0?"+":""}${f(o.bias.v)} [${f(o.bias.lo)}, ${f(o.bias.hi)}], MAE ${f(o.mae.v)} · ${n} games`)}"/>`})});
  const table=`<details><summary>Table</summary><table><tr><th>Subgroup</th><th>Games</th>${rows.map(r=>`<th>${esc(r.model)} bias</th><th>MAE</th>`).join("")}</tr>
   ${groups.map(k=>`<tr><td>${SG[k]}</td><td>${(rows[0].metrics.subgroups[k]||{}).n}</td>${rows.map(r=>{const o=(r.metrics.subgroups[k]||{})[r.model];return o?`<td>${sgn(o.bias)}</td><td>${f(o.mae.v)}</td>`:"<td>–</td><td>–</td>"}).join("")}</tr>`).join("")}</table></details>`;
  return `<h2>Bias by subgroup</h2><p class="sub">The brief's target: within ±0.3 FP/game overall and in every subgroup. Subgroups are known before tip-off.</p>
   <div class="legend">${rows.map(r=>`<span><i style="background:${COL(r.model)}"></i>${esc(r.model)}</span>`).join("")}</div>
   <svg viewBox="0 0 ${W} ${Hh}" width="100%" class="hov">${g}</svg>${table}`;
}

function checks(){
  const nd=lat("validation","next_day",SEASONS); if(!nd.length) return "";
  const b=best(nd,"mae"), m=b.metrics, t=D.targets;
  const sub=Object.entries(m.subgroups||{}).filter(([k,v])=>v[b.model]);
  const badSub=sub.filter(([k,v])=>Math.abs(v[b.model].bias.v)>t.bias_abs).map(([k])=>SG[k]||k);
  const cov=m.coverage80?m.coverage80.v:null;
  const items=[
    [Math.abs(m.bias.v)<=t.bias_abs,`Overall bias ${m.bias.v>=0?"+":""}${f(m.bias.v)} FP/game (target ±${t.bias_abs})`],
    [!badSub.length,badSub.length?`Subgroup bias outside ±${t.bias_abs}: ${badSub.join(", ")}`:"Every subgroup within target"],
    [cov!=null&&cov>=t.coverage[0]&&cov<=t.coverage[1],`80% range holds ${cov==null?"–":f(cov,1)+"%"} of games (target ${t.coverage[0]}–${t.coverage[1]}%)`],
    [b.model!==b.baseline&&m.mae.diff&&m.mae.diff.hi<0,b.model===b.baseline?`No model beats the baseline (${esc(b.baseline)}) on per-game error yet`:`Per-game error vs ${esc(b.baseline)}: Δ ${sgn(m.mae.diff)}`],
  ];
  return `<h2>Targets (rebuild brief, section 5)</h2><p class="sub">Checked on ${esc(b.model)}, validation, next-day horizon.</p>
   <ul>${items.map(([ok,s])=>`<li class="${ok?"ok":"no"}">${s}</li>`).join("")}</ul>`;
}

function logTable(){
  return `<h2>Experiment log</h2><p class="sub">Every run stored, oldest first. Hypotheses go in the note.</p>
  <table><tr><th>#</th><th class="l">When</th><th class="l">Label</th><th class="l">Model</th><th class="l">Part</th><th class="l">Horizon</th><th class="l">Seasons</th><th>Games</th><th>MAE</th><th>Δ MAE</th><th>Weekly %</th><th>Bias</th><th class="l">Note</th></tr>
  ${D.log.map(r=>`<tr><td>${r.bt_id}</td><td class="l">${esc(r.at.slice(5,16).replace("T"," "))}</td><td class="l">${esc(r.label)}</td><td class="l">${esc(r.model)}</td>
  <td class="l">${esc(r.part)}</td><td class="l">${esc(r.horizon)}</td><td class="l">${esc((r.seasons||[]).join("+"))}</td><td>${r.n_games}</td><td>${f(r.mae&&r.mae.v)}</td>
  <td>${r.model===r.baseline?"base":(r.mae&&r.mae.diff?sgn(r.mae.diff):"–")}</td><td>${f(r.weekly_err&&r.weekly_err.v,1)}</td><td>${f(r.bias&&r.bias.v)}</td><td class="l">${esc(r.note)}</td></tr>`).join("")}</table>`;
}

function replay(){
  const R=D.replay||{latest:[],log:[]}; if(!R.latest.length) return "";
  const parts=["validation","fresh","holdout"], scopes=["all","ours"];
  const order=r=>[parts.indexOf(r.part),scopes.indexOf(r.teams),r.policy==="actual"?-1:1,r.policy];
  const rows=[...R.latest].sort((a,b)=>{const x=order(a),y=order(b);for(let i=0;i<x.length;i++){if(x[i]<y[i])return -1;if(x[i]>y[i])return 1}return 0});
  const PC=p=>p==="actual"?"var(--text-secondary)":`var(--s${(["engine","engine_floor","engine_no_p","season_avg"].indexOf(p)+8)%8+1})`;
  const dot=p=>`<i style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${PC(p)};margin-right:6px"></i>`;
  const v=rows.find(r=>r.part==="validation"&&r.teams==="all"&&r.policy==="engine"), m=v?v.metrics:null;
  const T=(k,val,d)=>`<div class="tile"><div class="k">${k}</div><div class="v">${val}</div><div class="d">${d}</div></div>`;
  const tiles=m?`<div class="tiles">
   ${T("Engine vs actual lineups",(m.vs_actual.v>=0?"+":"")+f(m.vs_actual.v)+" FP/day",`per team-day [${f(m.vs_actual.lo)}, ${f(m.vs_actual.hi)}] · ${m.n_team_days} team-days`)}
   ${T("Hindsight gap closed",f(m.gap_closed.v,0)+"%",`actual ${f(m.actual_fp,1)} · best ${f(m.best_fp,1)} FP/day`)}
   ${T("Start the right player",f(m.right_pct.v,1)+"%",`contested days (${m.n_contested}); managers ${f((rows.find(r=>r.part==="validation"&&r.teams==="all"&&r.policy==="actual")||{metrics:{right_pct:{}}}).metrics.right_pct.v,1)}%`)}
   ${T("ESPN team points matched",f(m.recorded_match,1)+"%","replayed actual lineups vs ESPN's daily totals")}
  </div>`:"";
  const table=`<table><thead><tr><th class="l">Policy</th><th class="l">Part</th><th class="l">Teams</th><th>Team-days</th><th>FP/day</th><th>vs actual</th><th>vs best</th><th>Gap closed</th><th>Right %</th><th>vs base</th><th>W/L days</th></tr></thead><tbody>
  ${rows.map(r=>{const x=r.metrics,b=x.vs_base;return `<tr><td>${dot(r.policy)}${esc(r.policy)}</td><td class="l">${esc(r.part)}</td><td class="l">${esc(r.teams)}</td><td>${r.n_team_days}</td>
   <td>${f(x.fp.v,1)}</td><td>${x.vs_actual?sgn(x.vs_actual):"–"}</td><td>${sgn(x.vs_best)}</td><td>${x.gap_closed?f(x.gap_closed.v,0)+"%":"–"}</td>
   <td>${ci(x.right_pct,1)}</td><td>${b&&r.policy!==b.base?sgn(b.fp)+`<span class="note ci">vs ${esc(b.base)}</span>`:"–"}</td><td>${x.wins!=null?x.wins+"/"+x.losses:"–"}</td></tr>`}).join("")}</tbody></table>`;
  // per-week FP gained vs actual, validation, all teams
  const pw=(v&&v.metrics.per_week)||[], pols=rows.filter(r=>r.part==="validation"&&r.teams==="all"&&r.policy!=="actual").map(r=>r.policy);
  let chart="";
  if(pw.length&&pols.length){
    const W=980,Hh=240,L=48,Rr=16,Tt=14,B=40, ser=[...pols.map(p=>({p,vals:pw.map(w=>w[p]-w.actual)})),{p:"hindsight best",vals:pw.map(w=>w.best-w.actual)}];
    const all=ser.flatMap(s=>s.vals), lo=Math.min(0,...all)-1, hi=Math.max(0,...all)+1;
    const x=i=>L+(pw.length<2?0:i*(W-L-Rr)/(pw.length-1)), y=q=>Tt+(hi-q)*(Hh-Tt-B)/(hi-lo);
    let g=`<line class="grid" x1="${L}" x2="${W-Rr}" y1="${y(0)}" y2="${y(0)}"/><text class="muted" x="${L-8}" y="${y(0)+4}" text-anchor="end">0</text>`;
    [lo,hi].forEach(q=>g+=`<text class="muted" x="${L-8}" y="${y(q)+4}" text-anchor="end">${f(q,0)}</text>`);
    pw.forEach((w,i)=>g+=`<text class="muted" x="${x(i)}" y="${Hh-B+18}" text-anchor="middle">${w.week.slice(5)}</text>`);
    g+=`<text class="muted" x="${L}" y="${Tt-2}">FP per team-day vs the managers' actual lineups</text>`;
    ser.forEach(s=>{const c=s.p==="hindsight best"?"var(--text-secondary)":PC(s.p);
      g+=`<polyline fill="none" stroke="${c}" stroke-width="2" ${s.p==="hindsight best"?'stroke-dasharray="5 4"':""} points="${s.vals.map((q,i)=>x(i)+","+y(q)).join(" ")}"/>`;
      s.vals.forEach((q,i)=>g+=`<circle cx="${x(i)}" cy="${y(q)}" r="4" fill="${c}" stroke="var(--surface-1)" stroke-width="2" data-t="${esc(`<b>Week of ${pw[i].week}</b><br>${s.p}: ${q>=0?"+":""}${f(q)} FP/team-day vs actual (${pw[i].n} team-days)`)}"/>`)});
    chart=`<div class="legend">${ser.map(s=>`<span><i style="background:${s.p==="hindsight best"?"var(--text-secondary)":PC(s.p)}"></i>${esc(s.p)}</span>`).join("")}</div>
     <svg viewBox="0 0 ${W} ${Hh}" width="100%" class="hov">${g}</svg>
     <details><summary>Table</summary><table><tr><th>Week</th><th>Team-days</th><th>Actual</th><th>Best</th>${pols.map(p=>`<th>${esc(p)}</th>`).join("")}</tr>
     ${pw.map(w=>`<tr><td>${w.week}</td><td>${w.n}</td><td>${f(w.actual,1)}</td><td>${f(w.best,1)}</td>${pols.map(p=>`<td>${f(w[p],1)}</td>`).join("")}</tr>`).join("")}</table></details>`;
  }
  const log=`<details><summary>Replay log</summary><table><tr><th>#</th><th class="l">When</th><th class="l">Label</th><th class="l">Policy</th><th>Team-days</th><th>FP/day</th><th>vs actual</th><th>vs base</th><th>Right %</th><th class="l">Note</th></tr>
   ${R.log.map(r=>`<tr><td>${r.rp_id}</td><td class="l">${esc(r.at.slice(5,16).replace("T"," "))}</td><td class="l">${esc(r.label)}</td><td class="l">${esc(r.policy)}</td><td>${r.n_team_days}</td>
   <td>${f(r.fp&&r.fp.v,1)}</td><td>${r.vs_actual?sgn(r.vs_actual):"–"}</td><td>${r.vs_base&&r.policy!==r.vs_base.base?sgn(r.vs_base.fp):"–"}</td><td>${f(r.right_pct&&r.right_pct.v,1)}</td><td class="l">${esc(r.note)}</td></tr>`).join("")}</table></details>`;
  return `<h2>Lineup replay</h2><p class="sub">Every past fantasy day re-decided by each policy from what was known before the day's first tip (stats through the day before;
   P(plays) from injury tags where recorded, else the absence-streak table), scored on the actual box scores, against the managers' actual lineups and the hindsight best.
   Brackets: 90% bootstrap interval, team-weeks resampled. "Right %" = share of the hindsight-best starters also started, on contested days (more players with a game than slots).
   Managers could react to news until each tip; the engine decides before the first.</p>${tiles}${table}${chart}${log}`;
}

function moves(){
  const R=D.moves||{latest:[],log:[]}; if(!R.latest.length) return "";
  const parts=["validation","fresh","holdout"], scopes=["all","active","ours"];
  const order=r=>[parts.indexOf(r.part),scopes.indexOf(r.teams),r.policy==="actual"?-1:r.policy==="moves"?0:1,r.policy];
  const rows=[...R.latest].sort((a,b)=>{const x=order(a),y=order(b);for(let i=0;i<x.length;i++){if(x[i]<y[i])return -1;if(x[i]>y[i])return 1}return 0});
  const table=`<table><thead><tr><th class="l">Policy</th><th class="l">Part</th><th class="l">Teams</th><th>Team-weeks</th><th>Week gain</th><th>ROS gain</th><th>Total</th><th>Adds/wk</th><th>Per add</th><th>vs actual</th><th>vs base</th></tr></thead><tbody>
  ${rows.map(r=>{const x=r.metrics,b=x.vs_base;return `<tr><td class="l">${esc(r.policy)}</td><td class="l">${esc(r.part)}</td><td class="l">${esc(r.teams)}</td><td>${r.n_team_weeks}</td>
   <td>${sgn(x.week)}</td><td>${sgn(x.ros)}</td><td>${ci(x.total,1)}</td><td>${f(x.adds,2)}</td><td>${x.per_add!=null?f(x.per_add,1):"–"}</td>
   <td>${x.vs_actual?sgn(x.vs_actual):"–"}</td><td>${b&&r.policy!==b.base?sgn(b.total)+`<span class="note ci">vs ${esc(b.base)}</span>`:"–"}</td></tr>`}).join("")}</tbody></table>`;
  const log=`<details><summary>Move replay log</summary><table><tr><th>#</th><th class="l">When</th><th class="l">Label</th><th class="l">Policy</th><th>Team-weeks</th><th>Total</th><th>Adds/wk</th><th>vs actual</th><th>vs base</th><th class="l">Note</th></tr>
   ${R.log.map(r=>`<tr><td>${r.mr_id}</td><td class="l">${esc(r.at.slice(5,16).replace("T"," "))}</td><td class="l">${esc(r.label)}</td><td class="l">${esc(r.policy)}</td><td>${r.n_team_weeks}</td>
   <td>${r.total?sgn(r.total):"–"}</td><td>${f(r.adds,2)}</td><td>${r.vs_actual?sgn(r.vs_actual):"–"}</td><td>${r.vs_base&&r.policy!==r.vs_base.base?sgn(r.vs_base.total):"–"}</td><td class="l">${esc(r.note)}</td></tr>`).join("")}</table></details>`;
  return `<h2>Add/drop replay</h2><p class="sub">Each team-week replayed from Monday's roster: the engine makes its own moves day by day (stats through the day before; the pool = players on no roster),
   the managers' actual rosters, and "hold" (Monday's roster kept). IR slot changes follow the manager on every path. All paths scored with the hindsight-best lineup on actual box scores.
   Week gain = FP over hold this week; ROS gain = the end-of-week roster held for the next 14 days (never past the evaluation split) vs hold. FP per team-week; brackets: 90% bootstrap, team-weeks resampled.
   "active" = teams with 4+ adds in the span; "old_scout" = the previous bot's daily top pick for our team.</p>${table}${log}`;
}

function draw(){
  app.innerHTML=header()+tiles()+checks()+board()+weekChart()+biasChart()+replay()+moves()+logTable()+
   `<p class="note" style="margin-top:30px">Method: rolling origin by matchup week; a model is fitted only on weeks before the one it predicts. Next-day horizon = stats through the day before the game; week horizon = stats through the Sunday before the week, absences counted only if already running then. Ranking: share of same-week player pairs whose weekly totals (2+ games) are ordered right; "pool" = the ${200} best by season FP/G known at the cut-off.</p>`;
  $("#seasonSel")&&$("#seasonSel").addEventListener("change",e=>{SEASONS=JSON.parse(e.target.value);draw()});
  wireWeek();
  document.querySelectorAll("svg.hov [data-t]").forEach(el=>{el.addEventListener("mousemove",e=>showTip(e,el.dataset.t.replace(/&lt;/g,"<").replace(/&gt;/g,">")));el.addEventListener("mouseleave",hideTip)});
}
draw();
</script></body></html>
"""
