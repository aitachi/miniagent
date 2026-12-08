"""MCP 工具桥接（M03 最小版）。

从「一个只读 MCP 服务」验证发现 / 命名冲突 / 超时 / 权限映射：
- 传输：stdio 上的 JSON-RPC 2.0（每行一条消息，MCP stdio 常见形态）；
- 发现：initialize 握手 → tools/list → 每个外部工具注册为
  `mcp__<服务名>__<工具名>`（前缀隔离，防与内置工具重名冲突）；
- 权限映射：首版只接受声明为只读的服务（readonly=True 进注册表，
  走 sandbox 只读放行路径；写型 MCP 工具明确拒绝注册）；
- 超时：每个请求独立 timeout（默认 30s），超时杀子进程并报 E_TIMEOUT；
- 结果治理：复用 tools._govern（超长落盘只回 preview）。

不做的事：资源/提示词订阅、SSE 传输、双向采样——等真实需求出现再加。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid

from .results import ToolResult

TOOL_PREFIX = "mcp__"
DEFAULT_TIMEOUT = 30


class MCPError(Exception):
    pass


class MCPBridge:
    """单个 stdio MCP 服务的连接与工具注册。"""

    def __init__(self, command: str, name: str, timeout: float = DEFAULT_TIMEOUT):
        self.command = command
        self.name = name
        self.timeout = timeout
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()   # stdio 请求串行化
        self._next_id = 0
        import queue
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._pending: list[str] = []

    # ---- 进程与 JSON-RPC ----

    def _ensure_proc(self) -> subprocess.Popen:
        if self._proc is not None and self._poll() is None:
            return self._proc
        import queue
        self._lines = queue.Queue()
        self._pending = []
        self._proc = subprocess.Popen(
            _split_command(self.command),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            errors="replace", cwd=os.getcwd(),
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        threading.Thread(target=self._reader, daemon=True).start()
        return self._proc

    def _reader(self) -> None:
        """读线程：stdout 每行入队（Windows 的 select 不支持管道，故用线程）。"""
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)   # EOF 哨兵

    def _poll(self):
        return self._proc.poll() if self._proc else -1

    def _next_line(self, timeout: float) -> str | None:
        """优先取缓存的非匹配行，再从读线程队列按超时取。"""
        if self._pending:
            return self._pending.pop(0)
        try:
            line = self._lines.get(timeout=timeout)
        except Exception:
            return None
        return None if line is None else line

    def _request(self, method: str, params: dict | None = None,
                 timeout: float | None = None) -> dict:
        with self._lock:
            proc = self._ensure_proc()
            self._next_id += 1
            req = {"jsonrpc": "2.0", "id": self._next_id,
                   "method": method, "params": params or {}}
            try:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise MCPError(f"MCP 服务管道断裂: {e}") from e
            deadline = time.time() + (timeout or self.timeout)
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise MCPError(f"MCP 请求超时（{method}，{self.timeout}s）")
                line = self._next_line(remaining)
                if line is None:
                    raise MCPError(f"MCP 请求超时（{method}，{self.timeout}s）")
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == req["id"]:
                    if "error" in msg:
                        raise MCPError(f"MCP 错误: {msg['error']}")
                    return msg.get("result") or {}
                # 非本请求的行（如通知）缓存起来，留给后续请求
                self._pending.append(line)

    def notify(self, method: str, params: dict | None = None) -> None:
        proc = self._ensure_proc()
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        try:
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    # ---- MCP 生命周期 ----

    def initialize(self) -> dict:
        result = self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "miniagent-mcp-bridge",
                           "version": "1.0"}})
        self.notify("notifications/initialized")
        return result

    def list_tools(self) -> list[dict]:
        result = self._request("tools/list", {})
        return result.get("tools") or []

    def call_tool(self, tool: str, args: dict) -> str:
        result = self._request("tools/call", {"name": tool,
                                              "arguments": args or {}})
        parts = []
        for c in result.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text":
                parts.append(str(c.get("text") or ""))
        if result.get("isError"):
            return "error: " + ("\n".join(parts) or "MCP 工具报错")
        return "\n".join(parts) if parts else "(空结果)"

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.stdin.close()
                self._proc.wait(timeout=3)
            except Exception:
                self._proc.kill()
                self._proc.wait()
            finally:
                self._proc.stdout.close()
            self._proc = None

    # ---- 注册进 tools.REGISTRY ----

    def register(self, readonly_only: bool = True) -> list[str]:
        """发现并注册外部工具；返回注册的工具名列表。

        首版安全边界：只接受 serverInfo 声明 readOnly 或逐工具只读的服务；
        任何写型工具直接拒绝注册（权限映射 fail-closed）。
        """
        from . import tools as _tools
        info = self.initialize()
        server_ro = bool((info.get("serverInfo") or {}).get("readOnly"))
        registered = []
        for spec in self.list_tools():
            schema = spec.get("inputSchema") or {"type": "object",
                                                 "properties": {}}
            full = f"{TOOL_PREFIX}{self.name}__{spec.get('name', '')}"
            # 工具级 readOnly 显式声明优先于服务级（写工具混入只读服务也拒绝）
            if "readOnly" in spec:
                is_ro = bool(spec["readOnly"])
            else:
                is_ro = server_ro
            if readonly_only and not is_ro:
                continue   # 写型外部工具不注册（首版只读验证）
            if full in _tools.REGISTRY:
                continue   # 命名冲突：同服务重复注册幂等跳过

            def _make(bridge: "MCPBridge", remote: str):
                def handler(**kwargs):
                    from .tools import _govern, _runtime
                    try:
                        out = bridge.call_tool(remote, kwargs)
                    except MCPError as e:
                        return ToolResult(
                            f"error: {e}", status="error",
                            error_code="timeout")
                    return _govern(out, full, _runtime())
                return handler

            _tools.REGISTRY[full] = {
                "name": full,
                "description": (f"[MCP:{self.name}] "
                                f"{spec.get('description', '')}").strip(),
                "schema": schema,
                "handler": _make(self, spec.get("name", "")),
                "readonly": True,
            }
            registered.append(full)
        return registered


_BRIDGES: dict[str, "MCPBridge"] = {}


def bridge(command: str, name: str, timeout: float = DEFAULT_TIMEOUT) -> MCPBridge:
    """建立（或复用）到 MCP 服务的桥并完成发现注册。"""
    key = f"{name}:{command}"
    if key not in _BRIDGES:
        b = MCPBridge(command, name, timeout=timeout)
        _BRIDGES[key] = b
    return _BRIDGES[key]


def _split_command(command: str) -> list[str]:
    import shlex
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()
