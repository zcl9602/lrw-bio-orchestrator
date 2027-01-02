#!/usr/bin/env python3
"""
LRW Bio Orchestrator 零上下文占用侧边栏 MCP App 服务端（SEP-1865 / Antigravity aux_pane + global）。

设计要点：
1. 纯 Python 标准库实现 Stdio JSON-RPC 2.0 MCP Server（零 pip 第三方依赖，Windows/Linux/macOS 开箱即用）；
2. 仅暴露 1 个极简入口工具 `open_bio_panel`（支持右侧边栏 `+` 菜单 `aux_pane` 与左侧栏 `global` 打开）；
3. 其余全部交互动作（任务扫描、详情刷新、一键 Helium Low 结果总结 `brief`、工程师代码方案确认/打回 `confirm-code`、添加项目根目录）
   均标记 `_meta.ui.visibility = ["app"]`——对大模型完全隐藏，占 0 个模型上下文 Token；
4. `tools/call` 采用工作线程并发分发 + stdout 写锁，生成 `brief` 期间绝不阻塞宿主 `ping` 或切换查看其他任务。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from daemon_lib.agent_config import (
    build_agent_roster_snapshot,
    compute_pipeline_stages_state,
    reset_all_agent_overrides,
    save_agent_override,
)
from daemon_lib.core import (
    DEFAULT_CODE_CONFIRM_TIMEOUT_SEC,
    IS_WINDOWS,
    configure_stdio_utf8,
    now_iso,
    read_text_utf8,
    utf8_child_env,
    write_text_utf8_lf,
)
from daemon_lib.project_map import resolve_project_map_path
from daemon_lib.state import (
    calc_scripts_sha256,
    get_panel_registry_path,
    is_local_pid_alive,
    load_watch_state,
    parse_spec_header,
    register_task_for_panel,
)
from daemon_lib.walkthrough import WALKTHROUGH_FILENAME, write_confirm_response_signal


APP_URI = "ui://lrw-bio/panel.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_HTML_PATH = (_SCRIPTS_DIR.parent / "ui" / "bio_panel.html").resolve()
DAEMON_RUNNER_PATH = (_SCRIPTS_DIR / "daemon_runner.py").resolve()


def _file_uri(p: Path) -> str:
    return p.resolve().as_uri()


def _is_task_dir(p: Path) -> bool:
    if not p.is_dir():
        return False
    return any(
        (p / rel).is_file()
        for rel in ("state/job_watch.json", "01_spec.md", "01_method_draft.md", "00_request.md", WALKTHROUGH_FILENAME)
    )


def is_task_daemon_alive(task_dir: Path) -> bool:
    lf = task_dir / "state" / "daemon.lock"
    if not lf.is_file():
        return False
    try:
        pid = int(json.loads(read_text_utf8(lf, lossy=True)).get("pid") or 0)
        return bool(pid and is_local_pid_alive(pid))
    except Exception:
        return False


def _roots_store_path(data_dir: Path | None) -> Path:
    base = data_dir if data_dir is not None else (Path.home() / ".lrw-bio-orchestrator")
    base.mkdir(parents=True, exist_ok=True)
    return (base / "panel_roots.json").resolve()


def _load_extra_roots(data_dir: Path | None) -> list[Path]:
    sp = _roots_store_path(data_dir)
    if not sp.is_file():
        return []
    try:
        raw = json.loads(read_text_utf8(sp, lossy=True))
        items = raw.get("roots") if isinstance(raw, dict) else []
        return [Path(str(x)).expanduser().resolve() for x in (items or []) if x]
    except Exception:
        return []


def _save_extra_root(root_path: Path, data_dir: Path | None) -> list[Path]:
    cur = _load_extra_roots(data_dir)
    rp = root_path.expanduser().resolve()
    merged = [rp, *[p for p in cur if p != rp]][:30]
    sp = _roots_store_path(data_dir)
    write_text_utf8_lf(sp, json.dumps({"roots": [str(p) for p in merged]}, ensure_ascii=False, indent=2) + "\n")
    return merged


def discover_known_tasks(data_dir: Path | None = None, hint_dir: str | None = None) -> list[Path]:
    """聚合任务自动注册表、用户手动添加的项目根与当前工作目录，秒级发现所有任务目录（零 Token）。"""
    seen: set[Path] = set()
    tasks: list[Path] = []

    def _add_if_task(cand: Path) -> None:
        try:
            rp = cand.resolve()
        except Exception:
            return
        if rp not in seen and _is_task_dir(rp):
            seen.add(rp)
            tasks.append(rp)

    def _scan_root(root: Path, max_depth: int = 3) -> None:
        if not root.exists():
            return
        if _is_task_dir(root):
            _add_if_task(root)
            return
        if not root.is_dir():
            return
        skip_names = {".git", "node_modules", "__pycache__", ".pixi", ".venv", "venv", "results", "logs", "scripts", "state"}

        def _walk(cur: Path, depth: int) -> None:
            if depth > max_depth:
                return
            try:
                children = sorted(cur.iterdir())
            except Exception:
                return
            for ch in children:
                if not ch.is_dir() or ch.name.startswith(".") or ch.name in skip_names:
                    continue
                if _is_task_dir(ch):
                    _add_if_task(ch)
                else:
                    _walk(ch, depth + 1)

        _walk(root, 1)

    if hint_dir:
        hp = Path(hint_dir).expanduser()
        _scan_root(hp, max_depth=3)

    reg_p = get_panel_registry_path()
    if reg_p.is_file():
        try:
            raw = json.loads(read_text_utf8(reg_p, lossy=True))
            for item in (raw.get("tasks") or []):
                if isinstance(item, dict) and item.get("path"):
                    _add_if_task(Path(str(item["path"])))
        except Exception:
            pass

    for r in _load_extra_roots(data_dir):
        _scan_root(r, max_depth=3)

    _scan_root(Path.cwd(), max_depth=2)

    def _sort_key(td: Path) -> float:
        wf = td / "state" / "job_watch.json"
        if wf.is_file():
            return wf.stat().st_mtime
        for fn in (WALKTHROUGH_FILENAME, "01_spec.md", "01_method_draft.md", "00_request.md"):
            fp = td / fn
            if fp.is_file():
                return fp.stat().st_mtime
        return 0.0

    tasks.sort(key=_sort_key, reverse=True)
    return tasks[:50]


def _build_task_summary_item(td: Path) -> dict[str, Any]:
    w = load_watch_state(td)
    phase = str(w.get("phase") or ("SPEC_READY" if (td / "01_spec.md").is_file() else "INIT"))
    tgt = w.get("target") or {}
    pm = resolve_project_map_path(td)
    proj_name = pm.parent.name if pm.is_file() else td.parent.name
    return {
        "task_dir": str(td),
        "name": td.name,
        "project": proj_name,
        "phase": phase,
        "attempt": int(w.get("attempt") or 0),
        "backend": str(tgt.get("backend") or "-"),
        "workspace": str(tgt.get("workspace") or "-"),
        "updated_at": str(w.get("updated_at") or ""),
        "has_walkthrough": (td / WALKTHROUGH_FILENAME).is_file(),
        "has_brief": (td / "state" / "latest_brief.md").is_file(),
        "waiting_confirm": phase == "WAITING_CODE_CONFIRM",
    }


def build_task_detail_payload(td: Path) -> dict[str, Any]:
    """读取单个任务目录的完整面板状态（代码走查、10 min 倒计时、最新 Helium Low 总结、PROJECT_MAP 与文档 URI）。"""
    td = td.resolve()
    w = load_watch_state(td)
    phase = str(w.get("phase") or ("SPEC_READY" if (td / "01_spec.md").is_file() else "INIT"))
    tgt = w.get("target") or {}
    rec = w.get("receipt") or {}
    daemon_alive = is_task_daemon_alive(td)

    wt_file = td / WALKTHROUGH_FILENAME
    wt_text = read_text_utf8(wt_file, lossy=True).strip()[:18000] if wt_file.is_file() else ""

    remaining_sec: int | None = None
    since_raw = str(w.get("pending_confirm_since") or "").strip()
    if phase == "WAITING_CODE_CONFIRM" and since_raw:
        try:
            since_dt = dt.datetime.fromisoformat(since_raw)
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=dt.timezone.utc)
            elapsed = (dt.datetime.now(dt.timezone.utc) - since_dt.astimezone(dt.timezone.utc)).total_seconds()
            remaining_sec = max(0, int(DEFAULT_CODE_CONFIRM_TIMEOUT_SEC - elapsed))
        except Exception:
            remaining_sec = DEFAULT_CODE_CONFIRM_TIMEOUT_SEC

    brief_file = td / "state" / "latest_brief.md"
    brief_text = read_text_utf8(brief_file, lossy=True).strip()[:12000] if brief_file.is_file() else ""
    brief_mtime = (
        dt.datetime.fromtimestamp(brief_file.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        if brief_file.is_file()
        else ""
    )

    readme_file = td / "README.md"
    readme_excerpt = read_text_utf8(readme_file, lossy=True).strip()[:8000] if readme_file.is_file() else ""

    spec_file = td / "01_spec.md"
    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    pm_file = resolve_project_map_path(td, spec_meta=spec_meta)
    pm_text = read_text_utf8(pm_file, lossy=True).strip()[:10000] if pm_file.is_file() else ""

    files_links: list[dict[str, str]] = []
    for label, cand in [
        ("01b_code_walkthrough.md", wt_file),
        ("01_spec.md", spec_file),
        ("01_method_draft.md", td / "01_method_draft.md"),
        ("README.md", readme_file),
        ("02_audit_result.md", td / "02_audit_result.md"),
        ("03_escalation.md", td / "03_escalation.md"),
        ("data_recon.md", td / "state" / "data_recon.md"),
        ("PROJECT_MAP.md", pm_file),
    ]:
        if cand.is_file():
            files_links.append({"label": label, "path": str(cand), "uri": _file_uri(cand)})

    handle_id = rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-"
    return {
        "task_dir": str(td),
        "name": td.name,
        "phase": phase,
        "attempt": int(w.get("attempt") or 0),
        "updated_at": str(w.get("updated_at") or ""),
        "daemon_alive": daemon_alive,
        "backend": str(tgt.get("backend") or rec.get("backend") or "-"),
        "workspace": str(tgt.get("workspace") or rec.get("workspace_name") or "-"),
        "route": str(tgt.get("lrw_route") or rec.get("handle_type") or "-"),
        "handle_id": str(handle_id),
        "last_poll": w.get("last_poll") or {},
        "approved_sha256": str(w.get("approved_sha256") or "")[:16],
        "confirmed_count": len(w.get("confirmed_file_shas") or {}),
        "confirm_history": (w.get("code_confirm_history") or [])[-5:],
        "waiting_confirm": phase == "WAITING_CODE_CONFIRM",
        "confirm_remaining_sec": remaining_sec,
        "walkthrough_text": wt_text,
        "brief_text": brief_text,
        "brief_updated_at": brief_mtime,
        "readme_excerpt": readme_excerpt,
        "project_map_path": str(pm_file) if pm_file.is_file() else "",
        "project_map_text": pm_text,
        "files": files_links,
    }


def build_panel_snapshot(data_dir: Path | None, selected_task_dir: str | None = None) -> dict[str, Any]:
    tasks = discover_known_tasks(data_dir=data_dir, hint_dir=selected_task_dir)
    items = [_build_task_summary_item(t) for t in tasks]
    chosen: Path | None = None
    if selected_task_dir:
        cand = Path(selected_task_dir).expanduser().resolve()
        if _is_task_dir(cand):
            chosen = cand
    if chosen is None and tasks:
        # 优先默认选中正等待确认代码或运行中的任务
        waiting = next((t for t in tasks if load_watch_state(t).get("phase") == "WAITING_CODE_CONFIRM"), None)
        chosen = waiting or tasks[0]
    chosen_watch = load_watch_state(chosen) if chosen is not None else {}
    detail = build_task_detail_payload(chosen) if chosen is not None else None
    return {
        "generated_at": now_iso(),
        "tasks": items,
        "selected": detail,
        "pipeline": compute_pipeline_stages_state(chosen_watch, chosen),
        "agent_system": build_agent_roster_snapshot(chosen, chosen_watch),
    }


def handle_run_brief(task_dir_str: str, question: str, data_dir: Path | None) -> dict[str, Any]:
    td = Path(task_dir_str).expanduser().resolve()
    if not td.is_dir():
        raise RuntimeError(f"任务目录不存在: {td}")
    register_task_for_panel(td)
    cmd = [sys.executable, "-u", str(DAEMON_RUNNER_PATH), "brief", str(td), "--no-login"]
    if question.strip():
        cmd.extend(["-q", question.strip()])
    res = subprocess.run(
        cmd,
        cwd=str(td),
        env=utf8_child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout or f"exit={res.returncode}").strip()[-1200:]
        raise RuntimeError(f"生成结果总结失败: {err_msg}")
    return build_panel_snapshot(data_dir=data_dir, selected_task_dir=str(td))


def handle_confirm_code(task_dir_str: str, action: str, message: str, data_dir: Path | None) -> dict[str, Any]:
    td = Path(task_dir_str).expanduser().resolve()
    if not td.is_dir():
        raise RuntimeError(f"任务目录不存在: {td}")
    register_task_for_panel(td)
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
            "env": utf8_child_env(),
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

    snap = build_panel_snapshot(data_dir=data_dir, selected_task_dir=str(td))
    snap["notice"] = mode_note
    return snap


def handle_add_root(path_str: str, data_dir: Path | None) -> dict[str, Any]:
    raw = (path_str or "").strip().strip("\"'")
    if not raw:
        raise RuntimeError("请输入项目目录或任务目录路径。")
    p = Path(raw).expanduser().resolve()
    if not p.exists():
        raise RuntimeError(f"路径不存在: {p}")
    if _is_task_dir(p):
        register_task_for_panel(p)
        selected = str(p)
    else:
        _save_extra_root(p, data_dir)
        found = discover_known_tasks(data_dir=data_dir, hint_dir=str(p))
        for td in found:
            if p in td.parents or td == p:
                register_task_for_panel(td)
        selected = str(found[0]) if found else None
    snap = build_panel_snapshot(data_dir=data_dir, selected_task_dir=selected)
    snap["notice"] = f"已登记路径并扫描到 {len(snap['tasks'])} 个任务"
    return snap


def handle_set_agent_model(args: dict[str, Any], data_dir: Path | None) -> dict[str, Any]:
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

    snap = build_panel_snapshot(data_dir=data_dir, selected_task_dir=td_raw or None)
    snap["notice"] = note
    return snap


PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "LRW Bio"},
            {"type": "global", "title": "LRW Bio"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}


def get_mcp_tools_manifest() -> list[dict[str, Any]]:
    return [
        {
            "name": "open_bio_panel",
            "title": "LRW Bio",
            "description": "Open the LRW Bio Orchestrator side panel (Helium Low result summaries and 10-min code walkthrough confirmation with zero main-chat context cost).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_dir": {"type": "string", "description": "Optional task or project directory path"}
                },
            },
            "_meta": PANE_META,
        },
        {
            "name": "panel_list_tasks",
            "title": "List Bio Tasks",
            "description": "App-only: list registered tasks and selected task detail.",
            "inputSchema": {
                "type": "object",
                "properties": {"task_dir": {"type": "string"}},
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_get_task",
            "title": "Get Bio Task Detail",
            "description": "App-only: fetch live detail for a specific task directory.",
            "inputSchema": {
                "type": "object",
                "properties": {"task_dir": {"type": "string"}},
                "required": ["task_dir"],
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_run_brief",
            "title": "Generate Helium Low Result Summary",
            "description": "App-only: run Helium Low brief summary (~3k tokens) for a task.",
            "inputSchema": {
                "type": "object",
                "properties": {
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
                    "task_dir": {"type": "string"},
                    "action": {"type": "string", "enum": ["approve", "revise", "architect_auto"]},
                    "message": {"type": "string"},
                },
                "required": ["task_dir", "action"],
            },
            "_meta": APP_ONLY_META,
        },
        {
            "name": "panel_add_root",
            "title": "Add Project or Task Directory",
            "description": "App-only: register an existing project or task directory.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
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

    def dispatch_tool_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name in ("open_bio_panel", "panel_list_tasks"):
                snap = build_panel_snapshot(self.data_dir, selected_task_dir=args.get("task_dir"))
                sel = snap.get("selected")
                txt = (
                    f"LRW Bio 面板已就绪（共发现 {len(snap['tasks'])} 个任务"
                    + (f"，当前选中: {sel['name']} [{sel['phase']}]" if sel else "")
                    + "）。"
                )
                return {"content": [{"type": "text", "text": txt}], "structuredContent": snap}
            if name == "panel_get_task":
                snap = build_panel_snapshot(self.data_dir, selected_task_dir=str(args["task_dir"]))
                return {"content": [{"type": "text", "text": "已刷新任务详情"}], "structuredContent": snap}
            if name == "panel_run_brief":
                snap = handle_run_brief(str(args["task_dir"]), str(args.get("question") or ""), self.data_dir)
                return {"content": [{"type": "text", "text": "已生成最新 Agent 结果总结"}], "structuredContent": snap}
            if name == "panel_confirm_code":
                snap = handle_confirm_code(
                    str(args["task_dir"]),
                    str(args["action"]),
                    str(args.get("message") or ""),
                    self.data_dir,
                )
                return {"content": [{"type": "text", "text": snap.get("notice", "已提交确认结果")}], "structuredContent": snap}
            if name == "panel_add_root":
                snap = handle_add_root(str(args["path"]), self.data_dir)
                return {"content": [{"type": "text", "text": snap.get("notice", "已添加目录")}], "structuredContent": snap}
            if name == "panel_set_agent_model":
                snap = handle_set_agent_model(args, self.data_dir)
                return {"content": [{"type": "text", "text": snap.get("notice", "已更新模型配置")}], "structuredContent": snap}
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

        # Notifications (no id)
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
                    "serverInfo": {"name": "lrw-bio-panel", "version": "1.0.2"},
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
                            "name": "LRW Bio Orchestrator Panel",
                            "description": "Zero-context side panel for Helium Low result summaries and 10-min code walkthrough confirmation.",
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

            def _worker() -> None:
                res = self.dispatch_tool_call(tname, targs)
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
    p = argparse.ArgumentParser(description="LRW Bio Orchestrator Side-Pane MCP App Server")
    p.add_argument("--data-dir", default=None, help="持久化面板配置目录（如 ${PLUGIN_DATA}）")
    p.add_argument("--html-path", default=None, help="可选：自定义 bio_panel.html 路径")
    args = p.parse_args()
    ddir = Path(args.data_dir).expanduser().resolve() if args.data_dir else None
    hpath = Path(args.html_path).expanduser().resolve() if args.html_path else None
    BioPanelMcpServer(data_dir=ddir, html_path=hpath).serve_forever()


if __name__ == "__main__":
    main()
