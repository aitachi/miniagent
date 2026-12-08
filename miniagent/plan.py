"""长任务计划与检查点（M04）。

复杂改造需要明确记录「哪些子目标完成、哪些验证未通过」，并在压缩或
恢复后从**未完成的验证项**继续——而不是靠模型回忆。

- PlanStore：goal / steps[{id,desc,status}] / pass_criteria[{id,desc,done}]，
  持久化 <workdir>/.miniagent/plan.json（tmp+rename 原子写）；
- 工具：plan_create / plan_update / plan_status（写两个，读一个）；
- 恢复语义：压缩（compact）或 --resume 之后，模型第一步应 plan_status
  拿到未完成项列表继续；小任务保持现有单循环，不强制建计划。
"""
from __future__ import annotations

import json
import os
import time

from .tools import _runtime, _workdir

STEP_PENDING = "pending"
STEP_DONE = "done"
STEP_FAILED = "failed"


class PlanError(Exception):
    pass


class PlanStore:
    def __init__(self, workdir: str):
        self.workdir = os.path.abspath(workdir)
        self.path = os.path.join(self.workdir, ".miniagent", "plan.json")

    # ---- 持久化 ----

    def _load(self) -> dict | None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def _save(self, plan: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        plan["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # ---- API ----

    def create(self, goal: str, steps: list[str],
               pass_criteria: list[str] | None = None) -> dict:
        if self._load() is not None:
            raise PlanError("已有进行中的计划；用 plan_status 查看，或先完成/放弃")
        if not str(goal).strip():
            raise PlanError("目标不能为空")
        plan = {
            "goal": goal.strip(),
            "steps": [{"id": f"s{i+1}", "desc": str(s).strip(),
                       "status": STEP_PENDING}
                      for i, s in enumerate(steps) if str(s).strip()],
            "pass_criteria": [{"id": f"c{i+1}", "desc": str(c).strip(),
                               "done": False}
                              for i, c in enumerate(pass_criteria or [])
                              if str(c).strip()],
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self._save(plan)
        return plan

    def update_step(self, step_id: str, status: str) -> dict:
        plan = self._require()
        if status not in (STEP_PENDING, STEP_DONE, STEP_FAILED):
            raise PlanError(f"非法步骤状态: {status}")
        for s in plan["steps"]:
            if s["id"] == step_id:
                s["status"] = status
                self._save(plan)
                return plan
        raise PlanError(f"步骤不存在: {step_id}")

    def mark_criterion(self, cid: str, done: bool) -> dict:
        plan = self._require()
        for c in plan["pass_criteria"]:
            if c["id"] == cid:
                c["done"] = bool(done)
                self._save(plan)
                return plan
        raise PlanError(f"验证项不存在: {cid}")

    def _require(self) -> dict:
        plan = self._load()
        if plan is None:
            raise PlanError("尚无计划；先 plan_create")
        return plan

    def status(self) -> dict:
        plan = self._load()
        if plan is None:
            return {"exists": False}
        undone_steps = [s["id"] for s in plan["steps"]
                        if s["status"] != STEP_DONE]
        unmet = [c["id"] for c in plan["pass_criteria"] if not c["done"]]
        return {"exists": True, **plan,
                "undone_steps": undone_steps, "unmet_criteria": unmet,
                "next_action": (f"先补齐未通过验证: {unmet}" if unmet
                                else (f"继续步骤: {undone_steps[0]}"
                                      if undone_steps else "全部完成"))}


# ---- 工具注册（宿主显式调用，保持核心 11 工具注册表默认不变） ----

def register() -> list[str]:
    from .tools import tool

    @tool("plan_create", "创建长任务计划：目标/步骤/通过条件（检查点持久化，压缩或恢复后从未完成项继续）。", {
        "type": "object",
        "properties": {
            "goal": {"type": "string"},
            "steps": {"type": "string", "description": "步骤列表，分号分隔"},
            "pass_criteria": {"type": "string", "description": "通过条件，分号分隔（可空）"},
        },
        "required": ["goal", "steps"],
    })
    def plan_create(goal: str, steps: str, pass_criteria: str = "") -> str:
        store = PlanStore(_workdir())
        try:
            plan = store.create(goal,
                                [s for s in steps.split("；") if s.strip()],
                                [c for c in pass_criteria.split("；")
                                 if c.strip()] or None)
        except PlanError as e:
            return f"error: {e}"
        return (f"计划已建立：{len(plan['steps'])} 步 / "
                f"{len(plan['pass_criteria'])} 项通过条件。用 plan_update 推进。")

    @tool("plan_update", "推进计划：更新步骤状态（done/failed/pending）或勾验通过条件。", {
        "type": "object",
        "properties": {
            "step_id": {"type": "string", "description": "步骤 id（如 s1）；勾验证项时留空"},
            "status": {"type": "string", "description": "done/failed/pending"},
            "criterion_id": {"type": "string", "description": "通过条件 id（如 c1）"},
            "criterion_done": {"boolean"},
        },
    })
    def plan_update(step_id: str = "", status: str = "",
                    criterion_id: str = "", criterion_done: bool = True) -> str:
        store = PlanStore(_workdir())
        try:
            if criterion_id:
                store.mark_criterion(criterion_id, criterion_done)
            elif step_id:
                store.update_step(step_id, status or STEP_DONE)
            else:
                raise PlanError("需要 step_id 或 criterion_id")
        except PlanError as e:
            return f"error: {e}"
        return "已更新。" + _status_line(store)

    @tool("plan_status", "查看计划进度与下一步（未完成验证优先；压缩/恢复后先看这里）。", {
        "type": "object",
        "properties": {},
    }, readonly=True)
    def plan_status() -> str:
        store = PlanStore(_workdir())
        return _status_line(store)

    def _status_line(store: PlanStore) -> str:
        st = store.status()
        if not st.get("exists"):
            return "（尚无计划）"
        done = sum(1 for s in st["steps"] if s["status"] == STEP_DONE)
        met = sum(1 for c in st["pass_criteria"] if c["done"])
        return (f"目标: {st['goal']}\n步骤: {done}/{len(st['steps'])} 完成"
                f"（未完成: {st['undone_steps'] or '无'}）\n"
                f"验证: {met}/{len(st['pass_criteria'])} 通过"
                f"（未通过: {st['unmet_criteria'] or '无'}）\n"
                f"下一步: {st['next_action']}")

    return ["plan_create", "plan_update", "plan_status"]
