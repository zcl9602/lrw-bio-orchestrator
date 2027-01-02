"""核心常量、UTF-8 跨平台 I/O、模型映射、路径解析与 lrworkspace MCP 发现。"""

from __future__ import annotations

import datetime as dt
import json
import locale
import os
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any


MODEL_ARCHITECT = os.environ.get("AGY_MODEL_ARCHITECT", "neon")            # High: 科学质疑、与用户争辩、立项与熔断诊断


MODEL_CO_PI = os.environ.get("AGY_MODEL_CO_PI", "helium")                  # xhigh: 与 Neon High 架构师跨底座异构红队预审（最多 3 轮）


MODEL_ENGINEER_BASE = os.environ.get("AGY_MODEL_ENGINEER", "helium")       # xhigh: 平铺直白生信代码快速生成（默认不用 high）


MODEL_CODE_REVIEWER = os.environ.get("AGY_MODEL_REVIEWER", "neon")         # Medium -> High: 与 Helium 跨底座异构审码防同源盲区


MODEL_RESULT_AUDITOR = os.environ.get("AGY_MODEL_AUDITOR", "neon")         # High: 单轮终审生物学合理性与归档


MODEL_VISUAL_DESIGNER = os.environ.get("AGY_MODEL_VIZ", "helium")          # ExHigh: CNS 顶刊多方案图表设计与审美自更新


MODEL_CARBON_RESCUE = os.environ.get("AGY_MODEL_RESCUE", "carbon")         # 仅在显式开启 --allow-carbon-rescue 且终轮死锁时启用


AGY_EXHIGH_FLAG = os.environ.get("AGY_EXHIGH_TIER", "xhigh")               # AGY 超高思考档位名（xhigh；若传 exhigh 自动归一化）


AGY_MODEL_FAMILIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "neon": ("gemini-4-neon", ("low", "medium", "high", "xhigh")),
    "helium": ("gemini-helium", ("low", "medium", "high", "xhigh")),
    "carbon": ("gemini-4-carbon", ("low", "medium", "high")),
    "hydrogen": ("gemini-4-hydrogen", ("low", "medium", "high", "xhigh")),
}


AGY_TIER_SUFFIXES = ("-none", "-low", "-medium", "-high", "-xhigh", "-max")


DEFAULT_MAX_EXEC_RETRIES = 3


DEFAULT_MAX_STATIC_REVIEWS = 4


DEFAULT_MAX_CO_PI_ROUNDS = 3


DEFAULT_POLL_LOCAL_SEC = 10


DEFAULT_POLL_LRW_SEC = 60


DEFAULT_SESSION_CACHE_TTL_SEC = int(os.environ.get("AGY_SESSION_CACHE_TTL_SEC", "3300"))  # ~55 分钟，匹配 Prompt 缓存热窗口


DEFAULT_SESSION_MAX_TURNS = int(os.environ.get("AGY_SESSION_MAX_TURNS", "6"))  # 单会话连续续聊上限，防止长对话上下文雪球


DEFAULT_AGY_TURN_TIMEOUT_SEC = int(os.environ.get("AGY_TURN_TIMEOUT_SEC", "1800"))  # 单次 AGY CLI 轮次超时保护（默认 30 分钟）


DEFAULT_CODE_CONFIRM_TIMEOUT_SEC = int(os.environ.get("LRW_CODE_CONFIRM_TIMEOUT_SEC", "600"))  # 工程师代码走查默认等待用户 10 分钟，超时转架构师自动审核


SCRIPT_ROOT = Path(__file__).resolve().parent.parent


IS_WINDOWS = platform.system().lower().startswith("win")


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
    """为子进程注入跨平台 UTF-8 与确定性哈希种子环境变量（不破坏非 Python 程序）"""
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONHASHSEED", "42")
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
    """跨平台拆分命令字符串：Windows 上禁用 POSIX 反斜杠转义，避免损坏 C:\\Users\\...\\agy.exe 路径"""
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


_BASH_RUNNABLE_CACHE: dict[str, bool] = {}


def _probe_bash_runnable(bash_path: str) -> bool:
    """探测候选 bash 在当前进程/沙箱环境中是否真正可启动（过滤 Windows 沙箱下 MSYS NtCreateDirectoryObject 0xC0000022 等启动失败）。"""
    cached = _BASH_RUNNABLE_CACHE.get(bash_path)
    if cached is not None:
        return cached
    try:
        res = subprocess.run(
            [bash_path, "-n"],
            input=b":\n",
            capture_output=True,
            text=False,
            timeout=5,
        )
        ok = res.returncode == 0
    except Exception:
        ok = False
    _BASH_RUNNABLE_CACHE[bash_path] = ok
    return ok


def find_real_bash() -> str | None:
    """查找真实可用的 Bash（Windows 下跳过 WSL 占位符并自检可启动性，避免 MSYS 沙箱 0xC0000022 误报）。"""
    candidates: list[str] = []
    cand = shutil.which("bash")
    if cand and IS_WINDOWS:
        low = cand.replace("/", "\\").lower()
        if "\\windowsapps\\bash.exe" in low or "\\system32\\bash.exe" in low or "\\sysnative\\bash.exe" in low:
            cand = None
    if cand:
        candidates.append(cand)
    if IS_WINDOWS:
        for git_bash in (
            Path("C:/Program Files/Git/bin/bash.exe"),
            Path("C:/Program Files/Git/usr/bin/bash.exe"),
            Path("C:/Program Files (x86)/Git/bin/bash.exe"),
        ):
            if git_bash.is_file():
                s = str(git_bash)
                if s not in candidates:
                    candidates.append(s)
    for path in candidates:
        if _probe_bash_runnable(path):
            return path
    return None


def _normalize_thinking_tier(thinking: str) -> str:
    t = (thinking or "high").strip().lower()
    if t == "exhigh":
        return "xhigh"
    return t


def _is_helium_model(model: str) -> bool:
    return "helium" in (model or "").lower()


def model_family_base(model_id: str) -> str:
    """提取模型家族前缀（剥离 -low/-medium/-high/-xhigh 等档位后缀），用于同底座跨档位复用会话与缓存。"""
    low = (model_id or "").strip().lower()
    if not low:
        return ""
    for suf in AGY_TIER_SUFFIXES:
        if low.endswith(suf) and len(low) > len(suf):
            return low[: -len(suf)]
    return low


def resolve_agy_model_and_effort(
    model: str,
    thinking: str,
    *,
    respect_explicit_tier: bool = False,
) -> tuple[str, str | None]:
    """
    将编排器短别名（neon/helium/carbon/hydrogen）或自定义模型 ID 解析为本机 `agy.exe` 兼容参数：
    - 短别名映射为 `agy models` 中的完整 ID（如 neon+high -> gemini-4-neon-high），且不再重复传 --effort；
    - 当 `respect_explicit_tier=True`（用户在侧边栏面板显式选定了档位）时，严格采用用户指定的档位（如 helium+high -> gemini-helium-high）；
    - 已带档位后缀的完整 ID（如 gemini-helium-xhigh）原样保留，不传 --effort；
    - 其他无档位后缀的自定义模型名原样保留，并附带 --effort <tier>。
    """
    raw_model = (model or "").strip()
    low = raw_model.lower()
    tier = _normalize_thinking_tier(thinking)

    if low in AGY_MODEL_FAMILIES:
        prefix, supported = AGY_MODEL_FAMILIES[low]
        if (not respect_explicit_tier) and low == "helium" and tier in ("", "high", "xhigh", "exhigh", "max"):
            # 未显式指定覆盖时，Helium 默认及未指定/high 档位统一提升为 xhigh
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
        "co_pi": ("bio-co-pi.md", "06_co_pi.md"),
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


def strip_subagent_summary_section(md_text: str) -> str:
    """CLI 无头模式下自动剥离仅对对话内 subagent 有效的“向主界面同步摘要协议”段落，节省每次系统提示词额度。"""
    lines = md_text.splitlines()
    out: list[str] = []
    skipping = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("## ") and "向主界面同步摘要协议" in s:
            skipping = True
            continue
        if skipping and s.startswith("## "):
            skipping = False
        if not skipping:
            out.append(ln)
    return "\n".join(out).rstrip()


def discover_lrw_mcp_config(explicit_path: str | None = None) -> tuple[str | None, dict[str, str]]:
    """自动查找 lrworkspace-mcp 路径及配套环境变量（支持读取 .claude.json、.local/bin 与 .local/share/lrworkspace）"""
    extra_env: dict[str, str] = {}
    claude_cmd: str | None = None
    mcp_cfg_candidates: list[Path] = []
    homes_for_cfg: list[Path] = [Path.home()]
    if IS_WINDOWS and os.environ.get("USERNAME"):
        user_home = Path("C:/Users") / os.environ["USERNAME"]
        if user_home not in homes_for_cfg:
            homes_for_cfg.append(user_home)
    for h in homes_for_cfg:
        mcp_cfg_candidates.extend([
            h / ".agent" / "mcp.json",
            h / ".gemini" / "antigravity" / "mcp_config.json",
            h / ".gemini" / "settings.json",
            h / "Claude" / ".claude.json",
        ])
    for root in _iter_candidate_roots():
        mcp_cfg_candidates.extend([root / ".claude.json", root / "mcp.json", root / "mcp_config.json"])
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
