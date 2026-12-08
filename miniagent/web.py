"""Web 表面层（教程 Ch.8：CLI / ACP 之外的第三种表面）。

GET  /                  查询表单页（启动任务 / 轮询状态 / 取消）
POST /api/run           {"text":..., "session_id":..., "request_id":...}
                        → 启动后台任务；同会话续聊复用 workdir 与 transcript；
                          request_id 幂等（重复提交返回同一 run）
GET  /api/run/<id>      任务状态 JSON（结果/用量/工具轨迹）
POST /api/cancel/<id>   请求取消（协作式：当前操作收尾后生效）
GET  /api/sessions      当前用户的会话列表（H02：重启后可续聊）
GET  /api/writes        写操作核对队列（中断任务结果未知的写操作）
POST /api/writes/<id>   {"status": "confirmed|rolled_back"} 核对处置
POST /api/query         旧同步接口（保留兼容）
GET  /api/audit         审计尾部（仅本地/管理员）

安全边界：并发闸（默认 1）+ 输入长度护栏（loop 层 20 万字符）+ 每请求独立
workdir + 后台 key 只走环境变量。H01：取消令牌贯穿 Agent，闸门在任务真实
结束后释放；H03：MINIAGENT_WEB_USERS 配置后按角色限工具、会话按用户归属；
H02：sessions/runs/写操作核对队列持久化到 SQLite，服务重启可恢复。
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import concurrency as _concurrency
from . import identity as _identity
from .changes import ChangeTracker
from .loop import Agent
from .runstate import CancelToken, Steer

# 压测模式：MINIAGENT_LOADTEST=1 → 用确定性 LoadTestLLM（不触网不耗 token）
_LOADTEST = os.environ.get("MINIAGENT_LOADTEST", "0") == "1"
if _LOADTEST:
    from .loadtest import LoadTestLLM
from .store import Store
from .telemetry import TaskLedger

MAX_CONCURRENT = int(os.environ.get("MINIAGENT_WEB_CONCURRENCY", "1"))
TASK_TIMEOUT = int(os.environ.get("MINIAGENT_WEB_TIMEOUT", "600"))
WEB_ROOT = os.path.realpath(
    os.environ.get("MINIAGENT_WEB_ROOT",
                   os.path.join(tempfile.gettempdir(), "miniagent_web")))

_sem = threading.Semaphore(MAX_CONCURRENT)   # 旧同步接口 /api/query 专用

_USERS = _identity.parse_users(os.environ.get("MINIAGENT_WEB_USERS", ""))
_AUDIT = _identity.AuditLog(os.path.join(WEB_ROOT, "audit.jsonl"))
_STORE = Store(os.path.join(WEB_ROOT, "state.db"))
# M02：web 默认启用流式（provider 不支持时 llm.stream 自动降级非流式）
_STREAM = os.environ.get("MINIAGENT_LLM_STREAM", "1") != "0"


def _sched_on_start(job) -> None:
    _STORE.mark_running_if_active(job.run_id)   # F2：cancelling 不被覆盖
    _STORE.record_event(job.run_id, "run.started", user=job.user,
                        session_id=job.session_id)


def _sched_on_end(job) -> None:
    row = _STORE.get_run(job.run_id)
    _STORE.record_event(job.run_id, "run.finished",
                        status=(row or {}).get("status", "?"))


# 多任务并发：调度器 + 队列 + Worker 池 + 分层限流（并发管理层）
_SCHED = _concurrency.TaskScheduler(
    _STORE, on_start=_sched_on_start, on_end=_sched_on_end)


# ---- 运行注册表：run_id -> WebRun（取消令牌 + 终态）----

_RUNS: dict[str, "WebRun"] = {}
_RUNS_LOCK = threading.Lock()
_RUNS_MAX = 50

# ---- 会话内存缓存：session_id -> Agent（重启后由 store 重建）----

_SESSION_AGENTS: dict[str, Agent] = {}
_SESSION_AGENTS_LOCK = threading.Lock()


class WebRun:
    """一次后台任务：协作式取消令牌 + 终态汇总。"""

    def __init__(self, run_id: str, workdir: str, text: str, user: str,
                 user_ref: "_identity.User | None" = None,
                 session_id: str = "", request_id: str = ""):
        self.run_id = run_id
        self.workdir = workdir
        self.text = text
        self.user = user
        self.user_ref = user_ref
        self.session_id = session_id
        self.request_id = request_id
        self.cancel = CancelToken(deadline_s=float(
            os.environ.get("MINIAGENT_WEB_RUN_DEADLINE", "0") or 0) or None)
        self.steer = Steer()          # 指导通道：运行中投递，不打断 turn
        self.status = "queued"
        self.result = ""
        self.error = ""
        self.usage: dict = {}
        self.tools: list[str] = []
        self.changes_report = ""
        self.cost: dict = {}
        self.deltas: list[str] = []       # M02：流式文本增量（轮询拉取）
        self._deltas_lock = threading.Lock()
        self.started = time.time()
        self.finished: float | None = None

    def push_delta(self, piece: str) -> None:
        with self._deltas_lock:
            self.deltas.append(str(piece))

    def tail_deltas(self, start: int) -> tuple[list[str], int]:
        with self._deltas_lock:
            return self.deltas[start:], len(self.deltas)

    def summary(self) -> dict:
        return {"run_id": self.run_id, "status": self.status, "text": self.text,
                "user": self.user, "usage": self.usage, "tools": self.tools,
                "result": self.result, "error": self.error,
                "workdir": self.workdir, "session_id": self.session_id,
                "request_id": self.request_id, "changes_report": self.changes_report,
                "cost": self.cost,
                "elapsed": round((self.finished or time.time()) - self.started, 2)}


def _trim_runs() -> None:
    with _RUNS_LOCK:
        done = [r for r in _RUNS.values() if r.status in ("done", "error", "cancelled")]
        for r in done[:max(0, len(_RUNS) - _RUNS_MAX)]:
            _RUNS.pop(r.run_id, None)


def _get_or_create_agent(sid: str, workdir: str, transcript: str,
                         user: "_identity.User") -> Agent:
    """会话 Agent 缓存；重启后由 store 的 transcript 重建（消息列表连续）。"""
    with _SESSION_AGENTS_LOCK:
        agent = _SESSION_AGENTS.get(sid)
    if agent is not None:
        return agent
    agent = Agent(workdir, permission_mode="auto",
                  tool_policy=_identity.ToolPolicy(user),
                  llm=LoadTestLLM() if _LOADTEST else None,
                  transcript_path=transcript if (
                      transcript and os.path.exists(transcript)) else None)
    with _SESSION_AGENTS_LOCK:
        _SESSION_AGENTS[sid] = agent
    return agent


def run_task_ex(run: WebRun) -> None:
    """后台线程体：跑 Agent，收集结果/工具轨迹/用量；取消令牌贯穿全程。

    H02：会话续聊复用 workdir 与 transcript；写操作逐条登记核对队列，
    正常结束批量确认、中断/取消保持 open 待人工核对。
    """
    if run.status != "cancelling":   # F2：排队期取消的任务启动时保持 cancelling
        run.status = "running"
    tool_names: list[str] = []
    bash_calls: list[dict] = []
    ledger = TaskLedger()   # H05：任务级预算与用量/耗时分解
    tracker = ChangeTracker(run.workdir)
    tracker.before()   # M01：任务前快照（区分本轮改动与基线脏文件）

    def ev_after_tool(payload):
        name = payload.get("tool", "?")
        tool_names.append(name)
        st = payload.get("structured") or {}
        if name == "bash":
            bash_calls.append({"command": (payload.get("args") or {}).get("command", ""),
                               "result": payload.get("result", "")})
        if st.get("status") == "ok" and not st.get("replay_safe", True):
            _STORE.record_write(run.run_id, run.session_id, run.workdir,
                                name, payload.get("args") or {})

    if run.session_id:
        entry = _STORE.get_session(run.session_id) or {}
        agent = _get_or_create_agent(run.session_id, run.workdir,
                                     entry.get("transcript", ""),
                                     run.user_ref or _identity.LOCAL_USER)
        # 换绑本轮事件与账本（复用 Agent 时 hooks 是构造时快照）
        agent.hooks.clear()
        agent.hooks.on("after_tool", ev_after_tool)
        agent.ledger = ledger
    else:
        agent = Agent(run.workdir, permission_mode="auto",
                      tool_policy=_identity.ToolPolicy(
                          run.user_ref or _identity.LOCAL_USER),
                      ledger=ledger,
                      llm=LoadTestLLM() if _LOADTEST else None,
                      on_event={"after_tool": ev_after_tool})
    if _STREAM:   # M02：流式（文本增量 + 流中取消）
        agent.use_stream = True
        agent.on_delta = run.push_delta
    try:
        result = agent.run(run.text, cancel=run.cancel, steer=run.steer)
        run.result = result
        run.usage = dict(agent.usage)
        run.tools = tool_names
        if run.cancel.requested and run.status != "error":
            run.status = "cancelled"
        else:
            run.status = "done"
    except Exception as e:  # agent 内部异常不拖死服务
        run.status = "error"
        run.error = f"{type(e).__name__}: {e}"
    finally:
        run.finished = time.time()
        run.cost = ledger.summary()
        try:
            run.changes_report = tracker.after(bash_calls)   # M01：审阅报告
        except Exception:
            pass
        _STORE.finish_run(run.run_id, run.status, run.result, run.error,
                          run.usage)
        if run.session_id:
            turn = (_STORE.get_session(run.session_id) or {}).get("turn", 0)
            _STORE.upsert_session(run.session_id, run.user, run.workdir,
                                  agent.transcript.path, turn + 1)
        _AUDIT.append("run_end", user=run.user, run_id=run.run_id,
                      status=run.status, tools=len(tool_names))


# 兼容旧属性名（run_task 直跑函数保留给同步接口）
def _new_workdir() -> str:
    wd = os.path.join(WEB_ROOT, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                      + "-" + uuid.uuid4().hex[:6])
    os.makedirs(wd, exist_ok=True)
    return wd


def run_task(text: str) -> dict:
    """在独立 workdir 里跑一次 agent，收集结果/工具轨迹/用量（同步兼容入口）。"""
    wd = _new_workdir()
    agent = Agent(wd, permission_mode="auto")
    result = agent.run(text)
    tools: list[str] = []
    for e in agent.transcript.resume():
        if e.get("type") != "message":
            continue
        m = e["message"]
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                tools.append((tc.get("function") or {}).get("name", "?"))
    return {"result": result, "usage": agent.usage,
            "tools": tools, "steps": len(tools)}


FORM = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>miniagent · 在线运行</title>
<style>
body{margin:0;background:#0f1419;color:#d7e0e8;font:15px/1.7 "Microsoft YaHei",system-ui,sans-serif}
.wrap{max-width:860px;margin:0 auto;padding:36px 20px 60px}
h1{color:#fff;font-size:24px}.sub{color:#8b9aab;margin-bottom:18px}
a{color:#4fb3ff}
textarea{width:100%;min-height:120px;background:#0a0e12;color:#d7e0e8;border:1px solid #2b3744;border-radius:8px;padding:12px;font:14px/1.6 Consolas,monospace;box-sizing:border-box}
button{margin-top:12px;background:#4fb3ff;color:#06121c;border:none;border-radius:8px;padding:10px 26px;font-size:15px;font-weight:700;cursor:pointer}
button:disabled{background:#2b3744;color:#8b9aab;cursor:not-allowed}
button.stop{background:#ff6b6b;margin-left:10px}
.card{background:#1a222b;border:1px solid #2b3744;border-radius:10px;padding:16px 20px;margin:16px 0;white-space:pre-wrap;word-break:break-word}
.meta{color:#3fd68f;font-size:13px}
.stat{color:#e5c07b;font-size:13px}
.err{color:#ff6b6b}
.tools span{display:inline-block;background:#22303d;border:1px solid #2b3744;border-radius:20px;padding:1px 10px;font-size:12px;color:#4fb3ff;margin:2px 4px 2px 0}
.userbar{display:flex;gap:8px;align-items:center;margin-bottom:12px;font-size:13px;color:#8b9aab}
.userbar input{background:#0a0e12;color:#d7e0e8;border:1px solid #2b3744;border-radius:6px;padding:5px 9px;font:13px Consolas,monospace}
</style></head><body><div class="wrap">
<h1>miniagent · 在线运行</h1>
<div class="sub">最小完备 coding agent · 后端 qwen3.7-max · <a href="/miniagent/">返回入口</a> · 每次请求独立工作目录 · 任务可取消</div>
<div class="userbar">用户 <input id="uname" placeholder="用户名(共享部署填)"> <input id="utoken" placeholder="访问令牌" type="password"> <span id="urole"></span></div>
<textarea id="t" placeholder="例如:创建一个 fib.py 实现斐波那契并写 unittest 跑通"></textarea><br>
<button id="go" onclick="run()">运行</button>
<button id="stop" class="stop" onclick="stopRun()" style="display:none">停止</button>
<div id="out"></div>
<script>
let runId=null,timer=null,tailN=0,tailTimer=null;
function auth(){try{return JSON.parse(localStorage.getItem('miniagent-user')||'{}')}catch(_){return{}}}
function saveAuth(){const u=document.getElementById('uname').value.trim(),k=document.getElementById('utoken').value.trim();
  localStorage.setItem('miniagent-user',JSON.stringify({u,k}));location.reload()}
function headers(){const a=auth();const h={'Content-Type':'application/json'};
  if(a.u)h['X-User']=a.u; if(a.k)h['X-Token']=a.k; return h}
(function(){const a=auth();if(a.u){document.getElementById('uname').value=a.u;
  document.getElementById('utoken').value=a.k||'';
  document.getElementById('urole').textContent='已保存 · <a href="#" onclick="saveAuth()">改</a>'}})();
async function run(){
  const t = document.getElementById('t').value.trim();
  if(!t) return;
  const btn = document.getElementById('go'), out = document.getElementById('out'), stop=document.getElementById('stop');
  btn.disabled = true; btn.textContent = '运行中...'; stop.style.display='inline-block';
  out.innerHTML = '<div class="card stat" id="st">启动中…</div><div class="card" id="live" style="display:none;max-height:260px;overflow-y:auto"></div>';
  try{
    const r = await fetch('/api/run',{method:'POST',headers:headers(),body:JSON.stringify({text:t})});
    const d = await r.json();
    if(!d.ok){ out.innerHTML = `<div class="card err">${d.error||'启动失败'}</div>`; reset(); return; }
    runId=d.run_id; poll();
  }catch(e){ out.innerHTML = `<div class="card err">网络错误: ${e}</div>`; reset(); }
}
function poll(){
  timer=setInterval(async()=>{
    try{
      const r=await fetch('/api/run/'+runId,{headers:headers()});
      const d=await r.json();
      const st=document.getElementById('st');
      if(st)st.textContent=(d.status==='queued'?('排队中 · 前方 '+Math.max(0,d.queued_ahead||0)+' 个任务'):
        ('运行中 · '+d.elapsed+'s'+(d.tools?(' · 已调用 '+d.tools.length+' 次工具'):'')));
      if(d.status==='done'||d.status==='error'||d.status==='cancelled'){
        clearInterval(timer); clearInterval(tailTimer); render(d); reset();
      }
    }catch(e){ clearInterval(timer); clearInterval(tailTimer); reset(); }
  },1000);
  tailTimer=setInterval(async()=>{
    if(!runId)return;
    try{
      const r=await fetch('/api/run/'+runId+'/tail?from='+tailN,{headers:headers()});
      const d=await r.json();
      if(d.ok&&d.deltas.length){
        tailN=d.n;
        const live=document.getElementById('live');
        live.style.display='block';
        live.textContent+=d.deltas.join('');
        live.scrollTop=live.scrollHeight;
      }
    }catch(_){}
  },400);
}
function render(d){
  const out=document.getElementById('out');
  if(d.status==='error'){out.innerHTML=`<div class="card err">${(d.error||'运行失败')}</div>`;return}
  const tools=(d.tools||[]).map(x=>`<span>${x}</span>`).join('');
  const head=d.status==='cancelled'
    ?`<div class="card stat">已取消 · 已执行的操作均已记录</div>`
    :`<div class="card meta">用量: prompt ${d.usage.prompt_tokens} + completion ${d.usage.completion_tokens} tokens · LLM 调用 ${d.usage.calls} 次 · 工具调用 ${(d.tools||[]).length} 次</div>`;
  out.innerHTML=head+(tools?`<div class="card tools">${tools}</div>`:'')
    +`<div class="card">${(d.result||'').replace(/&/g,'&amp;').replace(/</g,'&lt;')}</div>`;
}
async function stopRun(){
  if(!runId)return;
  const st=document.getElementById('st'); if(st)st.textContent='已请求取消，等待当前操作收尾…';
  try{ await fetch('/api/cancel/'+runId,{method:'POST',headers:headers()}); }catch(_){}
}
function reset(){ const btn=document.getElementById('go');
  btn.disabled=false; btn.textContent='运行';
  document.getElementById('stop').style.display='none'; runId=null; tailN=0;
  clearInterval(tailTimer); }
</script>
</div></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---- 基础 ----

    def _send(self, code: int, body: str,
              ctype: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _user(self) -> "_identity.User":
        return _identity.resolve_user(self.headers, _USERS)

    def _payload(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 1_000_000:
            self._json(400, {"ok": False, "error": "请求体长度非法"})
            return None
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return None
        return payload

    # ---- 路由 ----

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            return self._send(200, FORM)
        route0 = self.path.split("?")[0]
        if route0.startswith("/api/run/") and route0.endswith("/events"):
            run_id = route0[len("/api/run/"):-len("/events")]
            user = self._user()
            with _RUNS_LOCK:
                run = _RUNS.get(run_id)
            owner = run.user if run is not None else                 (_STORE.get_run(run_id) or {}).get("user")
            if owner is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and owner != user.name:
                return self._json(403, {"ok": False, "error": "无权访问该任务"})
            return self._json(200, {"ok": True,
                                    "events": _STORE.list_events(run_id)})
        if self.path.startswith("/api/run/"):
            tail_match = re.fullmatch(r"/api/run/([0-9a-f]+)/tail(?:\?from=(\d+))?",
                                      self.path)
            if tail_match:
                run_id, from_n = tail_match.group(1), int(tail_match.group(2) or 0)
                user = self._user()
                with _RUNS_LOCK:
                    run = _RUNS.get(run_id)
                if run is None:
                    return self._json(404, {"ok": False, "error": "run_id 不存在"})
                if not user.is_local and run.user != user.name:
                    return self._json(403, {"ok": False, "error": "无权访问该任务"})
                deltas, total = run.tail_deltas(from_n)
                return self._json(200, {"ok": True, "status": run.status,
                                        "deltas": deltas, "n": total})
            run_id = self.path[len("/api/run/"):]
            user = self._user()
            with _RUNS_LOCK:
                run = _RUNS.get(run_id)
            if run is not None:
                if not user.is_local and run.user != user.name:
                    _AUDIT.append("access_denied", user=user.name, run_id=run_id,
                                  action="read_run")
                    return self._json(403, {"ok": False, "error": "无权访问该任务"})
                return self._json(200, {"ok": True, **run.summary()})
            stored = _STORE.get_run(run_id)
            if stored is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and stored["user"] != user.name:
                _AUDIT.append("access_denied", user=user.name, run_id=run_id,
                              action="read_run")
                return self._json(403, {"ok": False, "error": "无权访问该任务"})
            return self._json(200, {"ok": True, "run_id": stored["id"],
                                    "status": stored["status"],
                                    "result": stored["result"],
                                    "error": stored["error"],
                                    "user": stored["user"],
                                    "session_id": stored["session_id"],
                                    "usage": json.loads(stored["usage_json"] or "{}")})
        if self.path.split("?")[0] == "/api/sessions":
            user = self._user()
            return self._json(200, {"ok": True,
                                    "sessions": _STORE.list_sessions(
                                        user=user.name, status="active")})
        if self.path.split("?")[0] == "/api/queue":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False, "error": "仅管理员可看全局队列"})
            return self._json(200, {"ok": True, "scheduler": _SCHED.snapshot()})
        if self.path.split("?")[0].startswith("/api/run/") and \
                self.path.split("?")[0].endswith("/events"):
            run_id = self.path.split("?")[0][len("/api/run/"):-len("/events")]
            user = self._user()
            with _RUNS_LOCK:
                run = _RUNS.get(run_id)
            owner = run.user if run is not None else \
                (self._STORE.get_run(run_id) or {}).get("user")
            if owner is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and owner != user.name:
                return self._json(403, {"ok": False, "error": "无权访问该任务"})
            return self._json(200, {"ok": True,
                                    "events": _STORE.list_events(run_id)})
        if self.path == "/api/writes":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False,
                                        "error": "仅管理员可查看核对队列"})
            status = "open"
            if "status=" in self.path:
                status = self.path.split("status=")[1].split("&")[0] or "open"
            return self._json(200, {"ok": True,
                                    "writes": _STORE.list_writes(status=status)})
        if self.path == "/api/audit":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False, "error": "仅管理员可读审计"})
            return self._json(200, {"ok": True,
                                    "events": _AUDIT.tail(limit=100,
                                                          user=user.name)})
        if self.path == "/api/stats":
            user = self._user()
            if not user.is_local and "admin" not in user.roles:
                return self._json(403, {"ok": False, "error": "仅管理员可看统计"})
            return self._json(200, {"ok": True, "store": _STORE.stats(),
                                    "scheduler": _SCHED.snapshot(),
                                    "runs_in_memory": len(_RUNS),
                                    "sessions_cached": len(_SESSION_AGENTS)})
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        route = self.path.split("?")[0]
        if route == "/api/run":
            return self._handle_run()
        if route.startswith("/api/cancel/"):
            return self._handle_cancel(route[len("/api/cancel/"):])
        if route.startswith("/api/steer/"):
            return self._handle_steer(route[len("/api/steer/"):])
        if route.startswith("/api/writes/"):
            return self._handle_resolve_write(route[len("/api/writes/"):])
        if route == "/api/query":
            return self._handle_query()
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def _handle_run(self) -> None:
        payload = self._payload()
        if payload is None:
            return
        text = str(payload.get("text") or "").strip()
        if not text:
            return self._json(400, {"ok": False, "error": "任务为空"})
        user = self._user()
        if _USERS and user.name == "unknown":
            return self._json(401, {"ok": False,
                                    "error": "服务已启用用户表，请提供有效的 X-User/X-Token"})
        # H02 幂等：同一 request_id 重复提交 → 返回既有运行（原子判定在
        # create_run 内的库锁下完成，并发重放不会产生第二行/第二次执行）
        request_id = str(payload.get("request_id")
                         or self.headers.get("Idempotency-Key") or "").strip()[:64]
        # H02 会话：原 ID 续聊（复用 workdir 与 transcript），归属校验
        session_id = str(payload.get("session_id") or "").strip()
        wd = None
        turn = 1
        if session_id:
            if not re.fullmatch(r"[0-9a-f]{6,32}", session_id):
                session_id = ""
            else:
                entry = _STORE.get_session(session_id)
                if entry:
                    if not user.is_local and entry["user"] != user.name:
                        _AUDIT.append("access_denied", user=user.name,
                                      action="resume_session", run_id=session_id)
                        return self._json(403, {"ok": False,
                                                "error": "该会话不属于当前用户"})
                    if entry.get("status") == "archived":
                        return self._json(409, {"ok": False,
                                                "error": "会话已归档，请开新会话"})
                    wd = entry["workdir"]
                    turn = int(entry.get("turn") or 0) + 1
        try:
            if wd is None:
                wd = _new_workdir()
            run_id = uuid.uuid4().hex[:12]
            sid = session_id or ""
            how, created = _STORE.create_run(run_id, sid, request_id,
                                             user.name, wd, text)
            if how == "duplicate":
                return self._json(200, {"ok": True, "duplicate": True,
                                        "run_id": created["id"],
                                        "status": created["status"]})
            run = WebRun(run_id, wd, text, user.name, user_ref=user,
                         session_id=sid, request_id=request_id)
            with _RUNS_LOCK:
                _RUNS[run_id] = run
            if not sid:
                sid = uuid.uuid4().hex[:12]
                _STORE.upsert_session(sid, user.name, wd, "", 1)
                run.session_id = sid

            # 多任务并发：经调度器准入（每会话串行/每用户上限/队列有界）
            admission = _SCHED.submit(run_id, user.name, sid,
                                      work=lambda: run_task_ex(run))
            if not admission.ok:
                _STORE.update_run_status(run_id, "rejected")
                _STORE.record_event(run_id, "run.rejected",
                                    reason=admission.reason)
                code = {"per_session": 409, "per_user": 429,
                        "queue_full": 503}.get(admission.reason, 429)
                return self._json(code, {"ok": False, "error": admission.detail,
                                         "reason": admission.reason})
            _STORE.record_event(run_id, "run.queued", user=user.name,
                                session_id=sid, queued_ahead=admission.queued_ahead)
            _AUDIT.append("run_start", user=user.name, run_id=run_id,
                          roles=sorted(user.roles), text_len=len(text),
                          session_id=sid, turn=turn,
                          status=admission.status)
            self._json(200, {"ok": True, "run_id": run_id, "workdir": wd,
                             "session_id": sid, "turn": turn,
                             "status": admission.status,
                             "queued_ahead": admission.queued_ahead})
        except Exception as e:
            self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def _handle_steer(self, run_id: str) -> None:
        """指导通道：向运行中任务投递用户指导——不打断 turn，下一个检查点生效。

        语义区分：排队中(run 还没启动)不接受 steer（等它开始）；
        已结束的任务返回 409 提示开新 turn。与「停止」(cancel) 互补。
        """
        user = self._user()
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
        if run is None:
            stored = _STORE.get_run(run_id)
            if stored is None:
                return self._json(404, {"ok": False, "error": "run_id 不存在"})
            if not user.is_local and stored["user"] != user.name:
                return self._json(403, {"ok": False, "error": "无权操作该任务"})
            return self._json(409, {"ok": False,
                                    "error": "任务已不在内存（可能已结束或服务重启）"})
        if not user.is_local and run.user != user.name:
            _AUDIT.append("access_denied", user=user.name, action="steer", run_id=run_id)
            return self._json(403, {"ok": False, "error": "无权操作该任务"})
        payload = self._payload() or {}
        text = str(payload.get("text") or "").strip()
        if not text:
            return self._json(400, {"ok": False, "error": "指导内容为空"})
        if run.status in ("done", "error", "cancelled"):
            return self._json(409, {"ok": False,
                                    "error": f"任务已结束（{run.status}），请发起新任务"})
        run.steer.send(text[:4000])
        _STORE.record_event(run_id, "run.steered", preview=text[:200])
        _AUDIT.append("run_steer", user=user.name, run_id=run_id,
                      text_len=len(text))
        return self._json(200, {"ok": True, "status": run.status,
                                "pending": run.steer.pending})

    def _handle_resolve_write(self, tail: str) -> None:
        """核对队列处置：{"status": "confirmed" | "rolled_back"}。"""
        user = self._user()
        if not user.is_local and "admin" not in user.roles:
            return self._json(403, {"ok": False, "error": "仅管理员可处置核对项"})
        try:
            write_id = int(tail.split("/")[0])
        except ValueError:
            return self._json(400, {"ok": False, "error": "非法 write id"})
        payload = self._payload() or {}
        status = str(payload.get("status") or "").strip()
        if status not in ("confirmed", "rolled_back"):
            return self._json(400, {"ok": False,
                                    "error": "status 须为 confirmed/rolled_back"})
        _STORE.resolve_write(write_id, status)
        _AUDIT.append("write_resolved", user=user.name, write_id=write_id,
                      status=status)
        self._json(200, {"ok": True})

    def _handle_cancel(self, run_id: str) -> None:
        user = self._user()
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
        if run is None:
            return self._json(404, {"ok": False, "error": "run_id 不存在"})
        if not user.is_local and run.user != user.name:
            _AUDIT.append("access_denied", user=user.name, run_id=run_id,
                          action="cancel_run")
            return self._json(403, {"ok": False, "error": "无权取消该任务"})
        run.cancel.request("user")
        if run.status == "running":
            run.status = "cancelling"   # 已请求取消，等待当前操作收尾
            _STORE.update_run_status(run_id, "cancelling")
        _AUDIT.append("run_cancel", user=user.name, run_id=run_id)
        self._json(200, {"ok": True, "status": run.status})

    def _handle_query(self) -> None:
        """旧接口：同步阻塞跑完返回（保留兼容）。"""
        payload = self._payload()
        if payload is None:
            return
        text = str(payload.get("text") or "").strip()
        if not text:
            return self._json(400, {"ok": False, "error": "任务为空"})
        if not _sem.acquire(blocking=False):
            return self._json(429, {"ok": False,
                                    "error": "当前有任务在运行，请稍后重试（并发闸=1）"})
        box: dict = {}

        def work() -> None:
            try:
                box["r"] = run_task(text)
            except Exception as e:  # agent 内部异常不拖死服务
                box["e"] = f"{type(e).__name__}: {e}"
            finally:
                _sem.release()

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(TASK_TIMEOUT)
        if t.is_alive():
            return self._json(504, {"ok": False,
                                    "error": f"任务超时（{TASK_TIMEOUT}s），已放弃等待"})
        if "e" in box:
            return self._json(500, {"ok": False, "error": box["e"][:500]})
        self._json(200, {"ok": True, **box["r"]})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[web] {fmt % args}", file=sys.stderr)


def main() -> None:
    port = int(os.environ.get("MINIAGENT_WEB_PORT", "19120"))
    os.makedirs(WEB_ROOT, exist_ok=True)
    _STORE.cleanup_events(ttl_days=7)          # F8：事件账本保留期
    orphans = _STORE.recover_interrupted()   # H02：重启恢复中断运行
    if orphans:
        print(f"[web] 重启恢复：{len(orphans)} 个中断运行已标记 interrupted，"
              f"其写操作进入核对队列", file=sys.stderr)
    print(f"[web] miniagent web listening on :{port}, workroot={WEB_ROOT}",
          file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
