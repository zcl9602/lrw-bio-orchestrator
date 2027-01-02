"""工程师前置数据探路（recon：Helium Medium 同家族热缓存衔接写码）与低消耗按需 Agent 结果总结（brief：Helium Low）。"""

from __future__ import annotations

import json
import gzip
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agy_client import run_agy_agent
from .backends import query_local_job_once, query_lrw_job_once
from .core import (
    MODEL_ENGINEER_BASE,
    discover_lrw_mcp_binary,
    now_iso,
    read_text_utf8,
    resolve_dir_default,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .mcp_bridge import LrwMcpBridge
from .project_map import load_project_map_excerpt, resolve_project_map_path
from .state import build_effective_target, load_watch_state, parse_spec_header, save_watch_state

if TYPE_CHECKING:
    import argparse


DATA_RECON_REL = "state/data_recon.md"
LATEST_BRIEF_REL = "state/latest_brief.md"
_TABULAR_TEXT_EXTS = {
    ".tsv", ".csv", ".txt", ".bed", ".vcf", ".gff", ".gff3", ".gtf",
    ".fa", ".fasta", ".fna", ".fai", ".md", ".json", ".yaml", ".yml",
}
_FORBIDDEN_RECON_PATTERNS = re.compile(
    r"(^|[;&|\s])(rm|mv|cp|dd|chmod|chown|ln|mkdir|rmdir|touch|truncate|mkfs|sbatch|qsub|scancel|qdel|kill|pkill|tee)\b"
    r"|>>?|sed\s+-i|perl\s+-[a-zA-Z]*i",
    re.M,
)


def parse_need_data_recon(spec_text: str) -> tuple[list[str], str] | None:
    """解析架构师输出的 NEED_DATA_RECON 指令（委托生信工程师用 Helium Medium 前置探查未知目录/表头/ID格式）。"""
    lines = [ln.strip() for ln in (spec_text or "").strip().splitlines() if ln.strip()]
    if not lines:
        return None
    head = lines[0].lstrip("#>- ").strip().strip("`*")
    if not head.upper().startswith("NEED_DATA_RECON"):
        return None
    paths: list[str] = []
    questions: list[str] = []
    inline = head.split(":", 1)[1].strip() if ":" in head else ""
    if inline:
        paths.extend(p.strip() for p in inline.split(",") if p.strip())
    for ln in lines[1:]:
        up = ln.upper()
        if up.startswith("PATHS:"):
            raw = ln.split(":", 1)[1]
            paths.extend(p.strip().strip("`'\"") for p in raw.split(",") if p.strip())
        elif up.startswith(("QUESTIONS:", "FOCUS:", "NOTE:")):
            questions.append(ln.split(":", 1)[1].strip())
        else:
            questions.append(ln)
    return (paths, " ".join(q for q in questions if q).strip())


def extract_candidate_paths_from_text(text: str) -> list[str]:
    """从 00_request.md 提取出现的绝对路径或常见数据相对路径，供零 Token 预扫描。"""
    found: list[str] = []
    for m in re.finditer(r"(?:[A-Za-z]:[\\/][^\s`'\"<>|，。；）)]+|/(?:share|data|home|mnt|work|scratch|projects?|users?|public|lustre|gpfs|tmp)[^\s`'\"<>|，。；）)]*)", text or ""):
        p = m.group(0).rstrip(".,;:)]}")
        if p and p not in found:
            found.append(p)
    return found[:12]


def _preview_local_file_head(fp: Path, max_lines: int = 5) -> list[str]:
    ext = fp.suffix.lower()
    if ext == ".gz":
        inner_ext = Path(fp.stem).suffix.lower()
        if inner_ext not in _TABULAR_TEXT_EXTS and inner_ext != "":
            return []
        try:
            out: list[str] = []
            with gzip.open(fp, "rt", encoding="utf-8", errors="replace") as fh:
                for _ in range(max_lines):
                    ln = fh.readline()
                    if not ln:
                        break
                    out.append(ln.rstrip("\r\n")[:220])
            return out
        except Exception:
            return []
    if ext not in _TABULAR_TEXT_EXTS:
        return []
    try:
        raw_lines: list[str] = []
        with fp.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(max_lines):
                ln = fh.readline()
                if not ln:
                    break
                raw_lines.append(ln.rstrip("\r\n")[:220])
        return raw_lines
    except Exception:
        return []


def collect_local_recon_prescan(paths: list[str], base_dir: Path) -> str:
    """本地零 Token 预扫描：目录树（深度<=3）与表格/压缩文本原样前 5 行。"""
    if not paths:
        paths = [str(base_dir)]
    out: list[str] = ["=== 本地数据路径零 Token 预扫描 ==="]
    previewed = 0
    for raw in paths[:10]:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (base_dir / p).resolve()
        if not p.exists():
            out.append(f"[MISSING] {p}")
            continue
        if p.is_file():
            out.append(f"[FILE] {p} ({p.stat().st_size} bytes)")
            head = _preview_local_file_head(p)
            if head and previewed < 15:
                previewed += 1
                out.extend(f"  | {ln}" for ln in head)
            continue
        out.append(f"[DIR] {p}")
        entries = sorted(p.rglob("*"))
        shown = 0
        for sub in entries:
            rel = sub.relative_to(p)
            if len(rel.parts) > 3 or any(pt.startswith(".") for pt in rel.parts):
                continue
            if sub.is_file():
                shown += 1
                if shown <= 60:
                    out.append(f"  - {rel.as_posix()} ({sub.stat().st_size} bytes)")
                    if previewed < 15:
                        head = _preview_local_file_head(sub)
                        if head:
                            previewed += 1
                            out.extend(f"      | {ln}" for ln in head)
        if shown > 60:
            out.append(f"  ... (共 {shown} 个文件，其余略)")
    return "\n".join(out)


def collect_remote_readonly_file_api_snapshot(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    rel_paths: list[str],
) -> str:
    """使用 lrworkspace 原生只读文件 API (workspace_search_files + workspace_read_file) 探查远端目录与表头，100% 兼容 submit-only 集群。"""
    ws_id = str(ws_info["workspace_id"])
    lines: list[str] = [f"=== 远端工作区 ({ws_info.get('name')}) 只读文件快照 ==="]
    previewed = 0
    for rel in rel_paths[:6]:
        clean_rel = str(rel or "").replace("\\", "/").strip("/")
        if not clean_rel:
            continue
        try:
            sf = bridge.call_tool(
                "workspace_search_files",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": clean_rel,
                    "max_results": 40,
                    "timeout_sec": 35,
                },
            )
            entries = sf.get("files") or sf.get("entries") or sf.get("matches") or []
            if not entries:
                lines.append(f"[EMPTY_OR_NOT_YET_CREATED] {clean_rel}")
                continue
            lines.append(f"[DIR] {clean_rel} (共检出 {len(entries)} 项)")
            for it in entries[:30]:
                if isinstance(it, dict):
                    rp = str(it.get("relative_path") or it.get("path") or it.get("name") or "")
                    sz = it.get("size_bytes") if it.get("size_bytes") is not None else it.get("size")
                    lines.append(f"  - {rp}" + (f" ({sz} bytes)" if sz is not None else ""))
                else:
                    rp = str(it)
                    lines.append(f"  - {rp}")
                low_p = rp.lower()
                if previewed < 6 and low_p.endswith((".tsv", ".csv", ".txt", ".md", ".json", ".log", ".err", ".out", ".stats")):
                    full_rel = rp if rp.startswith(clean_rel) else f"{clean_rel}/{Path(rp).name}"
                    try:
                        rf = bridge.call_tool(
                            "workspace_read_file",
                            {"workspace_id": ws_id, "root": "work", "relative_path": full_rel.strip("/"), "timeout_sec": 25},
                        )
                        content = str(rf.get("content") or "").strip()
                        if content:
                            previewed += 1
                            snippet = content.splitlines()[-12:] if low_p.endswith((".log", ".err", ".out")) else content.splitlines()[:6]
                            lines.extend(f"      | {ln[:200]}" for ln in snippet)
                    except Exception:
                        pass
        except Exception as exc:
            lines.append(f"[SKIP {clean_rel}] {exc}")
    return "\n".join(lines)


def collect_remote_recon_prescan(bridge: LrwMcpBridge, ws_info: dict[str, Any], paths: list[str]) -> str:
    """远程 lrworkspace 零 Token 只读预扫描（无任何写临时文件或 rm 操作；submit-only 受限时自动回退原生文件 API）。"""
    ws_id = str(ws_info["workspace_id"])
    work_root = str(ws_info.get("remote_work_dir") or ".").rstrip("/")
    targets = paths[:10] if paths else [work_root]
    quoted = " ".join(shlex.quote(t) for t in targets)
    script = (
        f"cd {shlex.quote(work_root)} 2>/dev/null || true\n"
        f"for tgt in {quoted}; do\n"
        '  if [ ! -e "$tgt" ]; then echo "[MISSING] $tgt"; continue; fi\n'
        '  if [ -f "$tgt" ]; then\n'
        '    ls -lh "$tgt"\n'
        '    case "$tgt" in\n'
        '      *.tsv.gz|*.csv.gz|*.txt.gz|*.gtf.gz|*.gff*.gz|*.bed.gz|*.vcf.gz) gzip -dc "$tgt" 2>/dev/null | head -n 5 | cut -c 1-220 ;;\n'
        '      *.tsv|*.csv|*.txt|*.gtf|*.gff*|*.bed|*.vcf|*.fa|*.fasta|*.fai|*.md) head -n 5 "$tgt" 2>/dev/null | cut -c 1-220 ;;\n'
        '    esac\n'
        '  elif [ -d "$tgt" ]; then\n'
        '    echo "[DIR] $tgt"\n'
        '    find "$tgt" -maxdepth 3 -not -path "*/.*" -type f 2>/dev/null | sort | head -n 50 | while IFS= read -r f; do\n'
        '      [ -z "$f" ] && continue\n'
        '      ls -lh "$f" 2>/dev/null\n'
        '    done\n'
        '  fi\n'
        "done\n"
    )
    try:
        res = bridge.call_tool(
            "workspace_run",
            {"workspace_id": ws_id, "command": script, "force": "direct", "background": False, "timeout_sec": 90},
        )
        out = str((res.get("result") or {}).get("stdout") or res.get("stdout") or "").strip()
        err = str((res.get("result") or {}).get("stderr") or res.get("stderr") or "").strip()
        return f"=== 远端工作区 ({ws_info.get('name')}) 零 Token 预扫描 ===\n{out}" + (f"\n[STDERR]\n{err[:600]}" if err else "")
    except Exception:
        rel_targets = [
            (t[len(work_root):].strip("/") if work_root != "." and t.startswith(work_root) else t.strip("/"))
            for t in targets
        ]
        return collect_remote_readonly_file_api_snapshot(bridge, ws_info, rel_targets)


def is_safe_readonly_recon_sh(cmd: str) -> bool:
    """校验工程师申请补充执行的远端探路命令严格只读（禁止任何写文件、删改或提交作业命令）。"""
    s = (cmd or "").strip()
    if not s or len(s) > 2000:
        return False
    return _FORBIDDEN_RECON_PATTERNS.search(s) is None


def _extract_remote_recon_sh_request(text: str) -> str | None:
    m = re.search(r"NEED_REMOTE_RECON_SH:\s*\n(?:```(?:bash|sh)?\n)?(.*?)(?:\n```|\Z)", text or "", re.S)
    if not m:
        return None
    return m.group(1).strip()


def load_data_recon_block(task_dir: Path, max_chars: int = 6500) -> str:
    """若存在 state/data_recon.md，读取并截断封装，供 bio-architect / bio-co-pi / bio-engineer 直接共享。"""
    p = task_dir / DATA_RECON_REL
    if not p.is_file():
        return ""
    txt = read_text_utf8(p, lossy=True).strip()
    if not txt:
        return ""
    if len(txt) > max_chars:
        txt = txt[:max_chars] + f"\n... [探路报告已截断，完整版见 {p}] ..."
    return f"=== 工程师实地数据探路报告 (state/data_recon.md) ===\n{txt}"


def run_engineer_recon(
    *,
    task_dir: Path,
    prompts_dir: Path,
    backend: str,
    engineer_model: str = MODEL_ENGINEER_BASE,
    agy_bin: str = "agy",
    agy_mode: str = "stdin",
    watch: dict[str, Any] | None = None,
    bridge: LrwMcpBridge | None = None,
    ws_info: dict[str, Any] | None = None,
    extra_paths: list[str] | None = None,
    focus_questions: str = "",
) -> Path:
    """
    唤醒 bio-engineer 以 Helium Medium 档位前置探查真实输入目录、表头列名、ID 版本与样本规模：
    - 写入 <task_dir>/state/data_recon.md，同时供架构师定方案、Co-PI 预审与工程师后续 Helium XHigh 写码复用；
    - 使用同一 session_key='engineer'，同属 gemini-helium 家族可跨档位共享热缓存。
    """
    task_dir = task_dir.resolve()
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    recon_out = task_dir / DATA_RECON_REL
    req_file = task_dir / "00_request.md"
    req_txt = read_text_utf8(req_file, lossy=True) if req_file.is_file() else ""
    w = watch if watch is not None else load_watch_state(task_dir)

    cand_paths: list[str] = []
    for p in (extra_paths or []):
        if p and p not in cand_paths:
            cand_paths.append(p)
    for p in extract_candidate_paths_from_text(req_txt):
        if p not in cand_paths:
            cand_paths.append(p)

    if backend == "lrw":
        assert bridge is not None and ws_info is not None
        prescan = collect_remote_recon_prescan(bridge, ws_info, cand_paths)
    else:
        prescan = collect_local_recon_prescan(cand_paths, task_dir)

    recon_out.unlink(missing_ok=True)
    remote_rule = (
        "当前为远程 `BACKEND=lrw`：严禁直接调用 `workspace_*` MCP 工具，也严禁在本阶段创建任何 `scripts/*`。"
        "若下方预扫描尚缺某个子目录或特殊格式（如 `.bam`/`.rds`/深层样本表）的关键只读信息，你可仅输出 `NEED_REMOTE_RECON_SH:` 后跟一段纯只读 shell（如 `ls`/`head`/`gzip -dc | head`/`wc -l`，严禁任何重定向 `>` 或写删操作），由守护脚本代跑一次后回传；信息足够则直接输出最终探路报告。"
        if backend == "lrw"
        else "当前为本地 `BACKEND=local`：本阶段仅做只读数据探路（严禁修改上游数据或提前编写 `scripts/*`），如预扫描信息不足可只读查看目标文件表头，随后直接输出最终探路报告。"
    )
    instruction = (
        "MODE = RECON (前置只读数据探路，供总架构师定方案与你后续写码共用)\n"
        f"{remote_rule}\n"
        + (f"重点核实问题: {focus_questions}\n" if focus_questions else "")
        + "请将探路结果整理为高信息密度、60 行以内的 Markdown 报告（直接输出正文），必须原样保留真实绝对路径与表头：\n"
        "1. **已核实输入文件清单、大小与样本规模**（精确路径，不存在的路径明确标 `[MISSING]`）；\n"
        "2. **关键表格/注释文件原样表头与前 3 行示例**（绝不改写列名，标清分隔符）；\n"
        "3. **ID 与坐标编码特征**（如基因 ID 是否带 `.15` 版本后缀、染色体是 `chr1` 还是 `1`、0/1-based、缺失值符号 `NA`/`.`/空串）；\n"
        "4. **潜在数据陷阱提示**（供架构师定蓝图与你写脚本时防踩坑）。\n\n"
        f"=== 00_request.md ===\n{req_txt or '(未提供)'}\n\n"
        f"{prescan}"
    )

    raw = run_agy_agent(
        role="engineer_recon",
        model=engineer_model,
        thinking="medium",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "engineer"),
        instruction=instruction,
        session_key="engineer",
        watch=w,
        task_dir=task_dir,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
        expected_output_file=recon_out,
    )
    first_txt = read_text_utf8(recon_out, lossy=True).strip() if recon_out.is_file() else (raw or "").strip()

    if backend == "lrw" and bridge is not None and ws_info is not None:
        more_sh = _extract_remote_recon_sh_request(first_txt)
        if more_sh:
            recon_out.unlink(missing_ok=True)
            if is_safe_readonly_recon_sh(more_sh):
                ws_id = str(ws_info["workspace_id"])
                res2 = bridge.call_tool(
                    "workspace_run",
                    {"workspace_id": ws_id, "command": more_sh, "force": "direct", "background": False, "timeout_sec": 90},
                )
                extra_out = str((res2.get("result") or {}).get("stdout") or res2.get("stdout") or "").strip()[:8000]
                extra_note = f"=== 远端补充只读探路结果 ===\n{extra_out}"
            else:
                extra_note = "补充探路脚本因包含非只读语法被拦截，请仅基于已有预扫描如实输出最终探路报告。"
            run_agy_agent(
                role="engineer_recon",
                model=engineer_model,
                thinking="medium",
                system_prompt_file=resolve_role_prompt_file(prompts_dir, "engineer"),
                instruction=f"{instruction}\n\n{extra_note}",
                delta_instruction=f"{extra_note}\n\n请直接输出最终完整的 `state/data_recon.md` 正文（不再输出 NEED_REMOTE_RECON_SH）。",
                session_key="engineer",
                watch=w,
                task_dir=task_dir,
                agy_bin=agy_bin,
                agy_mode=agy_mode,
                expected_output_file=recon_out,
            )

    if not recon_out.is_file() or not read_text_utf8(recon_out, lossy=True).strip():
        write_text_utf8_lf(recon_out, f"# 数据路径预扫描快照 (@ {now_iso()})\n\n```text\n{prescan}\n```\n")
    save_watch_state(task_dir, w)
    print(f"[工程师前置探路完成] 报告已写入: {recon_out}", flush=True)
    return recon_out


def cmd_recon(args: argparse.Namespace) -> None:
    """CLI 子命令：独立调用工程师（Helium Medium）前置探查输入路径、表头与 ID 格式。"""
    task_dir = Path(args.task_dir).resolve()
    task_dir.mkdir(parents=True, exist_ok=True)
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    watch = load_watch_state(task_dir)
    saved_tgt = dict(watch.get("target") or {})
    raw_backend = str(getattr(args, "backend", "auto") or "auto").lower()
    ws_target = getattr(args, "workspace", None) or saved_tgt.get("workspace")
    backend = ("lrw" if (ws_target and str(ws_target).lower() != "local") else "local") if raw_backend == "auto" else raw_backend
    extra_paths = [p.strip() for p in str(getattr(args, "paths", "") or "").split(",") if p.strip()]
    focus_q = str(getattr(args, "question", "") or "").strip()

    if backend == "lrw":
        mcp_bin = discover_lrw_mcp_binary(args.mcp_bin)
        if not mcp_bin:
            raise RuntimeError("未定位到 lrworkspace-mcp，无法对远程工作区执行 recon。")
        with LrwMcpBridge(mcp_bin) as bridge:
            if not ws_target:
                items = bridge.list_workspaces_detailed()
                if len(items) == 1:
                    ws_target = str(items[0].get("name") or items[0].get("workspace_id"))
                else:
                    avail = ", ".join(str(w.get("name") or w.get("workspace_id")) for w in items)
                    raise RuntimeError(f"请通过 --workspace 指定远程工作区 ({avail})")
            ws_info = bridge.ensure_workspace_ready(str(ws_target), allow_login_popup=True)
            run_engineer_recon(
                task_dir=task_dir,
                prompts_dir=prompts_dir,
                backend="lrw",
                engineer_model=args.engineer_model,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                watch=watch,
                bridge=bridge,
                ws_info=ws_info,
                extra_paths=extra_paths,
                focus_questions=focus_q,
            )
    else:
        run_engineer_recon(
            task_dir=task_dir,
            prompts_dir=prompts_dir,
            backend="local",
            engineer_model=args.engineer_model,
            agy_bin=args.agy_bin,
            agy_mode=args.agy_mode,
            watch=watch,
            extra_paths=extra_paths,
            focus_questions=focus_q,
        )


def probe_live_task_snapshot(
    task_dir: Path,
    watch: dict[str, Any],
    target: dict[str, Any],
    *,
    mcp_bin: str | None = None,
    allow_login: bool = False,
    bridge: LrwMcpBridge | None = None,
) -> str:
    """实时连上本地或远程服务器（兼容 submit-only 集群）拉取正在运行/已跑完任务的调度状态、日志尾部与产出目录快照。"""
    rec = watch.get("receipt")
    if not isinstance(rec, dict) or not rec:
        return ""
    if rec.get("backend") == "local":
        snap = query_local_job_once(rec, tail_lines=25)
        work_p = Path(str(rec.get("work_dir") or (task_dir / target["work_subdir"])))
        res_preview = collect_local_recon_prescan([str(work_p / "results")], work_p) if (work_p / "results").is_dir() else ""
        return (
            f"status={snap.get('status')} | exit={snap.get('exit_code')}\n"
            f"STDOUT:\n{snap.get('stdout_tail','')}\nSTDERR:\n{snap.get('stderr_tail','')}\n{res_preview[:2500]}"
        )

    if rec.get("backend") != "lrw" or not discover_lrw_mcp_binary(mcp_bin):
        return ""

    def _query_with_bridge(br: LrwMcpBridge) -> str:
        ws_key = str(rec.get("workspace_id") or rec.get("workspace_name") or target.get("workspace") or "")
        ws_info = br.ensure_workspace_ready(ws_key, allow_login_popup=allow_login)
        ws_id = str(ws_info["workspace_id"])
        rec_eff = {**rec, "workspace_id": ws_id}
        parts: list[str] = []
        try:
            snap = query_lrw_job_once(br, rec_eff, tail_lines=25)
            # 同步把最新轮询状态落回 job_watch.json，供面板实时展示
            watch["last_poll"] = {
                "checked_at": now_iso(),
                "status": snap.get("status"),
                "hostname": snap.get("hostname"),
                "signatures": snap.get("signatures", []),
            }
            save_watch_state(task_dir, watch)
            parts.append(
                f"remote_status={snap.get('status')} | done={snap.get('done')} | exit={snap.get('exit_code')} | "
                f"job_or_task={rec.get('job_id') or rec.get('task_id')}"
            )
            if snap.get("stdout_tail"):
                parts.append(f"REMOTE_STDOUT_TAIL:\n{snap['stdout_tail']}")
            if snap.get("stderr_tail"):
                parts.append(f"REMOTE_STDERR_TAIL:\n{snap['stderr_tail']}")
        except Exception as exc:
            parts.append(f"(作业状态查询异常: {exc})")

        if rec.get("job_id"):
            try:
                sl_st = br.call_tool("workspace_slurm_status", {"workspace_id": ws_id, "job_id": str(rec["job_id"])})
                st_txt = json.dumps(sl_st, ensure_ascii=False)[:1500] if isinstance(sl_st, dict) else str(sl_st)[:1500]
                if st_txt:
                    parts.append(f"SCHEDULER_DETAIL:\n{st_txt}")
            except Exception:
                pass

        rel_work = str(rec.get("rel_work_dir") or target.get("work_subdir") or "").strip("/")
        probe_rels = [p for p in (f"{rel_work}/results" if rel_work else "", f"{rel_work}/logs" if rel_work else "") if p]
        run_rel = str(rec.get("run_relative") or "").strip("/")
        if run_rel:
            probe_rels.append(f"{run_rel}/array.0001")
        if probe_rels:
            try:
                parts.append(collect_remote_readonly_file_api_snapshot(br, ws_info, probe_rels)[:2800])
            except Exception as exc:
                parts.append(f"(远端产出文件枚举跳过: {exc})")
        return "\n".join(parts)

    try:
        if bridge is not None:
            return _query_with_bridge(bridge)
        with LrwMcpBridge(mcp_bin) as br:
            return _query_with_bridge(br)
    except Exception as exc:
        return f"(实时远端连接未就绪: {exc})"


def cmd_brief(args: argparse.Namespace) -> None:
    """
    CLI 子命令：连上本地/远程服务器探查实时作业与产出文件，用单轮 Helium Low 生成简洁状态总结。
    """
    import json as _json  # local alias safe

    _ = _json
    task_dir = Path(args.task_dir).resolve()
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    watch = load_watch_state(task_dir)
    spec_file = task_dir / "01_spec.md"
    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    cli_ov = {"workspace": args.workspace} if getattr(args, "workspace", None) else {}
    target = build_effective_target(task_dir, spec_meta, cli_ov, watch.get("target"))

    pm_path = resolve_project_map_path(task_dir, spec_meta=spec_meta)
    pm_txt = load_project_map_excerpt(pm_path, max_chars=2500)
    spec_txt = read_text_utf8(spec_file, lossy=True)[:2500] if spec_file.is_file() else ""
    readme_txt = read_text_utf8(task_dir / "README.md", lossy=True)[:3500] if (task_dir / "README.md").is_file() else ""
    audit_txt = read_text_utf8(task_dir / "02_audit_result.md", lossy=True)[:3000] if (task_dir / "02_audit_result.md").is_file() else ""
    probe_txt = read_text_utf8(task_dir / "state" / "probe_summary.txt", lossy=True)[:4000] if (task_dir / "state" / "probe_summary.txt").is_file() else ""

    live_block = probe_live_task_snapshot(
        task_dir,
        watch,
        target,
        mcp_bin=args.mcp_bin,
        allow_login=not getattr(args, "no_login", False),
    )

    focus_q = str(getattr(args, "question", "") or "").strip()
    out_file = task_dir / LATEST_BRIEF_REL
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.unlink(missing_ok=True)

    prompt = (
        "请用平实直白的中文，在 10～18 行内总结当前任务的**服务器实时运行进展与目前已产出的实质结果**：\n"
        "1. **当前远程/本地运行状态**：基于下方实时服务器调度状态、日志尾部与远端目录文件快照，直接说明任务跑到了哪一步、子任务/节点进展与是否有异常报错；\n"
        "2. **已产出的实质结果或关键数值**：区分 `[已验收结果]` 与 `[运行中阶段产出]`，严禁编造快照中未出现的数字；\n"
        + (f"3. **针对用户提问**：{focus_q}\n" if focus_q else "")
        + "（严禁调用任何工具重复读盘，直接基于下方快照作答。）\n\n"
        + (f"{pm_txt}\n\n" if pm_txt else "")
        + f"=== 当前任务状态 ===\nphase={watch.get('phase')} | attempt={watch.get('attempt', 0)}\n\n"
        + (f"=== 01_spec.md 摘要 ===\n{spec_txt}\n\n" if spec_txt else "")
        + (f"=== README.md / 02_audit_result.md ===\n{readme_txt or audit_txt}\n\n" if (readme_txt or audit_txt) else "")
        + (f"=== probe_summary.txt ===\n{probe_txt}\n\n" if probe_txt else "")
        + (f"=== 服务器实时运行与产出快照 ===\n{live_block}" if live_block else "")
    )
    raw = run_agy_agent(
        role="result_briefer",
        model=getattr(args, "brief_model", "helium"),
        thinking="low",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "result_auditor"),
        instruction=prompt,
        task_dir=task_dir,
        agy_bin=args.agy_bin,
        agy_mode=args.agy_mode,
        expected_output_file=out_file,
    )
    summary = read_text_utf8(out_file, lossy=True).strip() if out_file.is_file() else (raw or "").strip()
    if summary and not out_file.is_file():
        write_text_utf8_lf(out_file, summary + "\n")
    print(f"\n================ 状态总结 ({task_dir.name}) ================\n{summary}\n" + "=" * 60, flush=True)
