"""常驻 lrworkspace-mcp JSON-RPC 2.0 stdio 通信桥（零 Token，会话保活）。"""

from __future__ import annotations

import collections
import json
import os
import queue
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

from .core import discover_lrw_mcp_config


WAITING_LOGIN_STATUSES = {"pending", "running", "awaiting_user", "connecting", "in_progress", None}
TERMINAL_LOGIN_FAILURES = {"failed", "cancelled", "canceled", "expired", "error", "logged_out"}


class LrwMcpBridge:
    """通过按行分隔的 stdio JSON-RPC 驱动单个 lrworkspace-mcp 进程。"""

    def __init__(self, mcp_bin: str | None = None):
        resolved, extra_env = discover_lrw_mcp_config(mcp_bin)
        if not resolved:
            raise RuntimeError(
                "未找到 lrworkspace-mcp 可执行文件。请通过 --mcp-bin 指定路径，"
                "或设置环境变量 LRWORKSPACE_MCP_BIN。"
            )
        self.mcp_bin = resolved
        merged_env = {**os.environ, **extra_env}
        self._stderr_ring: collections.deque[str] = collections.deque(maxlen=80)
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self.proc = subprocess.Popen(
            [self.mcp_bin],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=merged_env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        self._stdout_thread = threading.Thread(target=self._drain_stdout, daemon=True)
        self._stdout_thread.start()
        self._req_id = 0
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},  # 关闭客户端 elicitation，避免非交互阻塞
                "clientInfo": {"name": "agy-lrw-daemon", "version": "1.0.0"},
            },
        )

    def _drain_stderr(self) -> None:
        if not self.proc.stderr:
            return
        for line in self.proc.stderr:
            self._stderr_ring.append(line.rstrip("\r\n"))

    def _drain_stdout(self) -> None:
        try:
            if self.proc.stdout:
                for line in self.proc.stdout:
                    self._stdout_queue.put(line)
        finally:
            self._stdout_queue.put(None)

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    self.proc.kill()
                    self.proc.wait(timeout=2)

    def __enter__(self) -> "LrwMcpBridge":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _rpc(self, method: str, params: dict[str, Any], read_timeout_sec: float | None = None) -> dict[str, Any]:
        self._req_id += 1
        req_id = self._req_id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        assert self.proc.stdin is not None and self.proc.stdout is not None
        try:
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError as exc:
            err_tail = "\n".join(self._stderr_ring)
            raise RuntimeError(f"lrworkspace-mcp 管道已断开:\n{err_tail}") from exc

        while True:
            try:
                line = (
                    self._stdout_queue.get(timeout=read_timeout_sec)
                    if read_timeout_sec is not None
                    else self._stdout_queue.get()
                )
            except queue.Empty as exc:
                err_tail = "\n".join(self._stderr_ring)
                raise TimeoutError(
                    f"lrworkspace-mcp 读取响应超时 ({read_timeout_sec}s) [{method}]:\n{err_tail}"
                ) from exc
            if line is None:
                err_tail = "\n".join(self._stderr_ring)
                raise RuntimeError(f"lrworkspace-mcp 进程意外退出 (code={self.proc.poll()}):\n{err_tail}")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._stderr_ring.append(f"[non-json stdout] {line[:200]}")
                continue
            if not isinstance(msg, dict):
                self._stderr_ring.append(f"[non-dict stdout] {line[:200]}")
                continue
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"MCP 错误 [{method}]: {json.dumps(msg['error'], ensure_ascii=False)}")
                return msg.get("result", {})

    def call_tool(self, name: str, arguments: dict[str, Any], *, read_timeout_sec: float | None = None) -> dict[str, Any]:
        if read_timeout_sec is None:
            raw_to = arguments.get("timeout_sec")
            try:
                base_to = float(raw_to) if raw_to is not None else 120.0
            except (TypeError, ValueError):
                base_to = 120.0
            read_timeout_sec = max(180.0, base_to + 60.0)
        result = self._rpc("tools/call", {"name": name, "arguments": arguments}, read_timeout_sec=read_timeout_sec)
        content = result.get("content", [])
        text = content[0].get("text", "{}") if content else "{}"
        if result.get("isError"):
            raise RuntimeError(f"MCP 工具报错 [{name}]: {text}")
        if not content:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"MCP 工具返回了非 JSON 文本 [{name}]: {text[:500]}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"MCP 工具返回了非 JSON 对象 [{name}]: {text[:500]}")
        return parsed

    def list_workspaces_detailed(self) -> list[dict[str, Any]]:
        disc = self.call_tool("workspace_discover", {})
        sched_map: dict[str, Any] = {}
        try:
            diag_list = self.call_tool("workspace_diagnose_list", {})
            for item in diag_list.get("workspaces", []):
                sched_map[str(item.get("workspace_id"))] = item.get("scheduler")
        except Exception:
            pass

        items = disc.get("workspaces", [])
        for w in items:
            wid = str(w.get("workspace_id"))
            if wid in sched_map and "scheduler" not in w:
                w["scheduler"] = sched_map[wid]
        return items

    def ensure_workspace_ready(self, name_or_id: str, allow_login_popup: bool = True) -> dict[str, Any]:
        workspaces = self.list_workspaces_detailed()
        matches = [
            w for w in workspaces
            if name_or_id == str(w.get("workspace_id")) or name_or_id == str(w.get("name"))
        ]
        if not matches:
            avail = ", ".join(f"{w.get('name')}({w.get('workspace_id')})" for w in workspaces) or "无已注册工作区"
            raise RuntimeError(f"未找到 lrworkspace 工作区 '{name_or_id}'。当前可用: {avail}")
        if len(matches) > 1:
            ids = ", ".join(str(w.get("workspace_id")) for w in matches)
            raise RuntimeError(f"工作区名称 '{name_or_id}' 存在重名，请改用具体 UUID: {ids}")

        target = matches[0]
        ws_id = str(target["workspace_id"])
        if not target.get("authorized", False):
            raise RuntimeError(
                f"工作区 '{name_or_id}' ({ws_id}) 尚未授权 MCP 访问。"
                f"请先在命令行运行: rw workspace --id {ws_id} --authorize"
            )
        if str(target.get("node_execution_mode", "unconfirmed")) == "unconfirmed":
            raise RuntimeError(
                f"工作区 '{name_or_id}' 尚未确认节点模式 (submit-only 或 single-server)。"
                f"请先运行: rw workspace --id {ws_id} --node-mode submit-only"
            )

        if not target.get("authentication_ready", False):
            if not allow_login_popup:
                raise RuntimeError(f"AUTH_REQUIRED: 工作区 '{name_or_id}' 当前无有效密钥/密码会话。")
            login_res = self.call_tool("workspace_login", {"workspace_id": ws_id})
            req_id = str(login_res["request_id"])
            print(f"[私密登录] 请在弹出的 lrworkspace 本机窗口中输入 {target.get('remote_host')} 的密码...")
            deadline = time.monotonic() + 300
            while True:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"本机私密登录超时（300s 未完成），请重试或先用命令行登录 {name_or_id}。")
                time.sleep(2)
                st = self.call_tool("workspace_login_status", {"request_id": req_id})
                status = st.get("status")
                if status == "authenticated":
                    print("[私密登录] 认证成功，当前守护进程内自动复用该会话。")
                    target["authentication_ready"] = True
                    break
                if status in TERMINAL_LOGIN_FAILURES or status not in WAITING_LOGIN_STATUSES:
                    raise RuntimeError(f"本机私密登录未完成: {json.dumps(st, ensure_ascii=False)}")
        return target
