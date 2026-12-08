"""代码变更审阅与验证（M01）。

任务结束生成「本轮改了什么、跑了哪些检查、哪些失败」的审阅报告：
- 按文件分组的 diff（difflib，零依赖；单文件 diff 限 200 行防报告爆炸）；
- 区分本轮改动与运行前已有改动：快照在 Agent 启动前打，快照后的全部变化
  算本轮；git 仓另用 `git status --porcelain` 标注基线脏文件（非本轮产生）；
- bash 命令与退出码（从工具结果尾部的 [exit code: N] 解析）；
- 测试摘要（识别 unittest/pytest 的 Ran N tests / OK / FAILED 行）。

报告落盘 <workdir>/.miniagent/changes_report.md；快照只记 相对路径 →
(size, mtime_ns)，不读内容——大仓零负担。
"""
from __future__ import annotations

import difflib
import os
import re
import subprocess
import time

SKIP_DIRS = {".git", ".miniagent", "__pycache__", "node_modules", ".venv",
             "tool_results", "sessions"}
MAX_FILE_BYTES = 200_000        # 超过只记大小变化，不做文本 diff
MAX_DIFF_LINES = 200
EXIT_RE = re.compile(r"\[exit code: (-?\d+)\]\s*$")
TEST_RE = re.compile(r"(Ran (\d+) tests?|^\s*OK\s*$|FAILED|(\d+) passed|"
                     r"(\d+) failed)", re.MULTILINE)


def _iter_files(workdir: str):
    for root, dirs, files in os.walk(workdir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, workdir)
            yield path, rel.replace(os.sep, "/")


def snapshot(workdir: str) -> dict:
    """只读快照：{rel: "size:mtime_ns"}。"""
    snap = {}
    for path, rel in _iter_files(workdir):
        try:
            st = os.stat(path)
            snap[rel] = f"{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            continue
    return snap


def git_dirty(workdir: str) -> list[str]:
    """git 仓的基线脏文件（运行前已有改动；非 git 仓返回空）。"""
    if not os.path.isdir(os.path.join(workdir, ".git")):
        return []
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=workdir, capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return []
        return [line.strip() for line in (proc.stdout or "").splitlines()
                if line.strip()][:50]
    except (OSError, subprocess.TimeoutExpired):
        return []


class ChangeTracker:
    """用法：t=ChangeTracker(workdir); t.before() → 跑任务 → t.after(bash_calls)

    快照 = 文件戳 + 文本内容缓存（≤200KB 非二进制；大文件只记大小变化）。
    """

    def __init__(self, workdir: str):
        self.workdir = os.path.abspath(workdir)
        self.snap: dict = {}
        self._contents: dict[str, str] = {}
        self.baseline_dirty: list[str] = []
        self.started = 0.0

    def before(self) -> None:
        self.snap = snapshot(self.workdir)
        self._contents = {}
        for rel in self.snap:
            path = os.path.join(self.workdir, rel)
            try:
                if os.path.getsize(path) <= MAX_FILE_BYTES:
                    with open(path, "rb") as f:
                        raw = f.read(4096)
                    if b"\x00" in raw:
                        continue
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        self._contents[rel] = f.read()
            except OSError:
                continue
        self.baseline_dirty = git_dirty(self.workdir)
        self.started = time.time()

    def after(self, bash_calls: list[dict] | None = None) -> str:
        """bash_calls: [{command, result}]（after_tool 事件收集）。返回 markdown 报告。"""
        now = snapshot(self.workdir)
        added, changed, removed, binary = [], [], [], []
        for rel, stamp in now.items():
            if rel not in self.snap:
                added.append(rel)
            elif self.snap[rel] != stamp:
                (binary if _is_binary(os.path.join(self.workdir, rel))
                 else changed).append(rel)
        for rel in self.snap:
            if rel not in now:
                removed.append(rel)

        lines = [f"# 变更审阅报告",
                 f"- 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                 f"- 本轮: 新增 {len(added)} · 修改 {len(changed)} · 删除 {len(removed)}"
                 f" · 二进制/超大 {len(binary)}"]

        if self.baseline_dirty:
            lines += ["", "## 运行前已有改动（非本轮产生，恢复操作不涉及）"]
            lines += [f"- `{p}`" for p in self.baseline_dirty]

        if removed:
            lines += ["", "## 删除的文件"]
            lines += [f"- `{r}`" for r in removed]
        if binary:
            lines += ["", "## 二进制/大文件变化（只记大小）"]
            lines += [f"- `{r}`" for r in binary]

        if added or changed:
            lines += ["", "## 按文件分组的 diff"]
            for rel in sorted(added):
                lines += [f"", f"### ＋ `{rel}`（新增）"]
                lines += self._diff(rel, None)
            for rel in sorted(changed):
                lines += [f"", f"### ✎ `{rel}`（修改）"]
                lines += self._diff(rel, self.snap[rel])

        lines += ["", "## 命令与退出码"]
        if bash_calls:
            for c in bash_calls:
                code = self._exit_code(str(c.get("result", "")))
                cmd = str(c.get("command", "")).strip().splitlines()
                first = (cmd[0][:100] + "…") if cmd and len(cmd[0]) > 100 else (
                    cmd[0] if cmd else "(空)")
                mark = "✓" if code == 0 else "✗"
                lines.append(f"- {mark} `{first}` → exit {code}")
        else:
            lines.append("-（本轮未执行 bash 命令）")

        summary = self._test_summary(bash_calls or [])
        lines += ["", "## 测试摘要"]
        lines += summary or ["-（未识别到测试输出）"]

        report = "\n".join(lines)
        outdir = os.path.join(self.workdir, ".miniagent")
        os.makedirs(outdir, exist_ok=True)
        with open(os.path.join(outdir, "changes_report.md"), "w",
                  encoding="utf-8") as f:
            f.write(report)
        return report

    # ---- 内部 ----

    @staticmethod
    def _exit_code(result: str) -> int | None:
        m = EXIT_RE.search(result.strip())
        return int(m.group(1)) if m else None

    def _diff(self, rel: str, old_stamp: str | None) -> list[str]:
        path = os.path.join(self.workdir, rel)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                new_text = f.read()
        except OSError:
            return ["-（无法读取）"]
        if len(new_text) > MAX_FILE_BYTES:
            return [f"-（{len(new_text)} 字符，超上限只记大小变化）"]
        if old_stamp is None:
            old_lines = []
        else:
            old_lines = self._contents.get(rel, "").splitlines(keepends=True)
        diff = list(difflib.unified_diff(
            old_lines, new_text.splitlines(keepends=True),
            fromfile=f"a/{rel}" if old_stamp else "/dev/null",
            tofile=f"b/{rel}", n=2))
        if not diff:
            return ["-（内容级无差异：仅时间戳/元数据变化）"]
        if len(diff) > MAX_DIFF_LINES:
            diff = diff[:MAX_DIFF_LINES] + [f"...[diff 截断，共 {len(diff)} 行]\n"]
        return ["".join(diff).rstrip()]

    @staticmethod
    def _test_summary(bash_calls: list[dict]) -> list[str]:
        out = []
        for c in bash_calls:
            result = str(c.get("result", ""))
            cmd = str(c.get("command", "")).strip()
            hits = TEST_RE.findall(result) if TEST_RE.search(result) else []
            if not hits:
                continue
            first = cmd.splitlines()[0][:80] if cmd.splitlines() else "(空)"
            status = "✗ FAILED" if ("FAILED" in result or "failed" in result
                                    and "0 failed" not in result) else "✓"
            out.append(f"- {status} `{first}`")
            for line in result.splitlines():
                s = line.strip()
                if s.startswith("Ran ") or s == "OK" or s.startswith("FAILED") \
                        or ("passed" in s and "failed" in s):
                    out.append(f"  - {s[:120]}")
        return out


def _is_binary(path: str) -> bool:
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            return True
        with open(path, "rb") as f:
            return b"\x00" in f.read(4096)
    except OSError:
        return True
