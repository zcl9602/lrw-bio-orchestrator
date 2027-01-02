#!/usr/bin/env python3
"""
LRW Bio Orchestrator 会话内聚零上下文侧边栏 MCP App 服务端（SEP-1865 / Antigravity aux_pane）。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, TextIO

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
from daemon_lib.panel_code_digest import build_final_code_view_cached
from daemon_lib.panel_data import (
    build_panel_snapshot,
    discover_session_tasks,
    invalidate_panel_snapshot_cache,
    is_task_daemon_alive,
)
from daemon_lib.panel_disk_cache import flush_panel_disk_cache, load_watch_json_cached, read_text_cached
from daemon_lib.panel_session import project_root_of_task, resolve_session_and_candidates
from daemon_lib.state import (
    calc_scripts_sha256,
    load_watch_state,
    register_task_for_panel,
)
from daemon_lib.walkthrough import write_confirm_response_signal


APP_URI = "ui://lrw-bio/panel.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_HTML_PATH = (_SCRIPTS_DIR.parent / "ui" / "bio_panel.html").resolve()
DAEMON_RUNNER_PATH = (_SCRIPTS_DIR / "daemon_runner.py").resolve()


def _has_gui_session() -> bool:
    return bool(IS_WINDOWS or sys.platform == "darwin" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _child_env_with_cid(conversation_id: str) -> dict[str, str]:
    env = utf8_child_env()
    if conversation_id:
        env["LRW_BIO_CONVERSATION_ID"] = conversation_id
    return env


def handle_run_brief(
    task_dir_str: str,
    question: str,
    data_dir: Path | None,
    *,
    conversation_id: str = "",
    scope: str = "task",
    manual_switch_able: bool = False,
) -> dict[str, Any]:
    allow_login = _has_gui_session()
    if scope == "overview":
        tasks, proj_root, _ = discover_session_tasks(
            conversation_id=conversation_id,
            hint_task_dir=task_dir_str or None,
        )
        if not tasks:
            raise RuntimeError("当前会话暂无可探查的任务。")
        running = [
            td for td in tasks
            if str(load_watch_state(td).get("phase") or "").upper() in ("RUNNING", "PROBING", "CODE_WRITING", "CODE_REVIEWING", "AUDITING")
        ]
        targets = running if running else tasks[:6]
        eff_root = proj_root or targets[0].parent
        from daemon_lib.panel_extract import run_overview_multi_task_brief

        with contextlib.redirect_stdout(sys.stderr):
            run_overview_multi_task_brief(
                running_tasks=targets,
                proj_root=eff_root,
                question=question,
                allow_login=allow_login,
            )
        invalidate_panel_snapshot_cache()
        return build_panel_snapshot(
            data_dir=data_dir,
            selected_task_dir=task_dir_str or str(targets[0]),
            conversation_id=conversation_id or None,
            manual_switch_able=manual_switch_able,
        )

    td = Path(task_dir_str).expanduser().resolve()
    if not td.is_dir():
        raise RuntimeError(f"任务目录不存在: {td}")
    register_task_for_panel(td, conversation_id=None)
    cmd = [sys.executable, "-u", str(DAEMON_RUNNER_PATH), "brief", str(td)]
    if not allow_login:
        cmd.append("--no-login")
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
    invalidate_panel_snapshot_cache()
    return build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=str(td),
        conversation_id=conversation_id or None,
        manual_switch_able=manual_switch_able,
    )


def handle_confirm_code(
    task_dir_str: str,
    action: str,
    message: str,
    data_dir: Path | None,
    conversation_id: str = "",
    *,
    manual_switch_able: bool = False,
) -> dict[str, Any]:
    td = Path(task_dir_str).expanduser().resolve()
    if not td.is_dir():
        raise RuntimeError(f"任务目录不存在: {td}")
    register_task_for_panel(td, conversation_id=None)
    act = action.strip().lower()
    if act not in ("approve", "revise", "architect_auto"):
        raise RuntimeError(f"不支持的确认动作: {action}")
    if act == "revise" and not message.strip():
        raise RuntimeError("打回修改时请填写具体的修改意见。")

    comb_sha, _ = calc_scripts_sha256(td / "scripts")
    alive = is_task_daemon_alive(td)
    if alive and act in ("approve", "revise"):
        with contextlib.redirect_stdout(sys.stderr):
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

    invalidate_panel_snapshot_cache()
    snap = build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=str(td),
        conversation_id=conversation_id or None,
        manual_switch_able=manual_switch_able,
    )
    snap["notice"] = mode_note
    return snap


def handle_set_agent_model(
    args: dict[str, Any],
    data_dir: Path | None,
    conversation_id: str = "",
    *,
    manual_switch_able: bool = False,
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

    invalidate_panel_snapshot_cache()
    snap = build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=td_raw or None,
        conversation_id=conversation_id or None,
        manual_switch_able=manual_switch_able,
    )
    snap["notice"] = note
    return snap


def handle_read_local_file(
    file_path_str: str,
    task_dir_str: str,
    conversation_id: str = "",
) -> dict[str, Any]:
    """毫秒级内联读取当前项目/任务范围内的文本文件（彻底解决点击切换文件时等待外部编辑器冷启动卡顿）。"""
    fp = Path(file_path_str).expanduser().resolve()
    if not fp.is_file():
        raise RuntimeError(f"文件不存在: {fp}")
    allowed_roots: list[Path] = []
    if task_dir_str:
        td = Path(task_dir_str).expanduser().resolve()
        if td.is_dir():
            allowed_roots.append(td)
            allowed_roots.append(project_root_of_task(td))
    if conversation_id:
        tasks, proj_root, _ = discover_session_tasks(conversation_id=conversation_id)
        if proj_root:
            allowed_roots.append(proj_root.resolve())
        allowed_roots.extend(t.resolve() for t in tasks)
    if not any(fp == r or r in fp.parents for r in allowed_roots):
        raise RuntimeError("安全拦截：仅允许预览当前项目或当前会话任务目录内的文件。")

    max_chars = 64_000
    txt = read_text_utf8(fp, lossy=True)
    truncated = len(txt) > max_chars
    if truncated:
        txt = txt[:max_chars] + f"\n\n... [文件较大，内联预览已截断至前 {max_chars} 字符；可点右上「在编辑器打开」查看全量] ..."
    return {
        "file_preview": {
            "label": fp.name,
            "path": str(fp),
            "uri": fp.as_uri(),
            "ext": fp.suffix.lower().lstrip("."),
            "size_kb": round(fp.stat().st_size / 1024.0, 1),
            "truncated": truncated,
            "content": txt,
        }
    }


def handle_open_html_report(
    html_path_str: str,
    task_dir_str: str,
    data_dir: Path | None,
    conversation_id: str = "",
    *,
    manual_switch_able: bool = False,
) -> dict[str, Any]:
    hp = Path(html_path_str).expanduser().resolve()
    if not hp.is_file() or hp.suffix.lower() != ".html":
        raise RuntimeError(f"无效的 HTML 结果文件: {hp}")
    snap = build_panel_snapshot(
        data_dir=data_dir,
        selected_task_dir=task_dir_str or None,
        conversation_id=conversation_id or None,
        manual_switch_able=manual_switch_able,
    )
    allowed_paths: set[str] = {
        str(Path(item["path"]).resolve())
        for item in [
            *(snap.get("overview", {}).get("present_html_files") or []),
            *((snap.get("selected") or {}).get("result_view", {}).get("present_html_files") or []),
        ]
        if item.get("path")
    }
    proj_root_str = str(snap.get("overview", {}).get("project_root") or "")
    if proj_root_str and hp.is_file():
        pr = Path(proj_root_str).resolve()
        if pr in hp.parents:
            allowed_paths.add(str(hp))
    if str(hp) not in allowed_paths:
        raise RuntimeError("安全拦截：仅允许打开当前会话任务或项目目录下的 HTML 结果汇报文件。")

    opened = False
    if _has_gui_session():
        try:
            import webbrowser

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
                    "host_project_id": {"type": "string"},
                    "manual_switch": {"type": "boolean"},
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
            "title": "Generate Live Status Summary",
            "description": "App-only: probe remote/local server live status and generate concise status summary (single task or overview running tasks).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "task_dir": {"type": "string"},
                    "scope": {"type": "string", "enum": ["task", "overview"]},
                    "question": {"type": "string"},
                },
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
        {
            "name": "panel_read_file",
            "title": "Fast Inline File Preview",
            "description": "App-only: read a text/code/markdown file in the active project for instant inline preview without editor tab lag.",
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
    """轻量线程安全 Stdio MCP Server（严格隔离 JSON-RPC 专用输出流，杜绝任何 print 污染协议管道）。"""

    def __init__(
        self,
        data_dir: Path | None = None,
        html_path: Path | None = None,
        rpc_out: TextIO | None = None,
    ):
        self.data_dir = data_dir
        self.html_path = (html_path or Path(os.environ.get("LRW_BIO_PANEL_HTML", str(DEFAULT_HTML_PATH)))).resolve()
        self._rpc_out: TextIO = rpc_out if rpc_out is not None else sys.stdout
        self._write_lock = threading.Lock()
        self._snap_lock = threading.RLock()
        self._first_call_seen = False
        self._hot_boot_js: str = ""
        self._last_active_cid: str = ""
        self._workers: list[threading.Thread] = []
        if not (os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR")):
            threading.Thread(target=self._background_hot_keeper, daemon=True).start()

    def _encode_boot_js(self, snap: dict[str, Any]) -> str:
        return (
            json.dumps(snap, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )

    def _record_hot_snap(self, snap: dict[str, Any]) -> None:
        if not snap or snap.get("error"):
            return
        cid = str(snap.get("conversation_id") or "").strip()
        if cid:
            self._last_active_cid = cid
        try:
            self._hot_boot_js = self._encode_boot_js(snap)
        except Exception:
            pass

    def _background_hot_keeper(self) -> None:
        """后台常驻保持内存热快照与全子任务代码摘要最新，使打开面板及点击任意历史子任务均为 <2ms 零等待。"""
        time.sleep(0.08)
        warmed_task_dirs: set[str] = set()
        while True:
            try:
                with self._snap_lock:
                    snap = build_panel_snapshot(
                        self.data_dir,
                        conversation_id=self._last_active_cid or None,
                        manual_switch_able=bool(self._last_active_cid),
                    )
                    self._record_hot_snap(snap)
                for t_item in (snap.get("tasks") or []):
                    tdir = str(t_item.get("task_dir") or "")
                    if tdir and tdir not in warmed_task_dirs:
                        p = Path(tdir)
                        if p.is_dir():
                            build_final_code_view_cached(p, load_watch_json_cached(p))
                            warmed_task_dirs.add(tdir)
                flush_panel_disk_cache()
            except Exception:
                pass
            time.sleep(3.5)

    def _send(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        with self._write_lock:
            self._rpc_out.write(line + "\n")
            self._rpc_out.flush()

    def _reply_ok(self, req_id: Any, result: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_err(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _load_html(self) -> str:
        if not self.html_path.is_file():
            return "<!doctype html><html><body><p>bio_panel.html not found.</p></body></html>"
        tpl = read_text_cached(self.html_path)
        boot_js = self._hot_boot_js
        if not boot_js and not (os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR")):
            try:
                with self._snap_lock:
                    snap = build_panel_snapshot(self.data_dir)
                    self._record_hot_snap(snap)
                    boot_js = self._hot_boot_js
            except Exception:
                boot_js = ""
        if boot_js:
            return tpl.replace(
                '<div id="app"></div>',
                f'<script>window.__LRW_BOOT_SNAP__={boot_js};</script><div id="app"></div>',
                1,
            )
        return tpl

    def dispatch_tool_call(
        self,
        name: str,
        args: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._first_call_seen = True
        try:
            explicit_cid = str(args.get("conversation_id") or "").strip() or None
            host_pid = str(args.get("host_project_id") or "").strip() or None
            manual_sw = bool(args.get("manual_switch", False))
            if name in ("open_bio_panel", "panel_list_tasks"):
                with self._snap_lock:
                    snap = build_panel_snapshot(
                        self.data_dir,
                        selected_task_dir=args.get("task_dir"),
                        conversation_id=explicit_cid,
                        meta=meta,
                        host_project_id=host_pid,
                        manual_switch_able=manual_sw,
                    )
                    self._record_hot_snap(snap)
                sel = snap.get("selected")
                txt = (
                    f"LRW Bio 会话面板已绑定（当前会话项目共 {len(snap['tasks'])} 个任务"
                    + (f"，焦点: {sel['name']} [{sel['bucket_label']}]" if sel else "")
                    + "）。"
                )
                return {"content": [{"type": "text", "text": txt}], "structuredContent": snap}
            if name == "panel_get_task":
                with self._snap_lock:
                    snap = build_panel_snapshot(
                        self.data_dir,
                        selected_task_dir=str(args["task_dir"]),
                        conversation_id=explicit_cid,
                        meta=meta,
                        host_project_id=host_pid,
                        manual_switch_able=manual_sw,
                    )
                    self._record_hot_snap(snap)
                return {"content": [{"type": "text", "text": "已刷新任务详情"}], "structuredContent": snap}

            cid, cid_confirmed, _ = resolve_session_and_candidates(
                explicit_cid=explicit_cid,
                meta=meta,
                selected_task_dir=str(args.get("task_dir") or "") or None,
                host_project_id=host_pid,
                manual_switch_able=manual_sw,
            )
            if name == "panel_read_file":
                fprev = handle_read_local_file(
                    str(args["path"]),
                    str(args.get("task_dir") or ""),
                    conversation_id=cid,
                )
                return {"content": [{"type": "text", "text": "已读取文件预览"}], "structuredContent": fprev}
            if name == "panel_run_brief":
                snap = handle_run_brief(
                    str(args.get("task_dir") or ""),
                    str(args.get("question") or ""),
                    self.data_dir,
                    conversation_id=cid,
                    scope=str(args.get("scope") or "task"),
                    manual_switch_able=manual_sw,
                )
                self._record_hot_snap(snap)
                return {"content": [{"type": "text", "text": "已刷新状态总结"}], "structuredContent": snap}
            if name == "panel_confirm_code":
                snap = handle_confirm_code(
                    str(args["task_dir"]),
                    str(args["action"]),
                    str(args.get("message") or ""),
                    self.data_dir,
                    conversation_id=cid if cid_confirmed else "",
                    manual_switch_able=manual_sw,
                )
                self._record_hot_snap(snap)
                return {"content": [{"type": "text", "text": snap.get("notice", "已提交确认结果")}], "structuredContent": snap}
            if name == "panel_set_agent_model":
                snap = handle_set_agent_model(
                    args,
                    self.data_dir,
                    conversation_id=cid if cid_confirmed else "",
                    manual_switch_able=manual_sw,
                )
                self._record_hot_snap(snap)
                return {"content": [{"type": "text", "text": snap.get("notice", "已更新模型配置")}], "structuredContent": snap}
            if name == "panel_open_html_report":
                snap = handle_open_html_report(
                    str(args["path"]),
                    str(args.get("task_dir") or ""),
                    self.data_dir,
                    conversation_id=cid if cid_confirmed else "",
                    manual_switch_able=manual_sw,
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
                    "serverInfo": {"name": "lrw-bio-panel", "version": "1.3.0"},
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
                            "description": "Session-isolated side panel for multi-agent architecture, master-detail project map, verified code view, live task status, and result viewer.",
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
        # 严格守护 stdio JSON-RPC 传输管道：将全局 sys.stdout 重定向至 sys.stderr，
        # 仅允许 self._send() 向原始协议输出流 self._rpc_out 写入合法 JSON-RPC 行。
        orig_stdout = sys.stdout
        if self._rpc_out is orig_stdout:
            sys.stdout = sys.stderr
        try:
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
        finally:
            if sys.stdout is sys.stderr:
                sys.stdout = orig_stdout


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
