#!/usr/bin/env python3
"""
LRW Bio Orchestrator 会话内聚零上下文侧边栏 MCP App 服务端（SEP-1865 / Antigravity aux_pane）。

设计要点：
1. 纯 Python 标准库实现 Stdio JSON-RPC 2.0 MCP Server（零 pip 第三方依赖，Windows/Linux/macOS 开箱即用）；
2. 仅暴露 1 个会话侧边栏入口工具 `open_bio_panel`（严格按当前 `conversation_id` 主动探测并隔离本会话任务，绝不跨会话串台）；
3. 其余交互动作（会话任务同步、模型与思考强度热切换、单轮无状态 `Helium Low` 状态总结、代码方案确认/打回、打开 `present-html` 演示稿）
   均标记 `_meta.ui.visibility = ["app"]`——对大模型完全隐藏，占 0 个主对话上下文 Token；
4. `tools/call` 采用工作线程并发分发 + stdout 写锁，生成总结期间绝不阻塞宿主 `ping` 或切换标签页。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from daemon_lib.agent_config import (
    reset_all_agent_overrides,
    save_agent_override,
)
from daemon_lib.core import (
    IS_WINDOWS,
    configure_stdio_utf8,
    read_text_utf8,
    utf8_child_env,
)
from daemon_lib.panel_data import (
    build_panel_snapshot,
    is_task_daemon_alive,
    resolve_session_conversation_id,
)
from daemon_lib.state import (
    calc_scripts_sha256,
    register_task_for_panel,
)
from daemon_lib.walkthrough import write_confirm_response_signal


APP_URI = "ui://lrw-bio/panel.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_HTML_PATH = (_SCRIPTS_DIR.parent / "ui" / "bio_panel.html").resolve()
DAEMON_RUNNER_PATH = (_SCRIPTS_DIR / "daemon_runner.py").resolve()


def _child_env_with_cid(conversation_id: str) -> dict[str, str]:
    env = utf8_child_env()
    if conversation_id:
        env["LRW_BIO_CONVERSATION_ID"] = conversation_id
    return env


def handle_run_brief(
    task_dir_str: str,
    question: str,
    data_dir: Path | None,
    conversation_id: str = "",
) -> dict[str, Any]:
    td = Path(task_dir_str).expanduser().resolve()
    if not td.is_dir():
        raise RuntimeError(f"任务目录不存在: {td}")
    register_task_for_panel(td, conversation_id=conversation_id or None)
    cmd = [sys.executable, "-u", str(DAEMON_RUNNER_PATH), "brief", str(td), "--no-login"]
    if conversation_id:
        cmd.extend(["--conversation-id", conversation_id])
    if question.strip():
        cmd.extend(["-q", question.strip()])
    res = subprocess.run(
        cmd,
        cwd=str(td),
        env=_child_env_with_cid(conversation_id),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout or f"exit={res.returncode}").strip()[-1200:]
        raise RuntimeError(f"生成状态总结失败: {err_msg}")
    return build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=str(td),
        conversation_id=conversation_id or None,
    )


def handle_confirm_code(
    task_dir_str: str,
    action: str,
    message: str,
    data_dir: Path | None,
    conversation_id: str = "",
) -> dict[str, Any]:
    td = Path(task_dir_str).expanduser().resolve()
    if not td.is_dir():
        raise RuntimeError(f"任务目录不存在: {td}")
    register_task_for_panel(td, conversation_id=conversation_id or None)
    act = action.strip().lower()
    if act not in ("approve", "revise", "architect_auto"):
        raise RuntimeError(f"不支持的确认动作: {action}")
    if act == "revise" and not message.strip():
        raise RuntimeError("打回修改时请填写具体的修改意见。")

    comb_sha, _ = calc_scripts_sha256(td / "scripts")
    alive = is_task_daemon_alive(td)
    if alive and act in ("approve", "revise"):
        write_confirm_response_signal(td, action=act, message=message.strip(), target_sha256=comb_sha or "*")
        mode_note = "已向运行中的守护进程发送即时信号（1 秒内自动接续执行）"
    else:
        log_p = td / "state" / "panel_resume.log"
        log_p.parent.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-u", str(DAEMON_RUNNER_PATH), "confirm-code", str(td)]
        if conversation_id:
            cmd.extend(["--conversation-id", conversation_id])
        if act == "approve":
            cmd.append("--approve")
        elif act == "architect_auto":
            cmd.append("--architect-auto")
        else:
            cmd.extend(["-m", message.strip()])
        cmd.append("--resume")
        fh = log_p.open("ab")
        popen_kw: dict[str, Any] = {
            "cwd": str(td),
            "env": _child_env_with_cid(conversation_id),
            "stdin": subprocess.DEVNULL,
            "stdout": fh,
            "stderr": subprocess.STDOUT,
        }
        if IS_WINDOWS:
            popen_kw["creationflags"] = 0x00000200 | 0x00000008
        else:
            popen_kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kw)
        finally:
            fh.close()
        mode_note = f"已在后台自动启动续跑进程 (PID={proc.pid}，日志见 state/panel_resume.log)"

    snap = build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=str(td),
        conversation_id=conversation_id or None,
    )
    snap["notice"] = mode_note
    return snap


def handle_set_agent_model(
    args: dict[str, Any],
    data_dir: Path | None,
    conversation_id: str = "",
) -> dict[str, Any]:
    agent_key = str(args.get("agent_key") or "").strip()
    scope = str(args.get("scope") or "global").strip().lower()
    if scope not in ("global", "task"):
        scope = "global"
    reset = bool(args.get("reset", False))
    td_raw = str(args.get("task_dir") or "").strip()
    td_path = Path(td_raw).expanduser().resolve() if td_raw else None

    if reset and agent_key == "all":
        reset_all_agent_overrides(scope=scope, task_dir=td_path)
        note = "已将全部 Agent 恢复为推荐异构默认排班" if scope == "global" else "已清除当前任务的自定义模型覆盖"
    else:
        save_agent_override(
            agent_key=agent_key,
            model=str(args.get("model") or "") or None,
            thinking=str(args.get("thinking") or "") or None,
            scope=scope,
            task_dir=td_path,
            reset=reset,
        )
        scope_cn = "当前任务" if scope == "task" else "全局默认"
        note = (
            f"已恢复 {agent_key} 的{scope_cn}推荐模型"
            if reset
            else f"已更新 {agent_key} ({scope_cn}) → {args.get('model')} · {args.get('thinking')}（下一轮调用自动热生效）"
        )

    snap = build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=td_raw or None,
        conversation_id=conversation_id or None,
    )
    snap["notice"] = note
    return snap


def handle_open_html_report(
    html_path_str: str,
    task_dir_str: str,
    data_dir: Path | None,
    conversation_id: str = "",
) -> dict[str, Any]:
    """在本地桌面默认浏览器打开 present-html 生成的静态 HTML 汇报文件（严格校验仅允许本会话任务/项目下的 .html 文件）。"""
    hp = Path(html_path_str).expanduser().resolve()
    if not hp.is_file() or hp.suffix.lower() != ".html":
        raise RuntimeError(f"无效的 HTML 结果文件: {hp}")
    snap = build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=task_dir_str or None,
        conversation_id=conversation_id or None,
    )
    allowed_paths = {
        str(Path(item["path"]).resolve())
        for item in [
            *(snap.get("overview", {}).get("present_html_files") or []),
            *((snap.get("selected") or {}).get("result_view", {}).get("present_html_files") or []),
        ]
        if item.get("path")
    }
    if str(hp) not in allowed_paths:
        raise RuntimeError("安全拦截：仅允许打开当前会话任务或项目目录下的 HTML 结果汇报文件。")

    opened = False
    if IS_WINDOWS or sys.platform == "darwin" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        try:
            opened = bool(webbrowser.open(hp.as_uri()))
        except Exception:
            opened = False
    snap["notice"] = (
        f"已在默认浏览器打开演示稿：{hp.name}"
        if opened
        else f"当前环境无图形桌面浏览器，已定位文件：{hp}"
    )
    return snap


PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "LRW Bio"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}


def get_mcp_tools_manifest() -> list[dict[str, Any]]:
    return [
        {
            "name": "open_bio_panel",
            "title": "LRW Bio",
            "description": "Open the session-scoped LRW Bio Orchestrator side panel (agent architecture & model switcher, master-detail project map, representative code view, task status, and result viewer).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {
                        "type": "string",
                        "description": "Current conversation ID to strictly bind and isolate this session's tasks",
                    },
                    "task_dir": {
                        "type": "string",
                        "description": "Optional task or project directory path in this conversation",
                    },
                },
            },
            "_meta": PANE_META,
        },
        {
            "name": "panel_list_tasks",
            "title": "Sync Session Bio Tasks",
            "description": "App-only: actively discover and sync tasks strictly belonging to the current conversation.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "task_dir": {"type": "string"},
                },
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_get_task",
            "title": "Get Session Bio Task Detail",
            "description": "App-only: fetch live code/status/result views for a task in the current conversation.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "task_dir": {"type": "string"},
                },
                "required": ["task_dir"],
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_run_brief",
            "title": "Generate Stateless Helium Low Status Summary",
            "description": "App-only: run stateless single-turn Helium Low status summary (~3k tokens) from disk snapshot.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "task_dir": {"type": "string"},
                    "question": {"type": "string"},
                },
                "required": ["task_dir"],
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_confirm_code",
            "title": "Confirm or Revise Code Walkthrough",
            "description": "App-only: approve or request edits on 01b_code_walkthrough.md.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "task_dir": {"type": "string"},
                    "action": {"type": "string", "enum": ["approve", "revise", "architect_auto"]},
                    "message": {"type": "string"},
                },
                "required": ["task_dir", "action"],
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_set_agent_model",
            "title": "Configure Agent Model and Thinking Strength",
            "description": "App-only: set or reset model family and thinking tier for an orchestrator agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "agent_key": {"type": "string"},
                    "model": {"type": "string"},
                    "thinking": {"type": "string"},
                    "scope": {"type": "string", "enum": ["global", "task"]},
                    "reset": {"type": "boolean"},
                    "task_dir": {"type": "string"},
                },
                "required": ["agent_key"],
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_open_html_report",
            "title": "Open Present-HTML Presentation Report",
            "description": "App-only: open a present-html generated static HTML report in the system browser.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "task_dir": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["path"],
            },
            "_meta": APP_ONLY_META,
        },
    ]


class BioPanelMcpServer:
    """轻量线程安全 Stdio MCP Server。"""

    def __init__(self, data_dir: Path | None = None, html_path: Path | None = None):
        self.data_dir = data_dir
        self.html_path = (html_path or Path(os.environ.get("LRW_BIO_PANEL_HTML", str(DEFAULT_HTML_PATH)))).resolve()
        self._write_lock = threading.Lock()
        self._workers: list[threading.Thread] = []

    def _send(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _reply_ok(self, req_id: Any, result: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_err(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _load_html(self) -> str:
        if not self.html_path.is_file():
            return "<!doctype html><html><body><p>bio_panel.html not found.</p></body></html>"
        return read_text_utf8(self.html_path, lossy=True)

    def dispatch_tool_call(
        self,
        name: str,
        args: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            cid = resolve_session_conversation_id(
                explicit_cid=str(args.get("conversation_id") or "") or None,
                meta=meta,
                selected_task_dir=str(args.get("task_dir") or "") or None,
            )
            if name in ("open_bio_panel", "panel_list_tasks"):
                snap = build_panel_snapshot(
                    self.data_dir,
                    selected_task_dir=args.get("task_dir"),
                    conversation_id=cid or None,
                    meta=meta,
                )
                sel = snap.get("selected")
                txt = (
                    f"LRW Bio 会话面板已绑定（会话发现 {len(snap['tasks'])} 个子任务"
                    + (f"，当前焦点: {sel['name']} [{sel['phase']}]" if sel else "")
                    + "）。"
                )
                return {"content": [{"type": "text", "text": txt}], "structuredContent": snap}
            if name == "panel_get_task":
                snap = build_panel_snapshot(
                    self.data_dir,
                    selected_task_dir=str(args["task_dir"]),
                    conversation_id=cid or None,
                    meta=meta,
                )
                return {"content": [{"type": "text", "text": "已刷新任务详情"}], "structuredContent": snap}
            if name == "panel_run_brief":
                snap = handle_run_brief(
                    str(args["task_dir"]),
                    str(args.get("question") or ""),
                    self.data_dir,
                    conversation_id=cid,
                )
                return {"content": [{"type": "text", "text": "已生成最新状态总结"}], "structuredContent": snap}
            if name == "panel_confirm_code":
                snap = handle_confirm_code(
                    str(args["task_dir"]),
                    str(args["action"]),
                    str(args.get("message") or ""),
                    self.data_dir,
                    conversation_id=cid,
                )
                return {"content": [{"type": "text", "text": snap.get("notice", "已提交确认结果")}], "structuredContent": snap}
            if name == "panel_set_agent_model":
                snap = handle_set_agent_model(args, self.data_dir, conversation_id=cid)
                return {"content": [{"type": "text", "text": snap.get("notice", "已更新模型配置")}], "structuredContent": snap}
            if name == "panel_open_html_report":
                snap = handle_open_html_report(
                    str(args["path"]),
                    str(args.get("task_dir") or ""),
                    self.data_dir,
                    conversation_id=cid,
                )
                return {"content": [{"type": "text", "text": snap.get("notice", "已打开汇报文件")}], "structuredContent": snap}
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"未知工具: {name}"}],
            }
        except Exception as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)}],
                "structuredContent": {"error": str(exc)},
            }

    def handle_request(self, req: dict[str, Any]) -> None:
        method = str(req.get("method") or "")
        req_id = req.get("id")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if req_id is None:
            return

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "2025-03-26")
            self._reply_ok(
                req_id,
                {
                    "protocolVersion": client_ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": "lrw-bio-panel", "version": "1.2.0"},
                },
            )
            return

        if method == "ping":
            self._reply_ok(req_id, {})
            return

        if method == "resources/list":
            self._reply_ok(
                req_id,
                {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "LRW Bio Session Panel",
                            "description": "Session-isolated side panel for multi-agent architecture, master-detail project map, representative code view, task status, and result presentation.",
                            "mimeType": APP_MIME,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            )
            return

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                self._reply_err(req_id, -32602, f"Unknown resource URI: {uri}")
                return
            self._reply_ok(
                req_id,
                {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": APP_MIME,
                            "text": self._load_html(),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            )
            return

        if method == "tools/list":
            self._reply_ok(req_id, {"tools": get_mcp_tools_manifest()})
            return

        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            tmeta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None

            def _worker() -> None:
                res = self.dispatch_tool_call(tname, targs, meta=tmeta)
                self._reply_ok(req_id, res)

            t = threading.Thread(target=_worker, daemon=False)
            t.start()
            self._workers = [w for w in self._workers if w.is_alive()]
            self._workers.append(t)
            return

        self._reply_err(req_id, -32601, f"Method not found: {method}")

    def serve_forever(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.lstrip("\ufeff").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if isinstance(msg, dict):
                self.handle_request(msg)
        for w in list(self._workers):
            w.join(timeout=10)


def main() -> None:
    configure_stdio_utf8()
    p = argparse.ArgumentParser(description="LRW Bio Orchestrator Session-Scoped Side-Pane MCP App Server")
    p.add_argument("--data-dir", default=None, help="持久化面板配置目录（如 ${PLUGIN_DATA}）")
    p.add_argument("--html-path", default=None, help="可选：自定义 bio_panel.html 路径")
    args = p.parse_args()
    ddir = Path(args.data_dir).expanduser().resolve() if args.data_dir else None
    hpath = Path(args.html_path).expanduser().resolve() if args.html_path else None
    BioPanelMcpServer(data_dir=ddir, html_path=hpath).serve_forever()


if __name__ == "__main__":
    main()
