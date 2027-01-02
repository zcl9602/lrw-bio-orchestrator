"""穿透套壳提取真实有效代表性生信命令、自写脚本目的/参数/实现原理解析，以及总览多任务远程状态汇总。"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from .agy_client import run_agy_agent
from .core import (
    discover_lrw_mcp_binary,
    read_text_utf8,
    resolve_dir_default,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .mcp_bridge import LrwMcpBridge
from .project_map import load_project_map_excerpt, resolve_project_map_path
from .recon_brief import probe_live_task_snapshot
from .state import (
    build_effective_target,
    calc_scripts_sha256,
    list_clean_script_files,
    load_watch_state,
    parse_spec_header,
)
from .walkthrough import WALKTHROUGH_FILENAME, WALKTHROUGH_WAIT_NOTICE


_SHELL_GLUE_PREFIXES = (
    "set ", "export ", "mkdir ", "cd ", "echo ", "printf ", "date", "sleep ",
    "trap ", "rm ", "mv ", "cp ", "touch ", "chmod ", "ln ", "wait", "shift",
    "return", "exit", "local ", "readonly ", "unset ", "umask ", "ulimit ",
    "then", "else", "elif ", "fi", "for ", "while ", "do", "done",
    "case ", "esac", "}", "{", "[[", "[ ", "test ", ":", "true", "false",
    "cat ", "tail ", "head ", "ls ", "pwd", "EOF", "_t0=", "_t1=",
)

_UTILITY_FN_NAMES = {
    "atomic_write_text", "read_tsv_dicts", "write_tsv_dicts", "parse_kv_args",
    "run_version_probe", "get_free_mem_info", "ensure_dir", "eprint", "log_info",
    "parse_args", "setup_logging", "read_text", "write_text",
}

_WRAPPER_RUN_RE = re.compile(r"^(?:/usr/bin/|/bin/)?(?:env\s+)?(?:bash|sh)\s+(?:\./)?scripts/run\.sh\b")
_VAR_ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9_]{1,40})=(.+)$")
_LONG_BIN_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}/(?:bin|envs/[^/\s]+/bin)/([A-Za-z0-9_.-]+)")


def _join_continuation_lines(lines: list[str]) -> list[str]:
    joined: list[str] = []
    buf = ""
    in_heredoc = False
    heredoc_delim = ""
    for raw in lines:
        s = raw.strip()
        if in_heredoc:
            if s == heredoc_delim:
                in_heredoc = False
            continue
        m_hd = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", s)
        if m_hd and not s.startswith("#"):
            in_heredoc = True
            heredoc_delim = m_hd.group(1)
            if buf:
                joined.append(buf.strip())
                buf = ""
            continue
        if not s or s.startswith("#"):
            if buf:
                joined.append(buf.strip())
                buf = ""
            continue
        if s.endswith("\\"):
            buf = f"{buf} {s[:-1].strip()}".strip()
        else:
            full = f"{buf} {s}".strip() if buf else s
            buf = ""
            joined.append(full)
    if buf:
        joined.append(buf.strip())
    return joined


def _collect_bin_var_aliases(lines: list[str]) -> dict[str, str]:
    """将 HIFIASM_BIN=\"/share/.../bin/hifiasm\" 或 HELPERS=\".../qc_helpers.py\" 映射为简洁可读名。"""
    aliases: dict[str, str] = {}
    for raw in lines[:110]:
        s = raw.strip()
        m = _VAR_ASSIGN_RE.match(s)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip().strip("\"'")
        v_clean = v.split()[0].strip("\"'") if v.split() else ""
        if k.endswith(("_BIN", "_EXEC", "_EXE", "_CMD", "_TOOL")) or "/bin/" in v_clean:
            base = Path(v_clean).name
            if base and re.match(r"^[A-Za-z0-9_.-]+$", base):
                aliases[k] = base
        elif v_clean.endswith((".py", ".R", ".pl", ".sh", ".awk")):
            base_s = Path(v_clean).name
            if base_s and re.match(r"^[A-Za-z0-9_.-]+$", base_s):
                aliases[k] = f"scripts/{base_s}"
    return aliases


def _simplify_command_for_display(cmd: str, bin_aliases: dict[str, str]) -> str:
    out = cmd.strip()
    # 剥离前置 flock / time / env / nohup 套壳
    out = re.sub(r"^(?:flock\s+[^\s]+\s+|/usr/bin/time\s+-[a-zA-Z]+\s+|nohup\s+)+", "", out).strip()
    for var_name, tool_base in bin_aliases.items():
        out = out.replace(f'"${{{var_name}}}"', tool_base)
        out = out.replace(f'"${var_name}"', tool_base)
        out = out.replace(f"${{{var_name}}}", tool_base)
        out = out.replace(f"${var_name}", tool_base)
    out = _LONG_BIN_PATH_RE.sub(r"\1", out)
    # 折叠连续空白并限制单条展示长度，保留核心参数与输入输出结构
    out = re.sub(r"\s{2,}", " ", out)
    # 去掉末尾纯日志重定向噪音 `> "$LOG" 2>&1`
    out = re.sub(r"\s+(?:1?>|2>|&>)+\s*\"?\$?[A-Za-z0-9_{}/.-]*log[A-Za-z0-9_{}/.-]*\"?(?:\s+2>&1)?$", "", out, flags=re.I)
    return out.strip()


def extract_effective_representative_commands(scripts_dir: Path) -> list[str]:
    """
    穿透 `commands.txt` 中的 `bash ./scripts/run.sh` 无意义外层套壳，
    从实际执行脚本中提取真实有效的代表性生信软件/分析调用命令（如 `hifiasm --primary ...`）。
    """
    if not scripts_dir.is_dir():
        return []
    sh_files = [p for p in [scripts_dir / "run.sh", *sorted(scripts_dir.glob("*.sh"))] if p.is_file()]
    seen_files: set[Path] = set()
    ordered_sh: list[Path] = []
    for p in sh_files:
        rp = p.resolve()
        if rp not in seen_files:
            seen_files.add(rp)
            ordered_sh.append(rp)

    primary_cmds: list[str] = []
    helper_cmds: list[str] = []
    seen_cmds: set[str] = set()

    for sh_p in ordered_sh:
        raw_lines = read_text_utf8(sh_p, lossy=True).splitlines()
        aliases = _collect_bin_var_aliases(raw_lines)
        logical_lines = _join_continuation_lines(raw_lines)
        for ln in logical_lines:
            s = ln.strip().lstrip("(").rstrip(")")
            # 解包 `if ! "$HIFIASM_BIN" ...; then` 中的真实核心命令
            if s.startswith("if "):
                s = re.sub(r"^if\s+!?\s*", "", s)
                s = re.sub(r";\s*then\b.*$", "", s).strip()
            if not s or s.startswith("#") or s.endswith("() {"):
                continue
            if any(s.startswith(pfx) for pfx in _SHELL_GLUE_PREFIXES):
                continue
            if s.startswith(("command -v ", "which ", "grep -q", "awk 'BEGIN")):
                continue
            if _VAR_ASSIGN_RE.match(s) and " " not in s.split("=", 1)[1].strip("\"'"):
                continue
            if _WRAPPER_RUN_RE.match(s):
                continue
            if s.startswith(("((", "let ", "read ")) or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
                continue
            pretty = _simplify_command_for_display(s, aliases)
            pretty = re.sub(r"\s*&\s*$", "", pretty).strip()
            if not pretty or any(pretty.startswith(pfx) for pfx in _SHELL_GLUE_PREFIXES):
                continue
            if len(pretty) < 8 or pretty in seen_cmds:
                continue
            seen_cmds.add(pretty)
            if pretty.startswith(("python", "Rscript")) and "scripts/" in pretty:
                helper_cmds.append(pretty)
            else:
                primary_cmds.append(pretty)

    extracted = [*primary_cmds[:10], *helper_cmds[:6]][:12]

    # 若无 .sh 脚本（例如纯 commands.txt 直调生信软件），再从 commands.txt 提取非套壳命令
    cmd_f = scripts_dir / "commands.txt"
    if not extracted and cmd_f.is_file():
        for raw in read_text_utf8(cmd_f, lossy=True).splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or _WRAPPER_RUN_RE.match(s):
                continue
            pretty = _simplify_command_for_display(s, {})
            if pretty and pretty not in seen_cmds:
                seen_cmds.add(pretty)
                extracted.append(pretty)
            if len(extracted) >= 10:
                break

    return extracted


def _analyze_python_script(fp: Path, txt: str) -> dict[str, Any]:
    purpose = ""
    params: list[str] = []
    io_hints: list[str] = []
    logic_points: list[str] = []
    try:
        tree = ast.parse(txt)
        mod_doc = ast.get_docstring(tree) or ""
        if mod_doc.strip():
            purpose = " ".join(x.strip() for x in mod_doc.strip().splitlines()[:3] if x.strip())[:220]
        fn_candidates: list[tuple[int, str]] = []
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                k = node.targets[0].id
                if k.isupper() and len(k) >= 3 and not k.startswith("_"):
                    val_src = ast.get_source_segment(txt, node.value) or ""
                    val_one = " ".join(val_src.split())[:72]
                    if any(tok in k for tok in ("IN", "OUT", "DIR", "PATH", "FILE", "TSV", "FA", "BAM", "VCF", "BED")):
                        if len(io_hints) < 5:
                            io_hints.append(f"{k} = {val_one}")
                    elif len(params) < 6:
                        params.append(f"{k} = {val_one}")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name.startswith("_") or node.name in _UTILITY_FN_NAMES:
                    continue
                span = max(1, getattr(node, "end_lineno", node.lineno) - node.lineno)
                prio = 0 if node.name.startswith(("cmd_", "run_", "compute_", "fit_", "analyze_", "build_", "merge_")) else 1
                fdoc = (ast.get_docstring(node) or "").strip().splitlines()
                first_ln = fdoc[0].strip() if fdoc else ""
                entry_s = f"`{node.name}()`：{first_ln}" if first_ln else f"`{node.name}()`（{span} 行核心逻辑）"
                fn_candidates.append((prio * 10000 - span, entry_s))
        fn_candidates.sort(key=lambda x: x[0])
        logic_points = [x[1] for x in fn_candidates[:7]]
    except Exception:
        pass

    if not io_hints:
        for m in re.finditer(r"['\"]([A-Za-z0-9_./-]+\.(?:tsv|csv|json|fa|fasta|fq|gz|bam|bed|vcf|md))['\"]", txt):
            cand = m.group(1)
            if cand not in io_hints and len(io_hints) < 5:
                io_hints.append(cand)

    return {
        "purpose": purpose,
        "params": params,
        "io_hints": io_hints,
        "logic_points": logic_points,
    }


def _analyze_r_or_other_script(txt: str) -> dict[str, Any]:
    lines = txt.splitlines()
    comments: list[str] = []
    params: list[str] = []
    io_hints: list[str] = []
    logic_points: list[str] = []
    for ln in lines[:45]:
        s = ln.strip()
        if s.startswith("#") and not s.startswith("#!"):
            c = s.lstrip("# ").strip()
            if len(c) >= 6 and not c.startswith(("===", "---")):
                comments.append(c)
        m_r = re.match(r"^([A-Z][A-Z0-9_.]{2,32})\s*(?:<-|=)\s*(.+)$", s)
        if m_r and len(params) < 6:
            params.append(f"{m_r.group(1)} = {m_r.group(2).strip()[:65]}")
    for ln in lines:
        s = ln.strip()
        m_fn = re.match(r"^([A-Za-z0-9_.]+)\s*<-\s*function\s*\(", s)
        if m_fn and len(logic_points) < 6:
            logic_points.append(f"`{m_fn.group(1)}()`")
        if re.match(r"^#\s*(?:Step|步骤|\d+[.)])\s*", s, re.I) and len(logic_points) < 6:
            logic_points.append(s.lstrip("# ").strip()[:120])
    for m in re.finditer(r"['\"]([A-Za-z0-9_./-]+\.(?:tsv|csv|rds|json|pdf|png|bed|vcf))['\"]", txt):
        cand = m.group(1)
        if cand not in io_hints and len(io_hints) < 5:
            io_hints.append(cand)
    return {
        "purpose": comments[0][:200] if comments else "",
        "params": params,
        "io_hints": io_hints,
        "logic_points": logic_points or comments[1:5],
    }


def analyze_custom_scripts(scripts_dir: Path, per_file_sha: dict[str, str]) -> list[dict[str, Any]]:
    """分析自写脚本（.py / .R / .pl / .awk 等），提取主要目的、输入输出与参数、功能实现原理与核心逻辑。"""
    out: list[dict[str, Any]] = []
    for fp in list_clean_script_files(scripts_dir):
        rel = fp.relative_to(scripts_dir).as_posix()
        if rel in ("commands.txt", "run.sh"):
            continue
        txt = read_text_utf8(fp, lossy=True)
        lines_cnt = len(txt.splitlines())
        ext = fp.suffix.lower()
        info = _analyze_python_script(fp, txt) if ext == ".py" else _analyze_r_or_other_script(txt)
        out.append({
            "label": f"scripts/{rel}",
            "path": str(fp),
            "uri": fp.resolve().as_uri(),
            "lines": lines_cnt,
            "sha": (per_file_sha.get(rel) or "")[:10],
            "purpose": info["purpose"] or "自写数据处理与统计分析模块",
            "io_hints": info["io_hints"],
            "params": info["params"],
            "logic_points": info["logic_points"],
        })
    return out


def build_final_code_view(td: Path, watch: dict[str, Any]) -> dict[str, Any]:
    """构建「代码查看」页数据：优先展示经代码审核员验真的 01b_code_walkthrough.md，同时提供穿透套壳后的代表性有效命令与自写脚本原理解析。"""
    scripts_dir = td / "scripts"
    cur_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
    approved_sha = str(watch.get("approved_sha256") or "")
    confirmed_sha = str(watch.get("confirmed_combined_sha256") or "")
    hist = watch.get("code_confirm_history") if isinstance(watch.get("code_confirm_history"), list) else []
    last_conf = hist[-1] if hist and isinstance(hist[-1], dict) else {}
    conf_by = str(last_conf.get("by") or "")

    phase = str(watch.get("phase") or "INIT").upper()
    is_reviewer_verified = bool(approved_sha and (not cur_sha or cur_sha == approved_sha))
    if is_reviewer_verified:
        ver_badge = "代码审核员已验真锁定"
    elif confirmed_sha and cur_sha == confirmed_sha:
        ver_badge = "架构师已确认" if "architect" in conf_by else "用户已确认"
    elif phase == "WAITING_CODE_CONFIRM":
        ver_badge = "待确认方案"
    elif cur_sha:
        ver_badge = "编写/审核中"
    else:
        ver_badge = "未生成代码"

    wt_file = td / WALKTHROUGH_FILENAME
    wt_clean = ""
    if wt_file.is_file():
        raw_wt = read_text_utf8(wt_file, lossy=True).strip()
        wt_lines = [ln for ln in raw_wt.splitlines() if WALKTHROUGH_WAIT_NOTICE not in ln]
        wt_clean = "\n".join(wt_lines).strip()[:16000]

    effective_cmds = extract_effective_representative_commands(scripts_dir)
    custom_scripts = analyze_custom_scripts(scripts_dir, per_file_sha)
    all_script_pills = [
        {
            "label": f"scripts/{fp.relative_to(scripts_dir).as_posix()}",
            "path": str(fp),
            "uri": fp.resolve().as_uri(),
            "lines": len(read_text_utf8(fp, lossy=True).splitlines()),
        }
        for fp in list_clean_script_files(scripts_dir)
    ]

    return {
        "task_name": td.name,
        "has_code": bool(all_script_pills or wt_clean),
        "reviewer_verified": is_reviewer_verified,
        "version_badge": ver_badge,
        "sha_short": (approved_sha or confirmed_sha or cur_sha)[:10],
        "effective_commands": effective_cmds,
        "custom_scripts": custom_scripts,
        "all_scripts": all_script_pills,
        "walkthrough_md": wt_clean,
    }


def run_overview_multi_task_brief(
    *,
    running_tasks: list[Path],
    proj_root: Path,
    question: str,
    prompts_dir: Path | None = None,
    mcp_bin: str | None = None,
    agy_bin: str = "agy",
    allow_login: bool = False,
) -> Path:
    """对总览下全部正在运行（或当前项目内）的任务一次性连接远程服务器探查实时进展，生成总览状态总结。"""
    eff_prompts = resolve_dir_default(str(prompts_dir) if prompts_dir else None, "prompts")
    pm_path = proj_root / "PROJECT_MAP.md"
    pm_txt = load_project_map_excerpt(pm_path, max_chars=2400) if pm_path.is_file() else ""

    task_snapshots: list[str] = []
    has_lrw = any(load_watch_state(td).get("receipt", {}).get("backend") == "lrw" for td in running_tasks)
    eff_mcp = discover_lrw_mcp_binary(mcp_bin)

    def _collect_all(br: LrwMcpBridge | None) -> None:
        for td in running_tasks[:8]:
            w = load_watch_state(td)
            sf = td / "01_spec.md"
            smeta = parse_spec_header(sf) if sf.is_file() else {}
            tgt = build_effective_target(td, smeta, {}, w.get("target"))
            live = probe_live_task_snapshot(
                td,
                w,
                tgt,
                mcp_bin=eff_mcp,
                allow_login=allow_login,
                bridge=br,
            )
            spec_goal = "\n".join(read_text_utf8(sf, lossy=True).splitlines()[:18]) if sf.is_file() else ""
            task_snapshots.append(
                f"### 子任务 {td.name} (phase={w.get('phase')}, attempt={w.get('attempt', 0)})\n"
                + (f"目标摘要:\n{spec_goal}\n" if spec_goal else "")
                + f"远程/本地实时探查:\n{live or '(尚无活跃运行句柄)'}"
            )

    if has_lrw and eff_mcp:
        try:
            with LrwMcpBridge(eff_mcp) as bridge:
                _collect_all(bridge)
        except Exception:
            _collect_all(None)
    else:
        _collect_all(None)

    anchor_dir = running_tasks[0]
    out_file = anchor_dir / "state" / "overview_brief.md"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.unlink(missing_ok=True)

    prompt = (
        f"当前共有 {len(running_tasks)} 个任务处于总览监控范围。请基于下方从远程/本地服务器实时拉取的各任务状态、调度队列与产出文件快照，"
        "用直白简洁的中文（总计 12～22 行）汇总：\n"
        "1. **各正在运行任务的实时进展**：逐个点明每个任务目前跑到哪一步、子任务/节点状态、已生成哪些中间或结果文件，有无报错风险；\n"
        "2. **整体推进判断**：哪些即将完成、是否存在阻塞；\n"
        + (f"3. **针对用户提问**：{question.strip()}\n" if question.strip() else "")
        + "（严禁调用任何工具重复读盘，严禁编造未出现的数字。）\n\n"
        + (f"{pm_txt}\n\n" if pm_txt else "")
        + "\n\n".join(task_snapshots)
    )
    eff_agy = os.environ.get("AGY_BIN") or agy_bin
    raw = run_agy_agent(
        role="result_briefer",
        model="helium",
        thinking="low",
        system_prompt_file=resolve_role_prompt_file(eff_prompts, "result_auditor"),
        instruction=prompt,
        task_dir=anchor_dir,
        agy_bin=eff_agy,
        agy_mode="stdin",
        expected_output_file=out_file,
    )
    if raw.strip() and not out_file.is_file():
        write_text_utf8_lf(out_file, raw.strip() + "\n")
    # 同步一份到项目根状态缓存以便跨任务读取
    proj_cache = proj_root / ".lrw_overview_brief.md"
    if out_file.is_file():
        try:
            write_text_utf8_lf(proj_cache, read_text_utf8(out_file, lossy=True))
        except Exception:
            pass
    return out_file
