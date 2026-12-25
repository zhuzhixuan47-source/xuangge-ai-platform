"""本地 Web 控制台：只读展示 + 受控操作（127.0.0.1 only，零成本）。

这是独立的本地控制台，**不是**生产 Guardian Listener：默认不自启，
由 ``tools/console.py`` 手动运行，Ctrl+C 即停。不安装 SCM 服务，
不发任何外部网络请求，不降低任何安全门槛。

安全边界（全部 fail-closed）：
- 仅绑定 ``127.0.0.1``（构造时硬校验，拒绝 0.0.0.0/局域网地址），
  绝不对外；Host 头必须为 127.0.0.1/localhost（防 DNS rebinding）。
- token 鉴权：启动时随机生成（或显式注入），打印一次；API 请求须带
  ``X-XG-Token`` 头（或 ``Authorization: Bearer``），常数时间比较；
  无 token / 错 token 一律 401 且不返回任何平台数据。
- CSRF 防护：所有写接口（POST）除 token 外还须带自定义头
  ``X-XG-Console: 1``（跨站表单无法伪造），Origin 存在时必须同源；
  请求体上限 64KB 且必须为 JSON 对象。
- 受控操作不绕过既有安全门：对话走 ``AgentChatService``（写意图
  拦截、ticket/审计、审批门不变）；告警确认走 ``AlertStore``；
  审批批准/拒绝走 ``WriteApprovalGate.decide``（与 CLI 同口径，
  批准仅作决定，执行仍由智能体工具一次性完成），且须二次确认
  （请求体 ``confirm: true``，页面先弹确认框）。
- 审计分离：只读接口与写接口分别记 ``console_audit`` 表
  （kind=read/write/auth_rejected），带哈希链纳入
  ``observability.AUDIT_CHAINS`` 统一校验；审计不记录 token，
  对话正文只记长度与 sha256 前缀，不落原文。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 64 * 1024
MAX_CHAT_CHARS = 4000
SOCKET_TIMEOUT_SECONDS = 30
MAX_AUDIT_ENDPOINT_CHARS = 200
TOKEN_HEADER = "X-XG-Token"
CSRF_HEADER = "X-XG-Console"
CONSOLE_AUDIT_FIELDS = ("audit_id", "at", "kind", "endpoint",
                        "status", "detail")


class ConsoleError(ValueError):
    """控制台配置/请求错误（fail-closed）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ 审计
class ConsoleAudit:
    """控制台接口审计（data/console_audit.sqlite3，哈希链）。"""

    def __init__(self, db_path: str | Path):
        from .observability import ensure_chain_columns
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with closing(sqlite3.connect(self.db_path,
                                     isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS console_audit (
                    audit_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                    kind TEXT NOT NULL, endpoint TEXT NOT NULL,
                    status INTEGER NOT NULL, detail TEXT NOT NULL)""")
            ensure_chain_columns(db, "console_audit",
                                 CONSOLE_AUDIT_FIELDS)
            db.commit()

    def record(self, *, kind: str, endpoint: str, status: int,
               detail: str = "") -> None:
        """记一条审计；审计失败不拖垮请求（与告警钩子同口径）。"""
        from .observability import chain_values
        if kind not in ("read", "write", "auth_rejected"):
            kind = "read"
        audit_id = str(uuid.uuid4())
        stamp = _now().isoformat()
        endpoint = str(endpoint)[:MAX_AUDIT_ENDPOINT_CHARS]
        detail = str(detail)[:500]
        try:
            with self._lock, closing(sqlite3.connect(
                    self.db_path, timeout=30,
                    isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                seq, prev_hash, row_hash = chain_values(
                    db, "console_audit", {
                        "audit_id": audit_id, "at": stamp, "kind": kind,
                        "endpoint": endpoint, "status": int(status),
                        "detail": detail})
                db.execute(
                    "INSERT INTO console_audit (audit_id, at, kind,"
                    " endpoint, status, detail, chain_seq, prev_hash,"
                    " row_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (audit_id, stamp, kind, endpoint, int(status),
                     detail, seq, prev_hash, row_hash))
                db.commit()
        except sqlite3.Error:
            pass

    def recent(self, limit: int = 20) -> list[dict]:
        try:
            with closing(sqlite3.connect(
                    f"file:{self.db_path}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                return [dict(r) for r in db.execute(
                    "SELECT at, kind, endpoint, status, detail "
                    "FROM console_audit ORDER BY chain_seq DESC "
                    "LIMIT ?", (limit,))]
        except sqlite3.Error:
            return []


# -------------------------------------------------------------- 数据聚合
def _ro_query(db_path: Path, query: str, params: tuple = ()):
    if not Path(db_path).is_file():
        return None
    try:
        with closing(sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query, params)]
    except sqlite3.Error:
        return None


def collect_overview(root: Path | None = None,
                     data_dir: Path | None = None) -> dict:
    """控制台总览：复用现有聚合函数，逐项降级不崩溃。"""
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"

    def _safe(fn, fallback):
        try:
            return fn()
        except Exception as exc:  # 单项损坏降级，不拖垮整页
            result = dict(fallback)
            result["error"] = type(exc).__name__
            return result

    from .agent_chat import pending_approvals
    from .agent_improvement import collect_evaluation
    from .metrics_history import collect_topology, collect_trends
    from .observability import collect_alerts, collect_health
    from .plugins import collect_plugins
    from .skills import load_skills

    def _skills():
        skills = load_skills(root / "skills")
        return {"skills": [s.to_dict() for s in sorted(
            skills.values(), key=lambda item: item.name)],
            "error": None}

    state_db = data_dir / "agent_state.sqlite3"
    tasks = _ro_query(
        state_db,
        "SELECT task_id, source, goal, routed_agent, tool_id, status,"
        " verdict, created_at FROM agent_tasks "
        "ORDER BY created_at DESC LIMIT 10")
    goals = _ro_query(
        state_db,
        "SELECT goal_id, title, status, steps_used, max_steps,"
        " verdict, updated_at FROM agent_goals "
        "ORDER BY created_at DESC LIMIT 10")
    memory_rows = _ro_query(
        data_dir / "agent_memory.sqlite3",
        "SELECT COUNT(*) AS n FROM agent_memories")
    recent_memory = _ro_query(
        data_dir / "agent_memory.sqlite3",
        "SELECT content, importance, created_at FROM agent_memories "
        "ORDER BY created_at DESC LIMIT 5") or []
    return {
        "generated_at": datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S %Z"),
        "health": _safe(lambda: collect_health(root, data_dir),
                        {"score": None, "status": "unknown",
                         "checks": [], "issues": []}),
        "alerts": _safe(lambda: collect_alerts(data_dir),
                        {"alerts": [], "unacknowledged": 0,
                         "critical_unacknowledged": 0}),
        "evaluation": _safe(lambda: collect_evaluation(data_dir),
                            {"available": False,
                             "tasks": {"total": 0, "completed": 0,
                                       "success_rate": None}}),
        "approvals": _safe(lambda: pending_approvals(data_dir),
                           {"queue_exists": False, "pending": 0,
                            "requests": []}),
        "skills": _safe(_skills, {"skills": [], "error": None}),
        "plugins": _safe(
            lambda: collect_plugins(root / "plugins",
                                    data_dir=data_dir),
            {"plugins": [], "enabled_count": 0, "error": None}),
        "tasks": tasks or [],
        "goals": goals or [],
        "memory": {
            "count": memory_rows[0]["n"] if memory_rows else 0,
            "recent": recent_memory},
        "trends": _safe(lambda: collect_trends(data_dir),
                        {"available": False, "points": [],
                         "count": 0, "latest": None}),
        "topology": _safe(lambda: collect_topology(root),
                          {"available": False, "nodes": [],
                           "edges": [], "error": None}),
    }


# ------------------------------------------------------------------ 页面
_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>轩哥AI智能体平台 · 本地控制台</title>
<style>
:root{color-scheme:dark;--cyan:#00e5ff;--violet:#8b5cff;--green:#00ffa3;
--red:#ff4d6d;--amber:#ffb020;--ink:#d7f3ff;--dim:#7d93ad}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);min-height:100vh;
font-family:"Segoe UI",system-ui,"Microsoft YaHei",sans-serif;
background:radial-gradient(900px 500px at 15% -10%,rgba(0,229,255,.16),transparent),
radial-gradient(800px 500px at 90% 0,rgba(139,92,255,.16),transparent),
linear-gradient(rgba(0,229,255,.05) 1px,transparent 1px),
linear-gradient(90deg,rgba(0,229,255,.05) 1px,transparent 1px),#050a14;
background-size:auto,auto,36px 36px,36px 36px,auto}
main{max-width:1180px;margin:0 auto;padding:22px 16px 40px}
.card{background:rgba(10,22,40,.72);border:1px solid rgba(0,229,255,.28);
border-radius:14px;padding:16px 18px;margin:14px 0;
box-shadow:0 0 24px rgba(0,229,255,.08);backdrop-filter:blur(6px)}
.eyebrow{letter-spacing:.35em;color:var(--cyan);font-size:12px}
h1{margin:6px 0;font-size:26px;background:linear-gradient(90deg,var(--cyan),var(--violet));
-webkit-background-clip:text;background-clip:text;color:transparent}
h2{margin:0 0 10px;font-size:16px;color:var(--cyan);letter-spacing:.12em}
.sub,.dim{color:var(--dim);font-size:13px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.kpi{background:rgba(10,22,40,.72);border:1px solid rgba(0,229,255,.28);
border-radius:14px;padding:14px}
.kpi .k{color:var(--dim);font-size:12px;letter-spacing:.15em}
.kpi .v{font-size:28px;font-weight:700;color:var(--cyan);
text-shadow:0 0 14px rgba(0,229,255,.55)}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:6px 8px;border-bottom:1px solid rgba(125,147,173,.22);
text-align:left;vertical-align:top;word-break:break-word}
.ok{color:var(--green)} .bad{color:var(--red)} .warn{color:var(--amber)}
button{background:rgba(0,229,255,.12);color:var(--ink);
border:1px solid rgba(0,229,255,.5);border-radius:8px;
padding:6px 14px;cursor:pointer;font-size:13px}
button:hover{background:rgba(0,229,255,.28)}
button.danger{border-color:rgba(255,77,109,.6);background:rgba(255,77,109,.12)}
textarea{width:100%;min-height:64px;background:rgba(5,10,20,.8);
color:var(--ink);border:1px solid rgba(0,229,255,.4);border-radius:10px;
padding:10px;font-size:14px}
pre{white-space:pre-wrap;word-break:break-word;background:rgba(5,10,20,.8);
border:1px solid rgba(125,147,173,.3);border-radius:10px;padding:10px;
font-size:13px;max-height:420px;overflow:auto}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
details summary{cursor:pointer;color:var(--cyan)}
svg.chart{width:100%;height:auto;display:block;margin-top:8px;
background:rgba(2,8,20,.55);border:1px solid rgba(0,229,255,.18);
border-radius:10px}
.gridline{stroke:rgba(0,229,255,.14);stroke-width:1}
.svg-label{fill:var(--dim);font-size:11px;font-family:Consolas,monospace}
.topo-name{fill:#fff;font-size:13px;font-weight:600}
.topo-edge{stroke-dasharray:5 5;animation:dashflow 1.6s linear infinite}
@keyframes dashflow{to{stroke-dashoffset:-20}}
.halo{animation:halo 2.4s ease-in-out infinite;transform-origin:center;
transform-box:fill-box}
@keyframes halo{0%,100%{opacity:.25;transform:scale(.92)}
50%{opacity:.8;transform:scale(1.08)}}
.trend-line{stroke-dasharray:1400;stroke-dashoffset:1400;
animation:drawline 1.8s ease-out forwards}
@keyframes drawline{to{stroke-dashoffset:0}}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;
background:var(--green);box-shadow:0 0 10px var(--green);
animation:pulse 1.8s ease-in-out infinite;vertical-align:middle}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
@media(prefers-reduced-motion:reduce){*{animation:none!important}}
</style></head><body><main>
<header class="card"><div class="eyebrow">XG PLATFORM · LOCAL CONSOLE</div>
<h1>轩哥AI智能体平台 · 本地控制台</h1>
<div class="sub">仅 127.0.0.1 · token 鉴权 · 手动运行（非生产 Listener/SCM）
· <span id="generated">加载中…</span>
<button id="refresh" type="button">刷新</button></div></header>
<section class="kpis" id="kpis"></section>
<section class="card"><h2>对话 COMMAND</h2>
<textarea id="chat-text" placeholder="例如：查看项目结构 / 生成报告 / 查看系统信息（写操作仍走审批门）"></textarea>
<div class="row"><button id="chat-send" type="button">发送</button>
<span class="dim" id="chat-state"></span></div>
<pre id="chat-out" hidden></pre></section>
<section class="card"><h2><span class="dot"></span> 指标趋势 TRENDS</h2>
<div id="trends"></div></section>
<section class="card"><h2>智能体拓扑 TOPOLOGY</h2>
<div id="topology"></div></section>
<section class="card"><h2>健康与告警 HEALTH &amp; ALERTS</h2>
<div id="health"></div><div id="alerts"></div></section>
<section class="card"><h2>待审批 APPROVALS</h2><div id="approvals"></div></section>
<section class="card"><h2>最近任务 TASKS</h2><div id="tasks"></div></section>
<section class="card"><h2>自主目标 GOALS</h2><div id="goals"></div></section>
<section class="card"><h2>长期记忆 MEMORY</h2><div id="memory"></div></section>
<section class="card"><h2>技能 SKILLS</h2><div id="skills"></div></section>
<section class="card"><h2>插件 PLUGINS</h2><div id="plugins"></div></section>
<footer class="dim">本地控制台 · 全部为模拟/纸面状态，非实盘，不构成投资建议 ·
关闭运行窗口即停止服务</footer>
</main>
<script>
(function(){
var params=new URLSearchParams(location.search);
var token=params.get('token')||sessionStorage.getItem('xg-console-token')||'';
if(params.get('token')){sessionStorage.setItem('xg-console-token',token);
history.replaceState(null,'',location.pathname);}
function esc(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){
return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function api(path,options){
options=options||{};options.headers=Object.assign(
{'X-XG-Token':token,'X-XG-Console':'1'},options.headers||{});
if(options.body){options.headers['Content-Type']='application/json';
options.body=JSON.stringify(options.body);}
return fetch(path,options).then(function(r){
return r.json().then(function(data){
if(!r.ok)throw new Error(data.error||('HTTP '+r.status));return data;});});}
function table(headers,rows){
if(!rows.length)return '<p class="dim">暂无数据</p>';
return '<table><tr>'+headers.map(function(h){
return '<th>'+esc(h)+'</th>';}).join('')+'</tr>'+rows.join('')+'</table>';}
function num(v){var n=Number(v);return isFinite(n)?n:null;}
function trendSvg(points){
var series=[['健康分','#00e5ff',points.map(function(p){
return num(p.health_score);})],
['任务成功率%','#00ffa3',points.map(function(p){
var v=num(p.task_success_rate);return v==null?null:v*100;})],
['审计通过率%','#8b5cff',points.map(function(p){
var v=num(p.audit_pass_rate);return v==null?null:v*100;})]]
.filter(function(s){return s[2].some(function(v){return v!=null;});});
if(!points.length||!series.length)
return '<p class="dim">暂无历史指标快照。运行 health/evaluate 后自动落表。</p>';
var W=720,H=210,pad=34,bottom=22,top=12,n=points.length,out='';
for(var i=0;i<5;i++){var y=top+i*(H-top-bottom)/4;
out+='<line x1="'+pad+'" x2="'+(W-14)+'" y1="'+y+'" y2="'+y+
'" class="gridline"/><text x="4" y="'+(y+4)+'" class="svg-label">'+
(100-i*25)+'</text>';}
series.forEach(function(s,idx){
var coords=[];
s[2].forEach(function(v,i){if(v==null)return;
var x=pad+(W-pad-14)*(n>1?i/(n-1):0.5);
var y=top+(100-Math.min(100,Math.max(0,v)))/100*(H-top-bottom);
coords.push([x,y,v]);});
if(coords.length>=2){var pts=coords.map(function(c){
return c[0].toFixed(1)+','+c[1].toFixed(1);}).join(' ');
out+='<polyline fill="none" stroke="'+s[1]+
'" stroke-opacity=".28" stroke-width="5" points="'+pts+'"/>'+
'<polyline class="trend-line" fill="none" stroke="'+s[1]+
'" stroke-width="2" points="'+pts+'"/>';}
var last=coords[coords.length-1];
out+='<circle cx="'+last[0]+'" cy="'+last[1]+'" r="3.5" fill="'+
s[1]+'"><title>'+esc(s[0])+' '+last[2].toFixed(1)+'</title></circle>'+
'<circle class="halo" cx="'+last[0]+'" cy="'+last[1]+
'" r="8" fill="none" stroke="'+s[1]+'" stroke-opacity=".55"/>'+
'<text x="'+(pad+idx*170)+'" y="'+(H-5)+'" class="svg-label" fill="'+
s[1]+'">■ '+esc(s[0])+' '+last[2].toFixed(1)+'</text>';});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+
'" role="img" aria-label="指标趋势图">'+out+'</svg>';}
function topologySvg(topo){
var nodes=(topo&&topo.nodes)||[];
if(!nodes.length)return '<p class="dim">拓扑数据暂不可用。</p>';
var W=720,H=340,cx=W/2,cy=H/2,pos={};
var commander=null,auditor=null,specialists=[];
nodes.forEach(function(n){
if(n.kind==='commander')commander=n;
else if(n.kind==='auditor')auditor=n;else specialists.push(n);});
if(commander)pos[commander.id]=[cx,cy];
if(auditor)pos[auditor.id]=[cx,44];
var ring=specialists.length?specialists:nodes.filter(function(n){
return !pos[n.id];});
ring.forEach(function(n,i){
var a=2*Math.PI*i/Math.max(1,ring.length)-Math.PI/2+Math.PI/Math.max(1,ring.length);
pos[n.id]=[cx+300*Math.cos(a),cy+118*Math.sin(a)+18];});
nodes.forEach(function(n){if(!pos[n.id])pos[n.id]=[cx,cy];});
var out='';
((topo&&topo.edges)||[]).forEach(function(e){
var a=pos[e.from],b=pos[e.to];if(!a||!b)return;
var color=(e.label==='复核'||e.label==='送审'||e.label==='裁决')?
'#8b5cff':'#00e5ff';
out+='<line class="topo-edge" x1="'+a[0]+'" y1="'+a[1]+'" x2="'+
b[0]+'" y2="'+b[1]+'" stroke="'+color+
'" stroke-opacity=".45" stroke-width="1.4"/>'+
'<text x="'+((a[0]+b[0])/2)+'" y="'+((a[1]+b[1])/2-4)+
'" text-anchor="middle" class="svg-label">'+esc(e.label)+'</text>';});
nodes.forEach(function(n){
var p=pos[n.id];
var color=n.kind==='commander'?'#00e5ff':
(n.kind==='auditor'?'#8b5cff':'#00ffa3');
var r=(n.kind==='commander'||n.kind==='auditor')?34:27;
out+='<g opacity="'+(n.enabled?'1':'.45')+'">'+
'<circle class="halo" cx="'+p[0]+'" cy="'+p[1]+'" r="'+(r+7)+
'" fill="none" stroke="'+color+'" stroke-opacity=".35"/>'+
'<circle cx="'+p[0]+'" cy="'+p[1]+'" r="'+r+
'" fill="rgba(6,16,34,.92)" stroke="'+color+'" stroke-width="1.8"/>'+
'<text x="'+p[0]+'" y="'+(p[1]-2)+
'" text-anchor="middle" class="topo-name">'+esc(n.name)+'</text>'+
'<text x="'+p[0]+'" y="'+(p[1]+13)+
'" text-anchor="middle" class="svg-label">'+esc(n.role)+
(n.enabled?' · 启用':' · 待启用')+'</text></g>';});
return '<p class="dim">总经理派单 · 专业智能体执行 · 审计员独立复核裁决</p>'+
'<svg class="chart" viewBox="0 0 '+W+' '+H+
'" role="img" aria-label="智能体拓扑图">'+out+'</svg>';}
function render(d){
document.getElementById('generated').textContent='生成时间 '+d.generated_at;
var health=d.health||{},alerts=d.alerts||{},ev=d.evaluation||{},
tasks=(ev.tasks||{}),rate=tasks.success_rate;
var kpis=[['健康分 HEALTH',health.score==null?'-':health.score],
['未确认告警 ALERTS',alerts.unacknowledged||0],
['待审批 APPROVALS',(d.approvals||{}).pending||0],
['任务成功率 SUCCESS',rate==null?'-':Math.round(rate*100)+'%'],
['长期记忆 MEMORY',(d.memory||{}).count||0],
['自主目标 GOALS',(d.goals||[]).length],
['技能 SKILLS',((d.skills||{}).skills||[]).length],
['插件 PLUGINS',((d.plugins||{}).enabled_count||0)+'/'+
(((d.plugins||{}).plugins||[]).length)]];
document.getElementById('kpis').innerHTML=kpis.map(function(k){
return '<div class="kpi"><div class="k">'+esc(k[0])+
'</div><div class="v">'+esc(k[1])+'</div></div>';}).join('');
var trends=d.trends||{};
document.getElementById('trends').innerHTML=
'<p class="dim">历史快照 '+esc(trends.count||0)+' 条（展示最近 '+
esc((trends.points||[]).length)+' 条）</p>'+
trendSvg(trends.points||[]);
document.getElementById('topology').innerHTML=topologySvg(d.topology||{});
document.getElementById('health').innerHTML=table(['检查项','状态','详情'],
(health.checks||[]).map(function(c){
var cls=c.status==='ok'?'ok':(c.status==='warn'?'warn':'bad');
return '<tr><td>'+esc(c.name)+'</td><td class="'+cls+'">'+
esc(c.status)+'</td><td>'+esc(c.detail)+'</td></tr>';}));
document.getElementById('alerts').innerHTML=table(
['级别','来源','消息','次数','操作'],
(alerts.alerts||[]).map(function(a){
var act=a.acknowledged?'<span class="dim">已确认</span>':
'<button type="button" data-ack="'+esc(a.alert_id)+'">确认</button>';
return '<tr><td>'+esc(a.severity)+'</td><td>'+esc(a.source)+'/'+
esc(a.category)+'</td><td>'+esc(a.message)+'</td><td>'+
esc(a.occurrences||1)+'</td><td>'+act+'</td></tr>';}));
document.getElementById('approvals').innerHTML=
((d.approvals||{}).requests||[]).length?
table(['智能体','路径','摘要','过期','操作'],
d.approvals.requests.map(function(r){
return '<tr><td>'+esc(r.agent_id)+'</td><td>'+esc(r.path)+
'</td><td>'+esc(r.summary)+'</td><td>'+esc(r.expires_at)+
'</td><td><button type="button" data-approve="'+esc(r.request_id)+
'">批准</button> <button type="button" class="danger" data-reject="'+
esc(r.request_id)+'">拒绝</button></td></tr>';}))
:'<p class="dim">审批队列为空（批准仅作决定，执行仍由智能体工具一次性完成）</p>';
document.getElementById('tasks').innerHTML=table(
['目标','路由','工具','状态','审计','时间'],
(d.tasks||[]).map(function(t){
return '<tr><td>'+esc(t.goal)+'</td><td>'+esc(t.routed_agent)+
'</td><td>'+esc(t.tool_id||'-')+'</td><td>'+esc(t.status)+
'</td><td>'+esc(t.verdict||'-')+'</td><td>'+esc(t.created_at)+
'</td></tr>';}));
document.getElementById('goals').innerHTML=table(
['目标','状态','步数','审计','更新'],
(d.goals||[]).map(function(g){
return '<tr><td>'+esc(g.title)+'</td><td>'+esc(g.status)+
'</td><td>'+esc(g.steps_used)+'/'+esc(g.max_steps)+'</td><td>'+
esc(g.verdict||'-')+'</td><td>'+esc(g.updated_at)+'</td></tr>';}));
document.getElementById('memory').innerHTML=table(['记忆','重要性','时间'],
((d.memory||{}).recent||[]).map(function(m){
return '<tr><td>'+esc(String(m.content||'').slice(0,160))+
'</td><td>'+esc(m.importance)+'</td><td>'+esc(m.created_at)+
'</td></tr>';}));
document.getElementById('skills').innerHTML=table(['技能','触发词','能力'],
(((d.skills||{}).skills)||[]).map(function(s){
return '<tr><td>'+esc(s.title||s.name)+'</td><td>'+
esc((s.triggers||[]).join('、'))+'</td><td>'+
esc((s.capabilities||[]).join('、'))+'</td></tr>';}));
document.getElementById('plugins').innerHTML=table(['插件','版本','状态','工具'],
(((d.plugins||{}).plugins)||[]).map(function(p){
return '<tr><td>'+esc(p.title||p.name)+'</td><td>'+esc(p.version)+
'</td><td>'+(p.enabled?'<span class="ok">已启用</span>':'默认禁用')+
'</td><td>'+esc((p.tools||[]).map(function(t){
return t.tool_id||t;}).join('、'))+'</td></tr>';}));
}
function refresh(){return api('/api/overview').then(render).catch(function(e){
document.getElementById('generated').textContent='加载失败：'+e.message;});}
document.getElementById('refresh').addEventListener('click',refresh);
document.body.addEventListener('click',function(ev){
var ack=ev.target.getAttribute('data-ack');
var approve=ev.target.getAttribute('data-approve');
var reject=ev.target.getAttribute('data-reject');
if(ack){api('/api/alerts/ack',{method:'POST',body:{alert_id:ack}})
.then(refresh).catch(function(e){alert(e.message);});}
if(approve||reject){
var id=approve||reject,ok=!!approve;
if(!confirm(ok?'确认批准该写请求？批准后由智能体工具一次性执行。'
:'确认拒绝该写请求？'))return;
api('/api/approvals/decide',{method:'POST',
body:{request_id:id,approve:ok,confirm:true}})
.then(refresh).catch(function(e){alert(e.message);});}});
document.getElementById('chat-send').addEventListener('click',function(){
var text=document.getElementById('chat-text').value.trim();
if(!text)return;
var state=document.getElementById('chat-state'),out=
document.getElementById('chat-out');
state.textContent='执行中…';
api('/api/chat',{method:'POST',body:{text:text}}).then(function(r){
state.textContent='状态 '+r.status+(r.verdict?' · 审计 '+r.verdict:'');
out.hidden=false;
out.textContent=r.summary+(r.output?'\\n--- 产出 ---\\n'+r.output:'')+
((r.suggestions&&r.suggestions.length)?
'\\n下一步建议：\\n- '+r.suggestions.join('\\n- '):'');
refresh();}).catch(function(e){state.textContent='失败：'+e.message;});});
refresh();setInterval(refresh,30000);
})();
</script></body></html>
"""

_UNAUTHORIZED_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>本地控制台 · 需要 token</title></head><body>
<h1>需要 token</h1><p>请使用启动时打印的带 token 地址打开控制台。</p>
</body></html>
"""


# ------------------------------------------------------------------ 服务
class LocalConsoleServer:
    """127.0.0.1 本地控制台服务（手动运行，默认不自启）。"""

    def __init__(self, *, root: Path | None = None,
                 data_dir: Path | None = None,
                 port: int = 0, token: str | None = None,
                 host: str = BIND_HOST):
        if host != BIND_HOST:
            raise ConsoleError(
                f"local console binds {BIND_HOST} only; "
                f"refused host={host!r}")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ConsoleError("port must be an integer 0..65535")
        self.root = Path(root) if root else ROOT
        self.data_dir = (Path(data_dir) if data_dir
                         else self.root / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.token = token or secrets.token_urlsafe(32)
        if not isinstance(self.token, str) or len(self.token) < 16:
            raise ConsoleError("console token too short")
        self.audit = ConsoleAudit(self.data_dir / "console_audit.sqlite3")
        self._chat_service = None
        self._chat_lock = threading.Lock()
        self._write_lock = threading.Lock()
        console = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "XGConsole/1.0"
            # Socket inactivity timeout: slow-loris clients cannot
            # hold a handler thread (and its connection) forever.
            timeout = SOCKET_TIMEOUT_SECONDS

            def log_message(self, *args):  # 不往 stderr 刷日志
                pass

            def do_GET(self):
                console._handle(self, write=False)

            def do_POST(self):
                console._handle(self, write=True)

            def do_PUT(self):
                console._reject_method(self)

            def do_DELETE(self):
                console._reject_method(self)

            def do_PATCH(self):
                console._reject_method(self)

        class _Httpd(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                # 客户端提前断开（超限请求体等）不刷堆栈。
                import sys as _sys
                if isinstance(_sys.exc_info()[1],
                              (BrokenPipeError, ConnectionResetError)):
                    return
                super().handle_error(request, client_address)

        self._httpd = _Httpd((BIND_HOST, port), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{BIND_HOST}:{self.port}/?token={self.token}"

    def start(self) -> None:
        if self._thread is not None:
            raise ConsoleError("console already started")
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True,
            name="xg-local-console")
        self._thread.start()

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # ---------------------------------------------------------- 内部
    def _chat(self):
        if self._chat_service is None:
            from .agent_chat import build_chat_service
            self._chat_service = build_chat_service(
                root=self.root, data_dir=self.data_dir,
                session_id="console")
        return self._chat_service

    def _authorized(self, handler, query: dict) -> bool:
        provided = handler.headers.get(TOKEN_HEADER) or ""
        auth = handler.headers.get("Authorization") or ""
        if not provided and auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided and handler.command == "GET":
            values = query.get("token") or []
            provided = values[0] if values else ""
        # Compare as bytes: compare_digest raises TypeError on
        # non-ASCII str, which must be a 401, never a 500.
        return bool(provided) and hmac.compare_digest(
            provided.encode("utf-8", "surrogatepass"),
            self.token.encode("utf-8", "surrogatepass"))

    def _host_ok(self, handler) -> bool:
        host = (handler.headers.get("Host") or "").strip().lower()
        return host in (BIND_HOST, f"{BIND_HOST}:{self.port}",
                        "localhost", f"localhost:{self.port}")

    def _origin_ok(self, handler) -> bool:
        origin = handler.headers.get("Origin")
        if not origin:
            return True
        return origin in (f"http://{BIND_HOST}:{self.port}",
                          f"http://localhost:{self.port}")

    def _send(self, handler, status: int, body: bytes,
              content_type: str) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")
        handler.end_headers()
        handler.wfile.write(body)

    def _send_json(self, handler, status: int, payload: dict) -> None:
        self._send(handler, status,
                   json.dumps(payload, ensure_ascii=False,
                              default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _reject_method(self, handler) -> None:
        self.audit.record(kind="auth_rejected",
                          endpoint=handler.path.split("?")[0][:200],
                          status=405,
                          detail=f"method={handler.command}")
        self._send_json(handler, 405,
                        {"error": "method not allowed"})

    def _handle(self, handler, *, write: bool) -> None:
        parsed = urlparse(handler.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        kind = "write" if write else "read"
        try:
            if not self._host_ok(handler):
                self.audit.record(kind="auth_rejected", endpoint=path,
                                  status=403, detail="bad host")
                return self._send_json(
                    handler, 403, {"error": "forbidden host"})
            if not self._authorized(handler, query):
                self.audit.record(kind="auth_rejected", endpoint=path,
                                  status=401, detail="bad token")
                if path == "/" and not write:
                    return self._send(
                        handler, 401,
                        _UNAUTHORIZED_PAGE.encode("utf-8"),
                        "text/html; charset=utf-8")
                return self._send_json(
                    handler, 401, {"error": "unauthorized"})
            if write:
                return self._handle_write(handler, path)
            return self._handle_read(handler, path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # 接口异常降级为 500，不崩服务
            self.audit.record(kind=kind, endpoint=path, status=500,
                              detail=type(exc).__name__)
            try:
                self._send_json(handler, 500,
                                {"error": type(exc).__name__})
            except Exception:
                pass

    def _handle_read(self, handler, path: str) -> None:
        if path == "/":
            self.audit.record(kind="read", endpoint=path, status=200,
                              detail="page")
            return self._send(handler, 200, _PAGE.encode("utf-8"),
                              "text/html; charset=utf-8")
        if path == "/api/overview":
            payload = collect_overview(self.root, self.data_dir)
            self.audit.record(kind="read", endpoint=path, status=200,
                              detail="overview")
            return self._send_json(handler, 200, payload)
        if path == "/api/approvals":
            from .write_approval import WriteApprovalGate
            gate = WriteApprovalGate.from_config(
                root=self.root,
                db_path=self.data_dir / "approvals.sqlite3",
                config_path=self.root / "config" / "write_policy.json")
            payload = {"requests": gate.list_requests("pending"),
                       "policy": gate.policy_status()}
            self.audit.record(kind="read", endpoint=path, status=200,
                              detail=f"pending={len(payload['requests'])}")
            return self._send_json(handler, 200, payload)
        self.audit.record(kind="read", endpoint=path, status=404,
                          detail="not found")
        return self._send_json(handler, 404, {"error": "not found"})

    def _read_json_body(self, handler) -> dict:
        length = handler.headers.get("Content-Length")
        try:
            size = int(length) if length is not None else -1
        except ValueError:
            size = -1
        if size < 0:
            raise ConsoleError("missing content length")
        if size > MAX_BODY_BYTES:
            raise ConsoleError("request body too large")
        content_type = (handler.headers.get("Content-Type") or "")
        if "application/json" not in content_type.lower():
            raise ConsoleError("content type must be application/json")
        raw = handler.rfile.read(size) if size else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError,
                RecursionError):
            raise ConsoleError("invalid json body") from None
        if not isinstance(payload, dict):
            raise ConsoleError("json body must be an object")
        return payload

    def _handle_write(self, handler, path: str) -> None:
        # CSRF：自定义头 + 同源 Origin（跨站表单两者都伪造不了）。
        if handler.headers.get(CSRF_HEADER) != "1" \
                or not self._origin_ok(handler):
            self.audit.record(kind="auth_rejected", endpoint=path,
                              status=403, detail="csrf check failed")
            return self._send_json(handler, 403,
                                   {"error": "csrf check failed"})
        try:
            payload = self._read_json_body(handler)
        except ConsoleError as exc:
            status = 413 if "too large" in str(exc) else 400
            self.audit.record(kind="write", endpoint=path,
                              status=status, detail=str(exc))
            return self._send_json(handler, status,
                                   {"error": str(exc)})
        if path == "/api/chat":
            return self._write_chat(handler, payload)
        if path == "/api/alerts/ack":
            return self._write_ack(handler, payload)
        if path == "/api/approvals/decide":
            return self._write_decide(handler, payload)
        self.audit.record(kind="write", endpoint=path, status=404,
                          detail="not found")
        return self._send_json(handler, 404, {"error": "not found"})

    def _write_chat(self, handler, payload: dict) -> None:
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() \
                or len(text) > MAX_CHAT_CHARS:
            self.audit.record(kind="write", endpoint="/api/chat",
                              status=400, detail="bad text")
            return self._send_json(
                handler, 400,
                {"error": f"text required, max {MAX_CHAT_CHARS} chars"})
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        with self._chat_lock:  # 对话服务非线程安全，串行化
            reply = self._chat().handle_text(text, source="chat")
        result = reply.to_dict()
        if len(result.get("output") or "") > 8000:
            result["output"] = result["output"][:8000] + "\n…（已截断）"
        self.audit.record(
            kind="write", endpoint="/api/chat", status=200,
            detail=f"chars={len(text)} sha256={digest} "
                   f"status={result.get('status')}")
        return self._send_json(handler, 200, result)

    def _write_ack(self, handler, payload: dict) -> None:
        alert_id = payload.get("alert_id")
        if not isinstance(alert_id, str) or not alert_id.strip() \
                or len(alert_id) > 128:
            self.audit.record(kind="write", endpoint="/api/alerts/ack",
                              status=400, detail="bad alert_id")
            return self._send_json(handler, 400,
                                   {"error": "alert_id required"})
        from .observability import AlertStore
        with self._write_lock:
            ok = AlertStore(self.data_dir / "agent_state.sqlite3") \
                .acknowledge(alert_id)
        self.audit.record(kind="write", endpoint="/api/alerts/ack",
                          status=200 if ok else 404,
                          detail=f"alert_id={alert_id} ok={ok}")
        return self._send_json(
            handler, 200 if ok else 404,
            {"ok": ok, "alert_id": alert_id})

    def _write_decide(self, handler, payload: dict) -> None:
        request_id = payload.get("request_id")
        approve = payload.get("approve")
        # 二次确认：页面确认框之外，服务端再验 confirm 标志。
        if payload.get("confirm") is not True:
            self.audit.record(kind="write",
                              endpoint="/api/approvals/decide",
                              status=400, detail="confirm required")
            return self._send_json(
                handler, 400,
                {"error": "second confirmation required"})
        if not isinstance(request_id, str) \
                or not request_id.strip() or len(request_id) > 128 \
                or type(approve) is not bool:
            self.audit.record(kind="write",
                              endpoint="/api/approvals/decide",
                              status=400, detail="bad request")
            return self._send_json(
                handler, 400,
                {"error": "request_id and approve(bool) required"})
        from .write_approval import WriteApprovalError, WriteApprovalGate
        gate = WriteApprovalGate.from_config(
            root=self.root,
            db_path=self.data_dir / "approvals.sqlite3",
            config_path=self.root / "config" / "write_policy.json")
        try:
            with self._write_lock:
                request = gate.decide(request_id, approve=approve,
                                      decided_by="console")
        except WriteApprovalError as exc:
            self.audit.record(kind="write",
                              endpoint="/api/approvals/decide",
                              status=409,
                              detail=f"request_id={request_id} "
                                     f"refused={exc}")
            return self._send_json(handler, 409, {"error": str(exc)})
        self.audit.record(
            kind="write", endpoint="/api/approvals/decide", status=200,
            detail=f"request_id={request_id} "
                   f"status={request['status']}")
        return self._send_json(handler, 200, {"request": request})
