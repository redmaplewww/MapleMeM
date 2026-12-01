"""Single-file zero-build viewer (no CDN, no bundler, works offline).

Design tokens verified via awesome-design (claude editorial stone light +
dramatic precision graphite dark): every foreground token passes WCAG 2.2 AA
(>= 4.5:1) across all surface elevations; CJK font weights capped at 600.
"""

from __future__ import annotations

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MapleMem · 跨 Agent 影子记忆工作台</title>
<style>
:root{
  color-scheme:light;
  --bg:#f6f5f2;
  --panel:#ffffff;
  --panel-2:#efece6;
  --panel-hover:#f4f2ed;
  --line:#dcdad3;
  --line-soft:#e8e6df;
  --rule:#d0cec6;
  --fg:#14171f;
  --fg-dim:#434c5e;
  --fg-faint:#555e70;
  --accent:#1d4ed8;
  --accent-ink:#1d4ed8;
  --accent-soft:rgba(29,78,216,.08);
  --accent-border:rgba(29,78,216,.28);
  --maple:#c83b2b;
  --maple-ink:#b83223;
  --maple-soft:rgba(200,59,43,.09);
  --ok:#16a34a; --ok-ink:#157347; --ok-soft:rgba(22,163,74,.10);
  --warn:#d97706; --warn-ink:#925005; --warn-soft:rgba(217,119,6,.11);
  --bad:#dc2626; --bad-ink:#c92a2a; --bad-soft:rgba(220,38,38,.09);
  --violet:#6d28d9; --violet-soft:rgba(109,40,217,.09);
  --shadow-sm:0 1px 2px rgba(20,23,31,.04);
  --shadow-lg:0 18px 48px rgba(20,23,31,.16);
  --mono:ui-monospace,SFMono-Regular,"SF Mono",Cascadia Mono,Consolas,"Liberation Mono",monospace;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei UI","Microsoft YaHei",sans-serif;
}
html[data-theme="dark"]{
  color-scheme:dark;
  --bg:#0b0e14;
  --panel:#121721;
  --panel-2:#19202e;
  --panel-hover:#161d2a;
  --line:#252f40;
  --line-soft:#1d2534;
  --rule:#2a3548;
  --fg:#f1f5f9;
  --fg-dim:#a8b5c8;
  --fg-faint:#8a99b0;
  --accent:#3b82f6;
  --accent-ink:#6ba6ff;
  --accent-soft:rgba(59,130,246,.14);
  --accent-border:rgba(96,165,250,.36);
  --maple:#e5533d;
  --maple-ink:#ff7a66;
  --maple-soft:rgba(229,83,61,.15);
  --ok:#22c55e; --ok-ink:#4ade80; --ok-soft:rgba(34,197,94,.13);
  --warn:#f59e0b; --warn-ink:#fbbf24; --warn-soft:rgba(245,158,11,.14);
  --bad:#ef4444; --bad-ink:#f87171; --bad-soft:rgba(239,68,68,.14);
  --violet:#a78bfa; --violet-soft:rgba(167,139,250,.14);
  --shadow-sm:0 1px 2px rgba(0,0,0,.28);
  --shadow-lg:0 22px 60px rgba(0,0,0,.55);
}
*{box-sizing:border-box}
html,body{height:100%}
body{
  margin:0;background:var(--bg);color:var(--fg);font-family:var(--sans);
  font-size:13px;line-height:1.55;-webkit-font-smoothing:antialiased;
}
button{font-family:inherit;font-size:12px;cursor:pointer;-webkit-appearance:none;appearance:none}
input,select,textarea{
  font-family:inherit;font-size:12px;color:var(--fg);background:var(--panel);
  border:1px solid var(--line);border-radius:6px;padding:6px 9px;outline:none;
  transition:border-color .15s,box-shadow .15s;
}
input:focus,select:focus,textarea:focus{
  border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-soft);
}
button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-thumb{background:var(--rule);border-radius:5px}
::-webkit-scrollbar-track{background:transparent}
svg.ico{width:14px;height:14px;stroke:currentColor;stroke-width:1.85;fill:none;stroke-linecap:round;stroke-linejoin:round;flex:none}

.app{display:grid;grid-template-columns:248px minmax(0,1fr) 360px;height:100vh;overflow:hidden}
.app.wide-main{grid-template-columns:248px minmax(0,1fr)}
.app.wide-main .inspector{display:none}

/* ---------- sidebar ---------- */
.sidebar{border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
.brand{padding:14px 14px 12px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px}
.brand-mark{
  width:32px;height:32px;border-radius:8px;background:var(--maple);color:#fff;
  display:grid;place-items:center;flex:none;box-shadow:0 2px 6px rgba(200,59,43,.26);
}
.brand-mark svg{width:18px;height:18px;fill:currentColor}
.brand-txt{min-width:0;flex:1}
.brand h1{margin:0;font-size:14.5px;letter-spacing:-.01em;font-weight:600;color:var(--fg);line-height:1.2}
.brand .sub{margin-top:3px;font-size:11px;color:var(--fg-faint);font-family:var(--mono);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

.status-row{
  display:flex;align-items:center;gap:7px;padding:8px 14px;border-bottom:1px solid var(--line);
  font-size:11.5px;color:var(--fg-dim);background:var(--panel-2);
}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 3px var(--ok-soft);flex:none}
.dot.off{background:var(--fg-faint);box-shadow:none}

.side-tools{padding:10px 10px 6px;display:flex;flex-direction:column;gap:6px}
.side-search{position:relative;display:flex;align-items:center}
.side-search svg.ico{position:absolute;left:8px;color:var(--fg-faint);pointer-events:none;width:13px;height:13px}
.side-search input{width:100%;padding:5px 8px 5px 26px;font-size:11.5px;background:var(--bg)}
.side-head{display:flex;align-items:center;justify-content:space-between;padding:2px 4px}
.sec-label{font-size:11px;font-weight:600;letter-spacing:.03em;color:var(--fg-faint)}
.mini-toggle{
  font-size:11px;color:var(--fg-faint);background:transparent;border:1px solid transparent;
  padding:2px 6px;border-radius:4px;display:inline-flex;align-items:center;gap:4px;
}
.mini-toggle:hover{color:var(--fg);background:var(--panel-2)}
.mini-toggle.on{color:var(--accent-ink);background:var(--accent-soft);border-color:var(--accent-border);font-weight:500}

.projects{flex:1;overflow-y:auto;padding:2px 8px 8px;min-height:0}
.proj{
  padding:7px 9px 7px 10px;border-radius:6px;cursor:pointer;display:flex;justify-content:space-between;
  gap:8px;align-items:center;border:1px solid transparent;position:relative;margin-bottom:1px;
}
.proj:hover{background:var(--panel-hover)}
.proj.active{background:var(--accent-soft);border-color:var(--accent-border)}
.proj.active::before{
  content:"";position:absolute;left:0;top:6px;bottom:6px;width:3px;border-radius:2px;background:var(--accent);
}
.proj .nm{font-size:12.5px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;color:var(--fg)}
.proj.active .nm{color:var(--accent-ink);font-weight:600}
.proj .ct{
  font-family:var(--mono);font-size:10.5px;color:var(--fg-faint);flex:none;
  background:var(--panel-2);padding:1px 6px;border-radius:10px;border:1px solid var(--line-soft);
}
.proj.active .ct{background:var(--panel);color:var(--accent-ink);border-color:var(--accent-border)}
.side-foot{padding:10px;border-top:1px solid var(--line);background:var(--panel)}

/* ---------- buttons ---------- */
.btn{
  background:var(--panel);border:1px solid var(--line);color:var(--fg);border-radius:6px;
  padding:6px 11px;font-weight:500;transition:background .14s,border-color .14s,color .14s;
  display:inline-flex;align-items:center;justify-content:center;gap:6px;white-space:nowrap;
  box-shadow:var(--shadow-sm);min-height:30px;
}
.btn:hover{background:var(--panel-2);border-color:var(--rule)}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff;box-shadow:0 1px 3px rgba(29,78,216,.24)}
.btn.primary:hover{filter:brightness(1.07)}
.btn.ghost{background:transparent;box-shadow:none}
.btn.ghost:hover{background:var(--panel-2)}
.btn.danger{color:var(--bad-ink);border-color:rgba(220,38,38,.32);background:var(--bad-soft);box-shadow:none}
.btn.danger:hover{border-color:var(--bad)}
.btn.ok{color:var(--ok-ink);border-color:rgba(22,163,74,.32);background:var(--ok-soft);box-shadow:none}
.btn.ok:hover{border-color:var(--ok)}
.btn.block{width:100%}
.btn.sm{padding:4px 9px;font-size:11.5px;min-height:26px}
.btn.active-pill{color:var(--maple-ink);background:var(--maple-soft);border-color:rgba(200,59,43,.35)}
.btn:disabled{opacity:.44;cursor:not-allowed;pointer-events:none;box-shadow:none}

/* ---------- main ---------- */
.main{display:flex;flex-direction:column;min-width:0;min-height:0;background:var(--bg)}
.topbar{
  display:flex;align-items:center;gap:10px;padding:0 16px;border-bottom:1px solid var(--line);
  background:var(--panel);height:48px;flex:none;
}
.tabs{display:flex;gap:4px;flex:1;min-width:0;align-items:center;overflow-x:auto}
.tab{
  padding:6px 12px;border-radius:6px;background:transparent;border:1px solid transparent;
  color:var(--fg-dim);font-weight:500;display:inline-flex;align-items:center;gap:6px;white-space:nowrap;
  min-height:32px;transition:background .14s,color .14s;
}
.tab:hover{color:var(--fg);background:var(--panel-hover)}
.tab.active{color:var(--accent-ink);background:var(--accent-soft);border-color:var(--accent-border);font-weight:600}
.tab .n{
  font-family:var(--mono);font-size:10.5px;color:var(--fg-faint);background:var(--panel-2);
  padding:0 6px;border-radius:10px;font-weight:500;
}
.tab.active .n{background:var(--panel);color:var(--accent-ink)}
.tab[data-tab="review"] .n.has-pending{background:var(--maple-soft);color:var(--maple-ink);font-weight:600}

.top-tools{display:flex;align-items:center;gap:6px;flex:none}
.icon-btn{
  height:30px;padding:0 9px;display:inline-flex;align-items:center;gap:5px;border-radius:6px;
  border:1px solid var(--line);background:var(--panel);color:var(--fg-dim);font-size:11.5px;font-weight:500;
}
.icon-btn:hover{color:var(--fg);background:var(--panel-2)}
.icon-btn.on{color:var(--maple-ink);background:var(--maple-soft);border-color:rgba(200,59,43,.38)}

.panel{flex:1;overflow:auto;padding:16px 18px;min-height:0}
.panel[hidden]{display:none}

.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
.search-wrap{position:relative;flex:1;min-width:200px;display:flex;align-items:center}
.search-wrap svg.ico{position:absolute;left:10px;color:var(--fg-faint);pointer-events:none}
.search-wrap input{width:100%;padding-left:31px;height:32px}
.toolbar select{height:32px}

/* ---------- tables ---------- */
.table-card{
  background:var(--panel);border:1px solid var(--line);border-radius:8px;
  overflow:hidden;box-shadow:var(--shadow-sm);
}
table{width:100%;border-collapse:collapse;font-size:12.5px;table-layout:fixed;background:var(--panel)}
th{
  text-align:left;font-weight:600;color:var(--fg-faint);font-size:11px;letter-spacing:.03em;
  padding:9px 10px;border-bottom:1px solid var(--rule);background:var(--panel-2);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}
td{
  padding:9px 10px;border-bottom:1px solid var(--line-soft);vertical-align:middle;
  overflow:hidden;text-overflow:ellipsis;color:var(--fg);
}
th + th, td + td{border-left:1px solid var(--line-soft)}
tbody tr:last-child td{border-bottom:none}
tr.row{cursor:pointer;transition:background .1s}
tr.row:hover td{background:var(--panel-hover)}
tr.row.sel td{background:var(--accent-soft)}
tr.row.sel td:first-child{box-shadow:inset 3px 0 0 var(--accent)}

.mono{font-family:var(--mono);font-size:11.5px}
.id{font-family:var(--mono);font-size:11.5px;color:var(--accent-ink);font-weight:600;white-space:nowrap}
.clip{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.clamp2{
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
  overflow:hidden;white-space:normal;word-break:break-word;line-height:1.5;
}

/* ---------- semantic chips & status ---------- */
.chip{
  display:inline-flex;align-items:center;padding:1px 7px;border-radius:5px;font-size:11px;font-weight:500;
  border:1px solid var(--line);background:var(--panel-2);color:var(--fg-dim);white-space:nowrap;
}
.chip.constraint{color:var(--bad-ink);background:var(--bad-soft);border-color:rgba(220,38,38,.28)}
.chip.decision{color:var(--accent-ink);background:var(--accent-soft);border-color:var(--accent-border)}
.chip.preference{color:var(--ok-ink);background:var(--ok-soft);border-color:rgba(22,163,74,.28)}
.chip.handoff,.chip.todo{color:var(--warn-ink);background:var(--warn-soft);border-color:rgba(217,119,6,.3)}
.chip.fact,.chip.note{color:var(--fg-dim);background:var(--panel-2);border-color:var(--line)}

.tag-mini{
  display:inline-flex;align-items:center;font-size:10.5px;padding:1px 5px;border-radius:4px;
  border:1px solid rgba(200,59,43,.3);background:var(--maple-soft);color:var(--maple-ink);
  margin-left:4px;font-weight:500;white-space:nowrap;
}
.agent-pill{
  display:inline-flex;align-items:center;gap:5px;font-family:var(--mono);font-size:11px;
  padding:2px 7px;border-radius:5px;background:var(--panel-2);border:1px solid var(--line);
  color:var(--fg-dim);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}

.st{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;color:var(--fg-dim);white-space:nowrap;font-weight:500}
.st i{width:6px;height:6px;border-radius:50%;background:var(--fg-faint);display:inline-block;flex:none}
.st.active{color:var(--ok-ink)}
.st.active i{background:var(--ok);box-shadow:0 0 0 2px var(--ok-soft)}
.st.pending{color:var(--violet)}
.st.pending i{background:var(--violet)}
.st.superseded{color:var(--warn-ink)}
.st.superseded i{background:var(--warn)}
.st.forgotten{color:var(--bad-ink)}
.st.forgotten i{background:var(--bad)}
.st.archived,.st.expired{color:var(--fg-faint)}

.files{display:flex;gap:4px;flex-wrap:wrap}
.file-chip{
  font-family:var(--mono);font-size:10.5px;padding:1px 6px;border-radius:4px;
  background:var(--panel-2);border:1px solid var(--line);color:var(--fg-dim);max-width:185px;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}

/* ---------- pulse strip ---------- */
.pulse{
  display:flex;gap:7px;align-items:center;overflow-x:auto;padding:9px 12px;border:1px solid var(--line);
  border-radius:8px;background:var(--panel);margin-bottom:12px;box-shadow:var(--shadow-sm);
}
.pulse .lead{
  font-family:var(--mono);font-size:10.5px;font-weight:600;letter-spacing:.06em;
  color:var(--maple-ink);background:var(--maple-soft);padding:2px 7px;border-radius:4px;flex:none;
}
.pulse .p{
  display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:99px;font-size:11.5px;
  border:1px solid var(--line);background:var(--panel-2);white-space:nowrap;cursor:pointer;flex:none;
}
.pulse .p:hover{border-color:var(--accent)}
.pulse .p.RUNNING{border-color:rgba(22,163,74,.4);background:var(--ok-soft);color:var(--ok-ink);font-weight:500}
.pulse .p.RECENT{border-color:rgba(217,119,6,.35);color:var(--fg-dim)}
.pulse .empty{color:var(--fg-faint);font-size:11.5px}

/* ---------- shadow preview ---------- */
.file-switch{
  display:inline-flex;gap:2px;align-items:center;flex-wrap:wrap;
  background:var(--panel-2);padding:3px;border-radius:7px;border:1px solid var(--line);
}
.file-switch .btn{
  border-color:transparent;background:transparent;box-shadow:none;min-height:26px;padding:3px 9px;
  font-family:var(--mono);font-size:11px;color:var(--fg-dim);
}
.file-switch .btn:hover{color:var(--fg)}
.file-switch .btn.active{
  background:var(--panel);border-color:var(--line);color:var(--accent-ink);font-weight:600;
  box-shadow:var(--shadow-sm);
}
.budget{
  margin:0 0 10px;padding:10px 13px;border:1px solid var(--line);border-radius:8px;
  background:var(--panel);box-shadow:var(--shadow-sm);
}
.budget .top{display:flex;justify-content:space-between;align-items:center;font-size:11.5px;color:var(--fg-dim);margin-bottom:6px}
.budget .bar{height:6px;border-radius:4px;background:var(--panel-2);overflow:hidden}
.budget .fill{height:100%;background:var(--accent);width:0;transition:width .25s}
.budget .fill.warn{background:var(--warn)}
.budget .fill.bad{background:var(--bad)}
pre.src{
  margin:0;padding:14px 16px;border:1px solid var(--line);border-radius:8px;background:var(--panel);
  font-family:var(--mono);font-size:12px;line-height:1.7;white-space:pre-wrap;word-break:break-word;
  color:var(--fg);max-height:calc(100vh - 235px);overflow:auto;box-shadow:var(--shadow-sm);
}
pre.src .md-h{color:var(--accent-ink);font-weight:600}
pre.src .md-c{color:var(--fg-faint)}
pre.src .md-id{color:var(--maple-ink);font-weight:600}

/* ---------- agents & status tab ---------- */
.stat-strip{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:12px}
.stat-tile{
  background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:11px 13px;
  box-shadow:var(--shadow-sm);
}
.stat-tile .k{font-size:11px;color:var(--fg-faint);font-weight:500}
.stat-tile .v{font-size:19px;font-weight:600;color:var(--fg);font-family:var(--mono);margin-top:3px;line-height:1.2}
.stat-tile .s{font-size:11px;color:var(--fg-dim);margin-top:3px}

.cards{display:grid;gap:12px}
.grid-2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.card{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px 16px;box-shadow:var(--shadow-sm)}
.card h3{margin:0 0 10px;font-size:13px;font-weight:600;display:flex;align-items:center;gap:8px;color:var(--fg)}

.agent-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.agent-card{
  border:1px solid var(--line);border-radius:7px;padding:11px 13px;background:var(--bg);
  display:flex;flex-direction:column;gap:6px;
}
.agent-card .top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.agent-card .nm{font-size:13px;font-weight:600;color:var(--fg)}
.agent-card .cnt{
  font-family:var(--mono);font-size:11px;font-weight:600;padding:1px 7px;border-radius:99px;
  background:var(--panel);border:1px solid var(--line);color:var(--fg-dim);
}
.agent-card .p{
  font-family:var(--mono);font-size:11px;color:var(--fg-faint);
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}

.cmd{display:flex;align-items:center;gap:8px;margin:7px 0}
.cmd code{
  flex:1;font-family:var(--mono);font-size:11.5px;background:var(--bg);border:1px solid var(--line);
  border-radius:6px;padding:7px 10px;overflow:auto;white-space:nowrap;color:var(--fg);
}
.privacy{font-size:12px;color:var(--fg-dim);line-height:1.85}
.privacy b{color:var(--fg);font-weight:600}

/* ---------- automation switches + review queue ---------- */
.auto-card{padding:12px 16px}
.auto-row{
  display:flex;align-items:center;justify-content:space-between;gap:14px;padding:12px 0;
  border-bottom:1px solid var(--line-soft);
}
.auto-row:last-of-type{border-bottom:none}
.auto-main{display:flex;align-items:flex-start;gap:12px;min-width:0}
.auto-ico{
  width:32px;height:32px;border-radius:8px;background:var(--panel-2);border:1px solid var(--line);
  display:grid;place-items:center;color:var(--fg-dim);flex:none;margin-top:1px;
}
.auto-title{font-size:13px;font-weight:600;color:var(--fg);display:flex;align-items:center;gap:8px}
.auto-sub{font-size:11.5px;color:var(--fg-dim);margin-top:2px;line-height:1.5}
.auto-actions{display:flex;align-items:center;gap:7px;flex-wrap:wrap;flex:none}
.switch{position:relative;display:inline-block;width:38px;height:22px;flex:none}
.switch input{opacity:0;width:0;height:0;position:absolute}
.switch .slider{
  position:absolute;cursor:pointer;inset:0;background:var(--panel-2);
  border:1px solid var(--rule);border-radius:22px;transition:.18s;
}
.switch .slider:before{
  content:"";position:absolute;width:16px;height:16px;left:2px;top:2px;
  background:var(--fg-faint);border-radius:50%;transition:.18s;
}
.switch input:checked + .slider{background:var(--accent);border-color:var(--accent)}
.switch input:checked + .slider:before{transform:translateX(16px);background:#fff}

.rv-item{
  border:1px solid var(--line);border-radius:8px;background:var(--panel);
  padding:12px 14px;margin-bottom:10px;box-shadow:var(--shadow-sm);
}
.rv-meta{display:flex;gap:8px;align-items:center;color:var(--fg-faint);font-size:11px;margin-bottom:8px;flex-wrap:wrap}
.rv-content{width:100%;min-height:60px;resize:vertical;margin-bottom:8px;background:var(--bg);line-height:1.55}
.rv-acts{display:flex;gap:7px;flex-wrap:wrap;justify-content:flex-end}
.cons-preview{border-top:1px dashed var(--line);margin-top:10px;padding-top:9px;font-size:11.5px;color:var(--fg-dim)}
.delta-pill{font-family:var(--mono);font-size:11px;font-weight:600;padding:1px 6px;border-radius:4px}
.delta-pill.up{color:var(--ok-ink);background:var(--ok-soft)}
.delta-pill.down{color:var(--bad-ink);background:var(--bad-soft)}

/* ---------- inspector ---------- */
.inspector{border-left:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
.insp-head{
  display:flex;align-items:center;justify-content:space-between;padding:0 14px;height:48px;
  border-bottom:1px solid var(--line);flex:none;
}
.insp-head h2{margin:0;font-size:13px;font-weight:600}
.insp-body{flex:1;overflow:auto;padding:14px;min-height:0}
.empty-hint{
  color:var(--fg-faint);font-size:12.5px;padding:34px 14px;text-align:center;line-height:1.9;
  background:var(--panel);border:1px dashed var(--line);border-radius:8px;
}
.inspector .empty-hint{background:transparent;border:none;padding:42px 12px}
.reading-box{
  padding:12px 13px;border-radius:7px;background:var(--bg);border:1px solid var(--line);
  font-size:13px;line-height:1.68;color:var(--fg);white-space:pre-wrap;word-break:break-word;margin-bottom:12px;
}
.meta-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:10px}
.field{margin-bottom:10px}
.field .lbl{font-size:11px;font-weight:600;color:var(--fg-faint);margin-bottom:3px}
.field .val{font-size:12.5px;white-space:pre-wrap;word-break:break-word;color:var(--fg)}
.field .val.mono{font-size:11.5px;color:var(--fg-dim)}

.chain{display:flex;flex-direction:column;gap:0;margin:6px 0 14px;padding:10px 11px;background:var(--bg);border:1px solid var(--line);border-radius:7px}
.chain .node{display:flex;gap:9px;align-items:flex-start;position:relative;padding-bottom:12px}
.chain .node:last-child{padding-bottom:0}
.chain .node:not(:last-child)::before{content:"";position:absolute;left:8px;top:17px;bottom:0;width:1px;background:var(--rule)}
.chain .mark{
  width:18px;height:18px;border-radius:50%;border:1px solid var(--rule);background:var(--panel);
  flex:none;display:grid;place-items:center;font-family:var(--mono);font-size:10px;color:var(--fg-faint);z-index:1;
}
.chain .node.current .mark{border-color:var(--accent);color:#fff;background:var(--accent);font-weight:600}
.chain .node.old .txt{color:var(--fg-faint);text-decoration:line-through}
.chain .txt{font-size:12px;flex:1;min-width:0;line-height:1.5}
.chain .txt .meta{font-family:var(--mono);font-size:10.5px;color:var(--fg-faint);margin-top:2px;text-decoration:none;display:inline-block}
.actions{display:flex;gap:7px;flex-wrap:wrap;margin-top:12px;padding-top:12px;border-top:1px solid var(--line-soft)}

/* ---------- modal & toast ---------- */
.mask{position:fixed;inset:0;background:rgba(15,18,26,.52);display:none;place-items:center;z-index:40;backdrop-filter:blur(2px)}
.mask.show{display:grid}
.modal{
  width:min(540px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:18px;box-shadow:var(--shadow-lg);
}
.modal h3{margin:0 0 12px;font-size:14px;font-weight:600}
.modal label{display:block;font-size:11.5px;font-weight:500;color:var(--fg-dim);margin:10px 0 4px}
.modal input,.modal select,.modal textarea{width:100%;background:var(--bg)}
.modal textarea{min-height:96px;resize:vertical;line-height:1.6}
.modal .row{display:flex;gap:8px;margin-top:16px;justify-content:flex-end}

.toast{
  position:fixed;bottom:20px;left:50%;transform:translateX(-50%) translateY(20px);opacity:0;
  background:var(--fg);color:var(--panel);border-radius:7px;padding:8px 15px;font-size:12.5px;font-weight:500;
  box-shadow:var(--shadow-lg);transition:.2s;pointer-events:none;z-index:60;
}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.toast.err{background:var(--bad);color:#fff}

@media (max-width:1200px){
  .app{grid-template-columns:220px minmax(0,1fr) 310px}
  .stat-strip{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@media (max-width:960px){
  .app{grid-template-columns:200px minmax(0,1fr)}
  .grid-2,.agent-grid{grid-template-columns:1fr}
  .inspector{display:none;position:fixed;top:0;right:0;bottom:0;width:min(390px,92vw);z-index:35;box-shadow:var(--shadow-lg)}
  .inspector.open{display:flex}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<div class="app">
  <!-- ============ LEFT SIDEBAR ============ -->
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-mark" aria-hidden="true">
        <svg viewBox="0 0 24 24"><path d="M12 2.2 9.4 7.6l-4.9-1.5 2.1 5.2-4.1 2.5 4.8 1.5-.8 3.2 4.5-1.4V21h2v-3.9l4.5 1.4-.8-3.2 4.8-1.5-4.1-2.5 2.1-5.2-4.9 1.5L12 2.2z"/></svg>
      </div>
      <div class="brand-txt">
        <h1>MapleMem</h1>
        <div class="sub" id="ver">v0.2.0 · 127.0.0.1</div>
      </div>
    </div>
    <div class="status-row"><span class="dot off" id="liveDot"></span><span id="liveTxt">连接中…</span></div>
    <div class="side-tools">
      <div class="side-search">
        <svg class="ico" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        <input id="projFilter" placeholder="筛选项目名…">
      </div>
      <div class="side-head">
        <span class="sec-label">项目工作区</span>
        <button class="mini-toggle" id="btnOnlyFacts" title="仅显示已有沉淀记忆的项目">仅看有记忆</button>
      </div>
    </div>
    <div class="projects" id="projects"></div>
    <div class="side-foot">
      <button class="btn primary block" id="btnSync">
        <svg class="ico" viewBox="0 0 24 24"><path d="M21 12a9 9 0 0 0-15.5-6.36L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 15.5 6.36L21 16"/><path d="M16 16h5v5"/></svg>
        <span>立即同步</span>
      </button>
    </div>
  </aside>

  <!-- ============ MAIN WORKBENCH ============ -->
  <main class="main">
    <div class="topbar">
      <div class="tabs">
        <button class="tab active" data-tab="facts">记忆账本<span class="n" id="nFacts">0</span></button>
        <button class="tab" data-tab="sessions">跨会话现场<span class="n" id="nSessions">0</span></button>
        <button class="tab" data-tab="review">待确认<span class="n" id="nPending">0</span></button>
        <button class="tab" data-tab="shadow">影子文件</button>
        <button class="tab" data-tab="agents">接入与状态</button>
      </div>
      <div class="top-tools">
        <button class="icon-btn" id="btnMask" title="截图脱敏模式：自动将本机用户名路径替换为 ~ 并隐藏临时 UUID 目录">
          <svg class="ico" viewBox="0 0 24 24"><path d="M12 3 4 7v6c0 5 3.4 7.8 8 9 4.6-1.2 8-4 8-9V7l-8-4z"/><path d="m9 12 2 2 4-4"/></svg>
          <span id="maskTxt">截图脱敏</span>
        </button>
        <button class="icon-btn" id="btnTheme" title="切换浅色纸感 / 深色暗夜主题">
          <svg class="ico" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>
          <span id="themeTxt">深色</span>
        </button>
      </div>
    </div>

    <!-- Tab 1: 记忆账本 -->
    <section class="panel" id="panel-facts">
      <div class="toolbar">
        <div class="search-wrap">
          <svg class="ico" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
          <input id="q" placeholder="搜索记忆（中英双语 FTS5 全文检索）">
        </div>
        <select id="fScope">
          <option value="">全部范围</option>
          <option value="project">当前项目</option>
          <option value="global">全局通用</option>
        </select>
        <select id="fKind">
          <option value="">全部类型</option>
          <option value="decision">架构决策 (decision)</option>
          <option value="constraint">约束红线 (constraint)</option>
          <option value="preference">个人偏好 (preference)</option>
          <option value="handoff">会话交接 (handoff)</option>
          <option value="fact">事实记录 (fact)</option>
          <option value="note">随手笔记 (note)</option>
        </select>
        <select id="fStatus">
          <option value="">全部状态</option>
          <option value="active">生效中 (active)</option>
          <option value="pending">待确认 (pending)</option>
          <option value="superseded">已取代 (superseded)</option>
          <option value="archived">已归档 (archived)</option>
          <option value="forgotten">已废弃 (forgotten)</option>
          <option value="expired">已过期 (expired)</option>
        </select>
        <button class="btn primary" id="btnWrite">+ 手动记一条</button>
      </div>
      <div class="table-card" id="factsCard">
        <table>
          <thead><tr>
            <th style="width:74px">短 ID</th>
            <th style="width:128px">类型与保护</th>
            <th>结论正文</th>
            <th style="width:112px">来源会话</th>
            <th style="width:94px">更新时间</th>
            <th style="width:82px">状态</th>
          </tr></thead>
          <tbody id="factsBody"></tbody>
        </table>
      </div>
      <div class="empty-hint" id="factsEmpty" hidden>当前筛选条件下暂无记忆。可点击左侧「立即同步」或右上「+ 手动记一条」。</div>
    </section>

    <!-- Tab 2: 跨会话现场 -->
    <section class="panel" id="panel-sessions" hidden>
      <div class="pulse" id="pulse"><span class="lead">LIVE 脉冲</span><span class="empty">加载中…</span></div>
      <div class="table-card" id="sessionsCard">
        <table>
          <thead><tr>
            <th style="width:108px">Agent</th>
            <th>会话标题与标识</th>
            <th style="width:250px">涉及文件</th>
            <th style="width:86px">活跃时间</th>
          </tr></thead>
          <tbody id="sessionsBody"></tbody>
        </table>
      </div>
      <div class="empty-hint" id="sessionsEmpty" hidden>暂无跨 Agent 会话记录。请确认已执行 smem init --yes 并点击左侧「立即同步」。</div>
    </section>

    <!-- Tab 3: 待确认 -->
    <section class="panel" id="panel-review" hidden>
      <div class="toolbar">
        <span class="mono" id="reviewCount" style="color:var(--fg-dim);font-weight:600">0 条待确认</span>
        <span style="font-size:11.5px;color:var(--fg-faint)">· 确认前对所有 Agent 物理隔离不可见；修改文字后确认将自动加盖「手写」保护锁</span>
        <div style="flex:1"></div>
        <button class="btn sm" id="btnReviewLearnNow">立即扫描新对话</button>
        <button class="btn sm primary" id="btnApproveAll">全部确认生效</button>
      </div>
      <div id="reviewList"></div>
      <div class="empty-hint" id="reviewEmpty">暂无待确认候选。后台「从对话中学习」会自动从近 7 天已结束对话中提炼高价值结论到这里。</div>
    </section>

    <!-- Tab 4: 影子文件 -->
    <section class="panel" id="panel-shadow" hidden>
      <div class="toolbar">
        <div class="file-switch" id="fileSwitch">
          <button class="btn sm active" data-file="MEMORY.md">MEMORY.md</button>
          <button class="btn sm" data-file="AGENTS.md">AGENTS.md</button>
          <button class="btn sm" data-file="MAP.md">MAP.md</button>
          <button class="btn sm" data-file="decisions.md">decisions.md</button>
          <button class="btn sm" data-file="LIVE_PULSE.md">LIVE_PULSE.md</button>
          <button class="btn sm" data-file="sessions/index.md">sessions/index.md</button>
          <button class="btn sm" data-file="inbox.processed.jsonl">inbox.jsonl</button>
        </div>
        <select id="selTopicFile" title="预览 1 跳模块详情卡 (.agents/topics/*.md)">
          <option value="">模块卡 (topics/*.md)…</option>
        </select>
        <div style="flex:1"></div>
        <button class="btn sm" id="btnCopyShadow">复制内容</button>
        <button class="btn sm" id="btnCompile">立即重编译</button>
        <button class="btn sm" id="btnConsume">消费 inbox</button>
      </div>
      <div class="budget" id="budgetBox">
        <div class="top"><span id="budgetName" style="font-weight:600;color:var(--fg)">MEMORY.md</span><span class="mono" id="budgetVal">— / 450 tokens</span></div>
        <div class="bar"><div class="fill" id="budgetFill"></div></div>
      </div>
      <pre class="src" id="shadowSrc">加载中…</pre>
    </section>

    <!-- Tab 5: 接入与状态 -->
    <section class="panel" id="panel-agents" hidden>
      <div class="stat-strip">
        <div class="stat-tile"><div class="k">本机已接入 Agent</div><div class="v" id="stAgents">4 / 4</div><div class="s">Claude · Codex · ZCode · AGY</div></div>
        <div class="stat-tile"><div class="k">生效中记忆</div><div class="v" id="stFacts">—</div><div class="s">0/1 跳渐进披露编译</div></div>
        <div class="stat-tile"><div class="k">跨端会话底账</div><div class="v" id="stSessions">—</div><div class="s">原生记忆 0-Token 去重复用</div></div>
        <div class="stat-tile"><div class="k">待确认学习候选</div><div class="v" id="stPending">0</div><div class="s">人工审批后写入影子文件</div></div>
      </div>

      <div class="cards">
        <div class="card auto-card">
          <h3>记忆自动化治理</h3>
          <div class="auto-row">
            <div class="auto-main">
              <div class="auto-ico" aria-hidden="true">
                <svg class="ico" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
              </div>
              <div>
                <div class="auto-title">从对话中学习</div>
                <div class="auto-sub">读完成的对话，找出值得记住的内容。每条都要你确认后 Agent 才会看到。</div>
              </div>
            </div>
            <div class="auto-actions">
              <select id="selApproval">
                <option value="review">需确认后生效</option>
                <option value="auto">自动生效</option>
              </select>
              <button class="btn sm" id="btnLearnNow">立即提取</button>
              <label class="switch"><input type="checkbox" id="swLearn"><span class="slider"></span></label>
            </div>
          </div>
          <div class="auto-row">
            <div class="auto-main">
              <div class="auto-ico" aria-hidden="true">
                <svg class="ico" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/></svg>
              </div>
              <div>
                <div class="auto-title">每晚整理</div>
                <div class="auto-sub">合并重复的记忆，归档过时的记忆。你写的和置顶的保持不变。</div>
              </div>
            </div>
            <div class="auto-actions">
              <button class="btn sm" id="btnConsPreview">预览整理</button>
              <button class="btn sm" id="btnConsRun">立即整理</button>
              <button class="btn sm" id="btnConsUndo">撤销上次整理</button>
              <label class="switch"><input type="checkbox" id="swConsolidate"><span class="slider"></span></label>
            </div>
          </div>
          <div class="auto-sub" id="consLast" style="padding-top:8px">最近整理：—</div>
          <div id="consPreview"></div>
        </div>

        <div class="card">
          <h3>本机 Agent 接入状态</h3>
          <div class="agent-grid" id="agentRows"></div>
        </div>

        <div class="grid-2">
          <div class="card">
            <h3>常用 CLI 命令</h3>
            <div class="cmd"><code>smem init --yes</code><button class="btn sm" data-copy="smem init --yes">复制</button></div>
            <div class="cmd"><code>smem sync --all --inject-agents-md</code><button class="btn sm" data-copy="smem sync --all --inject-agents-md">复制</button></div>
            <div class="cmd"><code>smem consolidate --all --dry-run</code><button class="btn sm" data-copy="smem consolidate --all --dry-run">复制</button></div>
          </div>
          <div class="card">
            <h3>本机封闭与安全红线</h3>
            <div class="privacy">
              · 仅监听本机回环 <b>127.0.0.1</b>，零外网请求、零遥测、零第三方运行依赖。<br>
              · 入库与编译前强制脱敏：自动拦截 <code>sk-</code> / <code>ghp_</code> / <code>AKIA</code> / 私钥 / 手机 / 邮箱。<br>
              · SQLite 单文件真相源：<span class="mono" id="dbPath">~/.shadow-memory/memory.sqlite</span><br>
              · 无痕卸载：<code>smem uninstall --yes</code> 自动备份并还原多端配置与 Skill。
            </div>
          </div>
        </div>

        <div class="card">
          <h3>7 天触发率与准确率观测
            <span class="mono" id="obsCutoff" style="color:var(--fg-faint);font-weight:400;font-size:11px"></span>
          </h3>
          <div style="display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:10px">
            <span class="mono" id="obsRange" style="color:var(--fg-dim);font-size:11.5px;flex:1;min-width:240px">加载中…</span>
            <div style="display:flex;gap:7px;flex:none">
              <button class="btn sm" id="btnObsStart" title="把当前时刻锁定为配置分界线，并扫一次配置前基线">锁定分界线</button>
              <button class="btn sm primary" id="btnObsScan">立即扫描观测</button>
            </div>
          </div>
          <div class="table-card" style="margin-bottom:12px">
            <table>
              <thead><tr>
                <th>核心指标</th><th style="width:110px">配置前基线</th>
                <th style="width:110px">配置后实测</th><th style="width:92px">净变化</th>
              </tr></thead>
              <tbody id="obsMetrics"></tbody>
            </table>
          </div>
          <div class="sec-label" style="padding:4px 0 6px">近 14 日分日趋势</div>
          <div class="table-card" style="margin-bottom:12px">
            <table>
              <thead><tr>
                <th style="width:88px">日期</th><th style="width:64px">阶段</th><th style="width:52px">会话</th>
                <th style="width:52px">活跃</th><th style="width:52px">触发读</th><th style="width:52px">触发写</th>
                <th style="width:64px">引用率</th><th style="width:68px">无纠偏率</th>
                <th style="width:64px">缓存命中</th>
              </tr></thead>
              <tbody id="obsDaily"></tbody>
            </table>
          </div>
          <div class="sec-label" style="padding:4px 0 6px">待人工复核 · 最近触发会话</div>
          <div id="obsPending"></div>
        </div>
      </div>
    </section>
  </main>

  <!-- ============ RIGHT INSPECTOR ============ -->
  <aside class="inspector">
    <div class="insp-head">
      <h2 id="inspTitle">检查器</h2>
      <button class="icon-btn" id="btnCloseInsp" title="关闭详情">✕</button>
    </div>
    <div class="insp-body" id="inspBody">
      <div class="empty-hint">点击左侧记忆行查看完整正文与<b>版本演进链</b>；<br>点击会话行查看摘要、末轮结论与涉及文件。</div>
    </div>
  </aside>
</div>

<!-- modal -->
<div class="mask" id="mask">
  <div class="modal">
    <h3>手动记一条记忆</h3>
    <label>结论正文（手写条目将自动加盖保护锁，永不被夜间整理归档或覆盖）</label>
    <textarea id="mContent" placeholder="简洁明确的架构决策、红线或偏好，建议 ≤200 字"></textarea>
    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px">
      <div><label>作用范围</label>
        <select id="mScope">
          <option value="project">当前项目</option>
          <option value="global">全局通用 (global)</option>
        </select>
      </div>
      <div><label>记忆类型</label>
        <select id="mKind">
          <option value="decision">架构决策 (decision)</option>
          <option value="constraint">约束红线 (constraint)</option>
          <option value="preference">个人偏好 (preference)</option>
          <option value="handoff">会话交接 (handoff)</option>
          <option value="fact">事实记录 (fact)</option>
        </select>
      </div>
      <div><label>取代旧条（可选 #短ID）</label><input id="mReplace" placeholder="#63bd40"></div>
    </div>
    <label>来源依据（可选）</label>
    <input id="mEvidence" placeholder="文件路径 / 实测数据 / 会议结论">
    <div class="row">
      <button class="btn ghost" id="mCancel">取消</button>
      <button class="btn primary" id="mSave">写入并重编译</button>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
"use strict";
const S = {
  projectId:"", tab:"facts", facts:[], sessions:[], projects:[], pending:[],
  settings:{}, shadowFile:"MEMORY.md", rawShadow:"", selectedFact:null,
  projQuery:"", onlyWithFacts:false, maskPrivacy:false, rawDbPath:"~/.shadow-memory/memory.sqlite"
};

const KIND_LABELS = {
  decision:"架构决策", constraint:"约束红线", preference:"个人偏好",
  handoff:"会话交接", todo:"待办交接", fact:"事实记录", note:"随手笔记"
};
const STATE_LABELS = {
  active:"生效中", pending:"待确认", superseded:"已取代",
  archived:"已归档", forgotten:"已废弃", expired:"已过期"
};
const UUID_DIR_RX = /^[0-9a-f]{8}-[0-9a-f]{4}-|^\d{10,}-[0-9a-f]{6,}/i;

const $ = (id) => document.getElementById(id);
const el = (tag, cls, txt) => { const n=document.createElement(tag); if(cls)n.className=cls; if(txt!==undefined)n.textContent=txt; return n; };
const esc = (s) => String(s==null?"":s).replace(/[&<>"']/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function maskPath(str){
  const raw = String(str==null?"":str);
  if(!S.maskPrivacy) return raw;
  return raw
    .replace(/[A-Za-z]:\\Users\\[^\\/]+/g, "~")
    .replace(/\/Users\/[^/]+/g, "~")
    .replace(/\/home\/[^/]+/g, "~")
    .replace(/[A-Za-z]:\\BaiduSyncdisk\\/gi, "~/Workspace/")
    .replace(/\\/g, "/");
}
function isNoiseProjName(name){
  const n = String(name||"").trim();
  if(!n) return true;
  if(UUID_DIR_RX.test(n)) return true;
  if(/^(zzg|temp|tmp|scratch|pytest)/i.test(n)) return true;
  return false;
}

async function api(path, opts){
  const r = await fetch(path, Object.assign({headers:{"Content-Type":"application/json"}}, opts||{}));
  const t = await r.text();
  let d; try{ d = t? JSON.parse(t):{}; }catch(e){ d = {ok:false, error:t}; }
  if(!r.ok || d.ok===false){ throw new Error(d.error || ("HTTP "+r.status)); }
  return d;
}
function toast(msg, isErr){
  const t=$("toast"); t.textContent=msg; t.className="toast show"+(isErr?" err":"");
  clearTimeout(t._h); t._h=setTimeout(()=>{t.className="toast"+(isErr?" err":"");},2200);
}
const ago = (s)=>{ s=Math.round(s||0); if(s<60)return "刚刚"; if(s<3600)return Math.floor(s/60)+" 分钟"; if(s<86400)return Math.floor(s/3600)+" 小时"; return Math.floor(s/86400)+" 天"; };
const qs = () => S.projectId ? ("?project_id="+encodeURIComponent(S.projectId)) : "";

/* ---------- sidebar ---------- */
async function loadStatus(){
  try{
    const d = await api("/api/status");
    $("ver").textContent = "v"+d.version+" · "+d.host+":"+d.port;
    $("liveDot").className = "dot";
    $("liveTxt").textContent = "运行中 · "+(d.counts.projects)+" 项目 / "+(d.counts.facts_active)+" 记忆";
    if(d.data && d.data.db){
      S.rawDbPath = d.data.db;
      $("dbPath").textContent = maskPath(S.rawDbPath);
    }
    if($("stFacts")) $("stFacts").textContent = String(d.counts.facts_active||0);
    if($("stSessions")) $("stSessions").textContent = String(d.counts.sessions||0);
    S.projectsRaw = d.counts;
  }catch(e){ $("liveDot").className="dot off"; $("liveTxt").textContent="离线 · "+e.message; }
}
function renderProjects(){
  const box = $("projects"); box.innerHTML="";
  const totalFacts = S.projects.reduce((a,p)=>a+(p.fact_count||0),0);
  const all = el("div","proj"+(S.projectId?"":" active"));
  all.appendChild(el("div","nm","全部项目"));
  all.appendChild(el("div","ct", totalFacts+" 记"));
  all.onclick = ()=>{ S.projectId=""; renderProjects(); refreshAll(); };
  box.appendChild(all);

  const q = S.projQuery.trim().toLowerCase();
  for(const p of S.projects){
    const rawName = p.name || p.root || "?";
    if(S.maskPrivacy && isNoiseProjName(rawName) && !(p.fact_count>0)) continue;
    if(S.onlyWithFacts && !(p.fact_count>0) && S.projectId!==p.project_id) continue;
    if(q && !rawName.toLowerCase().includes(q) && !String(p.root||"").toLowerCase().includes(q)) continue;
    const row = el("div","proj"+(S.projectId===p.project_id?" active":""));
    const dispName = S.maskPrivacy && isNoiseProjName(rawName) ? ("workspace-"+String(p.project_id).slice(0,4)) : rawName;
    const nm = el("div","nm", dispName); nm.title = maskPath(p.root);
    const fc = p.fact_count||0, sc = p.session_count||0;
    const ct = el("div","ct", fc>0 ? (fc+" 记 · "+sc) : String(sc));
    row.append(nm,ct);
    row.onclick = ()=>{ S.projectId=p.project_id; renderProjects(); refreshAll(); };
    box.appendChild(row);
  }
}
async function loadProjects(){
  const d = await api("/api/projects");
  S.projects = (d.projects || []).slice().sort((a,b)=>{
    const df = (b.fact_count||0) - (a.fact_count||0);
    if(df !== 0) return df;
    return (b.session_count||0) - (a.session_count||0);
  });
  renderProjects();
}

/* ---------- facts ---------- */
const AGENT_SHORT = {
  antigravity:"AGY", "claude-code":"Claude", codex:"Codex",
  zcode:"ZCode", "smem-backfill":"backfill", cli:"CLI", learn:"学习提炼"
};
function shortSource(agent, sid){
  const a = AGENT_SHORT[agent] || agent || "local";
  if(!sid) return a;
  const s = String(sid).replace(/^sess_/,"").slice(0,6);
  return a + "/" + s;
}
function kindChip(k){
  const lbl = KIND_LABELS[k] || k || "记录";
  return '<span class="chip '+esc(k)+'">'+esc(lbl)+'</span>';
}
function stateDot(st){
  return '<span class="st '+esc(st)+'"><i></i>'+esc(STATE_LABELS[st]||st)+'</span>';
}
async function loadFacts(){
  const p = new URLSearchParams();
  if(S.projectId) p.set("project_id", S.projectId);
  if($("q").value.trim()) p.set("q", $("q").value.trim());
  if($("fScope") && $("fScope").value) p.set("scope", $("fScope").value);
  if($("fKind").value) p.set("kind", $("fKind").value);
  if($("fStatus").value) p.set("status", $("fStatus").value);
  p.set("limit","300");
  const d = await api("/api/facts?"+p.toString());
  S.facts = d.facts||[];
  $("nFacts").textContent = S.facts.length;
  const body=$("factsBody"); body.innerHTML="";
  for(const f of S.facts){
    const tr = el("tr","row"+(S.selectedFact===f.fact_id?" sel":""));
    const srcFull = (f.source_agent||"local") + (f.source_session ? ("/"+f.source_session) : "");
    const src = shortSource(f.source_agent, f.source_session);
    const contentTxt = maskPath(f.content);
    tr.innerHTML =
      '<td class="id">#'+esc(f.fact_id.slice(0,6))+'</td>'+
      '<td>'+kindChip(f.kind)+(f.pinned?'<span class="tag-mini">置顶</span>':'')+(f.user_authored?'<span class="tag-mini">手写</span>':'')+'</td>'+
      '<td><div class="clamp2" title="'+esc(contentTxt)+'">'+esc(contentTxt)+'</div></td>'+
      '<td><span class="agent-pill" title="'+esc(S.maskPrivacy ? src : srcFull)+'">'+esc(src)+'</span></td>'+
      '<td class="mono" style="color:var(--fg-dim)">'+esc((f.updated_at||"").slice(5,16).replace("T"," "))+'</td>'+
      '<td>'+stateDot(f.status)+'</td>';
    tr.onclick = ()=>{ S.selectedFact=f.fact_id; showFact(f.fact_id); markRow(tr); };
    body.appendChild(tr);
  }
  $("factsCard").hidden = S.facts.length===0;
  $("factsEmpty").hidden = S.facts.length>0;
}
function markRow(tr){ document.querySelectorAll("#factsBody tr.sel").forEach(n=>n.classList.remove("sel")); tr.classList.add("sel"); }

/* ---------- sessions ---------- */
async function loadSessions(){
  const d = await api("/api/sessions"+qs());
  S.sessions = d.sessions||[];
  $("nSessions").textContent = S.sessions.length;
  const pulse=$("pulse"); pulse.innerHTML='<span class="lead">LIVE 脉冲</span>';
  if(!d.pulse.length) pulse.appendChild(el("span","empty","近 30 分钟内无活跃对话"));
  for(const p of d.pulse){
    const stLbl = p.state==="RUNNING" ? "进行中" : "刚活跃";
    const b = el("span","p "+p.state, stLbl+" · "+p.agent+" · "+(p.title||"未命名")+" · "+ago(p.age_seconds));
    b.onclick = ()=>showSession(p.session_key);
    pulse.appendChild(b);
  }
  const body=$("sessionsBody"); body.innerHTML="";
  for(const s of S.sessions){
    const tr=el("tr","row");
    const files=(s.touched_files||[]).slice(0,3).map(f=>'<span class="file-chip" title="'+esc(maskPath(f))+'">'+esc(f.split(/[\\/]/).pop())+'</span>').join("")
      + ((s.touched_files||[]).length>3? '<span class="file-chip">+'+(s.touched_files.length-3)+'</span>':'');
    const sidDisp = S.maskPrivacy ? String(s.session_id||"").slice(0,12) : s.session_id;
    tr.innerHTML =
      '<td><span class="agent-pill">'+esc(s.agent)+'</span></td>'+
      '<td><div class="clip" style="font-weight:500" title="'+esc(s.clean_title)+'">'+esc(s.clean_title||"(未命名会话)")+'</div>'+
        '<div class="mono" style="color:var(--fg-faint);font-size:10.5px;margin-top:2px">'+esc(sidDisp)+(s.cwd?(" · "+esc(maskPath(s.cwd))):"")+'</div></td>'+
      '<td><div class="files">'+(files||'<span style="color:var(--fg-faint)">—</span>')+'</div></td>'+
      '<td class="mono" style="color:var(--fg-dim)">'+ago(s.age_seconds)+'前</td>';
    tr.onclick = ()=>showSession(s.session_key);
    body.appendChild(tr);
  }
  $("sessionsCard").hidden = S.sessions.length===0;
  $("sessionsEmpty").hidden = S.sessions.length>0;
}

/* ---------- shadow ---------- */
function formatShadowHtml(raw){
  const masked = maskPath(raw);
  return masked.split("\n").map(line=>{
    const safe = esc(line);
    if(/^#{1,4}\s/.test(line)) return '<span class="md-h">'+safe+'</span>';
    if(/^&lt;!--.*--&gt;$/.test(safe.trim())) return '<span class="md-c">'+safe+'</span>';
    return safe.replace(/#[0-9a-f]{6}\b/g, m=>'<span class="md-id">'+m+'</span>');
  }).join("\n");
}
async function loadShadow(){
  const p = new URLSearchParams();
  if(S.projectId) p.set("project_id", S.projectId);
  p.set("file", S.shadowFile);
  try{
    const d = await api("/api/shadow?"+p.toString());
    S.rawShadow = d.exists ? (d.content||"") : "";
    $("shadowSrc").innerHTML = d.exists ? formatShadowHtml(S.rawShadow) : esc("（当前项目尚未生成该文件，可点击右上「立即重编译」）");

    const sel = $("selTopicFile");
    const topics = d.topic_files || [];
    const curVal = S.shadowFile.startsWith("topics/") ? S.shadowFile : "";
    sel.innerHTML = '<option value="">模块卡 ('+topics.length+')…</option>' +
      topics.map(tf=>'<option value="'+esc(tf)+'"'+(tf===curVal?' selected':'')+'>'+esc(tf.replace(/^topics\//,""))+'</option>').join("");

    const isMap = S.shadowFile === "MAP.md";
    const isMem = S.shadowFile === "MEMORY.md";
    const isBudgeted = isMem || isMap;
    const budget = isMap ? 1500 : 450;
    const pname = d.project_name ? (" · " + d.project_name) : "";
    $("budgetName").textContent = S.shadowFile + pname;
    if (isBudgeted) {
      $("budgetVal").textContent = (d.est_tokens||0)+" / "+budget+" tokens";
      const pct = Math.min(100, Math.round((d.est_tokens||0)/budget*100));
      const fill=$("budgetFill"); fill.style.width=pct+"%";
      fill.className = "fill"+(pct>100?" bad":(pct>85?" warn":""));
      $("budgetBox").querySelector(".bar").style.display = "";
    } else {
      $("budgetVal").textContent = (d.est_tokens||0)+" tokens · 按需 1 跳读取";
      $("budgetBox").querySelector(".bar").style.display = "none";
    }
  }catch(e){ $("shadowSrc").textContent = "读取失败："+e.message; }
}

/* ---------- agents ---------- */
async function loadAgents(){
  const d = await api("/api/agents");
  const list = d.agents || [];
  const connected = list.filter(a=>a.configured).length;
  if($("stAgents")) $("stAgents").textContent = connected+" / "+list.length;
  const box=$("agentRows"); box.innerHTML="";
  for(const a of list){
    const card = el("div","agent-card");
    const st = a.configured ? '<span class="st active"><i></i>已接入</span>'
      : (a.installed ? '<span class="st superseded"><i></i>已安装·未接入</span>'
      : '<span class="st"><i></i>未安装</span>');
    card.innerHTML =
      '<div class="top"><span class="nm">'+esc(a.label)+'</span>'+st+'</div>'+
      '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">'+
        '<div class="p" title="'+esc(maskPath(a.path))+'">'+esc(maskPath(a.path))+'</div>'+
        '<span class="cnt">'+esc(a.sessions_count)+' 会话</span>'+
      '</div>';
    box.appendChild(card);
  }
}

/* ---------- memory automation（开关②/③） ---------- */
function syncPendingBadge(cnt){
  const n = Number(cnt||0);
  $("nPending").textContent = n;
  $("nPending").classList.toggle("has-pending", n > 0);
  if($("stPending")) $("stPending").textContent = String(n);
}
async function loadSettings(){
  const d = await api("/api/settings");
  S.settings = d.settings || {};
  $("swLearn").checked = !!S.settings.learn_from_sessions;
  $("selApproval").value = S.settings.learn_approval_mode || "review";
  $("swConsolidate").checked = !!S.settings.nightly_consolidate;
  syncPendingBadge(d.pending_count || 0);
  $("btnConsUndo").disabled = !d.undoable_run_id;
  const r = (d.runs || [])[0];
  $("consLast").textContent = r
    ? ("最近整理：" + String(r.finished_at || r.started_at || "").slice(0,16).replace("T"," ") +
       " · 合并 " + (r.facts_merged||0) + " / 归档 " + (r.items_archived||0) +
       " / 压缩 " + (r.topics_compacted||0) + " / 脱水 " + (r.cards_slimmed||0) +
       (r.undone ? "（已撤销）" : ""))
    : "最近整理：尚无批次记录（可点击右侧「预览整理」体验零副作用预演）";
}
async function saveSetting(patch){
  try{ await api("/api/settings",{method:"POST",body:JSON.stringify(patch)}); await loadSettings(); }
  catch(e){ toast(e.message,true); await loadSettings(); }
}
async function loadReview(){
  const p = new URLSearchParams();
  if(S.projectId) p.set("project_id", S.projectId);
  const suffix = p.toString() ? ("?"+p.toString()) : "";
  const d = await api("/api/review"+suffix);
  S.pending = d.facts || [];
  syncPendingBadge(S.pending.length);
  $("reviewCount").textContent = S.pending.length + " 条待确认";
  const box = $("reviewList"); box.innerHTML = "";
  const projMap = Object.fromEntries(S.projects.map(x=>[x.project_id, x.name||x.project_id]));
  for(const f of S.pending){
    const item = el("div","rv-item");
    const meta = el("div","rv-meta");
    const pname = f.project_id ? (projMap[f.project_id] || f.project_id) : "全局通用";
    meta.innerHTML = '<span class="id">#'+esc(f.fact_id.slice(0,6))+'</span>' + kindChip(f.kind) +
      '<span class="agent-pill">'+esc(S.maskPrivacy && isNoiseProjName(pname) ? "workspace" : pname)+'</span>'+
      '<span class="mono">'+esc(f.source_agent||"learn")+'</span>' +
      '<span class="mono">'+esc((f.created_at||"").slice(0,16).replace("T"," "))+'</span>';
    const orig = (f.content || "").trim();
    const ta = el("textarea","rv-content"); ta.value = maskPath(f.content || "");
    const acts = el("div","rv-acts");
    const bOk = el("button","btn sm primary","确认生效");
    ta.oninput = ()=>{ bOk.textContent = ta.value.trim()!==maskPath(orig) ? "保存修改并生效" : "确认生效"; };
    bOk.onclick = ()=>decideReview(f.fact_id,"approve",ta.value);
    const bNo = el("button","btn sm danger","忽略");
    bNo.onclick = ()=>decideReview(f.fact_id,"reject");
    acts.append(bOk,bNo);
    item.append(meta,ta,acts);
    box.appendChild(item);
  }
  $("reviewEmpty").hidden = S.pending.length > 0;
  $("btnApproveAll").disabled = S.pending.length === 0;
}
async function decideReview(id, action, content){
  try{
    const body = {action, fact_id:id};
    if(content !== undefined) body.content = content;
    await api("/api/review/decide",{method:"POST",body:JSON.stringify(body)});
    toast(action==="approve" ? "已确认生效并编译" : "已忽略");
    await loadReview(); await loadSettings();
    if(S.tab==="facts") await loadFacts();
  }catch(e){ toast(e.message,true); }
}
async function learnNow(btnEl){
  const b = btnEl || $("btnLearnNow");
  const origTxt = b.textContent;
  b.disabled = true; b.textContent = "提取中…";
  try{
    const d = await api("/api/consolidate/run",{method:"POST",body:JSON.stringify({
      learn_now:true, learn_only:true, project_id:S.projectId||undefined
    })});
    toast("已提取 "+(((d.learn||{}).facts_written)||0)+" 条新候选");
    await loadSettings();
    if(S.tab==="review") await loadReview();
  }catch(e){ toast(e.message,true); }
  finally{ b.disabled=false; b.textContent=origTxt; }
}
const ACT_LABELS = {
  merge_fact:"重复合并", merge_evidence:"证据归并", merge_topic:"模块合并",
  archive_handoff:"过期归档", archive_handoff_topic:"交接归档",
  prune_dead_path:"清理死路径", compact_topic:"超量聚类", slim_card:"肥卡脱水"
};
function renderConsPreview(d){
  const box = $("consPreview"); box.innerHTML = "";
  const summary = el("div","cons-preview",
    "本轮汇总：合并 "+(d.facts_merged||0)+" · 归档 "+(d.items_archived||0)+" · 模块聚类 "+(d.topics_compacted||0)+
    " · 肥卡脱水 "+(d.cards_slimmed||0)+" · 清理死路径 "+(d.paths_cleaned||0));
  box.appendChild(summary);
  for(const it of (d.preview_actions||[]).slice(0,24)){
    const row = el("div","li");
    row.style.cssText = "padding:5px 0;border-bottom:1px solid var(--line-soft);font-size:11.5px;display:flex;gap:8px;align-items:center";
    const lbl = ACT_LABELS[it.action] || it.action || "整理";
    row.innerHTML = '<span class="chip decision">'+esc(lbl)+'</span><span class="clip">'+esc(maskPath(it.item||it.item_type||""))+'</span>';
    box.appendChild(row);
  }
}
async function consRun(dry){
  try{
    const d = await api("/api/consolidate/run",{method:"POST",body:JSON.stringify({
      dry_run:dry, project_id:S.projectId||undefined
    })});
    renderConsPreview(d);
    toast(dry ? "整理预演完成（零数据改动）" : "整理压缩完成");
    await loadSettings();
    if(!dry && S.tab==="facts") await loadFacts();
  }catch(e){ toast(e.message,true); }
}
async function consUndo(){
  try{
    const d = await api("/api/consolidate/undo",{method:"POST",body:"{}"});
    toast("已原子回滚上次整理 · 还原 "+d.items_restored+" 项");
    $("consPreview").innerHTML = "";
    await loadSettings();
    if(S.tab==="facts") await loadFacts();
  }catch(e){ toast(e.message,true); }
}

/* ---------- observe（7 天触发率 / 准确率看板） ---------- */
const obsPct = (v)=> (v===null||v===undefined||v===""||v<0) ? "—" : (Math.round(v*10)/10)+"%";
const obsNum = (v)=> (v===null||v===undefined) ? "—" : String(v);
function obsRow(label, bv, av, dv){
  return '<tr><td style="font-weight:500">'+esc(label)+'</td><td class="mono">'+bv+'</td>'+
         '<td class="mono" style="font-weight:600">'+av+'</td><td class="mono">'+dv+'</td></tr>';
}
function obsDelta(b, a, pct){
  if(b===null||b===undefined||a===null||a===undefined||b<0||a<0) return "—";
  const d = Math.round((a-b)*10)/10;
  if(d===0) return '<span style="color:var(--fg-faint)">0'+(pct?"pp":"")+'</span>';
  const txt = (d>0?"+":"")+d+(pct?"pp":"");
  if(!pct) return '<span style="color:var(--fg-dim)">'+esc(txt)+'</span>';
  const cls = d>0 ? "up" : "down";
  return '<span class="delta-pill '+cls+'">'+esc(txt)+'</span>';
}
function renderObserve(r){
  r = r || {};
  const b = r.baseline || {}, a = r.active || {};
  $("obsCutoff").textContent = r.baseline_cutoff_iso
    ? ("· 分界线 "+String(r.baseline_cutoff_iso).slice(0,16).replace("T"," "))
    : "· 未设置分界线";
  $("obsRange").textContent = "统计窗口 ±"+(r.window_days||7)+" 天 · 基线 "+(b.sessions||0)+
    " 会话 / 实测 "+(a.sessions||0)+" 会话 · 已排除评测噪声 "+((r.excluded&&r.excluded.sessions)||0)+" 会话";
  $("obsMetrics").innerHTML =
    obsRow("有效会话数", obsNum(b.sessions||0), obsNum(a.sessions||0),
           obsDelta(b.sessions||0, a.sessions||0, false)) +
    obsRow("触发读记忆率", obsPct(b.trigger_read_rate), obsPct(a.trigger_read_rate),
           obsDelta(b.trigger_read_rate, a.trigger_read_rate, true)) +
    obsRow("触发写记忆率", obsPct(b.trigger_write_rate), obsPct(a.trigger_write_rate),
           obsDelta(b.trigger_write_rate, a.trigger_write_rate, true)) +
    obsRow("已有事实引用率", obsPct(b.cited_rate), obsPct(a.cited_rate),
           obsDelta(b.cited_rate, a.cited_rate, true)) +
    obsRow("零用户纠偏率", obsPct(b.no_correction_rate), obsPct(a.no_correction_rate),
           obsDelta(b.no_correction_rate, a.no_correction_rate, true)) +
    obsRow("人工抽检准确率",
           b.audited_count ? (obsPct(b.audited_precision)+" ("+b.audited_count+")") : "—",
           a.audited_count ? (obsPct(a.audited_precision)+" ("+a.audited_count+")") : "—", "—") +
    obsRow("平均前缀缓存命中率", obsPct(b.avg_cache_hit_rate), obsPct(a.avg_cache_hit_rate),
           obsDelta(b.avg_cache_hit_rate, a.avg_cache_hit_rate, true));

  const db = $("obsDaily"); db.innerHTML = "";
  const daily = (r.daily||[]).slice(-14);
  for(const d of daily){
    const tr = document.createElement("tr");
    const isAct = d.period!=="baseline";
    tr.innerHTML = '<td class="mono">'+esc(d.date)+'</td>'+
      '<td><span class="chip '+(isAct?"decision":"")+'">'+esc(isAct?"配置后":"基线期")+'</span></td>'+
      '<td class="mono">'+esc(d.sessions)+'</td>'+
      '<td class="mono">'+esc(d.active_sessions||0)+'</td>'+
      '<td class="mono">'+esc(d.triggered_read||0)+'</td>'+
      '<td class="mono">'+esc(d.triggered_write||0)+'</td>'+
      '<td class="mono">'+obsPct(d.cited_rate)+'</td>'+
      '<td class="mono">'+obsPct(d.no_correction_rate)+'</td>'+
      '<td class="mono">'+obsPct(d.avg_cache_hit_rate)+'</td>';
    db.appendChild(tr);
  }
  if(!daily.length){
    db.innerHTML = '<tr><td colspan="9" style="color:var(--fg-faint);text-align:center;padding:18px">'+
      '暂无观测数据，点击右上「立即扫描观测」生成基线对照</td></tr>';
  }

  const box = $("obsPending"); box.innerHTML = "";
  const pending = r.pending_audit || [];
  for(const p of pending){
    const row = el("div","auto-row");
    row.style.padding = "8px 0";
    const left = el("div");
    const flags = (p.cited_fact ? "引用已存在事实" : "未引用") + " · " +
                  (p.user_correction ? "有纠偏信号" : "无纠偏");
    left.innerHTML = '<div style="font-size:12px;font-weight:500"><span class="agent-pill">'+esc(p.agent)+'</span> '+
      '<span class="mono" style="margin-left:4px">'+esc(String(p.session_id).slice(0,12))+'</span></div>'+
      '<div class="mono" style="color:var(--fg-faint);font-size:11px;margin-top:3px">'+esc(p.day)+' · '+esc(flags)+'</div>';
    const right = el("div"); right.style.display="flex"; right.style.gap="6px";
    const good = el("button","btn sm ok","✓ 准确");
    const wrong = el("button","btn sm danger","✕ 误报");
    good.onclick = ()=>obsAudit(p.session_id, "correct");
    wrong.onclick = ()=>obsAudit(p.session_id, "wrong");
    right.append(good, wrong);
    row.append(left, right);
    box.appendChild(row);
  }
  if(!pending.length){
    box.innerHTML = '<div style="color:var(--fg-faint);font-size:11.5px;padding:6px 0">'+
      '暂无待复核会话。触发记忆读写的会话将自动列于此处供一键抽检。</div>';
  }
}
async function loadObserve(){
  const d = await api("/api/observe");
  renderObserve(d.report || d);
}
async function obsAudit(sid, label){
  try{
    const d = await api("/api/observe/audit", {method:"POST", body:JSON.stringify({session_id:sid, label:label})});
    toast("已打标 "+(label==="correct"?"准确":"误报")+" · "+String(d.session_id||sid).slice(0,8));
    await loadObserve();
  }catch(e){ toast(e.message,true); }
}

/* ---------- inspector ---------- */
function openInsp(){ document.querySelector(".inspector")?.classList.add("open"); }
function clearInsp(){
  document.querySelector(".inspector")?.classList.remove("open");
  $("inspTitle").textContent="检查器";
  $("inspBody").innerHTML='<div class="empty-hint">点击左侧记忆行查看完整正文与<b>版本演进链</b>；<br>点击会话行查看摘要、末轮结论与涉及文件。</div>';
  S.selectedFact=null;
  document.querySelectorAll("#factsBody tr.sel").forEach(n=>n.classList.remove("sel"));
}
async function showFact(fid){
  openInsp();
  $("inspTitle").textContent="记忆详情";
  $("inspBody").innerHTML='<div class="empty-hint">加载中…</div>';
  try{
    const d = await api("/api/facts/"+encodeURIComponent(fid)+"/chain");
    const f = d.fact;
    const body=$("inspBody"); body.innerHTML="";

    const headBadges = el("div");
    headBadges.style.cssText = "display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:10px";
    headBadges.innerHTML = '<span class="id">#'+esc(f.fact_id.slice(0,6))+'</span>' +
      kindChip(f.kind) + stateDot(f.status) +
      (f.pinned?'<span class="tag-mini">置顶保护</span>':'') +
      (f.user_authored?'<span class="tag-mini">手写保护</span>':'');
    body.appendChild(headBadges);

    body.appendChild(el("div","reading-box", maskPath(f.content)));

    if(d.chain.length>1){
      const h = el("div","field");
      h.innerHTML='<div class="lbl">版本演进链（旧 → 新，共 '+d.chain.length+' 版）</div>';
      const chainBox = el("div","chain");
      d.chain.forEach((c,i)=>{
        const isCur = c.fact_id===f.fact_id;
        const node = el("div","node"+(isCur?" current":(i<d.chain.length-1?" old":"")));
        node.innerHTML = '<div class="mark">'+(i+1)+'</div><div class="txt">'+
          '<div>'+esc(maskPath(c.content))+'</div>'+
          '<div class="meta">#'+esc(c.fact_id.slice(0,6))+' · '+esc(KIND_LABELS[c.kind]||c.kind)+' · '+esc((c.updated_at||"").slice(0,16).replace("T"," "))+'</div></div>';
        chainBox.appendChild(node);
      });
      body.appendChild(h); body.appendChild(chainBox);
    }

    if(f.evidence) addField(body,"来源依据",maskPath(f.evidence));
    const grid = el("div","meta-grid");
    addField(grid,"来源通道",(f.source_agent||"local")+(f.source_session?(" / "+String(f.source_session).slice(0,10)):""),true);
    addField(grid,"完整 ID",f.fact_id,true);
    addField(grid,"创建时间",(f.created_at||"").slice(0,16).replace("T"," "),true);
    addField(grid,"最近更新",(f.updated_at||"").slice(0,16).replace("T"," "),true);
    body.appendChild(grid);
    if(f.supersedes_id) addField(body,"取代前序条目","#"+f.supersedes_id.slice(0,6)+" ("+f.supersedes_id+")",true);
    if(f.forget_reason) addField(body,"废弃原因",f.forget_reason);

    const acts = el("div","actions");
    const bOld = el("button","btn sm","改口取代此条");
    bOld.onclick = ()=>{ openModal(f.fact_id); };
    const bPin = el("button","btn sm"+(f.pinned?" active-pill":""), f.pinned ? "取消置顶" : "置顶保护");
    bPin.onclick = async ()=>{
      try{
        await api("/api/facts/"+encodeURIComponent(f.fact_id)+"/pin",{method:"POST",
          body:JSON.stringify({pinned:!f.pinned})});
        toast(f.pinned ? "已取消置顶" : "已加盖置顶保护锁");
        await loadFacts(); await showFact(f.fact_id);
      }catch(e){ toast(e.message,true); }
    };
    const bForget = el("button","btn sm danger", f.status==="forgotten"?"恢复生效":"废弃");
    bForget.onclick = ()=>toggleForget(f);
    acts.append(bOld,bPin,bForget);

    if(f.status==="pending"){
      const bOk = el("button","btn sm primary","确认生效");
      bOk.onclick = ()=>decideReview(f.fact_id,"approve",f.content);
      const bNo = el("button","btn sm danger","忽略");
      bNo.onclick = ()=>decideReview(f.fact_id,"reject");
      acts.append(bOk,bNo);
    }
    body.appendChild(acts);
  }catch(e){ $("inspBody").innerHTML='<div class="empty-hint">'+esc(e.message)+'</div>'; }
}
function addField(root,lbl,val,mono){
  const d=el("div","field");
  d.innerHTML='<div class="lbl">'+esc(lbl)+'</div><div class="val'+(mono?" mono":"")+'">'+esc(val)+'</div>';
  root.appendChild(d);
}
async function toggleForget(f){
  try{
    if(f.status==="forgotten" || f.status==="expired"){
      await api("/api/facts/"+encodeURIComponent(f.fact_id)+"/restore",{method:"POST",body:"{}"});
      toast("已恢复生效");
    }else{
      await api("/api/facts/"+encodeURIComponent(f.fact_id)+"/forget",{method:"POST",body:JSON.stringify({reason:"web"})});
      toast("已废弃");
    }
    await loadFacts(); await showFact(f.fact_id);
  }catch(e){ toast(e.message,true); }
}
async function showSession(key){
  const s = S.sessions.find(x=>x.session_key===key);
  if(!s){ toast("会话不在当前列表",true); return; }
  openInsp();
  $("inspTitle").textContent="会话详情";
  const body=$("inspBody"); body.innerHTML="";
  body.appendChild(el("div","reading-box", s.clean_title||"(未命名会话)"));
  const grid = el("div","meta-grid");
  addField(grid,"Agent",s.agent,true);
  addField(grid,"最近活跃",ago(s.age_seconds)+"前",true);
  body.appendChild(grid);
  addField(body,"会话 ID",S.maskPrivacy ? String(s.session_id).slice(0,12) : s.session_id,true);
  addField(body,"工作区路径",maskPath(s.cwd||"—"),true);
  if(s.summary) addField(body,"对话摘要",maskPath(s.summary));
  if(s.outcome) addField(body,"末轮结论",maskPath(s.outcome));
  if(s.next_steps) addField(body,"未完待办",maskPath(s.next_steps));
  const box=el("div","field");
  box.innerHTML='<div class="lbl">涉及文件 ('+(s.touched_files||[]).length+')</div>';
  const fl=el("div","files");
  (s.touched_files||[]).forEach(p=>fl.appendChild(el("span","file-chip",maskPath(p))));
  if(!(s.touched_files||[]).length) fl.appendChild(el("span","mono","（无）"));
  box.appendChild(fl); body.appendChild(box);
  const acts = el("div","actions");
  const bDec = el("button","btn sm primary","沉淀为架构决策");
  bDec.onclick = ()=>openModal(null, { kind:"decision", content:(s.outcome||s.summary||s.clean_title||"").slice(0,220), evidence:"会话 "+s.agent+"/"+s.session_id });
  const bHan = el("button","btn sm","沉淀为交接记忆");
  bHan.onclick = ()=>openModal(null, { kind:"handoff", content:(s.next_steps||s.outcome||s.clean_title||"").slice(0,220), evidence:"会话 "+s.agent+"/"+s.session_id });
  acts.append(bDec, bHan);
  body.appendChild(acts);
}

/* ---------- modal ---------- */
function openModal(replace, preset){
  $("mask").classList.add("show");
  const p = preset || {};
  $("mContent").value = p.content || "";
  $("mEvidence").value = p.evidence || "";
  if ($("mKind") && p.kind) $("mKind").value = p.kind;
  if ($("mScope")) $("mScope").value = p.scope || (S.projectId ? "project" : "global");
  $("mReplace").value = replace? ("#"+replace.slice(0,6)) : "";
  setTimeout(()=>$("mContent").focus(),30);
}
function closeModal(){ $("mask").classList.remove("show"); }
async function saveModal(){
  const content=$("mContent").value.trim();
  if(!content){ toast("正文不能为空",true); return; }
  const scope = $("mScope") ? $("mScope").value : "project";
  try{
    const d = await api("/api/facts",{method:"POST",body:JSON.stringify({
      content, kind:$("mKind").value, scope, evidence:$("mEvidence").value.trim(),
      project_id: scope==="global" ? undefined : (S.projectId||undefined),
      supersedes_id:$("mReplace").value.trim()||undefined
    })});
    closeModal();
    toast(d.status==="merged"?"已自动合并进相近记忆":"已写入 #"+(d.short_id||"")+"（手写保护已开启）");
    await refreshAll();
  }catch(e){ toast(e.message,true); }
}

/* ---------- theme & privacy mask ---------- */
function syncThemeBtn(){
  const isDark = document.documentElement.dataset.theme === "dark";
  $("themeTxt").textContent = isDark ? "浅色" : "深色";
}
function syncMaskBtn(){
  $("btnMask").classList.toggle("on", S.maskPrivacy);
  $("maskTxt").textContent = S.maskPrivacy ? "已脱敏" : "截图脱敏";
  $("dbPath").textContent = maskPath(S.rawDbPath);
}

/* ---------- wiring ---------- */
let refreshing=false;
async function refreshAll(){
  if(refreshing) return; refreshing=true;
  try{
    if(S.tab==="facts") await loadFacts();
    if(S.tab==="sessions") await loadSessions();
    if(S.tab==="review") await loadReview();
    if(S.tab==="shadow") await loadShadow();
    if(S.tab==="agents"){ await loadAgents(); await loadSettings(); await loadObserve(); }
  }catch(e){ toast(e.message,true); }
  finally{ refreshing=false; }
}
function switchTab(name){
  S.tab=name;
  document.querySelector(".app")?.classList.toggle("wide-main", name!=="facts" && name!=="sessions");
  document.querySelectorAll(".tab").forEach(t=>t.classList.toggle("active", t.dataset.tab===name));
  ["facts","sessions","review","shadow","agents"].forEach(k=>{ $("panel-"+k).hidden = (k!==name); });
  if(name==="sessions") loadSessions().catch(e=>toast(e.message,true));
  if(name==="review") loadReview().catch(e=>toast(e.message,true));
  if(name==="shadow") loadShadow().catch(e=>toast(e.message,true));
  if(name==="agents"){
    loadStatus().catch(()=>{});
    loadAgents().catch(e=>toast(e.message,true));
    loadSettings().catch(e=>toast(e.message,true));
    loadObserve().catch(e=>toast(e.message,true));
  }
  if(name==="facts") loadFacts().catch(e=>toast(e.message,true));
}
document.querySelectorAll(".tab").forEach(t=>t.onclick=()=>switchTab(t.dataset.tab));

$("projFilter").oninput = ()=>{ S.projQuery = $("projFilter").value; renderProjects(); };
$("btnOnlyFacts").onclick = ()=>{
  S.onlyWithFacts = !S.onlyWithFacts;
  $("btnOnlyFacts").classList.toggle("on", S.onlyWithFacts);
  renderProjects();
};

let qTimer=null;
$("q").oninput = ()=>{ clearTimeout(qTimer); qTimer=setTimeout(()=>loadFacts().catch(e=>toast(e.message,true)),200); };
if ($("fScope")) $("fScope").onchange = ()=>loadFacts().catch(e=>toast(e.message,true));
$("fKind").onchange = ()=>loadFacts().catch(e=>toast(e.message,true));
$("fStatus").onchange = ()=>loadFacts().catch(e=>toast(e.message,true));
$("btnWrite").onclick = ()=>openModal(null);
$("mCancel").onclick = closeModal;
$("mSave").onclick = saveModal;
$("mask").onclick = (e)=>{ if(e.target===$("mask")) closeModal(); };
$("btnCloseInsp").onclick = clearInsp;

document.querySelectorAll(".file-switch .btn").forEach(b=>b.onclick=()=>{
  S.shadowFile=b.dataset.file;
  document.querySelectorAll(".file-switch .btn").forEach(x=>x.classList.toggle("active",x===b));
  $("selTopicFile").value = "";
  loadShadow().catch(e=>toast(e.message,true));
});
$("selTopicFile").onchange = ()=>{
  const v = $("selTopicFile").value;
  if(!v) return;
  S.shadowFile = v;
  document.querySelectorAll(".file-switch .btn").forEach(x=>x.classList.remove("active"));
  loadShadow().catch(e=>toast(e.message,true));
};
$("btnCopyShadow").onclick = async ()=>{
  try{ await navigator.clipboard.writeText(maskPath(S.rawShadow||"")); toast("已复制当前影子文件内容"); }
  catch(e){ toast("复制失败",true); }
};
$("btnCompile").onclick = async ()=>{
  try{ await api("/api/compile",{method:"POST",body:JSON.stringify({project_id:S.projectId||undefined})});
    toast("已重编译影子文件"); await loadShadow(); }
  catch(e){ toast(e.message,true); }
};
$("btnConsume").onclick = async ()=>{
  try{ const d=await api("/api/inbox/consume",{method:"POST",body:JSON.stringify({project_id:S.projectId||undefined})});
    toast("已消费 inbox "+d.inbox.consumed+" 条"); await loadShadow(); }
  catch(e){ toast(e.message,true); }
};
$("btnSync").onclick = async ()=>{
  const b=$("btnSync"); b.disabled=true; b.querySelector("span").textContent="同步中…";
  try{ const d=await api("/api/sync",{method:"POST",body:JSON.stringify({project_id:S.projectId||undefined})});
    toast("同步完成："+((d.projects||[]).length)+" 项目，采集 "+((d.collected&&d.collected.total)||0)+" 会话");
    await loadStatus(); await loadProjects(); await refreshAll(); }
  catch(e){ toast(e.message,true); }
  finally{ b.disabled=false; b.querySelector("span").textContent="立即同步"; }
};
$("btnObsScan").onclick = async ()=>{
  const b=$("btnObsScan"); b.disabled=true; b.textContent="扫描中…";
  try{
    const d=await api("/api/observe/scan",{method:"POST",body:JSON.stringify({})});
    const rep=d.report||{};
    renderObserve(rep);
    toast("扫描完成：基线 "+((rep.baseline&&rep.baseline.sessions)||0)+
          " / 实测 "+((rep.active&&rep.active.sessions)||0)+" 会话");
  }catch(e){ toast(e.message,true); }
  finally{ b.disabled=false; b.textContent="立即扫描观测"; }
};
$("btnObsStart").onclick = async ()=>{
  if(!confirm("把当前时刻锁定为「配置分界线」？此前的 7 天将作为基线，已有的分界线和基线会被覆盖。")) return;
  try{
    const d = await api("/api/observe/scan",{method:"POST",body:JSON.stringify({reset:true})});
    renderObserve(d.report||{});
    toast("已锁定分界线，基线扫描完成");
  }catch(e){ toast(e.message,true); }
};
/* memory automation wiring */
$("swLearn").onchange = ()=>saveSetting({learn_from_sessions:$("swLearn").checked});
$("selApproval").onchange = ()=>saveSetting({learn_approval_mode:$("selApproval").value});
$("swConsolidate").onchange = ()=>saveSetting({nightly_consolidate:$("swConsolidate").checked});
$("btnLearnNow").onclick = ()=>learnNow($("btnLearnNow"));
$("btnReviewLearnNow").onclick = ()=>learnNow($("btnReviewLearnNow"));
$("btnConsPreview").onclick = ()=>consRun(true);
$("btnConsRun").onclick = ()=>consRun(false);
$("btnConsUndo").onclick = ()=>consUndo();
$("btnApproveAll").onclick = async ()=>{
  try{
    const d = await api("/api/review/decide",{method:"POST",body:JSON.stringify({
      action:"approve_all", project_id:S.projectId||undefined
    })});
    toast("已全部确认 "+d.count+" 条");
    await loadReview(); await loadSettings();
  }catch(e){ toast(e.message,true); }
};
document.querySelectorAll("[data-copy]").forEach(b=>b.onclick=async ()=>{
  try{ await navigator.clipboard.writeText(b.dataset.copy); toast("已复制命令"); }
  catch(e){ toast("复制失败，请手动选择",true); }
});
$("btnTheme").onclick = ()=>{
  const h=document.documentElement;
  h.dataset.theme = h.dataset.theme==="dark"?"light":"dark";
  syncThemeBtn();
  try{ localStorage.setItem("smem-theme",h.dataset.theme); }catch(e){}
};
$("btnMask").onclick = ()=>{
  S.maskPrivacy = !S.maskPrivacy;
  syncMaskBtn();
  try{ localStorage.setItem("smem-mask", S.maskPrivacy?"1":"0"); }catch(e){}
  renderProjects();
  refreshAll();
  if(S.selectedFact) showFact(S.selectedFact);
};

/* ---------- boot ---------- */
(function boot(){
  try{
    const t=localStorage.getItem("smem-theme");
    if(t==="dark" || t==="light") document.documentElement.dataset.theme=t;
    S.maskPrivacy = localStorage.getItem("smem-mask")==="1";
  }catch(e){}
  syncThemeBtn();
  syncMaskBtn();
  loadStatus().catch(()=>{});
  loadSettings().catch(()=>{});
  loadProjects().then(()=>refreshAll()).catch(e=>toast(e.message,true));
  setInterval(()=>{ loadStatus().catch(()=>{}); }, 15000);
  setInterval(()=>{ if(S.tab==="sessions") loadSessions().catch(()=>{}); }, 20000);
})();
</script>
</body>
</html>
"""
