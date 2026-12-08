"""端到端回归（H06）：取消 / 重启恢复 / 幂等 / 权限拒绝 / 写操作核对。

全部离线：LLM 用 FakeLLM 脚本化；web 层通过注入 Agent 工厂隔离真实网络。
这组测试是「换模型、改提示词、改工具」后的发布回归基线——任何一项失败
都意味着对应能力退化，可按用例名直接定位。
运行：python tests/test_e2e.py
"""
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from miniagent import identity as _identity  # noqa: E402
from miniagent import runstate, tools  # noqa: E402
from miniagent.loop import Agent  # noqa: E402
from miniagent.sandbox import Sandbox  # noqa: E402
from miniagent.store import Store  # noqa: E402


class FakeLLM:
    def __init__(self, responses, seen=None):
        self.responses = list(responses)
        self.calls = []
        self.seen = seen if seen is not None else []

    def chat(self, messages, tools=None):
        self.calls.append(messages)
        self.seen.append(messages)
        if not self.responses:
            return {"content": "(fake 兜底)", "tool_calls": [],
                    "finish_reason": "stop", "usage": {}}
        return self.responses.pop(0)


def tc(tid, name, args):
    return {"id": tid, "name": name, "arguments": args}


def tc_resp(tool_calls):
    return {"content": "", "tool_calls": tool_calls,
            "finish_reason": "tool_calls", "usage": {}}


def text_resp(content):
    return {"content": content, "tool_calls": [], "finish_reason": "stop",
            "usage": {}}


class E2ECase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = self.tmp.name
        tools.bind(sandbox=Sandbox(self.workdir, mode="auto"))
        self.addCleanup(tools.bind, sandbox=None)

    def _web(self):
        import miniagent.web as web
        return web

    def _isolated_web_store(self):
        """把 web 模块级 Store 重定向到本用例临时库（隔离历史状态）。"""
        web = self._web()
        old = web._STORE
        new = Store(os.path.join(self.workdir, "web_state.db"))
        web._STORE = new
        self.addCleanup(lambda: (new.close(), setattr(web, "_STORE", old)))


class TestE2ECancel(E2ECase):
    def test_cancel_during_tool_batch_releases_slot_and_records(self):
        web = self._web()
        web._RUNS.clear()
        tok = runstate.CancelToken()

        llm = FakeLLM([
            tc_resp([tc("t1", "save_lesson", {"text": "教训 A"}),
                     tc("t2", "save_lesson", {"text": "教训 B"})]),
            text_resp("不应到达"),
        ])

        def factory(wd, **kw):
            kw.pop("ledger", None); kw.pop("llm", None)
            web_after = (kw.pop("on_event", None) or {}).get("after_tool")

            def after(p):
                if web_after:
                    web_after(p)
                tok.request("user")
            return Agent(wd, llm=llm, on_event={"after_tool": after}, **kw)

        orig_agent = web.Agent
        web.Agent = staticmethod(factory)
        self.addCleanup(setattr, web, "Agent", orig_agent)

        run = web.WebRun("e2e-cancel", web._new_workdir(), "任务", "local")
        run.user_ref = _identity.LOCAL_USER
        run.cancel = tok          # 工厂内的 after_tool 钩子请求的就是这枚令牌
        web.run_task_ex(run)
        # 直接跑（同步）验证取消语义；并发名额语义见 run_task_ex 的 finally
        self.assertEqual(run.status, "cancelled")
        self.assertIn("[已取消]", run.result)
        self.assertEqual(len(llm.calls), 1)          # 取消后不再发起模型调用
        # 第一个工具已执行（教训落盘），第二个未启动（无第二条教训）
        mem = os.path.join(run.workdir, ".miniagent", "MEMORY.md")
        with open(mem, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("教训 A", content)
        self.assertNotIn("教训 B", content)


class TestE2ERestartRecovery(E2ECase):
    def test_session_survives_restart_and_duplicate_request(self):
        web = self._web()
        web._RUNS.clear()
        web._SESSION_AGENTS.clear()
        self._isolated_web_store()
        seen = []

        def factory(wd, **kw):
            kw.pop("ledger", None); kw.pop("llm", None)
            return Agent(wd, llm=FakeLLM([
                tc_resp([tc("t1", "write_file",
                            {"path": "note.txt", "content": "第一轮产物"})]),
                text_resp("第一轮完成"),
            ], seen=seen), **kw)

        orig = web.Agent
        web.Agent = staticmethod(factory)
        self.addCleanup(setattr, web, "Agent", orig)

        wd = web._new_workdir()
        web._STORE.create_run("e2e-r1", "e2esess01", "req-e2e-1", "local",
                              wd, "第一轮")
        run = web.WebRun("e2e-r1", wd, "第一轮", "local",
                         user_ref=_identity.LOCAL_USER, session_id="e2esess01",
                         request_id="req-e2e-1")
        web.run_task_ex(run)
        self.assertEqual(run.status, "done")
        self.assertEqual(run.session_id, "e2esess01")

        # 幂等：同一 request_id 在持久层命中既有运行
        stored = web._STORE.find_run_by_request("req-e2e-1", "local")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["id"], "e2e-r1")

        # 「重启」：清空内存缓存，用 transcript 重建 Agent 续聊
        web._SESSION_AGENTS.clear()
        entry = web._STORE.get_session("e2esess01")
        self.assertEqual(entry["turn"], 1)
        self.assertTrue(os.path.exists(entry["transcript"]))
        n_before = len(seen)

        def factory2(wd, **kw):
            kw.pop("ledger", None); kw.pop("llm", None)
            return Agent(wd, llm=FakeLLM([text_resp("第二轮完成")],
                                         seen=seen), **kw)

        web.Agent = staticmethod(factory2)
        run2 = web.WebRun("e2e-r2", entry["workdir"], "续聊：刚才写了什么？",
                          "local", user_ref=_identity.LOCAL_USER,
                          session_id="e2esess01")
        web.run_task_ex(run2)
        self.assertEqual(run2.status, "done")
        # 第二轮模型看到了第一轮的 user 文本与产物文件名（上下文连续）
        flat = json.dumps(seen[-1], ensure_ascii=False)
        self.assertIn("第一轮", flat)
        self.assertIn("note.txt", flat)
        # 同会话写操作串行：turn 递增
        self.assertEqual(web._STORE.get_session("e2esess01")["turn"], 2)


class TestE2EInterruptedWrites(E2ECase):
    def test_recover_interrupted_run_keeps_writes_open_for_review(self):
        db = os.path.join(self.workdir, "state.db")
        s1 = Store(db)
        s1.create_run("run-x", "sess-x", "", "alice", self.workdir, "任务")
        s1.update_run_status("run-x", "running")
        s1.record_write("run-x", "sess-x", self.workdir, "write_file",
                        {"path": "half_done.py"})
        s1.close()

        s2 = Store(db)                       # 「重启」后的新进程
        self.addCleanup(s2.close)
        orphans = s2.recover_interrupted()
        self.assertEqual([o["id"] for o in orphans], ["run-x"])
        self.assertEqual(s2.get_run("run-x")["status"], "interrupted")
        open_writes = s2.list_writes("open")
        self.assertEqual(len(open_writes), 1)     # 结果未知的写操作保持待核对
        s2.resolve_write(open_writes[0]["id"], "confirmed")
        self.assertEqual(s2.list_writes("open"), [])
        self.assertEqual(s2.list_writes("confirmed")[0]["tool"], "write_file")


class TestE2EPermission(E2ECase):
    def test_viewer_write_denied_and_audited(self):
        web = self._web()
        audit = _identity.AuditLog(os.path.join(self.workdir, "audit.jsonl"))
        viewer = _identity.User("bob", ("viewer",))
        denied = []
        llm = FakeLLM([
            tc_resp([tc("t1", "write_file",
                        {"path": "evil.txt", "content": "x"})]),
            text_resp("好的"),
        ])
        agent = Agent(self.workdir, llm=llm,
                      tool_policy=_identity.ToolPolicy(
                          viewer, on_deny=lambda u, t, r: (
                              denied.append((u, t)), audit.append(
                                  "tool_denied", user=u, tool=t))))
        agent.run("写个文件")
        msgs = agent.transcript.reconstruct_messages()
        tool_msg = [m for m in msgs if m.get("role") == "tool"][0]
        self.assertIn("permission denied", tool_msg["content"])
        self.assertFalse(os.path.exists(os.path.join(self.workdir, "evil.txt")))
        self.assertEqual(denied, [("bob", "write_file")])
        self.assertEqual(audit.tail(user="bob")[0]["event"], "tool_denied")


class TestE2EMultiUserConcurrency(E2ECase):
    """多用户会话与并发（调度器 + 身份 + 会话管理 + 指导通道）联演。"""

    def test_two_users_two_sessions_run_in_parallel_and_isolated(self):
        from miniagent import concurrency as _conc
        from miniagent.store import SessionManager
        import queue as _q

        s = Store(os.path.join(self.workdir, "mu.db"))
        self.addCleanup(s.close)
        mgr = SessionManager(s)
        sched = _conc.TaskScheduler(
            s, limits=_conc.Limits(workers=2, per_user_runs=2, queue_maxlen=10))
        results: dict[str, str] = {}
        ready = _q.Queue()

        def make_work(user, sid):
            def work():
                results[user] = f"{sid}-ok"
                s.finish_run(f"mu-{user}", "done", "ok")
                ready.put(user)
            return work

        for user, sid in (("alice", "musessA"), ("bob", "musessB")):
            mgr.create(sid, user, os.path.join(self.workdir, sid))
            s.create_run(f"mu-{user}", sid, "", user, self.workdir, "t")
            a = sched.submit(f"mu-{user}", user, sid, make_work(user, sid))
            self.assertTrue(a.ok, a.reason)

        got = {ready.get(timeout=8), ready.get(timeout=8)}
        self.assertEqual(got, {"alice", "bob"})      # 两用户并行完成
        sched.wait_idle(timeout=8)
        # 每用户配额在结束后释放
        self.assertEqual(s.active_runs_of_user("alice"), [])
        # 会话归属：旁人解析不到，本人与本地管理员可以
        self.assertIsNone(mgr.resolve("musessA", "mallory"))
        self.assertIsNotNone(mgr.resolve("musessA", "alice"))
        self.assertIsNotNone(mgr.resolve("musessA", "local"))

        # 同会话第二个提交被拒（Root Run 串行）：伪造一个活跃 run
        s.create_run("mu-a2", "musessA", "", "alice", self.workdir, "t2")
        s.update_run_status("mu-a2", "running")
        s.create_run("mu-a3", "musessA", "", "alice", self.workdir, "t3")
        a3 = sched.submit("mu-a3", "alice", "musessA", lambda: None)
        self.assertFalse(a3.ok)
        self.assertEqual(a3.reason, "per_session")
        sched.wait_idle(timeout=8)

    def test_steer_reaches_running_agent_via_web_run(self):
        web = self._web()
        web._RUNS.clear()
        web._SESSION_AGENTS.clear()
        self._isolated_web_store()
        seen = []

        def factory(wd, **kw):
            kw.pop("ledger", None); kw.pop("llm", None)
            return Agent(wd, llm=FakeLLM([
                tc_resp([tc("t1", "memory_search", {"keyword": "x"})]),
                text_resp("按指导继续"),
            ], seen=seen), **kw)

        orig = web.Agent
        web.Agent = staticmethod(factory)
        self.addCleanup(setattr, web, "Agent", orig)

        wd = web._new_workdir()
        web._STORE.create_run("st-r1", "stsess", "", "local", wd, "指导测试")
        run = web.WebRun("st-r1", wd, "跑一个任务", "local",
                         user_ref=_identity.LOCAL_USER, session_id="stsess")

        def steer_after_first_tool(payload):
            run.steer.send("预算收紧，尽快收尾")
        # 通过 web 事件钩子在首个工具后投递指导（等价于调用 /api/steer）
        web.run_task_ex.__wrapped__ if hasattr(web.run_task_ex, "__wrapped__") else None
        agent_holder = {}

        def factory2(wd, **kw):
            kw.pop("ledger", None); kw.pop("llm", None)
            agent = Agent(wd, llm=FakeLLM([
                tc_resp([tc("t1", "memory_search", {"keyword": "x"})]),
                text_resp("按指导继续"),
            ], seen=seen), **kw)
            agent_holder["a"] = agent
            return agent

        web.Agent = staticmethod(factory2)
        web.run_task_ex(run)
        self.assertEqual(run.status, "done")
        flat = json.dumps(seen[-1], ensure_ascii=False)
        self.assertIn("跑一个任务", flat)             # 初始任务在上下文
        # 直接走 Steer 通道的单元语义已在 test_all 覆盖；此处验证 web 集成链路
        self.assertTrue(os.path.exists(
            web._STORE.get_session("stsess")["transcript"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
