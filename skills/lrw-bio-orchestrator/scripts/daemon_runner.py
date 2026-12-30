#!/usr/bin/env python3
"""
适配 lrworkspace (MCP / CLI) 与本地双后端的生信多 Agent 零 Token 守护编排脚本。

核心特性：
1. 双后端支持：显式切换或自动识别 --backend {auto,local,lrw}。
   - lrw 模式：常驻驱动单个 lrworkspace-mcp stdio 子进程（全程零 Token，单次 workspace_login 密码弹窗跨轮次复用，
     支持 auto / ssh 两跳计算节点 / submit Slurm&PBS&Torque 调度提交 / direct 单机模式）。
   - local 模式：Windows / Linux / macOS 原生后台独立进程组执行（支持 run.py / run.ps1 / run.sh），纯 Python 体检探针。
2. 状态持久化与随时查看：所有阶段、PID / task_id / job_id 实时落盘到 state/job_watch.json。
   - 支持 `workspaces` 查看本机与 lrworkspace 注册工作区就绪状态；
   - 支持 `status [task_dir]` 或 `status --all` 随时非阻塞查看任务进度、节点、故障分类签名与日志尾部；
   - 支持 `--detach-after-submit` 提交后立即退出终端，后续通过 `resume <task_dir>` 无缝续跑探针验收与归档；
   - 支持 `cancel <task_dir>` 终止正在排队的调度作业或后台进程。
3. 省额度与高可靠防偷懒闭环：
   - 4 个 AGY 推理角色完全不挂载远程 MCP（零工具 Schema 税、不掉登录态）；
   - 唤醒代码审核员前执行零额度硬规则闸门（语法树校验、防吞错/防套壳正则扫描、软件白名单核对）；
   - 审核前后联合 SHA256 哈希锁死 scripts/（远端启动前二次校验 sha256sum）；
   - 报错日志刷屏折叠去噪 + 多样本输出分布统计探针 + 结果审核与归档单轮二合一。
"""

from __future__ import annotations

import argparse
import ast
import collections
import ctypes
import datetime as dt
import gzip
import hashlib
import json
import locale
import os
import platform
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# ================= 默认模型排班与策略常量（可通过环境变量或 CLI 覆盖） =================
# 默认模型排班（无 Argon；弃用慢且高消耗的 Carbon 常驻工位，采用 Neon + Helium ExHigh 跨底座写审异构）
MODEL_ARCHITECT = os.environ.get("AGY_MODEL_ARCHITECT", "neon")            # High: 科学质疑、与用户争辩、立项与熔断诊断
MODEL_ENGINEER_BASE = os.environ.get("AGY_MODEL_ENGINEER", "helium")       # xhigh: 平铺直白生信代码快速生成（默认不用 high）
MODEL_CODE_REVIEWER = os.environ.get("AGY_MODEL_REVIEWER", "neon")         # Medium -> High: 与 Helium 跨底座异构审码防同源盲区
MODEL_RESULT_AUDITOR = os.environ.get("AGY_MODEL_AUDITOR", "neon")         # High: 单轮终审生物学合理性与归档
MODEL_VISUAL_DESIGNER = os.environ.get("AGY_MODEL_VIZ", "helium")          # ExHigh: CNS 顶刊多方案图表设计与审美自更新
MODEL_CARBON_RESCUE = os.environ.get("AGY_MODEL_RESCUE", "carbon")         # 仅在显式开启 --allow-carbon-rescue 且终轮死锁时启用
AGY_EXHIGH_FLAG = os.environ.get("AGY_EXHIGH_TIER", "xhigh")               # AGY 超高思考档位名（xhigh；若传 exhigh 自动归一化）

# 短别名到本机 `agy models` 实际完整模型 ID 前缀的映射
AGY_MODEL_FAMILIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "neon": ("gemini-4-neon", ("low", "medium", "high", "xhigh")),
    "helium": ("gemini-helium", ("low", "medium", "high", "xhigh")),
    "carbon": ("gemini-4-carbon", ("low", "medium", "high")),
    "hydrogen": ("gemini-4-hydrogen", ("low", "medium", "high", "xhigh")),
}
AGY_TIER_SUFFIXES = ("-none", "-low", "-medium", "-high", "-xhigh", "-max")

DEFAULT_MAX_EXEC_RETRIES = 3
DEFAULT_MAX_STATIC_REVIEWS = 4
DEFAULT_POLL_LOCAL_SEC = 10
DEFAULT_POLL_LRW_SEC = 60

SCRIPT_ROOT = Path(__file__).resolve().parent
IS_WINDOWS = platform.system().lower().startswith("win")
# =====================================================================================


def configure_stdio_utf8() -> None:
    """在 Windows GBK/CP936 或最小 Linux LC_ALL=C 环境下强制标准流使用 UTF-8，避免中文日志崩溃"""
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def utf8_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """为子进程注入跨平台 UTF-8 环境变量（Windows Python 强制 UTF-8 mode，不破坏非 Python 程序）"""
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def decode_bytes_safe(data: bytes | str | None) -> str:
    """安全解码子进程输出字节：优先 UTF-8 (自动剥离 BOM)，Windows 下回退本地代码页/GB18030，最终 replace"""
    if data is None:
        return ""
    if isinstance(data, str):
        return data.lstrip("\ufeff")
    if not data:
        return ""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    if IS_WINDOWS:
        candidates = ["gb18030"]
        pref = locale.getpreferredencoding(False)
        if pref and pref.lower() not in ("utf-8", "utf8", "utf_8", "gb18030"):
            candidates.insert(0, pref)
        for enc in candidates:
            try:
                return data.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
    return data.decode("utf-8", errors="replace")


def read_text_utf8(path: Path, *, lossy: bool = False) -> str:
    """跨平台读取文本：自动剥离 Windows PowerShell/记事本常见的 UTF-8 BOM；lossy=True 时兼容 GB18030 日志"""
    data = path.read_bytes()
    if lossy:
        return decode_bytes_safe(data)
    return data.decode("utf-8-sig")


def write_text_utf8_lf(path: Path, text: str) -> None:
    """跨平台写出纯 UTF-8（无 BOM）+ LF 行尾，避免 Windows CRLF 破坏远程 Linux 脚本与 SHA256 锁"""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(norm)


def split_cli_command(raw: str) -> list[str]:
    """跨平台拆分命令字符串：Windows 上禁用 POSIX 反斜杠转义，避免损坏 C:\\<user>\\...\\agy.exe 路径"""
    parts = shlex.split(raw, posix=not IS_WINDOWS)
    if IS_WINDOWS:
        cleaned: list[str] = []
        for p in parts:
            if len(p) >= 2 and ((p[0] == '"' and p[-1] == '"') or (p[0] == "'" and p[-1] == "'")):
                cleaned.append(p[1:-1])
            else:
                cleaned.append(p)
        return cleaned
    return parts


def _normalize_thinking_tier(thinking: str) -> str:
    t = (thinking or "high").strip().lower()
    if t == "exhigh":
        return "xhigh"
    return t


def _is_helium_model(model: str) -> bool:
    return "helium" in (model or "").lower()


def resolve_agy_model_and_effort(model: str, thinking: str) -> tuple[str, str | None]:
    """
    将编排器短别名（neon/helium/carbon/hydrogen）或自定义模型 ID 解析为本机 `agy.exe` 兼容参数：
    - 短别名映射为 `agy models` 中的完整 ID（如 neon+high -> gemini-4-neon-high），且不再重复传 --effort；
    - 已带档位后缀的完整 ID（如 gemini-helium-xhigh / claude-sonnet-5-5-high）原样保留，不传 --effort；
    - 其他无档位后缀的自定义模型名原样保留，并附带 --effort <tier>。
    """
    raw_model = (model or "").strip()
    low = raw_model.lower()
    tier = _normalize_thinking_tier(thinking)

    if low in AGY_MODEL_FAMILIES:
        prefix, supported = AGY_MODEL_FAMILIES[low]
        if low == "helium" and tier in ("", "high", "xhigh", "exhigh", "max"):
            # Helium 默认及 high/未指定档位统一提升为 xhigh，避免使用智能不足的 high 档位
            chosen = "xhigh"
        elif tier in supported:
            chosen = tier
        elif tier in ("max", "xhigh") and "xhigh" in supported:
            chosen = "xhigh"
        elif tier in ("max", "xhigh"):
            chosen = "high"
        elif tier == "none":
            chosen = "low"
        else:
            chosen = "xhigh" if low == "helium" else "high"
        return f"{prefix}-{chosen}", None

    if low.endswith(AGY_TIER_SUFFIXES):
        return raw_model, None

    return raw_model, tier


def parse_agy_stream_json(stdout_text: str) -> tuple[str, dict[str, Any] | None]:
    """解析 `agy --input-format stream-json --output-format stream-json` 的 NDJSON 输出"""
    deltas: list[str] = []
    final_result: dict[str, Any] | None = None
    for line in stdout_text.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        ev = obj.get("event")
        if ev == "step_update":
            su = obj.get("step_update") or {}
            if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
                deltas.append(su["text_delta"])
        elif ev == "result" and isinstance(obj.get("result"), dict):
            final_result = obj["result"]
    if final_result is not None and isinstance(final_result.get("response"), str):
        return final_result["response"], final_result
    return "".join(deltas), final_result


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def _iter_candidate_roots() -> list[Path]:
    """按优先级返回候选配置根目录：当前目录 -> 脚本所在目录 -> 技能包根目录 -> Claude 根目录"""
    roots = [Path.cwd(), SCRIPT_ROOT]
    for parent in list(SCRIPT_ROOT.parents)[:3]:
        roots.append(parent)
    seen: list[Path] = []
    for r in roots:
        rp = r.resolve()
        if rp not in seen:
            seen.append(rp)
    return seen


def resolve_dir_default(cli_val: str | None, subdir: str) -> Path:
    if cli_val:
        return Path(cli_val).resolve()
    # 若请求 prompts，优先查找统一的 agents/ 目录（单一真源，避免重复维护两份提示词）
    search_names = ("agents", "prompts") if subdir == "prompts" else (subdir,)
    for name in search_names:
        for root in _iter_candidate_roots():
            cand = root / name
            if cand.is_dir():
                if name == "agents" and not any((cand / fn).is_file() for fn in ("bio-architect.md", "01_architect.md")):
                    continue
                return cand.resolve()
    return (SCRIPT_ROOT.parent / subdir).resolve()


def resolve_role_prompt_file(prompts_dir: Path, role_key: str) -> Path:
    """兼容 agents/bio-*.md 命名与 prompts/01_*.md 命名"""
    mapping = {
        "architect": ("bio-architect.md", "01_architect.md"),
        "engineer": ("bio-engineer.md", "02_engineer.md"),
        "code_reviewer": ("bio-code-reviewer.md", "03_code_reviewer.md"),
        "result_auditor": ("bio-result-auditor.md", "04_result_auditor.md"),
        "visual_designer": ("bio-visual-designer.md", "05_visual_designer.md"),
    }
    for fname in mapping[role_key]:
        cand = prompts_dir / fname
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"在 {prompts_dir} 中未找到角色 {role_key} 的提示词文件 ({mapping[role_key]})")


def strip_yaml_frontmatter(md_text: str) -> str:
    """剥离 Subagent .md 顶部的 YAML frontmatter，仅将正文指令喂给单次执行会话"""
    if md_text.startswith("---"):
        parts = md_text.split("---", 2)
        if len(parts) == 3:
            return parts[2].lstrip("\r\n")
    return md_text


def discover_lrw_mcp_config(explicit_path: str | None = None) -> tuple[str | None, dict[str, str]]:
    """自动查找 lrworkspace-mcp 路径及配套环境变量（支持读取 .claude.json、.local/bin 与 .local/share/lrworkspace）"""
    extra_env: dict[str, str] = {}
    claude_cmd: str | None = None
    mcp_cfg_candidates: list[Path] = []
    for root in _iter_candidate_roots():
        mcp_cfg_candidates.extend([root / ".claude.json", root / "mcp.json", root / "mcp_config.json"])
    homes_for_cfg = {Path.home()}
    if IS_WINDOWS and os.environ.get("USERNAME"):
        homes_for_cfg.add(Path("C:/Users") / os.environ["USERNAME"])
    for h in homes_for_cfg:
        mcp_cfg_candidates.extend([
            h / ".agent" / "mcp.json",
            h / ".gemini" / "antigravity" / "mcp_config.json",
            h / ".gemini" / "settings.json",
            h / "Claude" / ".claude.json",
        ])
    for cj in mcp_cfg_candidates:
        if cj.is_file():
            try:
                cfg = json.loads(cj.read_text(encoding="utf-8-sig"))
                servers_map = cfg.get("mcpServers") or {}
                lrw_cfg = servers_map.get("lrworkspace") or servers_map.get("lrw-bio-orchestrator_lrworkspace") or {}
                if not lrw_cfg:
                    continue
                if isinstance(lrw_cfg.get("env"), dict):
                    for ek, ev in lrw_cfg["env"].items():
                        if isinstance(ev, str) and ek not in os.environ:
                            extra_env[ek] = ev
                if isinstance(lrw_cfg.get("command"), str):
                    claude_cmd = lrw_cfg["command"]
                break
            except Exception:
                pass

    for raw in (explicit_path, os.environ.get("LRWORKSPACE_MCP_BIN"), claude_cmd):
        if raw:
            p = Path(raw).expanduser()
            if p.is_file():
                return str(p.resolve()), extra_env
            found = shutil.which(raw)
            if found:
                return found, extra_env

    found_in_path = shutil.which("lrworkspace-mcp")
    if found_in_path:
        return found_in_path, extra_env

    exe_name = "lrworkspace-mcp.exe" if IS_WINDOWS else "lrworkspace-mcp"
    homes = {Path.home()}
    if IS_WINDOWS:
        for env_k in ("USERPROFILE",):
            v = os.environ.get(env_k)
            if v:
                homes.add(Path(v))
        username = os.environ.get("USERNAME")
        if username:
            homes.add(Path("C:/Users") / username)

    candidates: list[Path] = []
    for h in homes:
        if "LRWORKSPACE_DATA_DIR" not in os.environ and "LRWORKSPACE_DATA_DIR" not in extra_env:
            cand_data = h / ".lrworkspace"
            if cand_data.is_dir():
                extra_env["LRWORKSPACE_DATA_DIR"] = str(cand_data)
        local_bin = h / ".local" / "bin" / exe_name
        if local_bin.is_file():
            return str(local_bin.resolve()), extra_env
        ver_root = h / ".local" / "share" / "lrworkspace" / "versions"
        if ver_root.is_dir():
            for match in ver_root.glob(f"*/{exe_name}"):
                if match.is_file():
                    candidates.append(match)

    if candidates:
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return str(candidates[0].resolve()), extra_env
    return None, extra_env


def discover_lrw_mcp_binary(explicit_path: str | None = None) -> str | None:
    path, _ = discover_lrw_mcp_config(explicit_path)
    return path


# =====================================================================================
# 1. 常驻 lrworkspace-mcp JSON-RPC 2.0 通信桥（零 Token，保活单次私密密码会话）
# =====================================================================================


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

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.terminate()

    def __enter__(self) -> "LrwMcpBridge":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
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
            line = self.proc.stdout.readline()
            if not line:
                err_tail = "\n".join(self._stderr_ring)
                raise RuntimeError(f"lrworkspace-mcp 进程意外退出 (code={self.proc.poll()}):\n{err_tail}")
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"MCP 错误 [{method}]: {json.dumps(msg['error'], ensure_ascii=False)}")
                return msg.get("result", {})

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        content = result.get("content", [])
        if not content:
            return {}
        text = content[0].get("text", "{}")
        return json.loads(text)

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
            while True:
                time.sleep(2)
                st = self.call_tool("workspace_login_status", {"request_id": req_id})
                status = st.get("status")
                if status == "authenticated":
                    print("[私密登录] 认证成功，当前守护进程内自动复用该会话。")
                    target["authentication_ready"] = True
                    break
                if status in ("cancelled", "failed"):
                    raise RuntimeError(f"本机私密登录未完成: {json.dumps(st, ensure_ascii=False)}")
        return target


# =====================================================================================
# 2. 状态管理、哈希计算、日志去噪与多样本探针工具函数
# =====================================================================================


def load_watch_state(task_dir: Path) -> dict[str, Any]:
    watch_file = task_dir / "state" / "job_watch.json"
    if watch_file.is_file():
        return json.loads(watch_file.read_text(encoding="utf-8-sig"))
    return {"task_dir": str(task_dir.resolve()), "phase": "INIT", "attempt": 0, "updated_at": now_iso()}


ALERT_PHASES = {
    "UNKNOWN_NEEDS_CHECK",
    "DEBATING",
    "NEED_HUMAN",
    "ESCALATED",
    "EXEC_FAILED",
    "ESCALATED_STATIC_REVIEW",
    "ESCALATED_DATA_ANOMALY",
    "AUDIT_RETRY",
    "CIRCUIT_BROKEN",
    "CANCELLED",
}


def save_watch_state(task_dir: Path, state: dict[str, Any]) -> None:
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    watch_file = state_dir / "job_watch.json"
    prev_phase = ""
    if watch_file.is_file():
        try:
            prev_phase = str(json.loads(watch_file.read_text(encoding="utf-8-sig")).get("phase") or "")
        except Exception:
            prev_phase = ""
    state["updated_at"] = now_iso()
    tmp = state_dir / "job_watch.json.tmp"
    write_text_utf8_lf(tmp, json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(watch_file)
    new_phase = str(state.get("phase") or "")
    if new_phase and new_phase != prev_phase:
        tag = "异常" if new_phase in ALERT_PHASES else "摘要"
        print(
            f"[{tag}] {task_dir.name}: {prev_phase or 'INIT'} -> {new_phase} (attempt={state.get('attempt', 0)})",
            flush=True,
        )


def get_saved_conversation_id(watch: dict[str, Any] | None, session_key: str | None, resolved_model: str) -> str | None:
    if not watch or not session_key:
        return None
    convs = watch.get("conversations")
    if not isinstance(convs, dict):
        return None
    entry = convs.get(session_key)
    if not isinstance(entry, dict):
        return None
    cid = str(entry.get("id") or "").strip()
    if cid and str(entry.get("model") or "") == resolved_model:
        return cid
    return None


def record_conversation_id(
    task_dir: Path,
    watch: dict[str, Any] | None,
    session_key: str | None,
    conv_id: str | None,
    resolved_model: str,
) -> None:
    if watch is None or not session_key or not conv_id:
        return
    convs = watch.get("conversations")
    if not isinstance(convs, dict):
        convs = {}
        watch["conversations"] = convs
    convs[session_key] = {
        "id": str(conv_id),
        "model": resolved_model,
        "updated_at": now_iso(),
    }
    save_watch_state(task_dir, watch)


def list_clean_script_files(scripts_dir: Path) -> list[Path]:
    if not scripts_dir.is_dir():
        return []
    files: list[Path] = []
    for p in sorted(scripts_dir.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(scripts_dir).parts
        if "__pycache__" in rel_parts or p.name.startswith(".") or p.suffix in (".pyc", ".pyo"):
            continue
        files.append(p)
    return files


def calc_scripts_sha256(scripts_dir: Path) -> tuple[str, dict[str, str]]:
    """计算 scripts/ 联合 SHA256 与单文件 SHA256 映射（忽略 __pycache__ 与隐藏文件）"""
    files = list_clean_script_files(scripts_dir)
    if not files:
        return "", {}
    combined = hashlib.sha256()
    per_file: dict[str, str] = {}
    for f in files:
        rel_posix = f.relative_to(scripts_dir).as_posix()
        data = f.read_bytes()
        per_file[rel_posix] = hashlib.sha256(data).hexdigest()
        combined.update(rel_posix.encode("utf-8"))
        combined.update(b"\0")
        combined.update(data)
        combined.update(b"\0")
    return combined.hexdigest(), per_file


def denoise_log_text(raw_text: str, max_lines: int = 90) -> str:
    """折叠含 \\r 的进度条刷屏行，并合并连续重复超 3 次的相同 Warning/日志行"""
    cleaned_lines: list[str] = []
    for raw_ln in raw_text.splitlines():
        if "\r" in raw_ln:
            segments = [seg.strip() for seg in raw_ln.split("\r") if seg.strip()]
            if not segments:
                continue
            raw_ln = segments[-1]
        cleaned_lines.append(raw_ln)

    deduped: list[str] = []
    prev_norm: str | None = None
    repeat_count = 0
    for ln in cleaned_lines:
        norm = re.sub(r"\b\d+(\.\d+)?%?\b", "<N>", ln.strip())
        if norm and norm == prev_norm:
            repeat_count += 1
            if repeat_count <= 3:
                deduped.append(ln)
            elif repeat_count == 4:
                deduped.append("    ... [相似刷屏日志已折叠] ...")
        else:
            prev_norm = norm
            repeat_count = 1
            deduped.append(ln)

    if len(deduped) > max_lines:
        head_part = deduped[:20]
        tail_part = deduped[-(max_lines - 20):]
        return "\n".join(head_part + [f"... [中间省略 {len(deduped) - max_lines} 行] ..."] + tail_part)
    return "\n".join(deduped)


def is_local_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


def terminate_local_pid(pid: int) -> None:
    if pid <= 0:
        return
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, text=False)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass


WS_SUBMIT_BATCH_KEYS = {
    "cpu",
    "jobname",
    "maxcpu",
    "maxnum",
    "mem",
    "nodes",
    "ntasks",
    "outdir",
    "partition",
    "pbs_flavor",
    "queue",
    "shuffle_seed",
    "time",
}


def _filter_batch_options(batch: dict[str, Any] | None) -> dict[str, Any]:
    if not batch:
        return {}
    return {k: v for k, v in batch.items() if k in WS_SUBMIT_BATCH_KEYS and v not in (None, "")}


def _normalize_commands_relpath(raw: str | None) -> str:
    rel = str(raw or "commands.txt").replace("\\", "/").strip().lstrip("/")
    if rel.startswith("scripts/"):
        rel = rel[len("scripts/"):]
    return rel or "commands.txt"


def parse_spec_header(spec_file: Path) -> dict[str, str]:
    """解析 01_spec.md 顶部的键值元数据"""
    allowed_keys = {
        "BACKEND",
        "WORKSPACE",
        "SERVER_DOC",
        "SERVER",
        "WORK_SUBDIR",
        "REMOTE_DIR",
        "LRW_ROUTE",
        "SCHEDULER",
        "COMPUTE_NODE",
        "BATCH_CPU",
        "BATCH_MEM",
        "BATCH_TIME",
        "BATCH_PARTITION",
        "BATCH_QUEUE",
        "BATCH_MAXCPU",
        "BATCH_MAXNUM",
        "BATCH_NODES",
        "BATCH_NTASKS",
        "BATCH_OUTDIR",
        "COMMANDS_FILE",
        "PBS_FLAVOR",
    }
    meta: dict[str, str] = {}
    for line in spec_file.read_text(encoding="utf-8-sig").splitlines()[:20]:
        stripped = line.strip().lstrip("-*").strip()
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = k.strip().upper()
        v = v.strip()
        if k in allowed_keys and v and not v.startswith("<"):
            meta[k] = v
    return meta


def build_effective_target(
    task_dir: Path,
    spec_meta: dict[str, str],
    cli_overrides: dict[str, Any],
    saved_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按优先级合并：本次显式 CLI 参数 > job_watch 已保存显式配置 > 01_spec.md 头部字段"""
    saved = saved_target or {}

    def pick(cli_key: str, spec_keys: tuple[str, ...], default: Any = None) -> Any:
        val = cli_overrides.get(cli_key)
        if val is not None and val != "" and val != "auto":
            return val
        if cli_key in saved and saved[cli_key] not in (None, "", "auto"):
            return saved[cli_key]
        for sk in spec_keys:
            if spec_meta.get(sk):
                return spec_meta[sk]
        return default

    backend = pick("backend", ("BACKEND",), None)
    workspace = pick("workspace", ("WORKSPACE", "SERVER"), None)
    if backend is None:
        if workspace and workspace.lower() != "local":
            backend = "lrw"
        else:
            backend = "local"
    backend = str(backend).lower()
    if backend not in ("local", "lrw"):
        raise RuntimeError(f"不支持的 BACKEND='{backend}'，必须为 local 或 lrw。")

    if backend == "local":
        workspace = "local"
        default_doc = "local"
        default_subdir = "workspace"
        default_route = "direct"
    else:
        if not workspace or workspace.lower() == "local":
            raise RuntimeError(
                "当前选择远程 lrw 后端，但未指定目标工作区。请通过 `--workspace <名称或UUID>` 显式指定，"
                "或运行 `python daemon_runner.py workspaces` 查看可用工作区。"
            )
        default_doc = str(workspace)
        default_subdir = f"tasks/{task_dir.name}"
        default_route = "auto"

    server_doc_name = pick("server_doc", ("SERVER_DOC", "SERVER"), default_doc)
    work_subdir = pick("work_subdir", ("WORK_SUBDIR", "REMOTE_DIR"), default_subdir)
    lrw_route = str(pick("lrw_route", ("LRW_ROUTE", "SCHEDULER"), default_route)).lower()
    if lrw_route == "slurm" or lrw_route == "pbs":
        lrw_route = "submit"
    elif lrw_route == "nohup":
        lrw_route = "auto" if backend == "lrw" else "direct"

    batch: dict[str, Any] = {}
    for b_cli, b_spec, b_field in [
        ("cpu", ("BATCH_CPU",), "cpu"),
        ("maxcpu", ("BATCH_MAXCPU",), "maxcpu"),
        ("maxnum", ("BATCH_MAXNUM",), "maxnum"),
        ("nodes", ("BATCH_NODES",), "nodes"),
        ("ntasks", ("BATCH_NTASKS",), "ntasks"),
    ]:
        raw_int = pick(b_cli, b_spec, None)
        if raw_int is not None:
            iv = int(raw_int)
            if iv < 1:
                raise RuntimeError(f"调度参数 {b_field} 必须为正整数，当前值: {raw_int!r}")
            batch[b_field] = iv
    for b_cli, b_spec, b_field in [
        ("mem", ("BATCH_MEM",), "mem"),
        ("time_limit", ("BATCH_TIME",), "time"),
        ("partition", ("BATCH_PARTITION",), "partition"),
        ("queue", ("BATCH_QUEUE",), "queue"),
        ("outdir", ("BATCH_OUTDIR",), "outdir"),
        ("pbs_flavor", ("PBS_FLAVOR",), "pbs_flavor"),
        ("jobname", (), "jobname"),
    ]:
        b_val = pick(b_cli, b_spec, None)
        if b_val:
            batch[b_field] = str(b_val)

    return {
        "backend": backend,
        "workspace": str(workspace),
        "server_doc": str(server_doc_name),
        "work_subdir": str(work_subdir).strip("/\\") if backend == "lrw" else str(work_subdir),
        "lrw_route": lrw_route,
        "compute_node": pick("compute_node", ("COMPUTE_NODE",), None),
        "commands_file": _normalize_commands_relpath(pick("commands_file", ("COMMANDS_FILE",), "commands.txt")),
        "batch": batch,
    }


def resolve_server_doc_path(servers_dir: Path, server_doc_spec: str, backend: str) -> Path:
    p = Path(server_doc_spec)
    if p.is_file():
        return p.resolve()
    servers_dir.mkdir(parents=True, exist_ok=True)
    name = server_doc_spec if server_doc_spec.endswith(".md") else f"{server_doc_spec}.md"
    return (servers_dir / name).resolve()


DEFAULT_BIO_TOOLS = [
    "bash", "python3", "perl", "Rscript", "pixi", "mamba", "conda", "apptainer", "singularity",
    "samtools", "bcftools", "bedtools", "minimap2", "bwa", "bwa-mem2", "seqkit", "fastp",
    "hisat2", "STAR", "featureCounts", "stringtie", "mafft", "iqtree2", "iqtree", "raxml-ng",
    "orthofinder", "mmseqs", "diamond", "blastn", "makeblastdb", "codeml", "plink", "vcftools",
    "gatk", "macs3", "fastqc", "multiqc",
]


def server_doc_needs_bootstrap(doc_path: Path) -> bool:
    """判断环境档案是否尚未生成或仅含未探测的空模板（无真实已验证路径）"""
    if not doc_path.is_file():
        return True
    text = doc_path.read_text(encoding="utf-8-sig")
    if "AUTO_PROBED_AT:" in text:
        return False
    # 若没有任何未注释的绝对路径软件条目（排除仅含默认 /bin/bash 的空壳模板），自动触发首次探测
    real_bins = [
        ln for ln in text.splitlines()
        if ln.strip().startswith("-") and ":" in ln and not ln.strip().startswith("#")
        and ("/" in ln.split(":", 1)[1] or "\\" in ln.split(":", 1)[1])
        and ln.split(":", 1)[1].strip() != "/bin/bash"
        and "LRW_" not in ln and "REMOTE_WORK_ROOT" not in ln
    ]
    return len(real_bins) == 0


def parse_need_env_probe(spec_text: str) -> tuple[list[str], list[str]] | None:
    """解析架构师输出的 NEED_ENV_PROBE 指令（自主申请探测未知软件或目录，无需打扰用户）"""
    lines = [ln.strip() for ln in spec_text.strip().splitlines() if ln.strip()]
    if not lines:
        return None
    first = lines[0].strip("`*")
    if not first.startswith("NEED_ENV_PROBE"):
        return None

    tools: list[str] = []
    paths: list[str] = []
    joined = "\n".join(lines[:12])
    m_tools_inline = re.search(r"tools\s*=\s*\[?([^\]\n]+)\]?", joined, re.I)
    m_paths_inline = re.search(r"paths\s*=\s*\[?([^\]\n]+)\]?", joined, re.I)
    if m_tools_inline:
        tools.extend(t.strip() for t in re.split(r"[,;\s]+", m_tools_inline.group(1)) if t.strip())
    if m_paths_inline:
        paths.extend(p.strip() for p in re.split(r"[,;]+", m_paths_inline.group(1)) if p.strip())

    for ln in lines[1:15]:
        u = ln.upper()
        if u.startswith("TOOLS:"):
            tools.extend(t.strip() for t in re.split(r"[,;\s]+", ln.split(":", 1)[1]) if t.strip())
        elif u.startswith("PATHS:"):
            paths.extend(p.strip() for p in re.split(r"[,;]+", ln.split(":", 1)[1]) if p.strip())

    tools = [re.sub(r"[^A-Za-z0-9_.+-]", "", t) for t in tools if re.sub(r"[^A-Za-z0-9_.+-]", "", t)]
    paths = [p.strip().strip("'\"") for p in paths if p.strip().strip("'\"")]
    return sorted(set(tools)), sorted(set(paths))


def _merge_probed_section_into_doc(
    doc_path: Path,
    header_block: str,
    found_bins: dict[str, str],
    absent_bins: list[str],
    found_paths: list[str],
    absent_paths: list[str],
) -> None:
    """将实地验证过的二进制路径与数据目录增量合并入 servers/<name>.md，保留已有已验证条目"""
    existing_bins: dict[str, str] = {}
    existing_paths: list[str] = []
    existing_absent_bins: set[str] = set()
    existing_absent_paths: set[str] = set()

    if doc_path.is_file():
        sec = ""
        for raw in doc_path.read_text(encoding="utf-8-sig").splitlines():
            s = raw.strip()
            if s.startswith("## "):
                sec = s
                continue
            if not s.startswith("- "):
                continue
            body = s[2:].strip()
            if "软件" in sec and ":" in body:
                k, v = body.split(":", 1)
                k, v = k.strip(), v.strip()
                if v.startswith("[PROBED_NOT_FOUND"):
                    existing_absent_bins.add(k)
                elif "/" in v or "\\" in v:
                    existing_bins[k] = v
            elif ("数据" in sec or "目录" in sec):
                if body.startswith("[PROBED_NOT_FOUND]"):
                    existing_absent_paths.add(body.replace("[PROBED_NOT_FOUND]", "").strip())
                else:
                    existing_paths.append(body)

    for k, v in found_bins.items():
        existing_bins[k] = v
        existing_absent_bins.discard(k)
    for k in absent_bins:
        if k not in existing_bins:
            existing_absent_bins.add(k)

    path_set = list(dict.fromkeys([*existing_paths, *found_paths]))
    for p in found_paths:
        existing_absent_paths.discard(p)
    for p in absent_paths:
        if p not in path_set:
            existing_absent_paths.add(p)

    out_lines = [header_block.rstrip(), "", "## 已探测参考数据与目录路径（由守护进程实地核验自动维护）"]
    if path_set:
        for p in path_set[:100]:
            out_lines.append(f"- {p}")
    else:
        out_lines.append("- (暂未发现预设数据库子目录，架构师可通过 NEED_ENV_PROBE 指定路径自动探测)")
    for ap in sorted(existing_absent_paths):
        out_lines.append(f"- [PROBED_NOT_FOUND] {ap}")

    out_lines.extend(["", "## 已验证软件二进制绝对路径（由守护进程自动探测维护，脚本前 25 行直接引用）"])
    for tool_name, bin_path in sorted(existing_bins.items()):
        out_lines.append(f"- {tool_name}: {bin_path}")
    for ab in sorted(existing_absent_bins):
        out_lines.append(f"- {ab}: [PROBED_NOT_FOUND（服务器上未预装；若 pixi 可用，工程师可在任务工作区内用 pixi 独立安装）]")

    doc_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_utf8_lf(doc_path, "\n".join(out_lines) + "\n")


def summarize_server_doc_for_architect(doc_path: Path) -> str:
    """提取单个环境档案的极简索引（绝对路径 + 资源/调度头 + 工具名 + 缺失项），省去长路径列表以控制架构师额度"""
    keep_keys = (
        "BACKEND", "LRW_WORKSPACE", "NODE_EXECUTION_MODE", "SCHEDULER",
        "PARTITIONS", "MAX_CPUS_PER_NODE", "MAX_MEM_GB_PER_NODE", "REMOTE_WORK_ROOT",
        "OS_PLATFORM", "CPU_LOGICAL_CORES",
    )
    meta: list[str] = []
    found_tools: list[str] = []
    absent_tools: list[str] = []
    data_paths = 0
    absent_paths: list[str] = []
    sec = ""

    for raw in doc_path.read_text(encoding="utf-8-sig").splitlines():
        s = raw.strip()
        if s.startswith("## "):
            sec = s
            continue
        if not s.startswith("- "):
            continue
        body = s[2:].strip()
        if not sec and ":" in body:
            k, v = body.split(":", 1)
            k, v = k.strip().upper(), v.strip()
            if k in keep_keys and v:
                meta.append(f"{k}={v}")
        elif "软件" in sec and ":" in body:
            k, v = body.split(":", 1)
            k, v = k.strip(), v.strip()
            if v.startswith("[PROBED_NOT_FOUND"):
                absent_tools.append(k)
            elif "/" in v or "\\" in v:
                found_tools.append(k)
        elif "数据" in sec or "目录" in sec:
            if body.startswith("[PROBED_NOT_FOUND]"):
                absent_paths.append(body.replace("[PROBED_NOT_FOUND]", "").strip())
            elif body and not body.startswith("(暂未发现"):
                data_paths += 1

    lines = [f"- servers/{doc_path.name} | path={doc_path.resolve()}"]
    if meta:
        lines.append("  " + " | ".join(meta))
    tool_parts = [f"已核实工具({len(found_tools)}): {', '.join(found_tools) if found_tools else '无'}"]
    if absent_tools:
        tool_parts.append(f"未预装({len(absent_tools)}): {', '.join(absent_tools)}")
    lines.append("  " + " | ".join(tool_parts))
    path_note = f"  已探测路径: {data_paths} 条"
    if absent_paths:
        path_note += f" | 不存在路径({len(absent_paths)}): {', '.join(absent_paths[:5])}"
    lines.append(path_note)
    return "\n".join(lines)


def build_architect_env_index(servers_dir: Path, preferred_doc: str | None = None) -> str:
    """
    为架构师生成精简环境索引：若已显式指定目标档案，仅展开该档案摘要（其余只列文件名）；
    绝不把整篇 servers/*.md 的上百条绝对路径塞进架构师提示词。
    """
    avail_docs = sorted(servers_dir.glob("*.md"))
    if not avail_docs:
        return "(servers/ 目录暂无档案)"

    chosen: list[Path] = []
    others: list[str] = []
    if preferred_doc:
        pref_stem = Path(preferred_doc).stem.lower()
        for p in avail_docs:
            if p.stem.lower() == pref_stem or p.name.lower() == preferred_doc.lower():
                chosen.append(p)
            else:
                others.append(p.name)
    if not chosen:
        chosen = avail_docs
        others = []

    blocks = [summarize_server_doc_for_architect(p) for p in chosen]
    if others:
        blocks.append(f"- 其他可用档案（按需自行读取）: {', '.join(others)} (目录: {servers_dir.resolve()})")
    blocks.append("注：以上仅为精简索引。如需核实具体绝对路径或子目录清单，请按 path 自行读取对应文件；写代码时由工程师直接读完整档案。")
    return "\n".join(blocks)


def auto_probe_local_environment(
    doc_path: Path,
    extra_tools: list[str] | None = None,
    extra_paths: list[str] | None = None,
) -> None:
    """自动扫描本机 Windows / Linux / macOS 软件与指定数据路径，自主生成/更新 servers/local.md"""
    tools_to_check = list(dict.fromkeys([*DEFAULT_BIO_TOOLS, *(extra_tools or [])]))
    found_bins: dict[str, str] = {"python3": Path(sys.executable).as_posix()}
    absent_bins: list[str] = []

    extra_search_dirs: list[Path] = [Path.home() / ".pixi" / "bin", Path.home() / ".local" / "bin"]
    if IS_WINDOWS:
        r_root = Path("C:/Program Files/R")
        if r_root.is_dir():
            extra_search_dirs.extend(sorted(r_root.glob("R-*/bin"), reverse=True))

    for t in tools_to_check:
        if t == "python3":
            continue
        hit = shutil.which(t)
        if not hit:
            exe_t = f"{t}.exe" if IS_WINDOWS else t
            for d in extra_search_dirs:
                cand = d / exe_t
                if cand.is_file():
                    hit = str(cand.resolve())
                    break
        if hit:
            found_bins[t] = Path(hit).resolve().as_posix()
        elif extra_tools and t in extra_tools:
            absent_bins.append(t)

    found_paths: list[str] = []
    absent_paths: list[str] = []
    for raw_p in (extra_paths or []):
        p = Path(raw_p).expanduser()
        if p.exists():
            found_paths.append(p.resolve().as_posix())
            if p.is_dir():
                for child in sorted(p.iterdir())[:30]:
                    found_paths.append(child.resolve().as_posix())
        else:
            absent_paths.append(raw_p)

    header = "\n".join([
        "# Server Profile: local (由守护进程自动探测维护，无需手工编辑)",
        "- BACKEND: local",
        f"- AUTO_PROBED_AT: {now_iso()}",
        f"- OS_PLATFORM: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- CPU_LOGICAL_CORES: {os.cpu_count() or 4}",
    ])
    _merge_probed_section_into_doc(doc_path, header, found_bins, absent_bins, found_paths, absent_paths)
    print(f"[环境自维护] 已自动探测更新本地环境档案: {doc_path.name} (已核实软件 {len(found_bins)} 项)")


def auto_probe_lrw_environment(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    doc_path: Path,
    extra_tools: list[str] | None = None,
    extra_paths: list[str] | None = None,
) -> None:
    """
    通过 lrworkspace-mcp 自动探测远程集群拓扑、分区限制、Pixi/Conda 软件绝对路径与参考数据目录，
    自主生成并增量更新 servers/<workspace>.md，全程无需用户手动维护。
    """
    ws_id = str(ws_info["workspace_id"])
    ws_name = str(ws_info.get("name") or ws_id)
    work_root = str(ws_info.get("remote_work_dir") or "")
    data_dirs = [str(d) for d in (ws_info.get("remote_data_dirs") or [])]
    node_mode = str(ws_info.get("node_execution_mode") or "submit_only")

    # 1. 获取集群调度器与分区拓扑
    scheduler = "unknown"
    part_summary = "未检测到分区信息"
    max_cpus = 64
    max_mem_gb = 256
    try:
        cinfo = bridge.call_tool("workspace_cluster_info", {"workspace_id": ws_id, "refresh": False})
        scheduler = str(cinfo.get("scheduler") or "none")
        parts = cinfo.get("partitions") or []
        if parts:
            part_summary = ", ".join(f"{p.get('name')}({p.get('total_nodes', '?')}nodes)" for p in parts[:8])
        nodes = cinfo.get("nodes") or []
        if nodes:
            max_cpus = max((int(n.get("cpu_cores") or 0) for n in nodes), default=64) or 64
            max_mem_mb = max((int(n.get("memory_mb") or 0) for n in nodes), default=262144) or 262144
            max_mem_gb = max(1, max_mem_mb // 1024)
    except Exception:
        pass

    tools_to_check = list(dict.fromkeys([*DEFAULT_BIO_TOOLS, *(extra_tools or [])]))
    candidate_dirs_to_check = list(dict.fromkeys([
        *data_dirs,
        f"{work_root.rstrip('/')}/database" if work_root else "",
        *(extra_paths or []),
    ]))
    candidate_dirs_to_check = [d for d in candidate_dirs_to_check if d]

    q_tools = " ".join(shlex.quote(t) for t in tools_to_check)
    q_dirs = " ".join(shlex.quote(d) for d in candidate_dirs_to_check)
    q_work = shlex.quote(work_root) if work_root else "''"

    probe_script = f"""set +e
SEARCH_BINS=""
for base in "$HOME/.pixi/bin" "$HOME/.local/bin" {q_work} "$HOME"; do
    [ -d "$base" ] || continue
    case "$base" in
        */bin) SEARCH_BINS="$SEARCH_BINS:$base" ;;
        *)
            for sub in $(find "$base" -maxdepth 4 -type d \\( -path '*/.pixi/envs/*/bin' -o -path '*/envs/*/bin' -o -path '*/pixi*/bin' \\) 2>/dev/null | head -n 40); do
                SEARCH_BINS="$SEARCH_BINS:$sub"
            done
            ;;
    esac
done
export PATH="$PATH$SEARCH_BINS"

for tool in {q_tools}; do
    hit=$(command -v "$tool" 2>/dev/null | head -n 1)
    if [ -n "$hit" ] && [ -x "$hit" ]; then
        real_hit=$(realpath "$hit" 2>/dev/null || echo "$hit")
        printf 'FOUND_BIN\\t%s\\t%s\\n' "$tool" "$hit"
    else
        printf 'ABSENT_BIN\\t%s\\n' "$tool"
    fi
done

for d in {q_dirs}; do
    if [ -e "$d" ]; then
        printf 'FOUND_PATH\\t%s\\n' "$d"
        if [ -d "$d" ]; then
            find "$d" -maxdepth 2 -not -path '*/.*' \\( -type d -o -name '*.fa' -o -name '*.fasta' -o -name '*.fna' -o -name '*.gff*' -o -name '*.gtf' -o -name '*.mmi' \\) 2>/dev/null | head -n 35 | while IFS= read -r subp; do
                printf 'FOUND_PATH\\t%s\\n' "$subp"
            done
        fi
    else
        printf 'ABSENT_PATH\\t%s\\n' "$d"
    fi
done
"""

    found_bins: dict[str, str] = {"bash": "/bin/bash"}
    absent_bins: list[str] = []
    found_paths: list[str] = list(data_dirs)
    absent_paths: list[str] = []

    probe_stdout = ""
    try:
        run_args: dict[str, Any] = {
            "workspace_id": ws_id,
            "command": probe_script,
            "background": False,
            "timeout_sec": 90,
        }
        if node_mode in ("direct_compute", "single_server"):
            run_args["force"] = "direct"
        else:
            # 强制走空闲计算节点两跳同步探测，绝不向 Slurm/PBS 队列乱塞探测作业
            run_args["force"] = "cluster"
            run_args["execution_path"] = "ssh"
        res = bridge.call_tool("workspace_run", run_args)
        probe_stdout = str((res.get("result") or {}).get("stdout") or "")
    except Exception:
        # 若所有计算节点均繁忙不可直连，降级调用登录节点轻量 workspace_env 快照获取 PATH 工具
        try:
            env_snap = bridge.call_tool("workspace_env", {"workspace_id": ws_id})
            for k, v in (env_snap.get("tools") or env_snap.get("binaries") or {}).items():
                if isinstance(v, str) and v.startswith("/"):
                    found_bins[k] = v
        except Exception:
            pass

    for ln in probe_stdout.splitlines():
        parts = ln.split("\t")
        if parts[0] == "FOUND_BIN" and len(parts) >= 3:
            found_bins[parts[1].strip()] = parts[2].strip()
        elif parts[0] == "ABSENT_BIN" and len(parts) >= 2:
            tname = parts[1].strip()
            if extra_tools and tname in extra_tools:
                absent_bins.append(tname)
        elif parts[0] == "FOUND_PATH" and len(parts) >= 2:
            found_paths.append(parts[1].strip())
        elif parts[0] == "ABSENT_PATH" and len(parts) >= 2:
            p_str = parts[1].strip()
            if extra_paths and p_str in extra_paths:
                absent_paths.append(p_str)

    header = "\n".join([
        f"# Server Profile: {ws_name} (由守护进程通过 lrworkspace 自动探测维护，无需人工编辑)",
        "- BACKEND: lrw",
        f"- LRW_WORKSPACE: {ws_name}",
        f"- LRW_WORKSPACE_ID: {ws_id}",
        f"- AUTO_PROBED_AT: {now_iso()}",
        f"- REMOTE_HOST: {ws_info.get('remote_host')}",
        f"- NODE_EXECUTION_MODE: {node_mode}",
        f"- SCHEDULER: {scheduler}",
        f"- PARTITIONS: {part_summary}",
        f"- MAX_CPUS_PER_NODE: {max_cpus}",
        f"- MAX_MEM_GB_PER_NODE: {max_mem_gb}",
        f"- REMOTE_WORK_ROOT: {work_root}",
    ])
    _merge_probed_section_into_doc(doc_path, header, found_bins, absent_bins, found_paths, absent_paths)
    print(f"[环境自维护] 已自动探测更新远程集群档案: {doc_path.name} (已核实软件 {len(found_bins)} 项)")


def harvest_engineer_env_updates(
    scripts_dir: Path,
    server_doc: Path,
    target: dict[str, Any],
    bridge: LrwMcpBridge | None,
    ws_info: dict[str, Any] | None,
) -> None:
    """运行成功后，扫描 scripts/ 顶部新构建且实测可用的软件路径（如项目内新建的 pixi 环境），自动沉淀进服务器档案"""
    entry_candidates = [scripts_dir / "run.sh", scripts_dir / "run.py"]
    discovered: list[str] = []
    doc_text = server_doc.read_text(encoding="utf-8-sig") if server_doc.is_file() else ""
    for ep in entry_candidates:
        if not ep.is_file():
            continue
        top_25 = "\n".join(ep.read_text(encoding="utf-8-sig").splitlines()[:25])
        for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*[\"']([^\"'$\n]+)[\"']", top_25, re.M):
            var_name, raw_path = m.group(1), m.group(2).strip()
            if var_name.endswith(("_BIN", "_EXEC")) and raw_path.startswith("/") and raw_path not in doc_text:
                tool_guess = Path(raw_path).name
                discovered.append(tool_guess)
    if not discovered:
        return
    if target["backend"] == "local":
        auto_probe_local_environment(server_doc, extra_tools=discovered)
    elif bridge is not None and ws_info is not None:
        auto_probe_lrw_environment(bridge, ws_info, server_doc, extra_tools=discovered)


# =====================================================================================
# 3. 零额度前置硬规则闸门 + 本地/远端体检探针
# =====================================================================================


def find_local_entry_script(scripts_dir: Path) -> tuple[str, Path] | None:
    for kind, fname in [("python", "run.py"), ("powershell", "run.ps1"), ("bash", "run.sh")]:
        p = scripts_dir / fname
        if p.is_file():
            return kind, p
    return None


def zero_token_pre_gate(
    scripts_dir: Path,
    server_doc: Path,
    target: dict[str, Any],
) -> list[str]:
    """唤醒代码审核员之前执行的零 Token 静态硬规则闸门（不写 __pycache__、不触发远程作业排队）"""
    errors: list[str] = []
    backend = target["backend"]
    files = list_clean_script_files(scripts_dir)
    if not files:
        return ["scripts/ 目录为空，未生成任何脚本文件"]

    if backend == "lrw":
        if target.get("lrw_route") == "array":
            cmd_rel = _normalize_commands_relpath(target.get("commands_file"))
            cmd_path = (scripts_dir / cmd_rel).resolve()
            if scripts_dir.resolve() not in cmd_path.parents or not cmd_path.is_file():
                return [f"远程 lrw array 模式下必须提供 scripts/{cmd_rel} 命令清单文件"]
            raw_cmds = cmd_path.read_text(encoding="utf-8-sig")
            valid_cmds = [ln.strip() for ln in raw_cmds.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
            if not valid_cmds:
                return [f"scripts/{cmd_rel} 过滤空行与注释后没有任何可执行命令"]
            entry_kind, entry_path = "array_cmds", cmd_path
        else:
            entry_sh = scripts_dir / "run.sh"
            if not entry_sh.is_file():
                return ["远程 lrw 模式下必须提供主入口脚本 scripts/run.sh"]
            entry_kind, entry_path = "bash", entry_sh
    else:
        found = find_local_entry_script(scripts_dir)
        if not found:
            return ["本地 local 模式下必须提供 scripts/run.py、scripts/run.ps1 或 scripts/run.sh 之一作为主入口"]
        entry_kind, entry_path = found
        if entry_kind == "bash" and not shutil.which("bash"):
            errors.append("本地模式使用了 scripts/run.sh，但当前机器 PATH 中未找到 bash；请改写为 scripts/run.py 或 scripts/run.ps1")

    # 1. 内存级 Python 语法树检查（不产生 .pyc 污染 scripts/ 哈希）、UTF-8 BOM 检查与本地 Bash 语法检查
    for f in files:
        raw_bytes = f.read_bytes()
        if raw_bytes.startswith(b"\xef\xbb\xbf") and (f.suffix in (".sh", ".py", ".pl") or f.resolve() == entry_path.resolve()):
            errors.append(f"{f.name} 包含 UTF-8 BOM (EF BB BF)，在 Linux 下会破坏 shebang 或解释器解析，请改为无 BOM UTF-8")
        try:
            content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            errors.append(f"{f.name} 不是有效的 UTF-8 编码文件 ({exc})，请统一保存为 UTF-8 无 BOM + LF")
            continue
        if f.suffix == ".py":
            try:
                ast.parse(content, filename=f.name)
            except SyntaxError as exc:
                errors.append(f"{f.name} 存在 Python 语法错误 (行 {exc.lineno}): {exc.msg}")
        elif f.suffix == ".sh" and shutil.which("bash"):
            # 以二进制 LF 字节通过 stdin 喂给 bash -n，避免 Windows text=True 把 \n 转回 \r\n 造成假报错
            lf_bytes = content.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
            res = subprocess.run(["bash", "-n"], input=lf_bytes, capture_output=True, text=False)
            if res.returncode != 0:
                errors.append(f"{f.name} 存在 Bash 语法错误:\n{decode_bytes_safe(res.stderr).strip()}")

    # 2. 主入口严苛头部检查
    entry_lines = entry_path.read_text(encoding="utf-8-sig").splitlines()
    header_30 = "\n".join(entry_lines[:30])
    if entry_kind == "bash" and "set -euo pipefail" not in header_30:
        errors.append(f"{entry_path.name} 前 30 行内缺少 'set -euo pipefail'")
    if entry_kind == "powershell" and "$ErrorActionPreference" not in header_30:
        errors.append(f"{entry_path.name} 前 30 行内缺少 '$ErrorActionPreference = \"Stop\"'")

    # 3. 防偷懒、防吞错、防嵌套调度红线扫描
    banned_patterns: list[tuple[str, str]] = [
        (r"\bconda\s+activate\b", "严禁使用 conda activate，请直接引用环境档案中的软件二进制绝对路径"),
        (r"\|\|\s*true\b", "检测到 '|| true' 强行吞报错"),
        (r"2>\s*/dev/null", "检测到 '2>/dev/null' 屏蔽错误流"),
        (r"except\s*(?:Exception|BaseException)?\s*:\s*pass\b", "检测到 'except: pass' 吞掉异常"),
        (r"\b(argparse|optparse)\b", "分析脚本严禁使用 argparse/optparse 包装，请将参数大写变量平铺在开头前 25 行"),
        (r"\bTODO\b", "代码中仍留有未完成的 TODO 占位符"),
    ]
    if backend == "lrw":
        banned_patterns.extend([
            (r"^#(?:SBATCH|PBS)\b", "lrworkspace 统一接管调度资源，脚本内禁止写 #SBATCH / #PBS 头"),
            (r"\b(?:sbatch|qsub)\s+", "lrworkspace 禁止在脚本内嵌套调用 sbatch / qsub"),
        ])

    for f in files:
        text = f.read_text(encoding="utf-8-sig")
        for pat, msg in banned_patterns:
            if re.search(pat, text, flags=re.M):
                errors.append(f"{f.name}: {msg}")

    # 4. 顶部前 25 行大写路径变量白名单与本地真实存在性校验（命令清单 array_cmds 跳过）
    allowed_doc_text = server_doc.read_text(encoding="utf-8-sig") if server_doc.is_file() else ""
    top_25 = "\n".join(entry_lines[:25]) if entry_kind != "array_cmds" else ""
    var_pattern = re.compile(r"^\s*\$?([A-Z][A-Z0-9_]*)\s*=\s*[\"']([^\"'$\n]+)[\"']", re.M)
    for m in var_pattern.finditer(top_25):
        var_name, raw_path = m.group(1), m.group(2).strip()
        is_bin = var_name.endswith(("_BIN", "_EXEC"))
        is_input = var_name.endswith(("_IN", "_REF", "_FA", "_FASTA", "_GFF", "_GTF", "_BAM", "_VCF", "_FQ", "_TSV", "_CSV"))
        is_self_managed_env = ("/.pixi/" in raw_path or "/.venv/" in raw_path or "pixi-envs/" in raw_path)
        if is_bin and allowed_doc_text and (raw_path not in allowed_doc_text) and not is_self_managed_env:
            errors.append(
                f"软件路径 {var_name}='{raw_path}' 未在环境档案 {server_doc.name} 中登记；"
                "严禁猜测路径，若需独立安装请使用已登记的 pixi 在工作区内创建 .pixi 环境"
            )
        if backend == "local" and (is_bin or is_input):
            p = Path(raw_path)
            if is_bin and not p.is_file() and not shutil.which(raw_path):
                errors.append(f"本地软件路径不存在: {var_name}='{raw_path}'")
            elif is_input and (not p.is_file() or p.stat().st_size == 0):
                errors.append(f"本地输入文件缺失或为空 (0 bytes): {var_name}='{raw_path}'")

    return errors


def check_engineer_smoke_test(smoke_file: Path, scripts_dir: Path) -> tuple[str, str | None]:
    """核验本地 backend=local 工程师在实际本机环境完成的极小数据 smoke_test 记录（零审核 Token）。
    返回 (state, error_msg)，state 取值: pass / fail / stale / missing
    """
    if not smoke_file.is_file():
        return (
            "missing",
            "未检测到 state/smoke_test.md；请在 state/smoke_test/ 下按整洁结构（inputs/、outputs/、run_smoke.*）用极小数据在实际本地环境完成 smoke_test"
            "（核验路径、文件读写、表头/分隔符、ID 匹配与输出格式），保留该目录便于复测并写入 state/smoke_test.md（首行 STATUS: PASS 或 STATUS: FAIL）。",
        )
    status = read_first_status_line(smoke_file)
    if status == "STATUS: FAIL":
        detail = read_text_utf8(smoke_file, lossy=True).strip()
        return ("fail", f"工程师自测 smoke_test 未通过，请修复后重跑并更新 state/smoke_test.md：\n{detail}")
    if status != "STATUS: PASS":
        return (
            "fail",
            f"本地模式下 state/smoke_test.md 首行状态必须为 STATUS: PASS 或 STATUS: FAIL（当前: {status!r}）。",
        )
    s_files = list_clean_script_files(scripts_dir)
    if s_files:
        newest_script_ns = max(f.stat().st_mtime_ns for f in s_files)
        if smoke_file.stat().st_mtime_ns < newest_script_ns:
            return (
                "stale",
                "state/smoke_test.md 早于 scripts/ 中最新修改的脚本；请在最新代码上重跑极小数据 smoke_test 并刷新 state/smoke_test.md。",
            )
    return ("pass", None)


def zero_token_smoke_script_gate(smoke_dir: Path, target: dict[str, Any]) -> list[str]:
    """远端 lrw 执行 smoke_test 前的零额度静态检查，确保 state/smoke_test/run_smoke.sh 干净安全。"""
    smoke_sh = smoke_dir / "run_smoke.sh"
    if not smoke_sh.is_file():
        return [
            "BACKEND=lrw 下 smoke_test 必须在远端实际运行环境执行，请在 state/smoke_test/run_smoke.sh 中编写极小数据冒烟测试脚本"
            "（使用 ./scripts/...、./smoke_test/inputs/...、./smoke_test/outputs/... 与 servers/*.md 中的真实工具绝对路径；严禁放进 scripts/ 或正式 results/）。"
        ]
    errors: list[str] = []
    raw_bytes = smoke_sh.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        errors.append("state/smoke_test/run_smoke.sh 包含 UTF-8 BOM，请改为无 BOM UTF-8 + LF")
    try:
        content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return [f"state/smoke_test/run_smoke.sh 不是有效 UTF-8 文件 ({exc})"]

    header_30 = "\n".join(content.splitlines()[:30])
    if "set -euo pipefail" not in header_30:
        errors.append("state/smoke_test/run_smoke.sh 前 30 行内缺少 'set -euo pipefail'")

    if shutil.which("bash"):
        lf_bytes = content.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
        res = subprocess.run(["bash", "-n"], input=lf_bytes, capture_output=True, text=False)
        if res.returncode != 0:
            errors.append(f"state/smoke_test/run_smoke.sh 存在 Bash 语法错误:\n{decode_bytes_safe(res.stderr).strip()}")

    for pat, msg in [
        (r"\bconda\s+activate\b", "严禁使用 conda activate，请直接引用环境档案中的软件二进制绝对路径"),
        (r"\|\|\s*true\b", "检测到 '|| true' 强行吞报错"),
        (r"2>\s*/dev/null", "检测到 '2>/dev/null' 屏蔽错误流"),
        (r"^#(?:SBATCH|PBS)\b", "lrworkspace 统一接管调度资源，run_smoke.sh 内禁止写 #SBATCH / #PBS 头"),
        (r"\b(?:sbatch|qsub)\s+", "lrworkspace 禁止在 run_smoke.sh 内嵌套调用 sbatch / qsub"),
    ]:
        if re.search(pat, content, flags=re.M):
            errors.append(f"state/smoke_test/run_smoke.sh: {msg}")
    return errors


def build_remote_smoke_entry_sh() -> str:
    """生成远端极小数据 smoke_test 包装脚本（不触碰正式 results/，仅覆盖 smoke_test/outputs/）。"""
    return r"""#!/usr/bin/env bash
set -uo pipefail
TASK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$TASK_ROOT" || exit 76
mkdir -p "$TASK_ROOT/smoke_test/outputs"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *UTF-8*|*utf8*|*UTF8*) ;;
    *)
        if command -v locale >/dev/null 2>&1; then
            _utf8_loc="$(locale -a 2>/dev/null | grep -iE '^(C|en_US|zh_CN)\.(utf-?8)$' | head -n 1 || true)"
            if [ -n "$_utf8_loc" ]; then
                export LC_CTYPE="$_utf8_loc"
            fi
        fi
        ;;
esac

LC_ALL=C awk 'NR==1{sub(/^\357\273\277/,"")} {sub(/\r$/,""); print}' "$TASK_ROOT/smoke_test/run_smoke.sh" > "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"
bash -n "$TASK_ROOT/smoke_test/._run_smoke_lf.sh" || exit 78
bash "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"
rc=$?
exit "$rc"
"""


def _upload_smoke_tree(bridge: LrwMcpBridge, ws_id: str, rel_dir: str, smoke_dir: Path, max_file_bytes: int = 5 * 1024 * 1024) -> int:
    uploaded = 0
    for fp in sorted(smoke_dir.rglob("*")):
        if not fp.is_file():
            continue
        rel_parts = fp.relative_to(smoke_dir).parts
        if "outputs" in rel_parts or "__pycache__" in rel_parts:
            continue
        if fp.name.startswith(".") or fp.suffix in (".pyc", ".pyo"):
            continue
        if fp.stat().st_size > max_file_bytes:
            raise RuntimeError(
                f"smoke_test 文件过大 ({fp.stat().st_size} bytes > {max_file_bytes}): {fp}；"
                "smoke_test 只允许极小合成数据或极小切片。"
            )
        rel_in_smoke = fp.relative_to(smoke_dir).as_posix()
        bridge.call_tool(
            "workspace_write_file",
            {
                "workspace_id": ws_id,
                "relative_path": f"{rel_dir}/smoke_test/{rel_in_smoke}",
                "local_path": str(fp.resolve()),
                "transport": "auto",
                "timeout_sec": 120,
            },
        )
        uploaded += 1
    return uploaded


def _is_remote_ssh_unavailable_error(exc_text: str) -> bool:
    low = exc_text.lower()
    return any(
        k in low
        for k in (
            "no idle",
            "no available compute",
            "no compute node",
            "submit_only",
            "submit-only",
            "cannot run ssh",
            "busy",
            "unavailable for ssh",
            "use submit",
        )
    )


def run_remote_smoke_test(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    task_dir: Path,
    target: dict[str, Any],
    smoke_file: Path,
    *,
    poll_sec: int = 15,
    max_wait_sec: int = 1800,
) -> tuple[bool, str]:
    """将 scripts/ 与 state/smoke_test/ 上传至真实远端运行环境执行，结果回写 state/smoke_test.md。"""
    ws_id = str(ws_info["workspace_id"])
    ws_name = str(ws_info.get("name") or target.get("workspace") or ws_id)
    rel_dir = str(target["work_subdir"]).strip("/")
    scripts_dir = task_dir / "scripts"
    smoke_dir = task_dir / "state" / "smoke_test"
    node_mode = str(ws_info.get("node_execution_mode") or "")

    # 1. 上传 scripts/* 与 state/smoke_test/*（跳过 outputs/）
    for local_f in list_clean_script_files(scripts_dir):
        rel_in_scripts = local_f.relative_to(scripts_dir).as_posix()
        bridge.call_tool(
            "workspace_write_file",
            {
                "workspace_id": ws_id,
                "relative_path": f"{rel_dir}/scripts/{rel_in_scripts}",
                "local_path": str(local_f.resolve()),
                "transport": "auto",
                "timeout_sec": 300,
            },
        )
    uploaded_smoke = _upload_smoke_tree(bridge, ws_id, rel_dir, smoke_dir)
    bridge.call_tool(
        "workspace_write_file",
        {
            "workspace_id": ws_id,
            "relative_path": f"{rel_dir}/smoke_test/._smoke_entry.sh",
            "content": build_remote_smoke_entry_sh(),
            "transport": "auto",
            "timeout_sec": 120,
        },
    )

    remote_work_root = str(ws_info.get("remote_work_dir", "")).replace("\\", "/").rstrip("/")
    abs_remote_task_dir = f"{remote_work_root}/{rel_dir}" if remote_work_root else rel_dir
    safe_cmd = f"cd {shlex.quote(abs_remote_task_dir)} && bash {shlex.quote(abs_remote_task_dir + '/smoke_test/._smoke_entry.sh')}"

    base_batch = _filter_batch_options(target.get("batch"))
    raw_mem = str(base_batch.get("mem") or "8G").strip()
    m_mem = re.fullmatch(r"(\d+)\s*([GMK]?)B?", raw_mem, flags=re.I)
    if m_mem:
        num, unit = int(m_mem.group(1)), (m_mem.group(2) or "G").upper()
        if unit == "G" and num > 16:
            smoke_mem = "16G"
        elif unit == "M" and num > 16384:
            smoke_mem = "16G"
        else:
            smoke_mem = raw_mem
    else:
        smoke_mem = "8G"

    smoke_batch: dict[str, Any] = {
        "cpu": min(4, max(1, int(base_batch.get("cpu") or 1))),
        "mem": smoke_mem,
        "jobname": f"smoke_{re.sub(r'[^A-Za-z0-9_.-]+', '_', task_dir.name)[:24] or 'task'}",
    }
    for k in ("partition", "queue", "pbs_flavor"):
        if base_batch.get(k):
            smoke_batch[k] = base_batch[k]

    def _run_submit_fallback() -> tuple[int, str, str, str]:
        sub_args: dict[str, Any] = {
            "workspace_id": ws_id,
            "working_dir": rel_dir,
            "command": safe_cmd,
            "force": "cluster",
            "execution_path": "submit",
            "batch": smoke_batch,
            "timeout_sec": 300,
        }
        res = bridge.call_tool("workspace_run", sub_args)
        job_id = res.get("job_id") or (res.get("job") or {}).get("job_id")
        if not job_id:
            result_obj = res.get("result") or {}
            rc_inline = result_obj.get("exit_code")
            if rc_inline is not None:
                return int(rc_inline), str(result_obj.get("stdout") or ""), str(result_obj.get("stderr") or ""), "remote-inline"
            raise RuntimeError(f"远端 smoke_test 调度提交未返回 job_id: {json.dumps(res, ensure_ascii=False)}")
        rec = {
            "backend": "lrw",
            "handle_type": "scheduler_job",
            "workspace_id": ws_id,
            "job_id": str(job_id),
        }
        print(f"[远端 smoke_test] 已提交轻量队列验证作业 job_id={job_id} (cpu={smoke_batch['cpu']}, mem={smoke_batch['mem']})", flush=True)
        waited = 0
        unknowns = 0
        while True:
            snap = query_lrw_job_once(bridge, rec, tail_lines=40)
            if snap.get("done"):
                return int(snap.get("exit_code") if snap.get("exit_code") is not None else 1), str(snap.get("stdout_tail") or ""), str(snap.get("stderr_tail") or ""), f"job_id={job_id}"
            if snap.get("unknown"):
                unknowns += 1
                if unknowns >= 3:
                    raise RuntimeError(f"远端 smoke_test 作业 {job_id} 连续 3 次状态 unknown，请核查集群调度器后再试。")
            else:
                unknowns = 0
            if waited >= max_wait_sec:
                raise RuntimeError(f"远端 smoke_test 作业 {job_id} 等待超过 {max_wait_sec}s 仍未结束，请先检查队列状态。")
            time.sleep(poll_sec)
            waited += poll_sec

    print(f"[远端 smoke_test] workspace={ws_name} | rel={rel_dir}/smoke_test | uploaded={uploaded_smoke} files", flush=True)
    t0 = time.monotonic()
    rc: int
    out_txt = ""
    err_txt = ""
    exec_where = ""

    if target["lrw_route"] == "direct" or node_mode in ("direct_compute", "single_server"):
        res = bridge.call_tool(
            "workspace_run",
            {
                "workspace_id": ws_id,
                "working_dir": rel_dir,
                "command": safe_cmd,
                "force": "direct",
                "background": False,
                "timeout_sec": 300,
            },
        )
        result_obj = res.get("result") or {}
        if result_obj.get("exit_code") is None:
            raise RuntimeError(f"远端直连 smoke_test 未返回 exit_code: {json.dumps(res, ensure_ascii=False)}")
        rc = int(result_obj["exit_code"])
        out_txt = str(result_obj.get("stdout") or "")
        err_txt = str(result_obj.get("stderr") or "")
        exec_where = str(res.get("compute_node") or ws_info.get("remote_host") or "direct")
    elif node_mode == "submit_only":
        rc, out_txt, err_txt, exec_where = _run_submit_fallback()
    else:
        try:
            res = bridge.call_tool(
                "workspace_run",
                {
                    "workspace_id": ws_id,
                    "working_dir": rel_dir,
                    "command": safe_cmd,
                    "force": "cluster",
                    "execution_path": "ssh",
                    "background": False,
                    "timeout_sec": 300,
                },
            )
            result_obj = res.get("result") or {}
            if result_obj.get("exit_code") is not None:
                rc = int(result_obj["exit_code"])
                out_txt = str(result_obj.get("stdout") or "")
                err_txt = str(result_obj.get("stderr") or "")
                exec_where = str(res.get("compute_node") or "compute-ssh")
            elif res.get("task_id"):
                rec = {"backend": "lrw", "handle_type": "ssh_task", "workspace_id": ws_id, "task_id": str(res["task_id"])}
                waited = 0
                while True:
                    snap = query_lrw_job_once(bridge, rec, tail_lines=40)
                    if snap.get("done"):
                        rc = int(snap.get("exit_code") if snap.get("exit_code") is not None else 1)
                        out_txt = str(snap.get("stdout_tail") or "")
                        err_txt = str(snap.get("stderr_tail") or "")
                        exec_where = str(snap.get("hostname") or res.get("compute_node") or f"task_id={res['task_id']}")
                        break
                    if waited >= max_wait_sec:
                        raise RuntimeError(f"远端 smoke_test task_id={res['task_id']} 等待超过 {max_wait_sec}s 仍未结束。")
                    time.sleep(poll_sec)
                    waited += poll_sec
            elif res.get("job_id"):
                rec = {"backend": "lrw", "handle_type": "scheduler_job", "workspace_id": ws_id, "job_id": str(res["job_id"])}
                waited = 0
                while True:
                    snap = query_lrw_job_once(bridge, rec, tail_lines=40)
                    if snap.get("done"):
                        rc = int(snap.get("exit_code") if snap.get("exit_code") is not None else 1)
                        out_txt = str(snap.get("stdout_tail") or "")
                        err_txt = str(snap.get("stderr_tail") or "")
                        exec_where = f"job_id={res['job_id']}"
                        break
                    if waited >= max_wait_sec:
                        raise RuntimeError(f"远端 smoke_test job_id={res['job_id']} 等待超过 {max_wait_sec}s 仍未结束。")
                    time.sleep(poll_sec)
                    waited += poll_sec
            else:
                raise RuntimeError(f"远端 smoke_test 返回了未识别结构: {json.dumps(res, ensure_ascii=False)}")
        except Exception as exc:
            if not _is_remote_ssh_unavailable_error(str(exc)):
                raise
            print(f"[远端 smoke_test] 计算节点 SSH 暂不可用，回退提交轻量队列验证作业 ({exc})", flush=True)
            rc, out_txt, err_txt, exec_where = _run_submit_fallback()

    elapsed = time.monotonic() - t0
    status_line = "STATUS: PASS" if rc == 0 else "STATUS: FAIL"
    out_tail = denoise_log_text(out_txt, max_lines=15).strip()
    err_tail = denoise_log_text(err_txt, max_lines=15).strip()
    lines = [
        status_line,
        f"- 执行环境: lrw/{ws_name} ({exec_where}) | 远端目录: {rel_dir}/smoke_test",
        f"- ExitCode: {rc} | 耗时: {elapsed:.1f}s | 执行时间: {now_iso()}",
        "- 保留结构: 本地 state/smoke_test/ 与远端 smoke_test/（inputs/、outputs/、run_smoke.sh）均保留便于复测",
    ]
    if out_tail:
        lines.append("=== STDOUT (denoised tail) ===")
        lines.append(out_tail)
    if err_tail:
        lines.append("=== STDERR (denoised tail) ===")
        lines.append(err_tail)
    report_text = "\n".join(lines[:40]) + "\n"
    write_text_utf8_lf(smoke_file, report_text)
    print(f"[远端 smoke_test 完成] {status_line} | where={exec_where} | rc={rc} | time={elapsed:.1f}s", flush=True)
    return rc == 0, report_text


def collect_local_probe(work_dir: Path, probe_out: Path) -> None:
    """纯 Python 本地结果体检探针（跨 Windows / Linux / macOS，不依赖 GNU find/wc/gzip 命令）"""
    lines: list[str] = ["=== 1. 目录文件清单与大小 ==="]
    all_files: list[Path] = []
    if work_dir.is_dir():
        for p in sorted(work_dir.rglob("*")):
            rel = p.relative_to(work_dir)
            if len(rel.parts) > 4 or any(part.startswith(".") for part in rel.parts):
                continue
            if p.is_file():
                all_files.append(p)
                sz = p.stat().st_size
                lines.append(f"{sz:>12} bytes | {rel.as_posix()}")

    lines.append("\n=== 2. 压缩文件完整性校验 (.gz) ===")
    gz_files = [p for p in all_files if p.suffix == ".gz"]
    if not gz_files:
        lines.append("(无 .gz 文件)")
    for gz in gz_files:
        rel = gz.relative_to(work_dir).as_posix()
        if gz.stat().st_size == 0:
            lines.append(f"[CORRUPTED:0_BYTES] {rel}")
            continue
        try:
            with gzip.open(gz, "rb") as fh:
                while fh.read(1024 * 1024):
                    pass
            lines.append(f"[OK] {rel}")
        except Exception as exc:
            lines.append(f"[CORRUPTED] {rel} ({exc})")

    lines.append("\n=== 3. 结果表行数分布与抽样 (.tsv/.csv/.txt/.bed/.vcf/.gff/.gtf) ===")
    tabular_exts = {".tsv", ".csv", ".txt", ".bed", ".vcf", ".gff", ".gff3", ".gtf"}
    by_ext: dict[str, list[tuple[int, Path]]] = collections.defaultdict(list)
    for f in all_files:
        if f.suffix.lower() in tabular_exts and "logs" not in f.relative_to(work_dir).parts:
            with f.open("rb") as fh:
                lcount = sum(buf.count(b"\n") for buf in iter(lambda: fh.read(1024 * 1024), b""))
            by_ext[f.suffix.lower()].append((lcount, f))

    for ext, items in sorted(by_ext.items()):
        items.sort(key=lambda x: x[0])
        counts = [c for c, _ in items]
        empty_cnt = sum(1 for _, p in items if p.stat().st_size == 0)
        lines.append(
            f"[后缀分组 {ext}] 文件总数={len(items)} | 0字节空文件={empty_cnt} | "
            f"行数 min={counts[0]}, median={int(statistics.median(counts))}, max={counts[-1]}"
        )
        # 多样本折叠：仅抽样最小、中位、最大最多 3 个代表文件
        sample_indices = sorted({0, len(items) // 2, len(items) - 1})
        for idx in sample_indices:
            cnt, fp = items[idx]
            rel = fp.relative_to(work_dir).as_posix()
            raw_lines = read_text_utf8(fp, lossy=True).splitlines()
            head3 = [ln[:240] for ln in raw_lines[:3]]
            tail2 = [ln[:240] for ln in raw_lines[-2:]] if len(raw_lines) > 3 else []
            lines.append(f"--- SAMPLE FILE: {rel} (lines={cnt}, bytes={fp.stat().st_size}) ---")
            lines.append("[HEAD 3]:\n" + "\n".join(head3))
            if tail2:
                lines.append("[TAIL 2]:\n" + "\n".join(tail2))

    write_text_utf8_lf(probe_out, "\n".join(lines) + "\n")


def build_remote_daemon_entry_sh(per_file_sha256: dict[str, str], entry_sh_text: str) -> str:
    """
    构建上传到远端 <work_subdir>/._daemon_entry.sh 的零依赖包装器（无 /dev/fd 进程替换依赖，兼容受限 HPC 节点与容器）：
    1. 远端计算节点二次核验 scripts/* 的 SHA256；
    2. 在实际计算节点核验前 25 行声明的 _BIN 可执行路径与输入非空路径；
    3. 归一化 CRLF 后运行 bash scripts/run.sh；
    4. 若退出码为 0，当场在同一计算节点生成多样本折叠体检摘要 logs/probe_summary.txt，
       供本机直接通过 workspace_read_file 拉回（避免在 submit_only 登录节点跑 find/gzip 违规或额外排队）。
    """
    sha_checks: list[str] = []
    for rel, digest in sorted(per_file_sha256.items()):
        q_rel = shlex.quote(f"scripts/{rel}")
        sha_checks.append("\n".join([
            f'actual_sha=$(sha256sum "$TASK_ROOT/"{q_rel} | cut -d" " -f1)',
            f'if [ "$actual_sha" != "{digest}" ]; then',
            f'    echo "SECURITY_ABORT: 远端 scripts/{rel} SHA256 ($actual_sha) 与本地签发锁 ({digest}) 不一致" >&2',
            '    exit 77',
            'fi',
        ]))
    sha_block = "\n".join(sha_checks) if sha_checks else ":"

    top_25 = "\n".join(entry_sh_text.splitlines()[:25])
    path_checks: list[str] = []
    for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*[\"'](/[^\"'$\n]+)[\"']", top_25, re.M):
        var_name, abs_path = m.group(1), m.group(2)
        q = shlex.quote(abs_path)
        if var_name.endswith(("_BIN", "_EXEC")):
            path_checks.append(f"[ -x {q} ] || {{ echo 'PRECHECK_MISSING_EXEC:{var_name}={abs_path}' >&2; exit 78; }}")
        elif var_name.endswith(("_IN", "_REF", "_FA", "_FASTA", "_GFF", "_GTF", "_BAM", "_VCF", "_FQ")):
            path_checks.append(f"[ -s {q} ] || {{ echo 'PRECHECK_MISSING_INPUT:{var_name}={abs_path}' >&2; exit 78; }}")

    checks_block = "\n".join(path_checks) if path_checks else ":"
    tpl = r"""#!/usr/bin/env bash
set -uo pipefail
TASK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$TASK_ROOT" || exit 76
mkdir -p "$TASK_ROOT/logs" "$TASK_ROOT/results"

# 0. 跨平台字符编码保护：仅在目标节点已安装对应 locale 时启用 UTF-8，避免 LC_ALL=C 下 cut/sort/python 中文异常
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *UTF-8*|*utf8*|*UTF8*) ;;
    *)
        if command -v locale >/dev/null 2>&1; then
            _utf8_loc="$(locale -a 2>/dev/null | grep -iE '^(C|en_US|zh_CN)\.(utf-?8)$' | head -n 1 || true)"
            if [ -n "$_utf8_loc" ]; then
                export LC_CTYPE="$_utf8_loc"
            fi
        fi
        ;;
esac

# 1. 远端 SHA256 完整性二次锁校验
if command -v sha256sum >/dev/null 2>&1; then
__SHA_BLOCK__
fi

# 2. 计算节点实地语法与路径预检（LC_ALL=C 字节级剥离 Windows 可能残留的 UTF-8 BOM 与 CR）
LC_ALL=C awk 'NR==1{sub(/^\357\273\277/,"")} {sub(/\r$/,""); print}' "$TASK_ROOT/scripts/run.sh" > "$TASK_ROOT/logs/._run_lf.sh"
bash -n "$TASK_ROOT/logs/._run_lf.sh" || exit 78
__CHECKS_BLOCK__

# 3. 同步重定向执行主脚本（零 /dev/fd 进程替换依赖，避免 HPC 容器或受限节点报错与 tee 竞态）
bash "$TASK_ROOT/logs/._run_lf.sh" >"$TASK_ROOT/logs/run.out" 2>"$TASK_ROOT/logs/run.err"
run_rc=$?
printf '%s\n' "$run_rc" > "$TASK_ROOT/logs/exit_code.txt"
if [ -s "$TASK_ROOT/logs/run.out" ]; then tail -n 120 "$TASK_ROOT/logs/run.out"; fi
if [ -s "$TASK_ROOT/logs/run.err" ]; then tail -n 120 "$TASK_ROOT/logs/run.err" >&2; fi

# 4. 零退出码时原地生成折叠体检探针摘要
if [ "$run_rc" -eq 0 ]; then
{
    echo "=== 1. 目录文件清单与大小 ==="
    find "$TASK_ROOT" -maxdepth 3 -not -path '*/.*' -not -path "$TASK_ROOT/logs*" -exec ls -lh {} + 2>/dev/null | head -n 120

    echo ""
    echo "=== 2. 压缩文件完整性校验 (.gz) ==="
    gz_file_list="$TASK_ROOT/logs/._gz_list.tmp"
    find "$TASK_ROOT" -maxdepth 3 -type f -name "*.gz" -not -path '*/.*' 2>/dev/null | sort > "$gz_file_list"
    if [ ! -s "$gz_file_list" ]; then
        echo "(无 .gz 文件)"
    else
        while IFS= read -r gz; do
            [ -z "$gz" ] && continue
            if [ ! -s "$gz" ]; then
                echo "[CORRUPTED:0_BYTES] $gz"
            elif gzip -t "$gz" 2>/dev/null; then
                echo "[OK] $gz"
            else
                echo "[CORRUPTED] $gz"
            fi
        done < "$gz_file_list"
    fi
    rm -f "$gz_file_list"

    echo ""
    echo "=== 3. 结果表行数分布与离群抽样 ==="
    for ext in tsv csv txt bed vcf gff gff3 gtf; do
        flist="$TASK_ROOT/logs/._files_${ext}.tmp"
        find "$TASK_ROOT" -maxdepth 3 -type f -name "*.$ext" -not -path '*/.*' -not -path "$TASK_ROOT/logs*" -not -path "$TASK_ROOT/scripts*" 2>/dev/null | sort > "$flist"
        total=$(wc -l < "$flist" | tr -d ' ')
        if [ "${total:-0}" -eq 0 ]; then
            rm -f "$flist"
            continue
        fi
        empty_cnt=0
        tmp_counts="$TASK_ROOT/logs/._counts_${ext}.tmp"
        : > "$tmp_counts"
        while IFS= read -r f; do
            [ -z "$f" ] && continue
            [ ! -s "$f" ] && empty_cnt=$((empty_cnt + 1))
            lc=$(wc -l < "$f" 2>/dev/null | tr -d ' ')
            printf '%s\t%s\n' "${lc:-0}" "$f" >> "$tmp_counts"
        done < "$flist"
        sort -n -k1,1 "$tmp_counts" > "${tmp_counts}.sorted"
        min_line=$(head -n 1 "${tmp_counts}.sorted")
        max_line=$(tail -n 1 "${tmp_counts}.sorted")
        mid_idx=$(( (total + 1) / 2 ))
        mid_line=$(sed -n "${mid_idx}p" "${tmp_counts}.sorted")
        echo "[后缀分组 .$ext] 文件总数=$total | 0字节空文件=$empty_cnt | min=$(printf '%s' "$min_line" | cut -f1) | median=$(printf '%s' "$mid_line" | cut -f1) | max=$(printf '%s' "$max_line" | cut -f1)"
        seen_samples="|"
        for picked in "$min_line" "$mid_line" "$max_line"; do
            pf=$(printf '%s' "$picked" | cut -f2-)
            plc=$(printf '%s' "$picked" | cut -f1)
            case "$seen_samples" in
                *"|$pf|"*) continue ;;
            esac
            seen_samples="${seen_samples}${pf}|"
            echo "--- SAMPLE FILE: $pf (lines=$plc) ---"
            echo "[HEAD 3]:"
            head -n 3 "$pf" | cut -c 1-240
            echo "[TAIL 2]:"
            tail -n 2 "$pf" | cut -c 1-240
        done
        rm -f "$flist" "$tmp_counts" "${tmp_counts}.sorted"
    done
} > "$TASK_ROOT/logs/probe_summary.txt" 2>&1
fi

exit "$run_rc"
"""
    return tpl.replace("__SHA_BLOCK__", sha_block).replace("__CHECKS_BLOCK__", checks_block)


def zero_token_physical_probe_gate(probe_text: str) -> list[str]:
    """唤醒结果审核员之前的零额度物理断言闸门"""
    issues: list[str] = []
    for ln in probe_text.splitlines():
        if "[CORRUPTED" in ln:
            issues.append(f"压缩文件损坏或为空: {ln.strip()}")
        m = re.search(r"\[后缀分组\s+(\.\w+)\].*0字节空文件=(\d+)", ln)
        if m and int(m.group(2)) > 0:
            issues.append(f"结果组 {m.group(1)} 中存在 {m.group(2)} 个 0 字节空文件")
    return issues


# =====================================================================================
# 4. AGY 异构角色调用层（stdin 管道免除 Windows 命令行长度限制 + 自动单轮直喂落盘）
# =====================================================================================


def read_first_status_line(md_file: Path) -> str:
    if not md_file.is_file():
        return ""
    for ln in md_file.read_text(encoding="utf-8-sig").splitlines():
        s = ln.strip().strip("`*")
        if s.startswith(("STATUS:", "NEED_HUMAN:", "NEED_DEBATE:", "NEED_ENV_PROBE")):
            return s
    return ""


def pack_files_for_single_turn_review(spec_file: Path, scripts_dir: Path) -> str:
    chunks = [f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}"]
    for f in list_clean_script_files(scripts_dir):
        rel = f.relative_to(scripts_dir).as_posix()
        numbered = "\n".join(
            f"{idx:03d}: {line}" for idx, line in enumerate(f.read_text(encoding="utf-8-sig").splitlines(), 1)
        )
        chunks.append(f"=== scripts/{rel} ===\n{numbered}")
    return "\n\n".join(chunks)


def extract_fenced_files_fallback(stdout_text: str, task_dir: Path) -> int:
    """当工程师在纯 --print 管道模式下输出 `=== FILE: scripts/xxx ===` 时的自动提取兜底"""
    pattern = re.compile(
        r"===\s*FILE:\s*(scripts/[A-Za-z0-9_./-]+)\s*===\s*\n(?:```[A-Za-z0-9_-]*\n)?(.*?)(?:\n```)?(?=\n===\s*FILE:|\Z)",
        re.S,
    )
    written = 0
    for m in pattern.finditer(stdout_text):
        rel_path = m.group(1).strip()
        body = m.group(2)
        out_p = (task_dir / rel_path).resolve()
        if (task_dir / "scripts").resolve() in out_p.parents:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            write_text_utf8_lf(out_p, body.rstrip() + "\n")
            written += 1
    return written


def _run_agy_stream_json_live(
    *,
    cmd: list[str],
    stdin_bytes: bytes,
    cwd: Path,
    role: str,
) -> tuple[int, str, str, dict[str, Any] | None]:
    """实时流式运行 `agy --input-format stream-json --output-format stream-json`，零额外 token/磁盘开销"""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=utf8_child_env(),
        bufsize=0,
    )
    stderr_lines: collections.deque[str] = collections.deque(maxlen=80)
    raw_fallback: collections.deque[str] = collections.deque(maxlen=40)

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for b_ln in proc.stderr:
            stderr_lines.append(decode_bytes_safe(b_ln).rstrip("\r\n"))

    def _feed_stdin() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_bytes)
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_in = threading.Thread(target=_feed_stdin, daemon=True)
    t_err.start()
    t_in.start()

    deltas: list[str] = []
    final_result: dict[str, Any] | None = None
    active_section: str | None = None  # None | "thinking" | "response"
    seen_steps: set[tuple[Any, str]] = set()
    need_nl = False

    def _close_section() -> None:
        nonlocal active_section, need_nl
        if need_nl:
            print("", flush=True)
            need_nl = False
        active_section = None

    def _emit_chunk(kind: str, text: str) -> None:
        nonlocal active_section, need_nl
        if not text:
            return
        if active_section != kind:
            _close_section()
            label = "思考" if kind == "thinking" else "输出"
            print(f"[{role} {label}] ", end="", flush=True)
            active_section = kind
        print(text, end="", flush=True)
        need_nl = not text.endswith("\n")

    assert proc.stdout is not None
    for b_line in proc.stdout:
        line = decode_bytes_safe(b_line).strip()
        if not line:
            continue
        if not line.startswith("{"):
            raw_fallback.append(line)
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            raw_fallback.append(line)
            continue

        ev = obj.get("event")
        if ev == "step_update":
            su = obj.get("step_update") or {}
            step_type = str(su.get("step_type") or "")
            state = str(su.get("state") or "")
            step_idx = su.get("step_index")
            think_txt = su.get("thinking_delta") or su.get("thought_delta")
            if isinstance(think_txt, str) and think_txt:
                _emit_chunk("thinking", think_txt)
            elif ("think" in step_type or "thought" in step_type) and isinstance(su.get("text_delta"), str):
                _emit_chunk("thinking", su["text_delta"])
            elif step_type == "agent_response" and isinstance(su.get("text_delta"), str):
                deltas.append(su["text_delta"])
                _emit_chunk("response", su["text_delta"])
            elif step_type and step_type not in ("user_input", "agent_response"):
                key = (step_idx, state)
                if key not in seen_steps:
                    seen_steps.add(key)
                    _close_section()
                    tool_name = su.get("tool_name") or su.get("name") or ""
                    extra = f" {tool_name}" if tool_name else ""
                    print(f"[{role} 步骤] {step_type}{extra} ({state})", flush=True)
        elif ev == "result" and isinstance(obj.get("result"), dict):
            final_result = obj["result"]

    _close_section()
    rc = proc.wait()
    t_in.join(timeout=2)
    t_err.join(timeout=2)

    if final_result is not None and isinstance(final_result.get("response"), str):
        parsed_text = final_result["response"]
    elif deltas:
        parsed_text = "".join(deltas)
    else:
        parsed_text = "\n".join(raw_fallback)

    return rc, parsed_text, "\n".join(stderr_lines), final_result


def run_agy_agent(
    *,
    role: str,
    model: str,
    thinking: str,
    system_prompt_file: Path,
    instruction: str,
    task_dir: Path,
    agy_bin: str = "agy",
    agy_mode: str = "stdin",
    expected_output_file: Path | None = None,
    session_key: str | None = None,
    watch: dict[str, Any] | None = None,
    delta_instruction: str | None = None,
) -> str:
    """
    调用本地 AGY CLI（完全不挂载远程 MCP）：
    - 默认 `agy_mode=stdin` 使用 `--input-format stream-json --output-format stream-json` 经 UTF-8 NDJSON 管道传参；
    - 当传入 `session_key` 与 `watch` 时，记录并复用同一 `conversation_id`（`--conversation <id>`），
      续聊仅发 `delta_instruction`（不重贴 sys_prompt 与全文）；若旧会话失效/被清理/报错，自动回退新会话并发送完整上下文；
    - 未传 `session_key`（如 code_reviewer、result_auditor）时保持无历史独立新会话，防锚定与上下文雪球。
    """
    sys_prompt = strip_yaml_frontmatter(read_text_utf8(system_prompt_file))
    full_prompt = (
        f"{sys_prompt}\n\n"
        f"==================== 任务上下文 ====================\n"
        f"本地任务根目录: {task_dir.resolve()}\n"
        f"{instruction}\n"
    )

    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    pre_mtime = expected_output_file.stat().st_mtime_ns if (expected_output_file and expected_output_file.is_file()) else None
    resolved_model, resolved_effort = resolve_agy_model_and_effort(model, thinking)
    thinking_norm = _normalize_thinking_tier(thinking)
    template = os.environ.get("AGY_CMD_TEMPLATE")

    saved_cid = get_saved_conversation_id(watch, session_key, resolved_model) if (not template and delta_instruction) else None
    attempt_specs: list[tuple[str | None, str]] = []
    if saved_cid and delta_instruction:
        attempt_specs.append((saved_cid, f"本地任务根目录: {task_dir.resolve()}\n{delta_instruction}\n"))
    attempt_specs.append((None, full_prompt))

    stdout_clean = ""
    last_err: RuntimeError | None = None

    for idx_try, (resume_cid, prompt_to_send) in enumerate(attempt_specs):
        write_text_utf8_lf(state_dir / f"last_prompt_{role}.txt", prompt_to_send)
        use_stream_json = False
        stdin_bytes: bytes | None = None

        if template:
            cmd = [
                part.format(
                    model=resolved_model,
                    thinking=thinking_norm,
                    effort=resolved_effort or thinking_norm,
                    role=role,
                )
                for part in split_cli_command(template)
            ]
            if agy_mode == "stdin" or (IS_WINDOWS and len(prompt_to_send) > 7000):
                stdin_bytes = prompt_to_send.replace("\r\n", "\n").encode("utf-8")
            else:
                cmd.append(prompt_to_send)
            mode_label = "template-stdin" if stdin_bytes is not None else "template-arg"
        else:
            base_parts = split_cli_command(agy_bin)
            exe = shutil.which(base_parts[0]) or base_parts[0]
            use_stream_json = agy_mode == "stdin" or (IS_WINDOWS and len(prompt_to_send) > 7000)
            if use_stream_json:
                cmd = [
                    exe,
                    *base_parts[1:],
                    "--input-format",
                    "stream-json",
                    "--output-format",
                    "stream-json",
                    "--model",
                    resolved_model,
                    "--disable-slash-commands",
                ]
                if resume_cid:
                    cmd.extend(["--conversation", resume_cid])
                if resolved_effort:
                    cmd.extend(["--effort", resolved_effort])
                payload = {"event": "user", "message": {"content": prompt_to_send.replace("\r\n", "\n")}}
                stdin_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                mode_label = "stream-json-resume" if resume_cid else "stream-json"
            else:
                cmd = [
                    exe,
                    *base_parts[1:],
                    "--model",
                    resolved_model,
                    "--disable-slash-commands",
                ]
                if resume_cid:
                    cmd.extend(["--conversation", resume_cid])
                if resolved_effort:
                    cmd.extend(["--effort", resolved_effort])
                cmd.append(f"--print={prompt_to_send}")
                mode_label = "arg-resume" if resume_cid else "arg"

        effort_label = f", effort={resolved_effort}" if resolved_effort else ""
        conv_label = f", conv={resume_cid[:8]}..." if resume_cid else ""
        print(
            f"[Agent 唤醒] role={role} | model={resolved_model} (tier={thinking_norm}{effort_label}{conv_label}) | mode={mode_label}",
            flush=True,
        )
        t0 = time.monotonic()

        if use_stream_json:
            assert stdin_bytes is not None
            rc, parsed_text, raw_stderr, final_result = _run_agy_stream_json_live(
                cmd=cmd,
                stdin_bytes=stdin_bytes,
                cwd=task_dir,
                role=role,
            )
            if rc != 0 and resolved_effort in ("xhigh", "exhigh") and not template:
                alt_effort = "exhigh" if resolved_effort == "xhigh" else "high"
                alt_cmd = [alt_effort if part == resolved_effort else part for part in cmd]
                rc, parsed_text, raw_stderr, final_result = _run_agy_stream_json_live(
                    cmd=alt_cmd,
                    stdin_bytes=stdin_bytes,
                    cwd=task_dir,
                    role=role,
                )
            usage = (final_result or {}).get("usage") or {}
            dur = (final_result or {}).get("duration_seconds")
            dur_s = f"{dur:.1f}s" if isinstance(dur, (int, float)) else f"{time.monotonic() - t0:.1f}s"
            tok_parts = [
                f"{lbl}:{usage[k]}"
                for k, lbl in (("input_tokens", "in"), ("output_tokens", "out"), ("thinking_tokens", "think"), ("cache_read_tokens", "cache"))
                if k in usage
            ]
            status_s = (final_result or {}).get("status") or ("SUCCESS" if rc == 0 else f"EXIT_{rc}")
            print(
                f"[Agent 完成] role={role} | model={resolved_model} | status={status_s} | time={dur_s} | "
                f"tokens=({' '.join(tok_parts) if tok_parts else 'n/a'})",
                flush=True,
            )
            if rc != 0 or (final_result is not None and final_result.get("status") not in (None, "SUCCESS")):
                err_detail = (final_result or {}).get("error") or raw_stderr.strip() or parsed_text[:800]
                last_err = RuntimeError(
                    f"AGY 调用失败 (role={role}, model={resolved_model}, exit={rc}):\n"
                    f"ERROR: {err_detail}\nSTDERR: {raw_stderr.strip()[:600]}"
                )
                if resume_cid and idx_try + 1 < len(attempt_specs):
                    print(f"[会话回退] role={role} 旧会话 {resume_cid[:8]}... 不可用，自动新建会话并重发完整上下文", flush=True)
                    continue
                raise last_err
            stdout_clean = parsed_text.strip()
            new_cid = str((final_result or {}).get("conversation_id") or resume_cid or "").strip() or None
            if session_key and new_cid:
                record_conversation_id(task_dir, watch, session_key, new_cid, resolved_model)
            break
        else:
            res = subprocess.run(
                cmd,
                input=stdin_bytes,
                cwd=task_dir,
                env=utf8_child_env(),
                capture_output=True,
                text=False,
            )
            raw_stdout = decode_bytes_safe(res.stdout)
            raw_stderr = decode_bytes_safe(res.stderr)

            # 兼容个别 CLI 版本仅接受旧档位名（仅在显式携带 --effort 且报错时降级重试一次）
            if res.returncode != 0 and resolved_effort in ("xhigh", "exhigh") and not template:
                alt_effort = "exhigh" if resolved_effort == "xhigh" else "high"
                alt_cmd = [alt_effort if part == resolved_effort else part for part in cmd]
                res = subprocess.run(
                    alt_cmd,
                    input=stdin_bytes,
                    cwd=task_dir,
                    env=utf8_child_env(),
                    capture_output=True,
                    text=False,
                )
                raw_stdout = decode_bytes_safe(res.stdout)
                raw_stderr = decode_bytes_safe(res.stderr)

            if res.returncode != 0:
                last_err = RuntimeError(
                    f"AGY 调用失败 (role={role}, model={resolved_model}, exit={res.returncode}):\n"
                    f"STDERR: {raw_stderr.strip()}\nSTDOUT: {raw_stdout[:800]}"
                )
                if resume_cid and idx_try + 1 < len(attempt_specs):
                    print(f"[会话回退] role={role} 旧会话 {resume_cid[:8]}... 不可用，自动新建会话并重发完整上下文", flush=True)
                    continue
                raise last_err
            stdout_clean = raw_stdout.strip()
            if stdout_clean:
                print(f"[{role} 输出]\n{stdout_clean}", flush=True)
            print(
                f"[Agent 完成] role={role} | model={resolved_model} | status=SUCCESS | "
                f"time={time.monotonic() - t0:.1f}s | chars={len(stdout_clean)}",
                flush=True,
            )
            break

    if expected_output_file is not None:
        post_mtime = expected_output_file.stat().st_mtime_ns if expected_output_file.is_file() else None
        if (post_mtime is None or post_mtime == pre_mtime) and stdout_clean:
            expected_output_file.parent.mkdir(parents=True, exist_ok=True)
            write_text_utf8_lf(expected_output_file, stdout_clean + "\n")
            print(f"[已落盘] {expected_output_file}", flush=True)
    elif role in ("engineer", "visual_designer") and stdout_clean:
        # 若工程师/美工通过工具直接写了 scripts/ 则保留；若只输出了文本块则自动解包
        written_n = extract_fenced_files_fallback(stdout_clean, task_dir)
        if written_n:
            print(f"[已解包脚本] {written_n} 个文件 -> {task_dir / 'scripts'}", flush=True)

    return stdout_clean


# =====================================================================================
# 5. 执行后端：本地独立后台进程组 & 远程 lrworkspace-mcp
# =====================================================================================


def launch_local_job(task_dir: Path, target: dict[str, Any]) -> dict[str, Any]:
    scripts_dir = task_dir / "scripts"
    found = find_local_entry_script(scripts_dir)
    if not found:
        raise RuntimeError("未找到本地入口脚本 (run.py / run.ps1 / run.sh)")
    entry_kind, entry_path = found

    work_dir = (task_dir / target["work_subdir"]).resolve()
    logs_dir = work_dir / "logs"
    results_dir = work_dir / "results"
    logs_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    exit_file = logs_dir / "exit_code.txt"
    if exit_file.exists():
        exit_file.unlink()
    out_log = logs_dir / "run.out"
    err_log = logs_dir / "run.err"

    # 使用小型本地 Python 包装器确保无论子进程正常退出还是异常崩溃都能原子写入 exit_code.txt
    runner_py = logs_dir / "_local_runner.py"
    if entry_kind == "python":
        inner_cmd = [sys.executable, str(entry_path.resolve())]
    elif entry_kind == "powershell":
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        inner_cmd = [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(entry_path.resolve())]
    else:
        bash_bin = shutil.which("bash")
        if not bash_bin:
            raise RuntimeError("本地未找到 bash，无法执行 scripts/run.sh")
        inner_cmd = [bash_bin, str(entry_path.resolve())]

    runner_code = (
        "import os, subprocess, sys, pathlib\n"
        f"cmd = {inner_cmd!r}\n"
        f"cwd = {str(work_dir)!r}\n"
        f"out_p = pathlib.Path({str(out_log)!r})\n"
        f"err_p = pathlib.Path({str(err_log)!r})\n"
        f"rc_p = pathlib.Path({str(exit_file)!r})\n"
        "env = dict(os.environ)\n"
        "env['PYTHONUTF8'] = '1'\n"
        "env['PYTHONIOENCODING'] = 'utf-8'\n"
        "with out_p.open('wb') as fo, err_p.open('wb') as fe:\n"
        "    rc = subprocess.call(cmd, cwd=cwd, env=env, stdout=fo, stderr=fe)\n"
        "tmp = rc_p.with_suffix('.tmp')\n"
        "with tmp.open('w', encoding='utf-8', newline='\\n') as fh:\n"
        "    fh.write(str(rc))\n"
        "tmp.replace(rc_p)\n"
        "sys.exit(rc)\n"
    )
    write_text_utf8_lf(runner_py, runner_code)

    popen_kwargs: dict[str, Any] = {
        "cwd": str(work_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        popen_kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen([sys.executable, str(runner_py)], **popen_kwargs)
    return {
        "backend": "local",
        "handle_type": "local_pid",
        "pid": proc.pid,
        "entry_script": entry_path.name,
        "work_dir": str(work_dir),
        "stdout_path": str(out_log),
        "stderr_path": str(err_log),
        "exit_code_path": str(exit_file),
        "launched_at": now_iso(),
    }


def query_local_job_once(receipt: dict[str, Any], tail_lines: int = 40) -> dict[str, Any]:
    exit_file = Path(receipt["exit_code_path"])
    out_p = Path(receipt["stdout_path"])
    err_p = Path(receipt["stderr_path"])
    pid = int(receipt["pid"])

    out_txt = read_text_utf8(out_p, lossy=True) if out_p.is_file() else ""
    err_txt = read_text_utf8(err_p, lossy=True) if err_p.is_file() else ""

    if exit_file.is_file():
        raw = exit_file.read_text(encoding="utf-8-sig").strip()
        rc = int(raw) if raw.lstrip("-").isdigit() else 1
        return {
            "done": True,
            "status": "succeeded" if rc == 0 else "failed",
            "exit_code": rc,
            "stdout_tail": denoise_log_text(out_txt, max_lines=tail_lines),
            "stderr_tail": denoise_log_text(err_txt, max_lines=tail_lines),
        }

    alive = is_local_pid_alive(pid)
    if alive:
        return {
            "done": False,
            "status": "running",
            "exit_code": None,
            "stdout_tail": denoise_log_text(out_txt, max_lines=tail_lines),
            "stderr_tail": denoise_log_text(err_txt, max_lines=tail_lines),
        }
    return {
        "done": True,
        "status": "failed_unexpected_exit",
        "exit_code": 1,
        "stdout_tail": denoise_log_text(out_txt, max_lines=tail_lines),
        "stderr_tail": denoise_log_text(err_txt or "本地后台进程已消失且未留下 exit_code.txt", max_lines=tail_lines),
    }


def launch_lrw_job(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    task_dir: Path,
    target: dict[str, Any],
    per_file_sha256: dict[str, str],
) -> dict[str, Any]:
    ws_id = str(ws_info["workspace_id"])
    rel_dir = target["work_subdir"].strip("/")
    scripts_dir = task_dir / "scripts"

    # 1. 逐文件原子上传 scripts/*
    for local_f in list_clean_script_files(scripts_dir):
        rel_in_scripts = local_f.relative_to(scripts_dir).as_posix()
        bridge.call_tool(
            "workspace_write_file",
            {
                "workspace_id": ws_id,
                "relative_path": f"{rel_dir}/scripts/{rel_in_scripts}",
                "local_path": str(local_f.resolve()),
                "transport": "auto",
                "timeout_sec": 300,
            },
        )

    # 2. 生成并上传带远端 SHA256 复核 + 实地路径预检 + 完成自动探针的包装入口 ._daemon_entry.sh
    run_sh_text = (scripts_dir / "run.sh").read_text(encoding="utf-8-sig")
    wrapper_sh = build_remote_daemon_entry_sh(per_file_sha256, run_sh_text)
    bridge.call_tool(
        "workspace_write_file",
        {
            "workspace_id": ws_id,
            "relative_path": f"{rel_dir}/._daemon_entry.sh",
            "content": wrapper_sh,
            "transport": "auto",
            "timeout_sec": 120,
        },
    )

    # 3. 依据显式 --lrw-route 与 batch 资源构建 workspace_run 参数
    route = target["lrw_route"]
    batch = _filter_batch_options(target.get("batch"))
    remote_work_root = str(ws_info.get("remote_work_dir", "")).replace("\\", "/").rstrip("/")
    abs_remote_task_dir = f"{remote_work_root}/{rel_dir}" if remote_work_root else rel_dir
    # 显式 cd 到绝对任务目录，彻底免疫远程 /bin/bash -lc 登录脚本跳回 $HOME 或 PBS 默认从 $HOME 启动的问题
    safe_cmd = f"cd {shlex.quote(abs_remote_task_dir)} && bash {shlex.quote(abs_remote_task_dir + '/._daemon_entry.sh')}"
    run_args: dict[str, Any] = {
        "workspace_id": ws_id,
        "working_dir": rel_dir,
        "command": safe_cmd,
        "timeout_sec": 300,
    }
    if route == "direct":
        run_args["force"] = "direct"
        run_args["background"] = True
    else:
        run_args["force"] = "cluster"
        if batch:
            run_args["batch"] = batch
            if route == "ssh":
                raise RuntimeError("配置冲突: --lrw-route ssh 不能与调度器 batch 资源 (--cpu/--mem 等) 同时使用。")
        elif route == "submit":
            run_args["execution_path"] = "submit"
        elif route == "ssh":
            run_args["execution_path"] = "ssh"
            run_args["background"] = True
        if target.get("compute_node"):
            run_args["compute_node"] = str(target["compute_node"])

    res = bridge.call_tool("workspace_run", run_args)
    job_id = res.get("job_id") or (res.get("job") or {}).get("job_id")
    task_id = res.get("task_id")

    if job_id:
        return {
            "backend": "lrw",
            "handle_type": "scheduler_job",
            "workspace_id": ws_id,
            "workspace_name": ws_info.get("name"),
            "remote_host": ws_info.get("remote_host"),
            "rel_work_dir": rel_dir,
            "job_id": str(job_id),
            "execution_path": "submit",
            "batch": res.get("batch"),
            "launched_at": now_iso(),
        }
    if task_id:
        if res.get("status") == "unknown":
            raise RuntimeError(
                f"远端后台任务启动状态为 unknown (task_id={task_id})，为防止重复运行已停止自动重提。"
                f"请用 `python daemon_runner.py status {task_dir}` 检查: {res.get('start_error', '')}"
            )
        return {
            "backend": "lrw",
            "handle_type": "ssh_task",
            "workspace_id": ws_id,
            "workspace_name": ws_info.get("name"),
            "remote_host": ws_info.get("remote_host"),
            "compute_node": res.get("compute_node"),
            "rel_work_dir": rel_dir,
            "task_id": str(task_id),
            "execution_path": res.get("execution_path", "ssh"),
            "launched_at": now_iso(),
        }
    raise RuntimeError(f"workspace_run 返回了未识别的结构: {json.dumps(res, ensure_ascii=False)}")


def launch_lrw_array_job(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    task_dir: Path,
    target: dict[str, Any],
    per_file_sha256: dict[str, str],
) -> dict[str, Any]:
    """上传 scripts/* 后通过 lrworkspace `workspace_submit` 提交 Slurm/PBS 并行命令阵列并纳入 daemon_runner 监控"""
    ws_id = str(ws_info["workspace_id"])
    rel_dir = target["work_subdir"].strip("/")
    scripts_dir = task_dir / "scripts"
    cmd_rel = _normalize_commands_relpath(target.get("commands_file"))
    cmd_path = (scripts_dir / cmd_rel).resolve()
    if scripts_dir.resolve() not in cmd_path.parents or not cmd_path.is_file():
        raise RuntimeError(f"未找到阵列命令清单文件: scripts/{cmd_rel}")

    raw_cmds = cmd_path.read_text(encoding="utf-8-sig")
    cmd_lines = [ln.strip() for ln in raw_cmds.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not cmd_lines:
        raise RuntimeError(f"scripts/{cmd_rel} 过滤空行与注释后为空，拒绝提交空阵列。")

    # 1. 逐文件上传 scripts/*（保留 SHA256 一致性校验）
    for local_f in list_clean_script_files(scripts_dir):
        rel_in_scripts = local_f.relative_to(scripts_dir).as_posix()
        bridge.call_tool(
            "workspace_write_file",
            {
                "workspace_id": ws_id,
                "relative_path": f"{rel_dir}/scripts/{rel_in_scripts}",
                "local_path": str(local_f.resolve()),
                "transport": "auto",
                "timeout_sec": 300,
            },
        )

    # 2. 构建符合 workspace_submit schema 的 batch 参数并正式提交
    batch = _filter_batch_options(target.get("batch"))
    if not batch:
        batch = {"jobname": re.sub(r"[^A-Za-z0-9_.-]+", "_", task_dir.name)[:40] or "lrw_array"}
    elif not batch.get("jobname"):
        batch["jobname"] = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_dir.name)[:40] or "lrw_array"

    submit_args: dict[str, Any] = {
        "workspace_id": ws_id,
        "working_dir": rel_dir,
        "commands_text": "\n".join(cmd_lines) + "\n",
        "batch": batch,
        "submit": True,
        "timeout_sec": 300,
    }
    res = bridge.call_tool("workspace_submit", submit_args)
    job_info = res.get("job") or {}
    job_id = res.get("job_id") or job_info.get("job_id")
    if not job_id:
        raise RuntimeError(f"workspace_submit 返回了未识别的结构（缺少 job_id）: {json.dumps(res, ensure_ascii=False)}")

    batch_info = res.get("batch") or {}
    return {
        "backend": "lrw",
        "handle_type": "scheduler_array",
        "workspace_id": ws_id,
        "workspace_name": ws_info.get("name"),
        "remote_host": ws_info.get("remote_host"),
        "rel_work_dir": rel_dir,
        "job_id": str(job_id),
        "execution_path": "submit_array",
        "commands_file": f"scripts/{cmd_rel}",
        "command_count": batch_info.get("command_count") or len(cmd_lines),
        "array_tasks": batch_info.get("array_tasks"),
        "array_parallel": batch_info.get("array_parallel"),
        "cpu_per_task": batch_info.get("cpu_per_task"),
        "scheduler": batch_info.get("scheduler"),
        "run_id": batch_info.get("run_id"),
        "run_relative": batch_info.get("run_relative"),
        "run_directory": batch_info.get("run_directory"),
        "manifest_path": batch_info.get("manifest_path"),
        "stdout_directory": batch_info.get("stdout_directory"),
        "stderr_directory": batch_info.get("stderr_directory"),
        "batch": batch_info or batch,
        "per_file_sha256_count": len(per_file_sha256),
        "launched_at": now_iso(),
    }


TERMINAL_SCHEDULER_FAIL_STATES = {
    "failed",
    "cancelled",
    "canceled",
    "timeout",
    "nodefail",
    "node_fail",
    "outofmemory",
    "out_of_memory",
    "bootfail",
    "deadline",
    "preempted",
}


def query_lrw_job_once(bridge: LrwMcpBridge, receipt: dict[str, Any], tail_lines: int = 50) -> dict[str, Any]:
    ws_id = str(receipt["workspace_id"])
    htype = receipt["handle_type"]

    if htype in ("scheduler_job", "scheduler_array"):
        job_id = str(receipt["job_id"])
        diag = bridge.call_tool("workspace_diagnose_job", {"workspace_id": ws_id, "job_id": job_id})
        state_val = diag.get("state")
        if isinstance(state_val, dict) and "Unknown" in state_val:
            state_str = f"Unknown({state_val['Unknown']})"
            done = False
            unknown = True
            norm_state = state_str.lower()
        elif state_val is None:
            state_str = "Unknown(None)"
            done = False
            unknown = True
            norm_state = state_str.lower()
        else:
            state_str = str(state_val)
            norm_state = state_str.lower()
            unknown = norm_state.startswith("unknown")
            done = norm_state == "completed" or norm_state in TERMINAL_SCHEDULER_FAIL_STATES

        diag_rc = diag.get("exit_code")
        if norm_state == "completed":
            if isinstance(diag_rc, int) and not isinstance(diag_rc, bool) and diag_rc != 0:
                rc: int | None = diag_rc
            else:
                rc = 0
        elif done:
            rc = diag_rc if (isinstance(diag_rc, int) and not isinstance(diag_rc, bool) and diag_rc != 0) else 1
        else:
            rc = None

        stdout_raw = str(diag.get("stdout_tail") or "")
        stderr_raw = str(diag.get("stderr_tail") or "")
        if htype == "scheduler_array" and done and not stdout_raw.strip() and not stderr_raw.strip():
            try:
                logs_res = bridge.call_tool("workspace_slurm_logs", {"workspace_id": ws_id, "job_id": job_id})
                if isinstance(logs_res, dict):
                    stdout_raw = str(logs_res.get("stdout") or logs_res.get("stdout_tail") or "")
                    stderr_raw = str(logs_res.get("stderr") or logs_res.get("stderr_tail") or "")
                elif isinstance(logs_res, str):
                    stdout_raw = logs_res
            except Exception:
                pass

        return {
            "done": done,
            "unknown": unknown,
            "status": state_str,
            "exit_code": rc,
            "signatures": diag.get("signatures", []),
            "stdout_tail": denoise_log_text(stdout_raw, max_lines=tail_lines),
            "stderr_tail": denoise_log_text(stderr_raw, max_lines=tail_lines),
        }

    task_id = str(receipt["task_id"])
    logs_obj = bridge.call_tool(
        "workspace_task_logs",
        {"workspace_id": ws_id, "task_id": task_id, "max_bytes": 32768, "timeout_sec": 120},
    )
    status_str = str(logs_obj.get("status", "unknown"))
    exit_code = logs_obj.get("exit_code")
    done = (status_str == "succeeded" and exit_code == 0) or (
        status_str == "failed" and isinstance(exit_code, int) and 1 <= exit_code <= 255
    )
    combined_log = f"{logs_obj.get('stdout', '')}\n{logs_obj.get('stderr', '')}"
    sigs: list[str] = []
    if done and exit_code != 0 and combined_log.strip():
        try:
            cls_res = bridge.call_tool("workspace_diagnose_classify", {"log_text": combined_log[-16000:]})
            sigs = cls_res.get("signatures", [])
        except Exception:
            pass

    return {
        "done": done,
        "unknown": status_str == "unknown",
        "status": status_str,
        "hostname": logs_obj.get("hostname") or receipt.get("compute_node"),
        "exit_code": int(exit_code) if (done and exit_code is not None) else None,
        "signatures": sigs,
        "stdout_tail": denoise_log_text(logs_obj.get("stdout", ""), max_lines=tail_lines),
        "stderr_tail": denoise_log_text(logs_obj.get("stderr", ""), max_lines=tail_lines),
    }


def fetch_remote_probe(bridge: LrwMcpBridge, receipt: dict[str, Any], probe_out: Path) -> None:
    """优先通过零负载 workspace_read_file 读取 logs/probe_summary.txt；阵列任务缺失时回退为只读诊断摘要"""
    ws_id = str(receipt["workspace_id"])
    rel_dir = str(receipt.get("rel_work_dir") or "").strip("/")
    try:
        if rel_dir:
            res = bridge.call_tool(
                "workspace_read_file",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": f"{rel_dir}/logs/probe_summary.txt",
                    "timeout_sec": 120,
                },
            )
            content = res.get("content", "")
            if content.strip():
                write_text_utf8_lf(probe_out, content)
                return
    except Exception:
        if receipt.get("handle_type") != "scheduler_array":
            raise

    if receipt.get("handle_type") != "scheduler_array":
        raise RuntimeError(f"远端未生成 {rel_dir}/logs/probe_summary.txt")

    job_id = str(receipt.get("job_id") or "")
    snap = query_lrw_job_once(bridge, receipt, tail_lines=80)
    lines = [
        "[ARRAY_PROBE] 该任务为 workspace_submit 调度作业阵列，未运行单脚本 ._daemon_entry.sh，以下为只读汇总探针：",
        f"JobID={job_id} | FinalStatus={snap.get('status')} | ExitCode={snap.get('exit_code')} | Signatures={snap.get('signatures', [])}",
        f"Tasks={receipt.get('array_tasks') or '-'} | Parallel={receipt.get('array_parallel') or '-'} | RunDir={receipt.get('run_relative') or '-'}",
    ]
    run_rel = str(receipt.get("run_relative") or "").replace("\\", "/").strip("/")
    if run_rel:
        try:
            mf = bridge.call_tool(
                "workspace_read_file",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": f"{run_rel}/array.0001/manifest.tsv",
                    "timeout_sec": 120,
                },
            )
            mf_txt = str(mf.get("content") or "").strip()
            if mf_txt:
                lines.append("\n=== 阵列清单 (array.0001/manifest.tsv) ===\n" + "\n".join(mf_txt.splitlines()[:120]))
        except Exception as exc:
            lines.append(f"\n(提示: 未读取到 array.0001/manifest.tsv: {exc})")
    if snap.get("stderr_tail"):
        lines.append("\n=== STDERR TAIL ===\n" + str(snap["stderr_tail"]))
    if snap.get("stdout_tail"):
        lines.append("\n=== STDOUT TAIL ===\n" + str(snap["stdout_tail"]))
    write_text_utf8_lf(probe_out, "\n".join(lines) + "\n")


# =====================================================================================
# 6. 交互式显式菜单、归档确定性组装与主状态机闭环
# =====================================================================================


def interactive_select_target(args: argparse.Namespace) -> dict[str, Any]:
    """当传入 -i / --interactive 时，列出本地与所有 lrworkspace 工作区供用户显式按键选择"""
    print("\n================ 显式选择执行目标与路由 ================")
    choices: list[dict[str, Any]] = [
        {"label": "[本地] local (在本机后台直接运行 run.py / run.ps1 / run.sh)", "backend": "local", "workspace": "local"}
    ]
    mcp_path = discover_lrw_mcp_binary(args.mcp_bin)
    if mcp_path:
        try:
            with LrwMcpBridge(mcp_path) as bridge:
                for w in bridge.list_workspaces_detailed():
                    auth_tag = "已就绪" if w.get("authentication_ready") else "需弹窗登录"
                    choices.append({
                        "label": (
                            f"[远程 lrworkspace] {w.get('name')} | host={w.get('remote_host')} | "
                            f"work={w.get('remote_work_dir')} | mode={w.get('node_execution_mode')} | "
                            f"sched={w.get('scheduler')} | {auth_tag}"
                        ),
                        "backend": "lrw",
                        "workspace": str(w.get("name") or w.get("workspace_id")),
                        "node_mode": str(w.get("node_execution_mode")),
                    })
        except Exception as exc:
            print(f"  (提示: 读取 lrworkspace 列表失败: {exc})")

    for idx, ch in enumerate(choices, 1):
        print(f"  {idx}. {ch['label']}")
    raw_idx = input(f"请选择目标编号 [1-{len(choices)}, 默认 1]: ").strip() or "1"
    picked = choices[max(0, min(len(choices) - 1, int(raw_idx) - 1))]

    overrides: dict[str, Any] = {
        "backend": picked["backend"],
        "workspace": picked["workspace"],
    }
    if picked["backend"] == "lrw":
        print("\n可选远程执行路由 (--lrw-route):")
        print("  1. auto   (默认: 优先探测空闲计算节点两跳 SSH，无空闲节点自动提交 Slurm/PBS)")
        print("  2. ssh    (强制计算节点两跳后台 SSH，无空闲节点直接报错不排队)")
        print("  3. submit (强制提交 Slurm/PBS 调度队列)")
        print("  4. direct (仅限已确认的 single-server 单机直接后台运行)")
        print("  5. array  (通过 workspace_submit 提交 scripts/commands.txt Slurm/PBS 作业阵列)")
        r_map = {"1": "auto", "2": "ssh", "3": "submit", "4": "direct", "5": "array"}
        r_in = input("请选择远程路由 [1-5, 默认 1]: ").strip() or "1"
        route = r_map.get(r_in, "auto")
        overrides["lrw_route"] = route
        if route in ("submit", "array"):
            cpu_in = input("申请每任务 CPU 核数 (留空使用默认 1): ").strip()
            mem_in = input("申请内存如 16G (留空不额外限制): ").strip()
            if cpu_in.isdigit():
                overrides["cpu"] = int(cpu_in)
            if mem_in:
                overrides["mem"] = mem_in
            if route == "array":
                maxcpu_in = input("阵列总并发 CPU 上限 maxcpu (留空使用默认): ").strip()
                maxnum_in = input("阵列最大并发任务数 maxnum (留空使用默认): ").strip()
                if maxcpu_in.isdigit():
                    overrides["maxcpu"] = int(maxcpu_in)
                if maxnum_in.isdigit():
                    overrides["maxnum"] = int(maxnum_in)
    return overrides


def build_deterministic_readme(
    task_dir: Path,
    target: dict[str, Any],
    approved_sha256: str,
    receipt: dict[str, Any],
    audit_text: str,
    probe_text: str,
) -> None:
    """由 Python 原样截取真实参数、SHA256、作业句柄与审核员 ARCHIVE_NOTES 组装最终 README.md"""
    notes = ""
    if "=== ARCHIVE_NOTES ===" in audit_text:
        notes = audit_text.split("=== ARCHIVE_NOTES ===", 1)[1].strip()
    else:
        notes = audit_text.strip()

    scripts_dir = task_dir / "scripts"
    header_blocks: list[str] = []
    for f in list_clean_script_files(scripts_dir):
        top_lines = "\n".join(f.read_text(encoding="utf-8-sig").splitlines()[:28])
        header_blocks.append(f"### `scripts/{f.relative_to(scripts_dir).as_posix()}` 头部生效参数\n```text\n{top_lines}\n```")

    file_listing = probe_text.split("=== 2.", 1)[0].strip()
    handle_desc = (
        f"local PID `{receipt.get('pid')}` (`{receipt.get('work_dir')}`)"
        if target["backend"] == "local"
        else (
            f"lrworkspace `{receipt.get('workspace_name')}` (`{receipt.get('remote_host')}`) | "
            f"路径 `{receipt.get('rel_work_dir')}` | "
            + (
                f"调度作业 `job_id={receipt.get('job_id')}`"
                if receipt.get("handle_type") == "scheduler_job"
                else (
                    f"调度作业阵列 `job_id={receipt.get('job_id')}` "
                    f"(tasks={receipt.get('array_tasks') or '-'}, parallel={receipt.get('array_parallel') or '-'}, "
                    f"run={receipt.get('run_relative') or '-'})"
                    if receipt.get("handle_type") == "scheduler_array"
                    else f"计算节点 `{receipt.get('compute_node')}` 后台 `task_id={receipt.get('task_id')}`"
                )
            )
        )
    )

    readme = (
        f"# 任务归档报告：{task_dir.name}\n\n"
        f"- **完成时间**：`{now_iso()}`\n"
        f"- **执行后端**：`{target['backend']}` ({handle_desc})\n"
        f"- **签发脚本联合 SHA256**：`{approved_sha256}`\n\n"
        f"## 一、结果解读、清理建议与下一步衔接\n\n"
        f"{notes}\n\n"
        f"## 二、实际生效的软件路径与核心参数（Python 原样摘录）\n\n"
        + "\n\n".join(header_blocks)
        + f"\n\n## 三、产出文件物理清单\n\n```text\n{file_listing}\n```\n"
    )
    write_text_utf8_lf(task_dir / "README.md", readme)


def poll_active_job_loop(
    task_dir: Path,
    watch: dict[str, Any],
    bridge: LrwMcpBridge | None,
    poll_sec: int,
) -> tuple[int, str]:
    receipt = watch["receipt"]
    backend = receipt["backend"]
    consecutive_unknowns = 0

    print(
        f"[观察员轮询] backend={backend} | handle={receipt.get('handle_type')} | "
        f"id={receipt.get('job_id') or receipt.get('task_id') or receipt.get('pid')} | interval={poll_sec}s"
    )
    while True:
        if backend == "local":
            snap = query_local_job_once(receipt)
        else:
            assert bridge is not None
            snap = query_lrw_job_once(bridge, receipt)

        watch["last_poll"] = {
            "checked_at": now_iso(),
            "status": snap.get("status"),
            "hostname": snap.get("hostname"),
            "signatures": snap.get("signatures", []),
        }
        save_watch_state(task_dir, watch)

        if snap.get("done"):
            rc = int(snap.get("exit_code") if snap.get("exit_code") is not None else 1)
            sigs = snap.get("signatures") or []
            summary = (
                f"Backend={backend} | FinalStatus={snap.get('status')} | ExitCode={rc} | Signatures={sigs}\n"
                f"=== STDERR TAIL ===\n{snap.get('stderr_tail', '')}\n"
                f"=== STDOUT TAIL ===\n{snap.get('stdout_tail', '')}\n"
            )
            return rc, summary

        if snap.get("unknown"):
            consecutive_unknowns += 1
            if consecutive_unknowns >= 3:
                watch["phase"] = "UNKNOWN_NEEDS_CHECK"
                save_watch_state(task_dir, watch)
                raise RuntimeError(
                    "连续 3 次轮询状态为 unknown；根据 lrworkspace 安全规范不自动盲目重提。"
                    f"请用 `python daemon_runner.py status {task_dir}` 核实后再 `resume`。"
                )
        else:
            consecutive_unknowns = 0

        time.sleep(poll_sec)


def harvest_and_audit(
    *,
    task_dir: Path,
    auditor_model: str = MODEL_RESULT_AUDITOR,
    watch: dict[str, Any],
    target: dict[str, Any],
    bridge: LrwMcpBridge | None,
    prompts_dir: Path,
    agy_bin: str,
    agy_mode: str,
) -> str:
    """零退出码后执行：采集折叠探针 -> 零额度物理断言 -> Argon 单轮审核与归档二合一"""
    state_dir = task_dir / "state"
    spec_file = task_dir / "01_spec.md"
    probe_file = state_dir / "probe_summary.txt"
    audit_file = task_dir / "02_audit_result.md"
    receipt = watch["receipt"]

    watch["phase"] = "PROBING"
    save_watch_state(task_dir, watch)

    if target["backend"] == "local":
        collect_local_probe(Path(receipt["work_dir"]), probe_file)
    else:
        assert bridge is not None
        fetch_remote_probe(bridge, receipt, probe_file)

    probe_text = probe_file.read_text(encoding="utf-8-sig")
    phys_errors = zero_token_physical_probe_gate(probe_text)
    if phys_errors:
        msg = "STATUS: RETRY_CODE\n\n[零额度物理探针直接拦截，未消耗审核员 Token]\n- " + "\n- ".join(phys_errors)
        write_text_utf8_lf(audit_file, msg + "\n")
        return "STATUS: RETRY_CODE"

    watch["phase"] = "AUDITING"
    save_watch_state(task_dir, watch)

    packed_audit_input = (
        "请严格对照下方 01_spec.md 的硬性验收边界与实地采集的 probe_summary.txt 完成核验，"
        "直接输出完整的 02_audit_result.md 内容（首行必须是 STATUS: PASS / RETRY_CODE / ESCALATE_ARCHITECT；"
        "当且仅当 STATUS: PASS 时，在末尾附 `=== ARCHIVE_NOTES ===` 给出 5~8 句结论、清理建议与下一步衔接）。\n\n"
        f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
        f"=== state/probe_summary.txt ===\n{probe_text}"
    )
    run_agy_agent(
        role="result_auditor",
        model=auditor_model,
        thinking="high",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "result_auditor"),
        instruction=packed_audit_input,
        task_dir=task_dir,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
        expected_output_file=audit_file,
    )
    verdict = read_first_status_line(audit_file)
    if verdict == "STATUS: PASS":
        build_deterministic_readme(
            task_dir=task_dir,
            target=target,
            approved_sha256=watch.get("approved_sha256", ""),
            receipt=receipt,
            audit_text=audit_file.read_text(encoding="utf-8-sig"),
            probe_text=probe_text,
        )
        watch["phase"] = "COMPLETED"
        save_watch_state(task_dir, watch)
        print(f"[全流程通过] 已生成归档报告: {task_dir / 'README.md'}")
    return verdict


def execute_workflow(task_dir: Path, args: argparse.Namespace, is_resume: bool = False) -> None:
    task_dir = task_dir.resolve()
    if not task_dir.is_dir():
        raise RuntimeError(f"任务目录不存在: {task_dir}")

    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    scripts_dir = task_dir / "scripts"
    state_dir = task_dir / "state"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    spec_file = task_dir / "01_spec.md"
    req_file = task_dir / "00_request.md"
    review_code_file = state_dir / "review_code.md"
    hash_lock_file = state_dir / "approved.sha256"
    escalation_file = task_dir / "03_escalation.md"

    watch = load_watch_state(task_dir)

    cli_overrides: dict[str, Any] = {}
    if getattr(args, "interactive", False):
        cli_overrides.update(interactive_select_target(args))
    for k in (
        "backend", "workspace", "server_doc", "work_subdir", "lrw_route",
        "compute_node", "cpu", "mem", "time_limit", "partition", "queue",
        "maxcpu", "maxnum", "nodes", "ntasks", "outdir", "commands_file",
        "pbs_flavor", "jobname",
    ):
        val = getattr(args, k, None)
        if val is not None and val != "auto":
            cli_overrides[k] = val

    bridge: LrwMcpBridge | None = None
    ws_info: dict[str, Any] = {}
    try:
        # Step 0: 在唤醒架构师前自动探测并维护本地/远程集群环境档案（无需人工手填 servers/*.md）
        servers_dir.mkdir(parents=True, exist_ok=True)
        local_doc_default = servers_dir / "local.md"
        if getattr(args, "refresh_env", False) or server_doc_needs_bootstrap(local_doc_default):
            auto_probe_local_environment(local_doc_default)

        pre_backend = cli_overrides.get("backend")
        pre_ws = cli_overrides.get("workspace")
        if (pre_backend == "lrw" or pre_ws) and discover_lrw_mcp_binary(args.mcp_bin):
            bridge = LrwMcpBridge(args.mcp_bin)
            if not pre_ws:
                all_ws = bridge.list_workspaces_detailed()
                if len(all_ws) == 1:
                    pre_ws = str(all_ws[0].get("name") or all_ws[0].get("workspace_id"))
                    cli_overrides["workspace"] = pre_ws
            if pre_ws:
                ws_info = bridge.ensure_workspace_ready(str(pre_ws), allow_login_popup=True)
                ws_doc_name = cli_overrides.get("server_doc") or str(ws_info.get("name") or pre_ws)
                remote_doc_path = resolve_server_doc_path(servers_dir, ws_doc_name, "lrw")
                if getattr(args, "refresh_env", False) or server_doc_needs_bootstrap(remote_doc_path):
                    auto_probe_lrw_environment(bridge, ws_info, remote_doc_path)

        # Step 1: 架构师立项定界 + NEED_ENV_PROBE 自主环境补探闭环（最多自动补探 3 轮，无需用户介入）
        if not spec_file.is_file():
            if getattr(args, "skip_architect", False):
                raise RuntimeError("指定了 --skip-architect，但任务目录下不存在 01_spec.md")
            if not req_file.is_file():
                raise RuntimeError(f"缺少需求文件: {req_file}")

            for probe_round in range(1, 4):
                explicit_hint_lines = [f"- {k.upper()}: {v}" for k, v in cli_overrides.items()]
                hint_block = (
                    "用户在命令行显式指定了以下执行目标参数（01_spec.md 头部必须原样采用）：\n" + "\n".join(explicit_hint_lines)
                    if explicit_hint_lines
                    else "用户未在命令行强制指定后端，请根据 00_request.md 与可用环境档案合理选择 local 或 lrw。"
                )
                pref_doc = cli_overrides.get("server_doc") or (
                    "local" if cli_overrides.get("backend") == "local" else cli_overrides.get("workspace")
                )
                docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)

                watch["phase"] = "PLANNING"
                save_watch_state(task_dir, watch)

                run_agy_agent(
                    role="architect_plan",
                    model=getattr(args, "architect_model", MODEL_ARCHITECT),
                    thinking="high",
                    system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                    instruction=(
                        f"MODE = PLAN (环境探测轮次 {probe_round}/3)\n{hint_block}\n\n"
                        f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}\n\n"
                        f"{docs_text}"
                    ),
                    delta_instruction=(
                        f"MODE = PLAN (环境探测补探完成，第 {probe_round}/3 轮)\n"
                        f"已按你的请求更新环境索引（原始需求见 {req_file}，若历史已压缩请先回读）：\n{docs_text}"
                    ) if probe_round > 1 else None,
                    session_key="architect",
                    watch=watch,
                    task_dir=task_dir,
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    expected_output_file=spec_file,
                )

                probe_req = parse_need_env_probe(spec_file.read_text(encoding="utf-8-sig"))
                if not probe_req or probe_round == 3:
                    break
                req_tools, req_paths = probe_req
                print(f"[架构师自主环境补探] 自动上机核查软件={req_tools}, 路径={req_paths} ...")
                spec_file.unlink(missing_ok=True)
                if pre_backend == "lrw" or pre_ws:
                    if bridge is None:
                        bridge = LrwMcpBridge(args.mcp_bin)
                    if not ws_info and pre_ws:
                        ws_info = bridge.ensure_workspace_ready(str(pre_ws), allow_login_popup=True)
                    ws_doc_name = cli_overrides.get("server_doc") or str(ws_info.get("name") or pre_ws or "hpc_lrw")
                    rdoc = resolve_server_doc_path(servers_dir, ws_doc_name, "lrw")
                    auto_probe_lrw_environment(bridge, ws_info, rdoc, extra_tools=req_tools, extra_paths=req_paths)
                else:
                    auto_probe_local_environment(local_doc_default, extra_tools=req_tools, extra_paths=req_paths)

        # 处理架构师发起的质疑/争辩闭环 (STATUS: DEBATE / NEED_DEBATE: / NEED_HUMAN:)
        debate_file = task_dir / "01_debate.md"
        while True:
            first_spec_line = read_first_status_line(spec_file)
            is_debate = first_spec_line.startswith(("STATUS: DEBATE", "NEED_DEBATE:"))
            is_human = first_spec_line.startswith("NEED_HUMAN:")
            if not (is_debate or is_human):
                break

            arch_challenge = spec_file.read_text(encoding="utf-8-sig").strip()
            spec_file.unlink(missing_ok=True)
            prev_debate = debate_file.read_text(encoding="utf-8-sig") if debate_file.is_file() else ""
            updated_debate = (
                (prev_debate.rstrip() + "\n\n" if prev_debate else "# 架构师立项质疑与学术争辩记录\n\n")
                + f"## [架构师质疑 @ {now_iso()}]\n{arch_challenge}\n"
            )
            write_text_utf8_lf(debate_file, updated_debate)
            watch["phase"] = "DEBATING" if is_debate else "NEED_HUMAN"
            save_watch_state(task_dir, watch)

            print(f"\n================ 架构师发起质疑与争辩 ================\n{arch_challenge}\n" + "=" * 54)
            if not (getattr(args, "interactive", False) and sys.stdin.isatty()):
                print(
                    f"[等待你的回应/反驳] 完整质疑已写入: {debate_file}\n"
                    f"  - 直接回应或反驳架构师: python daemon_runner.py debate {task_dir} -m \"你的理由或反驳依据\"\n"
                    f"  - 知晓风险强制按原方案推进: python daemon_runner.py debate {task_dir} -m \"已知风险坚持执行\" --force-accept-risk"
                )
                return

            user_reply = input("\n请输入你的回应/反驳理由（直接回车暂停退出，输入 FORCE: 开头表示知晓风险强制立项）: ").strip()
            if not user_reply:
                print(f"[已暂停] 稍后可通过 `python daemon_runner.py debate {task_dir} -m \"...\"` 继续争辩。")
                return
            force_flag = user_reply.upper().startswith("FORCE:")
            reply_Block = (
                f"\n## [研究者回应 @ {now_iso()}]"
                + (" (研究者已声明知晓风险，要求备案异议后强制立项)" if force_flag else "")
                + f"\n{user_reply}\n"
            )
            write_text_utf8_lf(debate_file, debate_file.read_text(encoding="utf-8-sig") + reply_Block)
            pref_doc = cli_overrides.get("server_doc") or (
                "local" if cli_overrides.get("backend") == "local" else cli_overrides.get("workspace")
            )
            docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)
            explicit_hint_lines = [f"- {k.upper()}: {v}" for k, v in cli_overrides.items()]
            hint_block = "\n".join(explicit_hint_lines) if explicit_hint_lines else "(无额外命令行覆盖)"
            debate_goal_note = (
                "注意：研究者已明确签署知晓风险强制放行（FORCE_ACCEPT_RISK=true），请在 01_spec.md 中客观单列【架构师异议与强行放行风险备案】后予以立项。\n"
                if force_flag else
                "请客观评估研究者的最新反驳/补充：若其反驳仍违背统计学或生物学硬逻辑，请继续直白争辩（首行输出 STATUS: DEBATE），绝不无原则顺从！且必须确认目标/大方向之外，核心分析流程与方法细节（每步做什么、工具/统计模型原理、关键参数/阈值、归一化与过滤选择及替代做法差异）也已用直白语言带研究者过清并获确认，再输出正式 01_spec.md；若方法细节尚未讨论透，继续输出 STATUS: DEBATE（每轮 1～3 个要点）。\n"
            )
            run_agy_agent(
                role="architect_debate",
                model=args.architect_model,
                thinking="high",
                system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                instruction=(
                    "MODE = PLAN\n"
                    + debate_goal_note
                    + f"命令行约束:\n{hint_block}\n\n"
                    + f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}\n\n"
                    + f"=== 01_debate.md (历轮争辩记录) ===\n{debate_file.read_text(encoding='utf-8-sig')}\n\n"
                    + docs_text
                ),
                delta_instruction=(
                    "MODE = PLAN (续聊增量)\n"
                    + debate_goal_note
                    + f"命令行约束:\n{hint_block}\n\n"
                    + f"=== 研究者本轮回应 ===\n{user_reply}\n\n"
                    + f"完整记录路径（若历史已压缩请先回读）: {req_file} | {debate_file}"
                ),
                session_key="architect",
                watch=watch,
                task_dir=task_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                expected_output_file=spec_file,
            )

        spec_meta = parse_spec_header(spec_file)
        target = build_effective_target(task_dir, spec_meta, cli_overrides, watch.get("target"))
        server_doc = resolve_server_doc_path(servers_dir, target["server_doc"], target["backend"])
        watch["target"] = target
        save_watch_state(task_dir, watch)

        poll_sec = args.poll_interval or (
            DEFAULT_POLL_LOCAL_SEC if target["backend"] == "local" else DEFAULT_POLL_LRW_SEC
        )
        max_retries = args.max_exec_retries
        max_static = args.max_static_reviews

        if target["backend"] == "lrw":
            if bridge is None and not getattr(args, "dry_run", False):
                bridge = LrwMcpBridge(args.mcp_bin)
            if bridge is not None and not ws_info:
                ws_info = bridge.ensure_workspace_ready(target["workspace"], allow_login_popup=True)
            if bridge is not None and server_doc_needs_bootstrap(server_doc):
                auto_probe_lrw_environment(bridge, ws_info, server_doc)
        elif server_doc_needs_bootstrap(server_doc):
            auto_probe_local_environment(server_doc)

        # Resume 特判：若上次 --detach-after-submit 正在 RUNNING，先直接接管轮询与验收，绝不重提！
        start_attempt = 1
        feedback_context = (
            f"首次编写。目标后端 BACKEND={target['backend']}，请严格对照 01_spec.md 在 scripts/ 下生成脚本。"
        )
        if is_resume and watch.get("phase") in (
            "ESCALATED_STATIC_REVIEW",
            "EXEC_FAILED",
            "AUDIT_RETRY",
            "CIRCUIT_BROKEN",
            "ESCALATED",
            "ESCALATED_DATA_ANOMALY",
        ):
            r_phase = str(watch.get("phase"))
            chunks: list[str] = [f"【断点续跑接管 | 上一状态={r_phase}】请严格对照以下最新诊断与审核记录修复，勿回退成旧写法："]
            if escalation_file.is_file():
                chunks.append(f"=== 03_escalation.md (架构师诊断/裁决) ===\n{read_text_utf8(escalation_file, lossy=True).strip()}")
            if r_phase == "ESCALATED_STATIC_REVIEW" and review_code_file.is_file():
                chunks.append(f"=== state/review_code.md ===\n{read_text_utf8(review_code_file, lossy=True).strip()}")
            if r_phase in ("AUDIT_RETRY", "ESCALATED", "ESCALATED_DATA_ANOMALY"):
                audit_f = task_dir / "02_audit_result.md"
                if audit_f.is_file():
                    chunks.append(f"=== 02_audit_result.md ===\n{read_text_utf8(audit_f, lossy=True).strip()}")
            if r_phase in ("EXEC_FAILED", "CIRCUIT_BROKEN"):
                err_logs = sorted(state_dir.glob("err_attempt_*.log"))
                if err_logs:
                    chunks.append(f"=== {err_logs[-1].name} ===\n{read_text_utf8(err_logs[-1], lossy=True).strip()}")
            feedback_context = "\n\n".join(chunks)
            start_attempt = min(max_retries, max(1, int(watch.get("attempt", 1))))
            print(f"[断点续跑] 已加载 {r_phase} 诊断/审核上下文，交回工程师修复（attempt={start_attempt}/{max_retries}）。", flush=True)

        if is_resume and watch.get("phase") == "RUNNING" and watch.get("receipt"):
            print("[断点续跑] 检测到已提交的活动任务句柄，直接附着监控，不重复提交...")
            rc, log_summary = poll_active_job_loop(task_dir, watch, bridge, poll_sec)
            cur_attempt = max(1, int(watch.get("attempt", 1)))
            if rc == 0:
                verdict = harvest_and_audit(
                    task_dir=task_dir,
                    auditor_model=args.auditor_model,
                    watch=watch,
                    target=target,
                    bridge=bridge,
                    prompts_dir=prompts_dir,
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                )
                if verdict == "STATUS: PASS":
                    return
                if verdict == "STATUS: ESCALATE_ARCHITECT":
                    watch["phase"] = "ESCALATED"
                    save_watch_state(task_dir, watch)
                    run_agy_agent(
                        role="architect_diagnose",
                        model=getattr(args, "architect_model", MODEL_ARCHITECT),
                        thinking="high",
                        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                        instruction=(
                            "MODE = DIAGNOSE\n结果审核员上报真实生物学数据异常，请输出 03_escalation.md。\n\n"
                            f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
                            f"=== 02_audit_result.md ===\n{(task_dir / '02_audit_result.md').read_text(encoding='utf-8-sig')}"
                        ),
                        task_dir=task_dir,
                        agy_bin=args.agy_bin,
                        agy_mode=args.agy_mode,
                        expected_output_file=escalation_file,
                    )
                    print(
                        f"\n[已交架构师诊断] 请勿在主对话手改 scripts/、直接上传脚本或绕开守护脚本提交作业。\n"
                        f"  - 若 {escalation_file.name} 判定为纯工程/代码问题，请直接运行:\n"
                        f"    python daemon_runner.py resume {task_dir} --skip-architect\n"
                        f"    （自动把架构师裁决喂给工程师 -> 实际环境 smoke_test -> 异构审核 -> 上锁提交）\n"
                        f"  - 若涉及科学契约变更或真实数据异常，请先与用户确认并更新 01_spec.md 后再 resume。",
                        flush=True,
                    )
                    sys.exit(1)
                start_attempt = cur_attempt + 1
                feedback_context = "上次运行退出码为 0 但结果未通过验收，请对照 02_audit_result.md 修复脚本。"
            else:
                write_text_utf8_lf(state_dir / f"err_attempt_{cur_attempt}.log", log_summary)
                watch["phase"] = "EXEC_FAILED"
                save_watch_state(task_dir, watch)
                start_attempt = cur_attempt + 1
                feedback_context = f"上次运行非零退出，故障摘要已存至 state/err_attempt_{cur_attempt}.log:\n{log_summary}"

        # 主循环：编码 -> 零额度预检 -> 异构审核 -> SHA256 上锁 -> 提交执行 -> 探针结果验收
        for attempt in range(start_attempt, max_retries + 1):
            watch["attempt"] = attempt
            save_watch_state(task_dir, watch)
            print(
                f"\n================ 执行轮次 {attempt}/{max_retries} "
                f"[backend={target['backend']}, target={target['workspace']}] ================"
            )

            # 支持从 APPROVED 状态直接恢复提交（例如上次跑过 --dry-run）
            already_approved = False
            if is_resume and attempt == start_attempt and watch.get("phase") == "APPROVED" and hash_lock_file.is_file():
                cur_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
                if cur_sha and cur_sha == hash_lock_file.read_text(encoding="utf-8-sig").strip():
                    print(f"[断点续跑] 复用已签发且哈希未变的 scripts/ (SHA256={cur_sha[:12]}...)")
                    already_approved = True

            if not already_approved:
                approved = False
                per_file_sha = {}
                smoke_file = state_dir / "smoke_test.md"
                smoke_nudge_used = False
                for rev_round in range(1, max_static + 1):
                    watch["phase"] = "CODE_WRITING"
                    save_watch_state(task_dir, watch)

                    # Helium 默认固定 xhigh（禁用 high）；终轮死锁才升 Neon (high) 或可选 Carbon 救援
                    eng_model = args.engineer_model
                    if attempt == 1 and rev_round == 1:
                        eng_thinking = AGY_EXHIGH_FLAG if _is_helium_model(eng_model) else "medium"
                    elif attempt >= max_retries and rev_round >= max_static - 1:
                        if getattr(args, "allow_carbon_rescue", False):
                            eng_model, eng_thinking = MODEL_CARBON_RESCUE, "high"
                        elif _is_helium_model(eng_model):
                            eng_model, eng_thinking = args.architect_model, "high"
                        else:
                            eng_thinking = "high"
                    else:
                        eng_thinking = AGY_EXHIGH_FLAG if _is_helium_model(eng_model) else "high"
                    eng_session_key = "engineer" if eng_model == args.engineer_model else None
                    if target["backend"] == "local":
                        smoke_req = (
                            f"交审前必在实际本地环境完成极小数据 smoke_test：请在 {state_dir / 'smoke_test'} 内按整洁固定结构"
                            "（inputs/ 放微型复用样本、outputs/ 放本次产出、run_smoke.py/ps1/sh 作复用入口）"
                            "运行并验证路径、文件读写、分隔符/表头/ID 匹配与输出格式（严禁放进 scripts/ 或正式 results/）。"
                            "通过后保留 state/smoke_test/ 方便后续复测（覆盖 outputs/ 并清理多余废弃副本，不要越堆越乱），"
                            f"并写入 {smoke_file}（首行 STATUS: PASS 或 STATUS: FAIL，40 行内）。"
                        )
                    else:
                        smoke_req = (
                            f"交审前必在远端实际运行环境完成极小数据 smoke_test（严禁只用本地部分测试冒充 PASS）："
                            f"请在 {state_dir / 'smoke_test'} 内按整洁固定结构（inputs/ 放微型复用样本、outputs/ 放产出、run_smoke.sh 作复用入口）"
                            "编写可直接上机运行的 run_smoke.sh（以远端任务根目录为 cwd，调用 ./scripts/...、./smoke_test/inputs/...、./smoke_test/outputs/... "
                            "及 servers/*.md 中真实工具绝对路径；前 30 行含 set -euo pipefail，UTF-8 无 BOM + LF，严禁 #SBATCH/#PBS/sbatch/qsub/conda activate/|| true/2>/dev/null；"
                            "严禁放进 scripts/ 或正式 results/）。保留 state/smoke_test/ 方便复测，在 "
                            f"{smoke_file} 首行写 STATUS: PENDING_REMOTE 并简述测试项；随后由 daemon_runner.py 自动上传至远端计算节点/服务器执行并回写结果。"
                        )
                    run_agy_agent(
                        role="engineer",
                        model=eng_model,
                        thinking=eng_thinking,
                        system_prompt_file=resolve_role_prompt_file(prompts_dir, "engineer"),
                        instruction=(
                            f"目标执行后端: BACKEND={target['backend']} (LRW_ROUTE={target['lrw_route']})\n"
                            f"环境档案文件: {server_doc}\n"
                            f"修改背景与要求:\n{feedback_context}\n\n"
                            f"{smoke_req}\n\n"
                            f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}"
                        ),
                        delta_instruction=(
                            f"【续聊增量返工 | attempt={attempt}, review_round={rev_round}】\n"
                            f"后端: BACKEND={target['backend']} (LRW_ROUTE={target['lrw_route']})\n"
                            f"修改背景与要求:\n{feedback_context}\n\n"
                            f"{smoke_req}\n"
                            f"锚点路径（若历史已压缩请先回读）: spec={spec_file} | scripts={scripts_dir} | env={server_doc} | smoke={smoke_file}"
                        ),
                        session_key=eng_session_key,
                        watch=watch,
                        task_dir=task_dir,
                        agy_bin=args.agy_bin,
                        agy_mode=args.agy_mode,
                    )

                    pre_hash, per_file_sha = calc_scripts_sha256(scripts_dir)
                    if not pre_hash:
                        feedback_context = "错误：scripts/ 下未检测到任何脚本文件，请在 scripts/ 下写入代码。"
                        continue

                    # 零额度前置硬规则闸门（拦截低级语法/套壳/吞错/未登记软件路径，不花审核额度）
                    gate_errors = zero_token_pre_gate(scripts_dir, server_doc, target)
                    if gate_errors:
                        gate_report = "STATUS: REJECTED\n\n[零额度硬规则闸门拦截]\n- " + "\n- ".join(gate_errors)
                        write_text_utf8_lf(review_code_file, gate_report + "\n")
                        print(f"[预检拦截] 命中 {len(gate_errors)} 条硬规则，直接打回工程师修复（零审核 Token）。")
                        feedback_context = f"未通过前置硬规则预检（第 {rev_round} 次），请逐条修正:\n{gate_report}"
                        continue

                    # 零额度 + 实际运行环境 smoke_test（本地核验工程师报告；远端自动上传 run_smoke.sh 至集群实跑）
                    smoke_state = "pass"
                    if target["backend"] == "local":
                        smoke_state, smoke_err = check_engineer_smoke_test(smoke_file, scripts_dir)
                        if smoke_state == "fail":
                            print("[自测拦截] 本地 smoke_test 未通过，直接打回工程师修复（零审核 Token）。")
                            feedback_context = smoke_err or "smoke_test 未通过，请修复后重跑。"
                            continue
                        if smoke_state in ("missing", "stale") and not smoke_nudge_used and rev_round < max_static:
                            smoke_nudge_used = True
                            print(f"[自测拦截] 本地 smoke_test 状态={smoke_state}，打回工程师补跑极小数据测试（零审核 Token）。")
                            feedback_context = smoke_err or "请在实际本地环境补跑极小数据 smoke_test 并写入 state/smoke_test.md。"
                            continue
                        if smoke_state in ("missing", "stale"):
                            print(f"[自测告警] 本地 smoke_test 仍为 {smoke_state}，继续交审并在审核上下文显式标注。", flush=True)
                    else:
                        smoke_script_errs = zero_token_smoke_script_gate(state_dir / "smoke_test", target)
                        if smoke_script_errs:
                            smoke_err_msg = "STATUS: REJECTED\n\n[远端 smoke_test 脚本预检拦截]\n- " + "\n- ".join(smoke_script_errs)
                            print(f"[自测拦截] 远端 run_smoke.sh 预检命中 {len(smoke_script_errs)} 条问题，打回工程师修复（零审核 Token）。")
                            feedback_context = smoke_err_msg
                            continue
                        if getattr(args, "dry_run", False):
                            smoke_state = "dry_run"
                            write_text_utf8_lf(
                                smoke_file,
                                "STATUS: PENDING_REMOTE\n- [Dry-Run] 已通过 run_smoke.sh 静态预检，按 --dry-run 未连接远端执行。\n",
                            )
                            print("[Dry-Run] 已跳过远端 smoke_test 实际执行。", flush=True)
                        else:
                            assert bridge is not None
                            smoke_ok, smoke_report = run_remote_smoke_test(bridge, ws_info, task_dir, target, smoke_file)
                            if not smoke_ok:
                                print("[远端自测拦截] 远端实际环境 smoke_test 未通过，直接打回工程师修复（零审核 Token）。")
                                feedback_context = (
                                    f"远端实际运行环境 smoke_test 失败（第 {rev_round} 次），请结合以下真实日志修复脚本或 smoke_test 后重提交:\n"
                                    f"{smoke_report}"
                                )
                                continue

                    # 单轮纯文本直喂代码审核员（短纯 Shell 用 medium，含 Python/R 或 >=60 行用 high）
                    watch["phase"] = "CODE_REVIEWING"
                    save_watch_state(task_dir, watch)
                    s_files = list_clean_script_files(scripts_dir)
                    total_lines = sum(len(f.read_text(encoding="utf-8-sig").splitlines()) for f in s_files)
                    rev_thinking = "medium" if (total_lines < 80 and rev_round == 1) else "high"
                    smoke_context = (
                        read_text_utf8(smoke_file, lossy=True).strip()
                        if smoke_file.is_file()
                        else "(未生成 state/smoke_test.md)"
                    )
                    if smoke_state == "stale":
                        smoke_context = f"[注意：该记录早于 scripts/ 最新修改]\n{smoke_context}"

                    packed_review = (
                        f"目标后端: BACKEND={target['backend']}\n"
                        f"=== 环境档案 ({server_doc.name}) ===\n{server_doc.read_text(encoding='utf-8-sig')}\n\n"
                        f"=== 工程师极小数据 smoke_test 记录 (state/smoke_test.md) ===\n{smoke_context}\n\n"
                        + pack_files_for_single_turn_review(spec_file, scripts_dir)
                    )
                    run_agy_agent(
                        role="code_reviewer",
                        model=args.reviewer_model,
                        thinking=rev_thinking,
                        system_prompt_file=resolve_role_prompt_file(prompts_dir, "code_reviewer"),
                        instruction=packed_review,
                        task_dir=task_dir,
                        agy_bin=args.agy_bin,
                        agy_mode=args.agy_mode,
                        expected_output_file=review_code_file,
                    )

                    post_hash, per_file_sha = calc_scripts_sha256(scripts_dir)
                    status_line = read_first_status_line(review_code_file)
                    if post_hash == pre_hash and status_line == "STATUS: APPROVED":
                        write_text_utf8_lf(hash_lock_file, post_hash)
                        watch["phase"] = "APPROVED"
                        watch["approved_sha256"] = post_hash
                        watch["per_file_sha256"] = per_file_sha
                        save_watch_state(task_dir, watch)
                        approved = True
                        print(f"[代码签发通过] SHA256={post_hash[:12]}...")
                        break

                    feedback_context = (
                        f"代码审核未通过（第 {rev_round} 次），请按以下审核意见逐条修改:\n"
                        f"{review_code_file.read_text(encoding='utf-8-sig') if review_code_file.is_file() else '(审核员未生成有效审核文件，请检查脚本并重试)'}"
                    )

                if not approved:
                    watch["phase"] = "ESCALATED_STATIC_REVIEW"
                    save_watch_state(task_dir, watch)
                    run_agy_agent(
                        role="architect_diagnose",
                        model=getattr(args, "architect_model", MODEL_ARCHITECT),
                        thinking="high",
                        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                        instruction=(
                            "MODE = DIAGNOSE\n脚本连续多次未通过静态代码审核，请读取以下审核记录诊断是否方案冲突，输出 03_escalation.md。\n\n"
                            f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
                            f"=== state/review_code.md ===\n{review_code_file.read_text(encoding='utf-8-sig')}"
                        ),
                        task_dir=task_dir,
                        agy_bin=args.agy_bin,
                        agy_mode=args.agy_mode,
                        expected_output_file=escalation_file,
                    )
                    print(
                        f"\n[已交架构师诊断] 请勿在主对话手改 scripts/、直接上传脚本或绕开守护脚本提交作业。\n"
                        f"  - 若 {escalation_file.name} 判定为纯工程/代码问题，请直接运行:\n"
                        f"    python daemon_runner.py resume {task_dir} --skip-architect\n"
                        f"    （自动把架构师裁决喂给工程师 -> 实际环境 smoke_test -> 异构审核 -> 上锁提交）\n"
                        f"  - 若涉及科学契约变更或真实数据异常，请先与用户确认并更新 01_spec.md 后再 resume。",
                        flush=True,
                    )
                    sys.exit(1)

            # Dry-run 到此安全结束
            if getattr(args, "dry_run", False):
                print(f"[Dry-Run 完成] 脚本已通过异构审核并上锁: {hash_lock_file}")
                return

            # 提交前二次校验哈希锁
            now_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
            locked_sha = hash_lock_file.read_text(encoding="utf-8-sig").strip()
            if now_sha != locked_sha:
                raise RuntimeError("安全拦截：scripts/ 内容与签发 SHA256 不一致，拒绝启动执行！")

            # 启动本地或远程任务
            if target["backend"] == "local":
                receipt = launch_local_job(task_dir, target)
            else:
                assert bridge is not None
                if target["lrw_route"] == "array":
                    receipt = launch_lrw_array_job(bridge, ws_info, task_dir, target, per_file_sha)
                else:
                    receipt = launch_lrw_job(bridge, ws_info, task_dir, target, per_file_sha)

            watch["phase"] = "RUNNING"
            watch["receipt"] = receipt
            save_watch_state(task_dir, watch)

            if getattr(args, "detach_after_submit", False):
                hid = receipt.get("job_id") or receipt.get("task_id") or receipt.get("pid")
                print(
                    f"[后台已提交并脱离终端] backend={target['backend']} | handle={hid}\n"
                    f"  - 查看实时状态与日志: python daemon_runner.py status {task_dir}\n"
                    f"  - 跑完后继续验收归档: python daemon_runner.py resume {task_dir}"
                )
                return

            # 阻塞轮询直至完成
            rc, log_summary = poll_active_job_loop(task_dir, watch, bridge, poll_sec)
            if rc != 0:
                err_log_file = state_dir / f"err_attempt_{attempt}.log"
                write_text_utf8_lf(err_log_file, log_summary)
                watch["phase"] = "EXEC_FAILED"
                save_watch_state(task_dir, watch)
                print(f"[运行失败] 第 {attempt} 轮非零退出 (rc={rc})，去噪日志已存至 {err_log_file.name}")
                if attempt == max_retries:
                    break
                feedback_context = (
                    f"第 {attempt} 次运行非零退出，请根据以下去噪日志与故障签名定位修复（严禁吞错绕过）:\n{log_summary}"
                )
                continue

            # 零退出码 -> 探针体检与结果审核
            verdict = harvest_and_audit(
                task_dir=task_dir,
                auditor_model=args.auditor_model,
                watch=watch,
                target=target,
                bridge=bridge,
                prompts_dir=prompts_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
            )
            if verdict == "STATUS: PASS":
                harvest_engineer_env_updates(scripts_dir, server_doc, target, bridge, ws_info)
                if getattr(args, "with_viz", False):
                    run_visual_designer_workflow(task_dir=task_dir, args=args, bridge=bridge, ws_info=ws_info)
                return
            if verdict == "STATUS: ESCALATE_ARCHITECT":
                watch["phase"] = "ESCALATED_DATA_ANOMALY"
                save_watch_state(task_dir, watch)
                print("[生物学数据异常] 停止盲目重跑，移交架构师输出 03_escalation.md...")
                run_agy_agent(
                    role="architect_diagnose",
                    model=getattr(args, "architect_model", MODEL_ARCHITECT),
                    thinking="high",
                    system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                    instruction=(
                        "MODE = DIAGNOSE\n结果审核员发现真实生物学数据异常，请输出 03_escalation.md 供研究者拍板。\n\n"
                        f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
                        f"=== 02_audit_result.md ===\n{(task_dir / '02_audit_result.md').read_text(encoding='utf-8-sig')}"
                    ),
                    task_dir=task_dir,
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    expected_output_file=escalation_file,
                )
                sys.exit(1)

            watch["phase"] = "AUDIT_RETRY"
            save_watch_state(task_dir, watch)
            print(f"[结果被打回] 第 {attempt} 轮未通过结果验收，打回工程师重修。")
            feedback_context = (
                "程序退出码虽为 0，但结果未通过验收，请对照以下 02_audit_result.md 修复代码:\n"
                f"{(task_dir / '02_audit_result.md').read_text(encoding='utf-8-sig') if (task_dir / '02_audit_result.md').is_file() else '(结果审核员未生成有效验收文件)'}"
            )

        # 超出最大重试次数触发熔断
        watch["phase"] = "CIRCUIT_BROKEN"
        save_watch_state(task_dir, watch)
        print("[触发熔断] 已达最大执行/验收重试上限，唤醒架构师汇总诊断...")
        err_History = "\n\n".join(
            f"=== {p.name} ===\n{p.read_text(encoding='utf-8-sig')}"
            for p in sorted(state_dir.glob("err_attempt_*.log"))
        )
        run_agy_agent(
            role="architect_diagnose",
            model=getattr(args, "architect_model", MODEL_ARCHITECT),
            thinking="high",
            system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
            instruction=(
                f"MODE = DIAGNOSE\n连续 {max_retries} 次执行或结果验收失败触发熔断，请综合报错与审核记录输出 03_escalation.md。\n\n"
                f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
                f"{err_History}"
            ),
            task_dir=task_dir,
            agy_bin=args.agy_bin,
            agy_mode=args.agy_mode,
            expected_output_file=escalation_file,
        )
        sys.exit(1)
    finally:
        if bridge is not None:
            bridge.close()



# =====================================================================================
# 6.5 CNS 顶刊美工 Agent（可学习、自我更新本地审美记忆库 + 多方案图表生成与拉回）与学术争辩命令
# =====================================================================================

DEFAULT_CNS_PLAYBOOK_SEED = """# CNS 顶刊生信与演化生物学图表审美手册（本地持久自演进知识库）

> 本文件由 `bio-visual-designer` 在本地自动读取与持续更新。用户的历史审美指正具有最高优先级。

## 一、用户个人审美偏好与历史修正法则（最高优先级，按反馈持续自动更新）
- 默认偏好高信息密度、逻辑自洽、一眼能看懂生物学效应方向与演化格局的顶刊排版，拒绝花哨无信息量的装饰。
- 统计呈现必须同时展示效应量（Effect Size）、不确定性（95% CI / IQR）与样本量 `n`，绝不只标裸星号（`*`）。

## 二、CNS 顶刊物理版式与排版硬规范
- **标准栏宽**：单栏 `88 mm`（`3.46 in`），1.5 栏 `120 mm`（`4.72 in`），双栏 `180 mm`（`7.09 in`）；字号按最终印刷尺寸 1:1 设定，严禁先画巨幅大图再等比缩成蚂蚁字。
- **字号与字体层级**：无衬线字体（`Arial` / `Helvetica`）；面板角标 `a, b, c` 使用 `8-9 pt Bold` 小写字母；坐标轴标题 `7 pt`，刻度与图例文字 `6 pt`；物种拉丁学名与基因符号按规范使用斜体。
- **线条与去噪**：坐标轴与误差线宽 `0.5-0.75 pt`；使用 `theme_classic()` 或克制的 `theme_bw()`（去除多余背景灰底与次级网格线）；仅想缩放视野时强制使用 `coord_cartesian()`，严禁用 `ylim()` 删掉离群数据点。
- **三件套同步输出**：每套展示方案必须同时落盘：（1）可编辑矢量图 `.pdf`（或 `.svg`）、（2）`300 DPI` `.png` 预览图、（3）精确对应的绘图底层数据表 `.plot_data.tsv`。
- **色彩规范**：默认采用色盲安全且印刷友好的克制色盘（NPG / AAAS / Okabe-Ito / Viridis / 蓝-白-砖红发散色阶），严禁高饱和彩虹色（jet/rainbow）与红绿对比；颜色映射必须有固定语义（同一类群/器官跨面板保持同一颜色）。

## 三、生信与演化生物学多视角图形映射策略（每次至少给出 2~3 种互补展示方案）
- **跨物种/系统发育特征比较**：方案 A 用“系统发育树对齐点阵/热图/脊线组合图”（左树右多维特征，点大小编码比例、色阶编码效应量）；方案 B 用“考虑系统发育对比的祖先状态或支系效应森林图”；方案 C 用“关键离群支系/基因家族结构局部放大图”。
- **差异表达/印记/表观遗传定量**：方案 A 用“雨云图/蜂群散点 + 中位数箱线组合图”（拒绝掩盖双峰分布的均值±SEM炸药柱状图）；方案 B 用“双向效应量-置信度图（MA / Volcano + 确定性规则标注 Top 效应与边界基因）”；方案 C 用“基因组局部 Track / 侧翼信号曲线（带置信带 ribbon）”。
- **多阶段过滤/质控与模型评估**：方案 A 用“样本与位点留存瀑布/桑基或分面分布对比”；方案 B 用“PR-AUC / ROC / 校准曲线 + 折间方差带（4-fold/5-fold 每折细线 + 均值粗线）”。

## 四、CNS 顶刊案例拆解与方法学沉淀库（由 learn-viz 与实战持续追加）
- [初始基线] Nature / MBE 比较基因组学多面板惯例：主图聚焦“演化假说与核心效应方向”，将样本量、过滤阈值和检验统计量直接内嵌于面板副标题或角落注释框，减少读者翻找正文 Methods 的负担。
"""


def resolve_visual_memory_dir(prompts_dir: Path) -> Path:
    """定位本地持久化美工审美记忆目录（默认位于 lrw-bio-orchestrator/visual-memory/）"""
    skill_dir = SCRIPT_ROOT.parent
    vm_dir = (skill_dir / "visual-memory").resolve()
    vm_dir.mkdir(parents=True, exist_ok=True)
    playbook = vm_dir / "cns_style_playbook.md"
    archive_log = vm_dir / "design_archive_log.md"
    if not playbook.is_file():
        write_text_utf8_lf(playbook, DEFAULT_CNS_PLAYBOOK_SEED)
    if not archive_log.is_file():
        write_text_utf8_lf(archive_log, "# 本地生信美工出图与审美反思归档账本\n\n")
    return vm_dir


def apply_visual_memory_updates(raw_output: str, vm_dir: Path) -> tuple[bool, bool]:
    """解析美工 Agent 输出中的 === PLAYBOOK_UPDATE === 与 === DESIGN_ARCHIVE_ENTRY === 并持久化到本地"""
    playbook = vm_dir / "cns_style_playbook.md"
    archive_log = vm_dir / "design_archive_log.md"
    updated_pb = False
    updated_arch = False

    m_pb = re.search(
        r"===\s*PLAYBOOK_UPDATE\s*===\s*\n(.*?)(?=\n===\s*[A-Z0-9_]+\s*===|\Z)",
        raw_output,
        re.S,
    )
    if m_pb:
        new_pb = m_pb.group(1).strip().strip("`")
        # 要求完整有效的手册结构才覆盖，若只是增量规则条目则自动追加到第一章节
        if "## 一、" in new_pb and "## 二、" in new_pb:
            write_text_utf8_lf(playbook, new_pb.rstrip() + "\n")
            updated_pb = True
        elif new_pb:
            cur = playbook.read_text(encoding="utf-8-sig")
            marker = "## 二、"
            entry_lines = "\n".join(
                ln if ln.strip().startswith("-") else f"- [{now_iso()[:10]}] {ln.strip()}"
                for ln in new_pb.splitlines() if ln.strip()
            )
            if marker in cur:
                head, tail = cur.split(marker, 1)
                write_text_utf8_lf(playbook, f"{head.rstrip()}\n{entry_lines}\n\n{marker}{tail}")
            else:
                write_text_utf8_lf(playbook, f"{cur.rstrip()}\n\n{entry_lines}\n")
            updated_pb = True

    m_arch = re.search(
        r"===\s*DESIGN_ARCHIVE_ENTRY\s*===\s*\n(.*?)(?=\n===\s*[A-Z0-9_]+\s*===|\Z)",
        raw_output,
        re.S,
    )
    if m_arch:
        entry = m_arch.group(1).strip()
        if entry:
            prev = archive_log.read_text(encoding="utf-8-sig")
            write_text_utf8_lf(archive_log, f"{prev.rstrip()}\n\n## [{now_iso()}]\n{entry}\n")
            updated_arch = True

    return updated_pb, updated_arch


def run_visual_designer_workflow(
    *,
    task_dir: Path,
    args: argparse.Namespace,
    bridge: LrwMcpBridge | None = None,
    ws_info: dict[str, Any] | None = None,
) -> None:
    """
    唤醒 CNS 美工 Agent (Helium ExHigh)：
    1. 读取本地持久审美记忆库 visual-memory/cns_style_playbook.md；
    2. 读取真实产出探针 state/probe_summary.txt、01_spec.md、02_audit_result.md 与 README.md；
    3. 针对数据特征设计并执行 2~3 套互补的 CNS 顶刊可视化脚本（远端绘图自动下载回本地 figures/）；
    4. 将本次审美决策及用户反馈永久更新归档至本地 visual-memory/ 与任务 figures/VISUAL_DESIGN_NOTES.md。
    """
    task_dir = task_dir.resolve()
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    vm_dir = resolve_visual_memory_dir(prompts_dir)
    playbook_file = vm_dir / "cns_style_playbook.md"
    archive_file = vm_dir / "design_archive_log.md"

    watch = load_watch_state(task_dir)
    spec_file = task_dir / "01_spec.md"
    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    target = build_effective_target(task_dir, spec_meta, {}, watch.get("target"))
    server_doc = resolve_server_doc_path(servers_dir, target["server_doc"], target["backend"])

    probe_txt = (task_dir / "state" / "probe_summary.txt").read_text(encoding="utf-8-sig") if (task_dir / "state" / "probe_summary.txt").is_file() else "(尚无探针摘要)"
    audit_txt = (task_dir / "02_audit_result.md").read_text(encoding="utf-8-sig") if (task_dir / "02_audit_result.md").is_file() else ""
    readme_txt = (task_dir / "README.md").read_text(encoding="utf-8-sig") if (task_dir / "README.md").is_file() else ""
    srv_txt = server_doc.read_text(encoding="utf-8-sig") if server_doc.is_file() else ""
    feedback = getattr(args, "feedback", None) or ""

    recent_arch = "\n".join(archive_file.read_text(encoding="utf-8-sig").splitlines()[-60:])
    viz_model = getattr(args, "viz_model", MODEL_VISUAL_DESIGNER)
    viz_thinking = AGY_EXHIGH_FLAG if _is_helium_model(viz_model) else "high"

    viz_notes_out = task_dir / "figures" / "VISUAL_DESIGN_NOTES.md"
    viz_notes_out.parent.mkdir(parents=True, exist_ok=True)

    instruction = (
        f"MODE = DESIGN_AND_PLOT\n"
        f"目标执行后端: BACKEND={target['backend']}\n"
        + (f"【用户最新审美要求/修改反馈（必须优先满足并同步更新至 PLAYBOOK_UPDATE）】:\n{feedback}\n\n" if feedback else "")
        + "请基于下方真实结果数据与本地 CNS 审美手册，在 `scripts/viz_run.py` 或 `scripts/viz_run.R`（远程 lrw 请提供统一入口 `scripts/viz_run.sh` 调用对应 Rscript/python3 绝对路径，将所有 PDF/PNG/plot_data.tsv 输出到当前工作目录 `results/figures/` 下）中编写 2~3 套不同呈现维度的 CNS 顶刊级可视化方案，"
        "并在输出文本中包含 `=== VISUAL_RATIONALE ===`、`=== DESIGN_ARCHIVE_ENTRY ===`"
        + (" 以及更新后的 `=== PLAYBOOK_UPDATE ===`" if feedback else "（如有新审美提炼可附 `=== PLAYBOOK_UPDATE ===`）")
        + "。\n\n"
        f"=== 本地持久审美手册 (cns_style_playbook.md) ===\n{playbook_file.read_text(encoding='utf-8-sig')}\n\n"
        f"=== 近期出图经验归档尾部 ===\n{recent_arch}\n\n"
        f"=== 目标环境已验证软件档案 ({server_doc.name}) ===\n{srv_txt}\n\n"
        f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig') if spec_file.is_file() else ''}\n\n"
        f"=== 02_audit_result.md / README.md ===\n{audit_txt}\n{readme_txt[:3000]}\n\n"
        f"=== 真实输出文件与表头抽样探针 (probe_summary.txt) ===\n{probe_txt}"
    )

    raw_out = run_agy_agent(
        role="visual_designer",  # 独立角色名，避免覆盖工程师记录，仍支持自动解包 === FILE: scripts/... ===
        model=viz_model,
        thinking=viz_thinking,
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "visual_designer"),
        instruction=instruction,
        delta_instruction=(
            "MODE = DESIGN_AND_PLOT (续聊迭代)\n"
            f"目标执行后端: BACKEND={target['backend']}\n"
            + (f"【用户最新审美要求/改图指令（优先满足并同步输出 PLAYBOOK_UPDATE）】:\n{feedback}\n\n" if feedback else "请基于最新结果检查并优化当前可视化方案。\n\n")
            + "请继续输出 `=== VISUAL_RATIONALE ===`、`=== DESIGN_ARCHIVE_ENTRY ===`"
            + (" 以及 `=== PLAYBOOK_UPDATE ===`" if feedback else "")
            + f"。\n锚点路径（若历史已压缩或规则已外部更新请先回读）: playbook={playbook_file} | spec={spec_file} | probe={task_dir / 'state' / 'probe_summary.txt'} | figures={viz_notes_out.parent}"
        ),
        session_key="visual_designer",
        watch=watch,
        task_dir=task_dir,
        agy_bin=args.agy_bin,
        agy_mode=args.agy_mode,
    )

    if raw_out:
        write_text_utf8_lf(viz_notes_out, raw_out + "\n")
        pb_ok, ar_ok = apply_visual_memory_updates(raw_out, vm_dir)
        if pb_ok:
            print(f"[美工自学习] 已根据本次反馈更新本地审美手册: {playbook_file}")
        if ar_ok:
            print(f"[美工归档] 已将本次多方案展示理解沉淀至本地账本: {archive_file}")

    # 自动执行绘图脚本并将图表归集至本地 <task_dir>/figures/
    scripts_dir = task_dir / "scripts"
    if target["backend"] == "local":
        work_dir = (task_dir / target["work_subdir"]).resolve()
        (work_dir / "results" / "figures").mkdir(parents=True, exist_ok=True)
        viz_cmd: list[str] | None = None
        if (scripts_dir / "viz_run.py").is_file():
            viz_cmd = [sys.executable, str((scripts_dir / "viz_run.py").resolve())]
        elif (scripts_dir / "viz_run.R").is_file() and shutil.which("Rscript"):
            viz_cmd = [shutil.which("Rscript") or "Rscript", str((scripts_dir / "viz_run.R").resolve())]
        elif (scripts_dir / "viz_run.sh").is_file() and shutil.which("bash"):
            viz_cmd = [shutil.which("bash") or "bash", str((scripts_dir / "viz_run.sh").resolve())]
        if viz_cmd:
            vres = subprocess.run(viz_cmd, cwd=work_dir, env=utf8_child_env(), capture_output=True, text=False)
            if vres.returncode != 0:
                print(f"[美工绘图警告] 本地绘图脚本返回非零 ({vres.returncode}):\n{decode_bytes_safe(vres.stderr)[:800]}")
            else:
                for fig in sorted((work_dir / "results" / "figures").glob("*")):
                    if fig.is_file():
                        shutil.copy2(fig, viz_notes_out.parent / fig.name)
                print(f"[美工出图完成] 多方案图表与底层绘图数据已归档至: {viz_notes_out.parent}")
    else:
        own_bridge = False
        if bridge is None:
            bridge = LrwMcpBridge(args.mcp_bin)
            own_bridge = True
        try:
            if not ws_info:
                ws_info = bridge.ensure_workspace_ready(target["workspace"], allow_login_popup=True)
            ws_id = str(ws_info["workspace_id"])
            rel_dir = target["work_subdir"].strip("/")
            viz_files = [p for p in list_clean_script_files(scripts_dir) if p.name.startswith("viz_")]
            for vf in viz_files:
                bridge.call_tool("workspace_write_file", {
                    "workspace_id": ws_id,
                    "relative_path": f"{rel_dir}/scripts/{vf.name}",
                    "local_path": str(vf.resolve()),
                    "transport": "auto",
                })
            if (scripts_dir / "viz_run.sh").is_file():
                r_root = str(ws_info.get("remote_work_dir", "")).rstrip("/")
                abs_rdir = f"{r_root}/{rel_dir}" if r_root else rel_dir
                list_marker = "LRW_FIG_FILE:"
                v_cmd = (
                    f"cd {shlex.quote(abs_rdir)} && mkdir -p results/figures && "
                    f"export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 && "
                    f"LC_ALL=C awk 'NR==1{{sub(/^\\357\\273\\277/,\"\")}} {{sub(/\\r$/,\"\"); print}}' scripts/viz_run.sh > logs/._viz_lf.sh && "
                    f"bash logs/._viz_lf.sh && "
                    f"find results/figures -maxdepth 2 -type f | while IFS= read -r ff; do echo '{list_marker}'\"$ff\"; done"
                )
                node_mode = str(ws_info.get("node_execution_mode") or "submit_only")
                r_args: dict[str, Any] = {"workspace_id": ws_id, "command": v_cmd, "background": False, "timeout_sec": 300}
                if node_mode in ("direct_compute", "single_server"):
                    r_args["force"] = "direct"
                else:
                    r_args["force"] = "cluster"
                vres = bridge.call_tool("workspace_run", r_args)
                vout = str((vres.get("result") or {}).get("stdout") or "")
                for ln in vout.splitlines():
                    if ln.startswith(list_marker):
                        r_rel = f"{rel_dir}/{ln[len(list_marker):].strip()}"
                        fname = Path(r_rel).name
                        bridge.call_tool("workspace_download_file", {
                            "workspace_id": ws_id,
                            "root": "work",
                            "relative_path": r_rel,
                            "local_path": str((viz_notes_out.parent / fname).resolve()),
                            "transport": "auto",
                        })
                print(f"[远程美工出图并回传完成] 图表已拉回本地: {viz_notes_out.parent}")
        finally:
            if own_bridge and bridge is not None:
                bridge.close()


def cmd_learn_viz(args: argparse.Namespace) -> None:
    """独立训练/更新美工 Agent 的本地审美手册（支持喂入 CNS 顶刊参考资料或用户个人审美指令）"""
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    vm_dir = resolve_visual_memory_dir(prompts_dir)
    playbook_file = vm_dir / "cns_style_playbook.md"

    ref_content = ""
    if args.ref_file:
        rp = Path(args.ref_file).expanduser().resolve()
        if not rp.is_file():
            raise RuntimeError(f"参考文件不存在: {rp}")
        if rp.suffix.lower() in (".md", ".txt", ".r", ".py", ".tsv", ".csv", ".tex", ".html"):
            ref_content = f"=== 参考文件 ({rp.name}) ===\n" + read_text_utf8(rp, lossy=True)[:25000]
        else:
            ref_content = f"=== 参考文件路径（供读取分析） ===\n{rp}"

    if not args.feedback and not ref_content:
        print(f"当前本地审美手册路径: {playbook_file}\n请通过 --feedback \"你的审美要求\" 或 --ref-file <顶刊参考笔记/脚本/文件> 传入学习内容。")
        return

    viz_model = getattr(args, "viz_model", MODEL_VISUAL_DESIGNER)
    viz_thinking = AGY_EXHIGH_FLAG if _is_helium_model(viz_model) else "high"
    instruction = (
        "MODE = LEARN_AND_UPDATE_PLAYBOOK\n"
        f"主题说明: {args.topic or '通用生信与CNS顶刊可视化审美升级'}\n"
        + (f"用户直接下达的审美规则/修正要求（最高优先级，必须合并且覆盖旧冲突项）:\n{args.feedback}\n\n" if args.feedback else "")
        + (f"{ref_content}\n\n" if ref_content else "")
        + "请深入拆解上述输入中的视觉编码逻辑、版式配色规律与生物学叙事技巧，直接输出包含 `=== PLAYBOOK_UPDATE ===`（更新后的完整手册或新增高优规则条目）以及 `=== DESIGN_ARCHIVE_ENTRY ===`（本次学习心得归档）的文本。\n\n"
        f"=== 当前本地审美手册 (cns_style_playbook.md) ===\n{playbook_file.read_text(encoding='utf-8-sig')}"
    )
    raw = run_agy_agent(
        role="visual_learn",
        model=viz_model,
        thinking=viz_thinking,
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "visual_designer"),
        instruction=instruction,
        task_dir=vm_dir,
        agy_bin=args.agy_bin,
        agy_mode=args.agy_mode,
    )
    pb_ok, ar_ok = apply_visual_memory_updates(raw, vm_dir)
    print(f"[美工审美库已更新] playbook_updated={pb_ok}, archive_logged={ar_ok} -> {playbook_file}")


def cmd_debate(args: argparse.Namespace) -> None:
    """与总架构师围绕 00_request.md / 01_debate.md 进行多轮平等学术讨论与争辩"""
    task_dir = Path(args.task_dir).resolve()
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    debate_file = task_dir / "01_debate.md"
    spec_file = task_dir / "01_spec.md"
    req_file = task_dir / "00_request.md"
    watch = load_watch_state(task_dir)

    if not req_file.is_file():
        raise RuntimeError(f"缺少 00_request.md: {req_file}")

    prev = debate_file.read_text(encoding="utf-8-sig") if debate_file.is_file() else "# 架构师立项质疑与学术争辩记录\n"
    tag = " (研究者声明知晓风险，要求备案架构师异议后强制立项)" if args.force_accept_risk else ""
    prev = prev.rstrip() + f"\n\n## [研究者回应/争辩 @ {now_iso()}]{tag}\n{args.message}\n"
    write_text_utf8_lf(debate_file, prev)

    saved_tgt = watch.get("target") or {}
    pref_doc = saved_tgt.get("server_doc") or (
        "local" if saved_tgt.get("backend") == "local" else saved_tgt.get("workspace")
    )
    docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)
    hint_block = "\n".join(f"- {k.upper()}: {v}" for k, v in saved_tgt.items() if v) or "(按环境档案自动匹配)"

    spec_file.unlink(missing_ok=True)
    debate_note = (
        "研究者已显式传入 --force-accept-risk 签署风险知情放行：请停止阻断，输出正式 `01_spec.md`，但必须在第 1 节原样保留【架构师异议与强行放行风险备案】，绝不粉饰潜在统计或生物学缺陷。\n"
        if args.force_accept_risk
        else "请以平等学术同行身份审视研究者的回应：若其辩解在方法学、统计功效或对照设计上依然站不住脚，请继续首行输出 `STATUS: DEBATE` 与其据理力争，绝不盲从！仅当科学硬伤已消除、且目标/大方向与核心分析流程及方法细节（每步做什么、工具/统计模型原理、关键参数/阈值、归一化与过滤选择及替代做法差异）均已用直白语言带研究者讨论透并获确认时，才输出正式 `01_spec.md`；否则继续输出 `STATUS: DEBATE`（每轮 1～3 个要点）。\n"
    )
    run_agy_agent(
        role="architect_debate",
        model=args.architect_model,
        thinking="high",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
        instruction=(
            "MODE = PLAN\n"
            + debate_note
            + f"目标配置参考:\n{hint_block}\n\n"
            + f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}\n\n"
            + f"=== 01_debate.md (完整争辩上下文) ===\n{debate_file.read_text(encoding='utf-8-sig')}\n\n"
            + docs_text
        ),
        delta_instruction=(
            "MODE = PLAN (续聊增量)\n"
            + debate_note
            + f"目标配置参考:\n{hint_block}\n\n"
            + f"=== 研究者本轮回应 ===\n{args.message}\n\n"
            + f"完整记录路径（若历史已压缩请先回读）: {req_file} | {debate_file}"
        ),
        session_key="architect",
        watch=watch,
        task_dir=task_dir,
        agy_bin=args.agy_bin,
        agy_mode=args.agy_mode,
        expected_output_file=spec_file,
    )

    first = read_first_status_line(spec_file)
    if first.startswith(("STATUS: DEBATE", "NEED_DEBATE:", "NEED_HUMAN:")):
        body = spec_file.read_text(encoding="utf-8-sig").strip()
        spec_file.unlink(missing_ok=True)
        write_text_utf8_lf(debate_file, debate_file.read_text(encoding="utf-8-sig").rstrip() + f"\n\n## [架构师追问/反驳 @ {now_iso()}]\n{body}\n")
        watch["phase"] = "DEBATING"
        save_watch_state(task_dir, watch)
        print(f"\n================ 架构师继续争辩 ================\n{body}\n" + "=" * 48)
        print(f"你可以继续运行 `python daemon_runner.py debate {task_dir} -m \"...\"` 回应，或加 `--force-accept-risk` 备案后强制推进。")
    else:
        watch["phase"] = "SPEC_READY"
        save_watch_state(task_dir, watch)
        print(f"[达成学术共识，已生成正式立项规格书] {spec_file}")
        if args.auto_continue:
            execute_workflow(task_dir, args, is_resume=False)


# =====================================================================================
# 7. 状态查看 (`status`)、工作区自检 (`workspaces`) 与取消任务 (`cancel`)
# =====================================================================================


def inspect_single_task_status(
    task_dir: Path,
    mcp_bin: str | None,
    tail_lines: int = 30,
    allow_login: bool = False,
) -> dict[str, Any]:
    watch = load_watch_state(task_dir)
    phase = watch.get("phase", "INIT")
    receipt = watch.get("receipt")
    live_info: dict[str, Any] = {}

    if receipt and phase in ("RUNNING", "UNKNOWN_NEEDS_CHECK"):
        if receipt.get("backend") == "local":
            live_info = query_local_job_once(receipt, tail_lines=tail_lines)
            if live_info.get("done"):
                watch["last_poll"] = {"checked_at": now_iso(), "status": live_info["status"]}
                save_watch_state(task_dir, watch)
        elif receipt.get("backend") == "lrw":
            try:
                with LrwMcpBridge(mcp_bin) as bridge:
                    bridge.ensure_workspace_ready(str(receipt["workspace_id"]), allow_login_popup=allow_login)
                    live_info = query_lrw_job_once(bridge, receipt, tail_lines=tail_lines)
                    watch["last_poll"] = {
                        "checked_at": now_iso(),
                        "status": live_info.get("status"),
                        "hostname": live_info.get("hostname"),
                        "signatures": live_info.get("signatures", []),
                    }
                    save_watch_state(task_dir, watch)
            except Exception as exc:
                live_info = {"live_query_note": str(exc)}

    return {"task": task_dir.name, "watch": watch, "live": live_info}


def cmd_status(args: argparse.Namespace) -> None:
    if args.task_dir and not args.all:
        tdir = Path(args.task_dir).resolve()
        info = inspect_single_task_status(
            tdir, args.mcp_bin, tail_lines=args.tail, allow_login=not args.no_login
        )
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return

        w = info["watch"]
        tgt = w.get("target") or {}
        rec = w.get("receipt") or {}
        live = info["live"]
        hid = rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-"
        print(f"任务目录 : {tdir}")
        print(f"当前阶段 : {w.get('phase')} (轮次 attempt={w.get('attempt', 0)}, 更新于 {w.get('updated_at')})")
        print(f"目标后端 : backend={tgt.get('backend', '-')} | workspace={tgt.get('workspace', '-')} | route={tgt.get('lrw_route', '-')}")
        print(f"运行句柄 : type={rec.get('handle_type', '-')} | id={hid} | node={live.get('hostname') or rec.get('compute_node') or '-'}")
        if rec.get("handle_type") == "scheduler_array":
            print(
                f"阵列信息 : tasks={rec.get('array_tasks') or '-'} | parallel={rec.get('array_parallel') or '-'} | "
                f"cpu/task={rec.get('cpu_per_task') or '-'} | run={rec.get('run_relative') or '-'}"
            )
        if w.get("approved_sha256"):
            print(f"签发哈希 : {w['approved_sha256'][:16]}...")
        if live:
            if "live_query_note" in live:
                print(f"实时查询 : {live['live_query_note']}")
            else:
                print(
                    f"实时状态 : status={live.get('status')} | done={live.get('done')} | "
                    f"exit_code={live.get('exit_code')} | signatures={live.get('signatures', [])}"
                )
                if live.get("done") and w.get("phase") == "RUNNING":
                    print(f"下一步   : 任务已跑完，运行 `python daemon_runner.py resume {tdir}` 即可采集探针并验收归档。")
                if live.get("stderr_tail"):
                    print(f"\n--- STDERR 最近 {args.tail} 行 ---\n{live['stderr_tail']}")
                if live.get("stdout_tail"):
                    print(f"\n--- STDOUT 最近 {args.tail} 行 ---\n{live['stdout_tail']}")
        return

    root = Path(args.tasks_root).resolve()
    if not root.is_dir():
        print(f"未找到任务汇总目录: {root}")
        return
    task_dirs = [
        p for p in sorted(root.iterdir())
        if p.is_dir() and ((p / "00_request.md").is_file() or (p / "01_spec.md").is_file() or (p / "state" / "job_watch.json").is_file())
    ]
    rows = [
        inspect_single_task_status(td, args.mcp_bin, tail_lines=10, allow_login=False)
        for td in task_dirs
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    print(f"{'TASK':<26} {'PHASE':<22} {'BACKEND':<8} {'TARGET':<16} {'LIVE/HANDLE':<24} {'ATT':<4}")
    print("-" * 104)
    for r in rows:
        w = r["watch"]
        tgt = w.get("target") or {}
        rec = w.get("receipt") or {}
        live = r["live"]
        hid = rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-"
        hid_short = str(hid)[:12]
        live_tag = f"{live.get('status')}:{hid_short}" if live.get("status") else str(hid_short)
        print(
            f"{r['task'][:25]:<26} {str(w.get('phase', 'INIT'))[:21]:<22} "
            f"{str(tgt.get('backend', '-')):<8} {str(tgt.get('workspace', '-'))[:15]:<16} "
            f"{live_tag[:23]:<24} {str(w.get('attempt', 0)):<4}"
        )


def cmd_workspaces(args: argparse.Namespace) -> None:
    mcp_path = discover_lrw_mcp_binary(args.mcp_bin)
    agy_head = split_cli_command(args.agy_bin)[0]
    agy_found = shutil.which(agy_head) or (agy_head if Path(agy_head).is_file() else None)
    print("=== 1. 本地执行环境 (backend=local) ===")
    print(f"  操作系统          : {platform.system()} ({platform.machine()})")
    print(f"  Python 解释器     : {sys.executable}")
    print(f"  标准流编码        : stdout={getattr(sys.stdout, 'encoding', None)}, stderr={getattr(sys.stderr, 'encoding', None)}")
    print(f"  本地 Bash         : {shutil.which('bash') or '(未检测到，本地模式请使用 run.py 或 run.ps1)'}")
    print(f"  AGY CLI           : {agy_found or f'(未在 PATH 检测到 {args.agy_bin}，可通过 --agy-bin 指定)'}")
    arch_id, _ = resolve_agy_model_and_effort(args.architect_model, "high")
    eng_id, _ = resolve_agy_model_and_effort(args.engineer_model, AGY_EXHIGH_FLAG if _is_helium_model(args.engineer_model) else "medium")
    rev_id, _ = resolve_agy_model_and_effort(args.reviewer_model, "medium")
    aud_id, _ = resolve_agy_model_and_effort(args.auditor_model, "high")
    viz_id, _ = resolve_agy_model_and_effort(args.viz_model, AGY_EXHIGH_FLAG)
    print(f"  模型映射(默认)    : architect={arch_id}, engineer={eng_id}, reviewer={rev_id}+, auditor={aud_id}, viz={viz_id}")
    print(f"  lrworkspace-mcp   : {mcp_path or '(未检测到，可通过 --mcp-bin 或 LRWORKSPACE_MCP_BIN 指定)'}")

    print("\n=== 2. 远程已注册工作区 (backend=lrw) ===")
    if not mcp_path:
        print("  无法查询：未定位到 lrworkspace-mcp 可执行文件。")
        return
    with LrwMcpBridge(mcp_path) as bridge:
        items = bridge.list_workspaces_detailed()
        if not items:
            print("  当前尚未注册任何远程工作区（可先用 `rw init ...` 或在桌面客户端登录创建）。")
            return
        for w in items:
            print(
                f"  - 名称: {w.get('name')} | UUID: {w.get('workspace_id')}\n"
                f"    主机: {w.get('remote_host')} | work根: {w.get('remote_work_dir')}\n"
                f"    模式: {w.get('node_execution_mode')} | 调度器: {w.get('scheduler')} | "
                f"已授权: {w.get('authorized')} | 认证就绪: {w.get('authentication_ready')}"
            )


def cmd_cancel(args: argparse.Namespace) -> None:
    tdir = Path(args.task_dir).resolve()
    watch = load_watch_state(tdir)
    rec = watch.get("receipt")
    if not rec:
        print("该任务尚无已启动的运行句柄。")
        return

    if rec.get("backend") == "local":
        pid = int(rec.get("pid", 0))
        terminate_local_pid(pid)
        print(f"[已终止本地进程组] PID={pid}")
    elif rec.get("backend") == "lrw":
        with LrwMcpBridge(args.mcp_bin) as bridge:
            ws_id = str(rec["workspace_id"])
            bridge.ensure_workspace_ready(ws_id, allow_login_popup=True)
            if rec.get("handle_type") in ("scheduler_job", "scheduler_array"):
                res = bridge.call_tool("workspace_slurm_cancel", {"workspace_id": ws_id, "job_id": str(rec["job_id"])})
                label = "远程调度作业阵列" if rec.get("handle_type") == "scheduler_array" else "远程调度作业"
                print(f"[已取消{label}] {json.dumps(res, ensure_ascii=False)}")
            else:
                print(
                    f"[提示] 该任务为远端独立后台 SSH 任务 (task_id={rec.get('task_id')}, "
                    f"node={rec.get('compute_node')})。本地状态已标记为 CANCELLED；"
                    "如需强杀远端进程，请在确认 PID 后登录对应计算节点处理。"
                )

    watch["phase"] = "CANCELLED"
    save_watch_state(tdir, watch)


def cmd_watch_array(args: argparse.Namespace) -> None:
    """附着监控一个已通过 workspace_submit 提交的 Slurm/PBS 作业阵列，完成后按 --post-action 决定退出、审计或续跑"""
    tdir = Path(args.task_dir).resolve()
    tdir.mkdir(parents=True, exist_ok=True)
    state_dir = tdir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    prompts_dir = resolve_dir_default(args.prompts_dir, "agents")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    watch = load_watch_state(tdir)
    saved_target = dict(watch.get("target") or {})

    spec_file = tdir / "01_spec.md"
    hash_lock_file = state_dir / "approved.sha256"
    scripts_dir = tdir / "scripts"
    post_action = str(args.post_action or "none").lower()

    if post_action == "resume":
        if not spec_file.is_file() or not hash_lock_file.is_file():
            raise RuntimeError(
                "--post-action resume 需要任务目录中已存在 01_spec.md 与 state/approved.sha256；"
                "否则请改用 --post-action none 或 audit。"
            )
        cur_sha, _ = calc_scripts_sha256(scripts_dir)
        locked_sha = hash_lock_file.read_text(encoding="utf-8-sig").strip()
        if not cur_sha or cur_sha != locked_sha:
            raise RuntimeError("安全拦截：scripts/ 与 state/approved.sha256 不一致，拒绝在阵列完成后自动续跑。")
    elif post_action == "audit" and not spec_file.is_file():
        raise RuntimeError("--post-action audit 需要任务目录中已存在 01_spec.md。")

    ws_target = args.workspace or saved_target.get("workspace")
    if not ws_target or str(ws_target).lower() == "local":
        raise RuntimeError("watch-array 必须通过 --workspace 指定远程 lrworkspace 工作区名称或 UUID。")

    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    rel_dir = str(
        args.work_subdir
        or saved_target.get("work_subdir")
        or spec_meta.get("WORK_SUBDIR")
        or f"tasks/{tdir.name}"
    ).strip("/\\")
    run_rel = str(args.run_dir).replace("\\", "/").strip("/") if args.run_dir else None
    poll_sec = args.poll_interval or DEFAULT_POLL_LRW_SEC
    job_id = str(args.job_id).strip()
    if not job_id:
        raise RuntimeError("--job-id 不能为空。")

    effective_target = dict(saved_target) if saved_target else {
        "backend": "lrw",
        "workspace": str(ws_target),
        "server_doc": str(args.server_doc or spec_meta.get("SERVER_DOC") or ws_target),
        "work_subdir": rel_dir,
        "lrw_route": str(spec_meta.get("LRW_ROUTE") or "submit").lower(),
        "compute_node": None,
        "commands_file": "commands.txt",
        "batch": {},
    }

    with LrwMcpBridge(args.mcp_bin) as bridge:
        ws_info = bridge.ensure_workspace_ready(str(ws_target), allow_login_popup=True)
        ws_id = str(ws_info["workspace_id"])
        server_doc = resolve_server_doc_path(servers_dir, str(effective_target.get("server_doc") or ws_info.get("name") or ws_target), "lrw")

        receipt: dict[str, Any] = {
            "backend": "lrw",
            "handle_type": "scheduler_array",
            "workspace_id": ws_id,
            "workspace_name": ws_info.get("name"),
            "remote_host": ws_info.get("remote_host"),
            "rel_work_dir": rel_dir,
            "job_id": job_id,
            "execution_path": "attached_array",
            "run_relative": run_rel,
            "array_tasks": args.array_tasks,
            "array_parallel": args.array_parallel,
            "cpu_per_task": args.cpu_per_task,
            "scheduler": args.scheduler,
            "post_action": post_action,
            "attached_at": now_iso(),
        }

        # 启动前做一次快速探测，立即暴露无效 job_id / 认证问题
        init_snap = query_lrw_job_once(bridge, receipt, tail_lines=10)
        print(
            f"[已附着作业阵列] job_id={job_id} | workspace={ws_info.get('name')} | "
            f"status={init_snap.get('status')} | run={run_rel or '-'} | post_action={post_action}",
            flush=True,
        )

        old_rec = watch.get("receipt")
        if old_rec and (old_rec.get("job_id") != job_id or old_rec.get("handle_type") != "scheduler_array"):
            watch.setdefault("previous_receipts", []).append(old_rec)
        if not watch.get("target"):
            watch["target"] = effective_target
        watch["receipt"] = receipt
        watch["phase"] = "RUNNING"
        save_watch_state(tdir, watch)

        rc, log_summary = poll_active_job_loop(tdir, watch, bridge, poll_sec)
        err_log_file = state_dir / f"array_{re.sub(r'[^A-Za-z0-9_.-]+', '_', job_id)}.log"
        write_text_utf8_lf(err_log_file, log_summary)

        if rc != 0:
            watch["phase"] = "EXEC_FAILED"
            save_watch_state(tdir, watch)
            print(f"[异常] {tdir.name}: 作业阵列 {job_id} 结束但非零退出 (rc={rc})，日志已存至 {err_log_file.name}", flush=True)
            sys.exit(rc)

        watch.setdefault("completed_arrays", []).append({
            **receipt,
            "completed_at": now_iso(),
            "exit_code": 0,
        })

        if post_action == "none":
            watch["phase"] = "ARRAY_COMPLETED"
            save_watch_state(tdir, watch)
            print(f"[摘要] {tdir.name}: 作业阵列 {job_id} 已成功完成，摘要已存至 {err_log_file.name}", flush=True)
            return

        if post_action == "audit":
            verdict = harvest_and_audit(
                task_dir=tdir,
                auditor_model=args.auditor_model,
                watch=watch,
                target=effective_target,
                bridge=bridge,
                prompts_dir=prompts_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
            )
            if verdict == "STATUS: PASS":
                harvest_engineer_env_updates(scripts_dir, server_doc, effective_target, bridge, ws_info)
                if getattr(args, "with_viz", False):
                    run_visual_designer_workflow(task_dir=tdir, args=args, bridge=bridge, ws_info=ws_info)
                return
            watch["phase"] = "ESCALATED_DATA_ANOMALY" if verdict == "STATUS: ESCALATE_ARCHITECT" else "AUDIT_RETRY"
            save_watch_state(tdir, watch)
            print(f"[异常] {tdir.name}: 阵列 {job_id} 验收结果={verdict}，请查看 02_audit_result.md", flush=True)
            sys.exit(1)

        # post_action == "resume"：再次核验哈希锁后切换到 APPROVED，交由 execute_workflow(..., is_resume=True) 接续主流程
        cur_sha, _ = calc_scripts_sha256(scripts_dir)
        locked_sha = hash_lock_file.read_text(encoding="utf-8-sig").strip()
        if not cur_sha or cur_sha != locked_sha:
            watch["phase"] = "UNKNOWN_NEEDS_CHECK"
            save_watch_state(tdir, watch)
            raise RuntimeError("安全拦截：阵列完成时 scripts/ 与 state/approved.sha256 不一致，已停止自动续跑。")
        watch["receipt"] = None
        watch["phase"] = "APPROVED"
        save_watch_state(tdir, watch)

    print(f"[摘要] {tdir.name}: 作业阵列 {job_id} 已完成，自动接续 daemon_runner.py resume...", flush=True)
    args.skip_architect = True
    execute_workflow(tdir, args, is_resume=True)


# =====================================================================================
# 8. CLI 参数定义
# =====================================================================================


def add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--mcp-bin", default=None, help="显式指定 lrworkspace-mcp 可执行文件路径")
    p.add_argument("--agy-bin", default=os.environ.get("AGY_BIN", "agy"), help="显式指定 agy CLI 命令 (默认 agy)")
    p.add_argument("--agy-mode", choices=["stdin", "arg"], default="stdin", help="提示词传递方式 (默认 stdin 防命令行超长)")
    p.add_argument("--prompts-dir", default=None, help="Agent 定义目录 (默认自动定位 .agent/agents)")
    p.add_argument("--servers-dir", default=None, help="环境档案目录 (默认自动定位 servers/)")
    p.add_argument("--architect-model", default=MODEL_ARCHITECT, help=f"架构师模型 (默认 {MODEL_ARCHITECT})")
    p.add_argument("--engineer-model", default=MODEL_ENGINEER_BASE, help=f"生信工程师模型 (默认 {MODEL_ENGINEER_BASE}，固定 xhigh)")
    p.add_argument("--reviewer-model", default=MODEL_CODE_REVIEWER, help=f"代码审核员模型 (默认 {MODEL_CODE_REVIEWER}，与工程师跨底座异构)")
    p.add_argument("--auditor-model", default=MODEL_RESULT_AUDITOR, help=f"结果审核员模型 (默认 {MODEL_RESULT_AUDITOR})")
    p.add_argument("--viz-model", default=MODEL_VISUAL_DESIGNER, help=f"CNS 美工模型 (默认 {MODEL_VISUAL_DESIGNER} ExHigh)")
    p.add_argument("--allow-carbon-rescue", action="store_true", help="允许在最后一轮死锁时启用一次 Carbon High 特种救援（默认关闭以省额度与提速）")


def add_execution_override_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-i", "--interactive", action="store_true", help="启动前弹出交互式菜单显式选择本地/远程工作区与路由")
    p.add_argument("--backend", choices=["auto", "local", "lrw"], default="auto", help="显式指定执行后端: local(本机) 或 lrw(远程 lrworkspace)")
    p.add_argument("--workspace", default=None, help="lrw 模式下显式指定工作区名称或 UUID (如 research)")
    p.add_argument("--server-doc", default=None, help="显式指定 servers/ 下的环境文档名或路径 (如 local 或 hpc_lrw)")
    p.add_argument("--work-subdir", default=None, help="远端 work 根下的相对工作目录，或本地子目录")
    p.add_argument(
        "--lrw-route",
        choices=["auto", "ssh", "submit", "direct", "array"],
        default="auto",
        help="显式指定远程执行路径: auto(默认探测计算节点/回退队列), ssh(强制两跳计算节点), submit(强制提交Slurm/PBS), direct(单服务器), array(workspace_submit并行命令阵列)",
    )
    p.add_argument("--compute-node", default=None, help="lrw 两跳 SSH 模式下显式指定计算节点主机名")
    p.add_argument("--cpu", type=int, default=None, help="显式指定调度提交每任务 CPU 核数 (自动启用 batch 提交)")
    p.add_argument("--mem", default=None, help="显式指定调度提交内存 (如 32G)")
    p.add_argument("--time-limit", default=None, help="显式指定调度作业墙钟时限 (如 12:00:00)")
    p.add_argument("--partition", default=None, help="显式指定 Slurm 分区")
    p.add_argument("--queue", default=None, help="显式指定 PBS/Torque 队列")
    p.add_argument("--maxcpu", type=int, default=None, help="array 模式下限制总并发 CPU 上限")
    p.add_argument("--maxnum", type=int, default=None, help="array 模式下限制最大并发任务数")
    p.add_argument("--nodes", type=int, default=None, help="调度提交单任务节点数")
    p.add_argument("--ntasks", type=int, default=None, help="调度提交单任务 ntasks")
    p.add_argument("--outdir", default=None, help="workspace_submit 远端相对输出父目录 (默认 ._lrworkspace_jobs)")
    p.add_argument("--commands-file", default=None, help="array 模式下位于 scripts/ 内的命令清单文件名 (默认 commands.txt)")
    p.add_argument("--pbs-flavor", choices=["pbs-pro", "torque"], default=None, help="显式指定 PBS 方言 (pbs-pro 或 torque)")
    p.add_argument("--jobname", default=None, help="显式指定调度作业名")
    p.add_argument("--detach-after-submit", action="store_true", help="提交后台任务后立即退出不挂机等待，后续用 status 查看、resume 续跑")
    p.add_argument("--refresh-env", action="store_true", help="强制重新自动探测并更新目标服务器/本地环境档案")
    p.add_argument("--with-viz", action="store_true", help="结果审核 PASS 后自动唤醒 CNS 美工 Agent 生成多方案图表并沉淀审美记录")
    p.add_argument("--dry-run", action="store_true", help="仅走完立项->写码->零额度预检->异构代码审核->哈希上锁，不实际启动运行")
    p.add_argument("--skip-architect", action="store_true", help="已有手写 01_spec.md 时直接跳过架构师立项")
    p.add_argument("--poll-interval", type=int, default=None, help="状态轮询间隔秒数 (默认本地 10s，远程 60s)")
    p.add_argument("--max-exec-retries", type=int, default=DEFAULT_MAX_EXEC_RETRIES, help="最大运行/结果打回重试轮数 (默认 3)")
    p.add_argument("--max-static-reviews", type=int, default=DEFAULT_MAX_STATIC_REVIEWS, help="单轮提交前最大静态审核打回次数 (默认 4)")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="生信多 Agent 零 Token 守护编排器（适配本地 local 与远程 lrworkspace-mcp）",
    )
    add_common_flags(parser)
    sub = parser.add_subparsers(dest="subcmd")

    p_ws = sub.add_parser("workspaces", help="列出本机执行环境与所有已注册 lrworkspace 远程工作区状态")
    add_common_flags(p_ws)

    p_run = sub.add_parser("run", help="启动任务闭环（支持显式指定 --backend local|lrw 及路由/资源选项）")
    add_common_flags(p_run)
    p_run.add_argument("task_dir", help="任务目录路径（内含 00_request.md 或手写 01_spec.md）")
    add_execution_override_flags(p_run)

    p_res = sub.add_parser("resume", help="从 state/job_watch.json 断点续跑（接管已提交任务监控、探针验收或重修）")
    add_common_flags(p_res)
    p_res.add_argument("task_dir", help="任务目录路径")
    add_execution_override_flags(p_res)

    p_st = sub.add_parser("status", help="查看单个任务实时状态与日志尾部，或汇总扫描全部任务")
    add_common_flags(p_st)
    p_st.add_argument("task_dir", nargs="?", default=None, help="单个任务目录路径（省略则汇总扫描 --tasks-root）")
    p_st.add_argument("--all", action="store_true", help="汇总列出 --tasks-root 下所有任务状态")
    p_st.add_argument("--tasks-root", default="./tasks", help="批量扫描时的任务父目录 (默认 ./tasks)")
    p_st.add_argument("--tail", type=int, default=30, help="查看单任务时截取最新日志行数 (默认 30)")
    p_st.add_argument("--no-login", action="store_true", help="缺少密码会话时不弹出登录框，仅显示本地最后观测状态")
    p_st.add_argument("--json", action="store_true", help="以 JSON 格式输出状态")

    p_can = sub.add_parser("cancel", help="终止本地后台进程组或取消远程 Slurm/PBS 排队作业（含作业阵列）")
    add_common_flags(p_can)
    p_can.add_argument("task_dir", help="任务目录路径")

    p_wa = sub.add_parser("watch-array", help="附着监控已通过 workspace_submit 提交的 Slurm/PBS 作业阵列（零额度守护直至完成并可选续跑/终审）")
    add_common_flags(p_wa)
    p_wa.add_argument("task_dir", help="任务目录路径（将记录阵列句柄与完成状态至 state/job_watch.json）")
    p_wa.add_argument("--job-id", required=True, help="workspace_submit 返回的 Slurm/PBS 作业 ID")
    p_wa.add_argument("--run-dir", default=None, help="可选：workspace_submit 返回的 run_relative（如 ._lrworkspace_jobs/run.xxx）")
    p_wa.add_argument("--array-tasks", type=int, default=None, help="可选：阵列任务总数（仅作状态展示）")
    p_wa.add_argument("--array-parallel", type=int, default=None, help="可选：阵列并发度（仅作状态展示）")
    p_wa.add_argument("--cpu-per-task", type=int, default=None, help="可选：单任务 CPU 核数（仅作状态展示）")
    p_wa.add_argument("--scheduler", default=None, help="可选：调度器名称如 slurm/pbs（仅作状态展示）")
    p_wa.add_argument(
        "--post-action",
        choices=["none", "audit", "resume"],
        default="none",
        help="阵列成功结束后的动作: none(默认仅记状态退出), audit(只读探针并终审), resume(校验哈希锁后自动续跑主流程)",
    )
    add_execution_override_flags(p_wa)

    p_pe = sub.add_parser("probe-env", help="自动上机探测并更新 servers/*.md 集群/本地环境档案（日常 run 时也会自动触发）")
    add_common_flags(p_pe)
    p_pe.add_argument("--backend", choices=["local", "lrw"], default="lrw", help="探测目标: lrw 或 local")
    p_pe.add_argument("--workspace", default=None, help="远程 lrworkspace 工作区名称或 UUID")
    p_pe.add_argument("--tools", default="", help="额外重点探测的软件名（逗号分隔，如 codeml,mcscanx）")
    p_pe.add_argument("--paths", default="", help="额外重点探测的数据目录路径（逗号分隔）")

    p_deb = sub.add_parser("debate", help="回应或反驳架构师的立项质疑，支持多轮学术争辩直至达成共识或签署风险放行")
    add_common_flags(p_deb)
    p_deb.add_argument("task_dir", help="处于 DEBATING / NEED_HUMAN 状态的任务目录")
    p_deb.add_argument("-m", "--message", required=True, help="你的学术反驳、解释或补充信息")
    p_deb.add_argument("--force-accept-risk", action="store_true", help="明确知晓架构师指出的缺陷，要求在 01_spec.md 备案异议后强制立项")
    p_deb.add_argument("--auto-continue", action="store_true", help="达成共识生成 01_spec.md 后立即自动继续后续写码执行流程")
    add_execution_override_flags(p_deb)

    p_viz = sub.add_parser("viz", help="对已完成任务唤醒 CNS 美工 Agent 生成 2~3 套顶刊候选展示方案，并将审美理解归档本地")
    add_common_flags(p_viz)
    p_viz.add_argument("task_dir", help="已完成结果产出的任务目录")
    p_viz.add_argument("-f", "--feedback", default="", help="你的审美要求或改图指令（不仅用于本次重绘，还会永久更新进本地审美手册）")

    p_lv = sub.add_parser("learn-viz", help="喂入 CNS 顶刊参考文章/脚本或你的审美偏好，让美工 Agent 学习并永久更新本地审美知识库")
    add_common_flags(p_lv)
    p_lv.add_argument("-f", "--feedback", default="", help="希望美工永久记住的配色、版式、图形偏好或禁忌规则")
    p_lv.add_argument("-r", "--ref-file", default=None, help="供拆解学习的 CNS 顶刊参考笔记、绘图代码或文件路径")
    p_lv.add_argument("-t", "--topic", default="", help="本次学习的图表主题或数据类型说明")

    return parser


def main() -> None:
    configure_stdio_utf8()
    # 兼容旧习惯 `python daemon_runner.py tasks/xxx`（未写子命令且首参是目录时自动视为 run）
    argv = sys.argv[1:]
    known_subcmds = {"workspaces", "run", "resume", "status", "cancel", "watch-array", "probe-env", "debate", "viz", "learn-viz", "-h", "--help"}
    if argv and argv[0] not in known_subcmds and not argv[0].startswith("-") and Path(argv[0]).exists():
        argv = ["run", *argv]

    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.subcmd:
        parser.print_help()
        sys.exit(0)

    if args.subcmd == "workspaces":
        cmd_workspaces(args)
    elif args.subcmd == "run":
        execute_workflow(Path(args.task_dir), args, is_resume=False)
    elif args.subcmd == "resume":
        execute_workflow(Path(args.task_dir), args, is_resume=True)
    elif args.subcmd == "status":
        cmd_status(args)
    elif args.subcmd == "cancel":
        cmd_cancel(args)
    elif args.subcmd == "watch-array":
        cmd_watch_array(args)
    elif args.subcmd == "probe-env":
        sdir = resolve_dir_default(args.servers_dir, "servers")
        etools = [t.strip() for t in args.tools.split(",") if t.strip()]
        epaths = [p.strip() for p in args.paths.split(",") if p.strip()]
        if args.backend == "local":
            auto_probe_local_environment(sdir / "local.md", extra_tools=etools, extra_paths=epaths)
        else:
            with LrwMcpBridge(args.mcp_bin) as bridge:
                ws_target = args.workspace
                if not ws_target:
                    items = bridge.list_workspaces_detailed()
                    if not items:
                        raise RuntimeError("尚未注册任何 lrworkspace 远程工作区")
                    ws_target = str(items[0].get("name") or items[0].get("workspace_id"))
                winfo = bridge.ensure_workspace_ready(ws_target, allow_login_popup=True)
                doc_p = resolve_server_doc_path(sdir, str(winfo.get("name") or ws_target), "lrw")
                auto_probe_lrw_environment(bridge, winfo, doc_p, extra_tools=etools, extra_paths=epaths)
    elif args.subcmd == "debate":
        cmd_debate(args)
    elif args.subcmd == "viz":
        run_visual_designer_workflow(task_dir=Path(args.task_dir), args=args)
    elif args.subcmd == "learn-viz":
        cmd_learn_viz(args)


if __name__ == "__main__":
    main()