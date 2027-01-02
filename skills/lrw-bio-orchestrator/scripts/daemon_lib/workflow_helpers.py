"""交互式路由菜单、确定性归档 README、作业轮询与收获终审辅助函数。"""

from __future__ import annotations

import collections
import gzip
import statistics
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agy_client import read_first_status_line, run_agy_agent
from .backends import fetch_remote_probe, query_local_job_once, query_lrw_job_once
from .core import (
    MODEL_RESULT_AUDITOR,
    discover_lrw_mcp_binary,
    now_iso,
    read_text_utf8,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .mcp_bridge import LrwMcpBridge
from .project_map import (
    build_executed_scripts_digest,
    parse_audit_sections,
    resolve_project_map_path,
    update_project_map_on_pass,
)
from .provenance import (
    collect_local_provenance_and_hashes,
    format_provenance_readme_section,
    is_file_older_than_run_start,
    verify_archive_numbers_grounding,
)
from .state import parse_spec_header, save_watch_state

if TYPE_CHECKING:
    import argparse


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
    if not raw_idx.isdigit():
        raise RuntimeError(f"无效的目标编号输入: {raw_idx!r}（请输入 1-{len(choices)} 的整数）")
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
            if cpu_in.isdigit():
                overrides["cpu"] = int(cpu_in)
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
    """由 Python 原样截取真实参数、核心执行命令、SHA256、作业句柄、溯源账本与审核员对账/归档摘要组装最终 README.md"""
    notes, _ = parse_audit_sections(audit_text)
    scripts_digest = build_executed_scripts_digest(task_dir / "scripts", max_chars=9000)
    state_dir = task_dir / "state"
    spec_txt = read_text_utf8(task_dir / "01_spec.md", lossy=True) if (task_dir / "01_spec.md").is_file() else ""
    smoke_txt = read_text_utf8(state_dir / "smoke_test.md", lossy=True) if (state_dir / "smoke_test.md").is_file() else ""
    grounding = verify_archive_numbers_grounding(notes, [probe_text, spec_txt, smoke_txt, scripts_digest])
    state_dir.mkdir(parents=True, exist_ok=True)
    import json as _json
    write_text_utf8_lf(state_dir / "number_grounding.json", _json.dumps(grounding, ensure_ascii=False, indent=2) + "\n")
    if grounding.get("ungrounded"):
        print(f"[归档数字溯源提示] 以下高精度数值未在探针摘要中直接检出，已标注于 README: {grounding['ungrounded']}", flush=True)
    prov_section = format_provenance_readme_section(state_dir, grounding)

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
        f"## 一、实际执行 vs 原方案对账、核心结果与下一步\n\n"
        f"{notes}\n\n"
        f"## 二、实际生效的参数与核心执行命令（Python 原样摘录）\n\n"
        f"{scripts_digest}\n\n"
        f"## 三、产出文件物理清单\n\n```text\n{file_listing}\n```\n\n"
        f"{prov_section}\n"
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
    consecutive_errors = 0
    max_poll_errors = 5

    print(
        f"[观察员轮询] backend={backend} | handle={receipt.get('handle_type')} | "
        f"id={receipt.get('job_id') or receipt.get('task_id') or receipt.get('pid')} | interval={poll_sec}s"
    )
    while True:
        try:
            if backend == "local":
                snap = query_local_job_once(receipt)
            else:
                assert bridge is not None
                snap = query_lrw_job_once(bridge, receipt)
            consecutive_errors = 0
        except Exception as exc:
            consecutive_errors += 1
            if consecutive_errors >= max_poll_errors:
                watch["phase"] = "UNKNOWN_NEEDS_CHECK"
                watch["last_poll"] = {"checked_at": now_iso(), "status": "poll_error", "error": str(exc)[:400]}
                save_watch_state(task_dir, watch)
                raise RuntimeError(
                    f"连续 {max_poll_errors} 次轮询异常（最后错误: {exc}）；任务仍可能运行中，未做盲目重提。"
                    f"请用 `python daemon_runner.py status {task_dir}` 核实后再 `resume`。"
                ) from exc
            print(f"[轮询抖动重试 {consecutive_errors}/{max_poll_errors}] {exc}（{poll_sec}s 后重试）", flush=True)
            time.sleep(poll_sec)
            continue

        if not snap.get("done") and not snap.get("unknown") and watch.get("phase") == "UNKNOWN_NEEDS_CHECK":
            watch["phase"] = "RUNNING"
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


VALID_AUDIT_VERDICTS = ("STATUS: PASS", "STATUS: RETRY_CODE", "STATUS: ESCALATE_ARCHITECT")


_PROBE_TEMP_DIR_NAMES = {"tmp", "temp", "checkpoints", "cache", "smoke_test"}


def _is_temp_rel_path(rel: Path) -> bool:
    return any(part.lower() in _PROBE_TEMP_DIR_NAMES for part in rel.parts[:-1])


def _format_human_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{n}B"


def collect_local_probe(work_dir: Path, probe_out: Path) -> None:
    """纯 Python 本地结果体检探针（跨 Windows / Linux / macOS，顶层交付优先全量列出，临时目录仅做汇总）"""
    lines: list[str] = ["=== 1. 目录文件清单与大小 ==="]
    all_files: list[Path] = []
    res_dir = work_dir / "results"
    has_results = res_dir.is_dir()
    marker_file = work_dir / "logs" / "._run_start_marker"

    def _stale_suffix(fp: Path) -> str:
        return " [STALE_OLDER_THAN_RUN_START]" if is_file_older_than_run_start(fp, marker_file) else ""

    if work_dir.is_dir():
        for p in sorted(work_dir.rglob("*")):
            rel = p.relative_to(work_dir)
            if len(rel.parts) > 4 or any(part.startswith(".") for part in rel.parts):
                continue
            if p.is_file() and not _is_temp_rel_path(rel):
                all_files.append(p)

    if has_results:
        top_res_files = [p for p in all_files if p.parent == res_dir][:200]
        sub_res_files = [p for p in all_files if res_dir in p.parents and p.parent != res_dir][:120]
        other_root_files = [
            p for p in all_files
            if res_dir not in p.parents and p.parent != res_dir
            and len(p.relative_to(work_dir).parts) <= 2
            and p.relative_to(work_dir).parts[0] not in ("logs", "scripts")
        ][:40]

        lines.append("[顶层正式交付文件 results/ (maxdepth 1)]")
        if not top_res_files:
            lines.append("(无顶层文件)")
        else:
            for p in top_res_files:
                lines.append(f"{p.stat().st_size:>12} bytes | {p.relative_to(work_dir).as_posix()}{_stale_suffix(p)}")

        lines.append("[非临时子目录交付文件 (maxdepth 2..4)]")
        if not sub_res_files:
            lines.append("(无非临时子目录文件)")
        else:
            for p in sub_res_files:
                lines.append(f"{p.stat().st_size:>12} bytes | {p.relative_to(work_dir).as_posix()}{_stale_suffix(p)}")

        temp_dirs: list[Path] = []
        for d in sorted(res_dir.rglob("*")):
            if not d.is_dir():
                continue
            rel_d = d.relative_to(res_dir)
            if len(rel_d.parts) <= 2 and d.name.lower() in _PROBE_TEMP_DIR_NAMES:
                temp_dirs.append(d)
        if temp_dirs:
            lines.append("[临时/中间目录磁盘占用汇总 (不逐文件展开)]")
            for td in temp_dirs:
                fcnt = 0
                tot_bytes = 0
                for fp in td.rglob("*"):
                    if fp.is_file():
                        fcnt += 1
                        tot_bytes += fp.stat().st_size
                lines.append(
                    f"  {_format_human_bytes(tot_bytes)} | files={fcnt} | {td.relative_to(work_dir).as_posix()}"
                )

        for p in other_root_files:
            lines.append(f"{p.stat().st_size:>12} bytes | {p.relative_to(work_dir).as_posix()}")
    else:
        for p in all_files[:200]:
            lines.append(f"{p.stat().st_size:>12} bytes | {p.relative_to(work_dir).as_posix()}")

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
    previewed_tables: set[Path] = set()
    top_dir_for_tables = res_dir if has_results else work_dir
    top_tables = [
        p for p in all_files
        if p.parent == top_dir_for_tables and p.suffix.lower() in tabular_exts
    ][:25]
    if top_tables:
        lines.append("[顶层正式表格逐表预览 (maxdepth 1, 最多 25 张)]")
        for tf in top_tables:
            previewed_tables.add(tf)
            rel = tf.relative_to(work_dir).as_posix()
            sz = tf.stat().st_size
            raw_lines = read_text_utf8(tf, lossy=True).splitlines()
            cnt = len(raw_lines)
            lines.append(f"--- TOP-LEVEL TABLE: {rel} (lines={cnt}, bytes={sz}) ---")
            if cnt <= 40 and sz <= 12288:
                lines.append("[FULL TABLE]:")
                lines.extend(ln[:240] for ln in raw_lines)
            else:
                lines.append("[HEAD 8]:")
                lines.extend(ln[:240] for ln in raw_lines[:8])
                if cnt > 8:
                    lines.append("[TAIL 2]:")
                    lines.extend(ln[:240] for ln in raw_lines[-2:])

    by_ext: dict[str, list[tuple[int, Path]]] = collections.defaultdict(list)
    for f in all_files:
        rel_parts = f.relative_to(work_dir).parts
        if f.suffix.lower() in tabular_exts and "logs" not in rel_parts and "scripts" not in rel_parts:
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
        sample_indices = sorted({0, len(items) // 2, len(items) - 1})
        for idx in sample_indices:
            cnt, fp = items[idx]
            rel = fp.relative_to(work_dir).as_posix()
            if fp in previewed_tables:
                lines.append(f"--- SAMPLE FILE: {rel} (lines={cnt}, bytes={fp.stat().st_size}) [已在顶层预览，略去重复内容] ---")
                continue
            raw_lines = read_text_utf8(fp, lossy=True).splitlines()
            head3 = [ln[:240] for ln in raw_lines[:3]]
            tail2 = [ln[:240] for ln in raw_lines[-2:]] if len(raw_lines) > 3 else []
            lines.append(f"--- SAMPLE FILE: {rel} (lines={cnt}, bytes={fp.stat().st_size}) ---")
            lines.append("[HEAD 3]:\n" + "\n".join(head3))
            if tail2:
                lines.append("[TAIL 2]:\n" + "\n".join(tail2))

    lines.append("\n=== 4. 关键非表格交付文件抽检 (.json/.md/.pdf/.png/.svg/.fa/.fasta/.nwk/.rds/.bam) ===")
    nontab_exts = {".json", ".md", ".pdf", ".png", ".svg", ".fa", ".fasta", ".nwk", ".rds", ".bam"}
    nt_candidates = [
        p for p in all_files
        if p.suffix.lower() in nontab_exts
        and (not has_results or res_dir in p.parents)
        and "logs" not in p.relative_to(work_dir).parts
        and "scripts" not in p.relative_to(work_dir).parts
    ]
    top_nt = [p for p in nt_candidates if p.parent == (res_dir if has_results else work_dir)]
    sub_nt = [p for p in nt_candidates if p.parent != (res_dir if has_results else work_dir)]
    nt_files = [*top_nt, *sub_nt][:60]
    if not nt_files:
        lines.append("(无此类交付文件)")
    else:
        nt_preview_cnt = 0
        for nf in nt_files:
            rel = nf.relative_to(work_dir).as_posix()
            sz = nf.stat().st_size
            lines.append(f"[DELIVERABLE] {rel} ({sz} bytes)")
            if nf.suffix.lower() in (".json", ".md") and sz > 0 and nt_preview_cnt < 12:
                nt_preview_cnt += 1
                all_nf_lines = read_text_utf8(nf, lossy=True).splitlines()
                excerpt = [ln[:240] for ln in all_nf_lines[:50]]
                if excerpt:
                    lines.extend(excerpt)
                if len(all_nf_lines) > 50:
                    lines.append(f"... [truncated: total {len(all_nf_lines)} lines, {sz} bytes]")

    write_text_utf8_lf(probe_out, "\n".join(lines) + "\n")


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
    reuse_probe: bool = False,
    project_map_path: Path | None = None,
) -> str:
    """零退出码后执行：采集折叠探针 -> Neon 结果审核与归档（审核员无有效输出时仅重试审核员，绝不误判为 RETRY_CODE）"""
    state_dir = task_dir / "state"
    spec_file = task_dir / "01_spec.md"
    probe_file = state_dir / "probe_summary.txt"
    audit_file = task_dir / "02_audit_result.md"
    receipt = watch["receipt"]

    if reuse_probe and probe_file.is_file() and read_text_utf8(probe_file, lossy=True).strip():
        print(f"[复用探针] 直接使用已采集的 {probe_file.name} 重新执行结果审核。", flush=True)
    else:
        watch["phase"] = "PROBING"
        save_watch_state(task_dir, watch)

        if target["backend"] == "local":
            work_p = Path(receipt["work_dir"])
            collect_local_probe(work_p, probe_file)
            collect_local_provenance_and_hashes(
                task_dir=task_dir,
                work_dir=work_p,
                state_dir=state_dir,
                approved_sha256=str(watch.get("approved_sha256") or ""),
            )
        else:
            assert bridge is not None
            fetch_remote_probe(bridge, receipt, probe_file)

    probe_text = probe_file.read_text(encoding="utf-8-sig")

    watch["phase"] = "AUDITING"
    save_watch_state(task_dir, watch)

    spec_text = spec_file.read_text(encoding="utf-8-sig")
    scripts_digest = build_executed_scripts_digest(task_dir / "scripts", max_chars=4200)
    smoke_file = state_dir / "smoke_test.md"
    smoke_note = ""
    if smoke_file.is_file():
        smoke_txt = read_text_utf8(smoke_file, lossy=True).strip()
        if smoke_txt:
            smoke_note = f"\n\n=== state/smoke_test.md (含工程师偏差登记如有) ===\n{smoke_txt[:2000]}"

    verdict = ""
    last_raw_out = ""
    for audit_try in (1, 2):
        audit_file.unlink(missing_ok=True)
        if audit_try == 1:
            probe_payload = probe_text
            retry_note = ""
        else:
            if len(probe_text) > 18000:
                probe_payload = (
                    probe_text[:10000]
                    + f"\n... [中间省略，完整探针见 {probe_file}] ...\n"
                    + probe_text[-7000:]
                )
            else:
                probe_payload = probe_text
            retry_note = (
                "【格式重试提醒】你上一轮未输出有效裁决（缺少首行 STATUS: 状态码）。"
                "本次禁止空回复或闲聊，第一行必须严格输出 `STATUS: PASS`、`STATUS: RETRY_CODE` 或 `STATUS: ESCALATE_ARCHITECT`。\n\n"
            )

        packed_audit_input = (
            retry_note
            + "请严格对照下方已完整内联的 01_spec.md、实际签发脚本参数/命令摘录、smoke_test 记录与实地采集的 probe_summary.txt 完成核验"
            "（严禁调用任何 lrworkspace MCP 工具或重复 read_file 已内联文件；尽量在 1～2 轮内直接输出最终裁决），"
            "直接输出完整的 02_audit_result.md 内容（首行必须是 STATUS: PASS / RETRY_CODE / ESCALATE_ARCHITECT；"
            "当且仅当 STATUS: PASS 时，在末尾附 `=== ARCHIVE_NOTES ===`〔含「实际执行 vs 原方案对账」与「核心结果、清理建议与下一步」〕"
            "及紧随其后的 5 行 `=== PROJECT_MAP_ENTRY ===`）。\n\n"
            f"=== 01_spec.md ===\n{spec_text}\n\n"
            f"=== 实际签发脚本参数与执行命令摘录 ===\n{scripts_digest}"
            f"{smoke_note}\n\n"
            f"=== state/probe_summary.txt ===\n{probe_payload}"
        )
        last_raw_out = run_agy_agent(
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
        if verdict in VALID_AUDIT_VERDICTS:
            break
        if audit_try == 1:
            print(
                f"[结果审核重试] 审核员第 1 次未生成有效 STATUS 裁决（解析到 {verdict!r}），仅重跑审核员一次（绝不打回工程师或重提作业）...",
                flush=True,
            )

    if verdict == "STATUS: PASS":
        audit_body = audit_file.read_text(encoding="utf-8-sig")
        build_deterministic_readme(
            task_dir=task_dir,
            target=target,
            approved_sha256=watch.get("approved_sha256", ""),
            receipt=receipt,
            audit_text=audit_body,
            probe_text=probe_text,
        )
        eff_map = project_map_path or resolve_project_map_path(
            task_dir,
            spec_meta=parse_spec_header(spec_file) if spec_file.is_file() else None,
        )
        update_project_map_on_pass(task_dir, spec_file, audit_body, eff_map)
        watch["phase"] = "COMPLETED"
        save_watch_state(task_dir, watch)
        print(f"[全流程通过] 已生成归档报告: {task_dir / 'README.md'}")
        return verdict

    if verdict not in VALID_AUDIT_VERDICTS:
        excerpt = (last_raw_out or "").strip()[:1200] or "(模型返回为空)"
        err_doc = (
            "STATUS: AUDIT_ERROR\n\n"
            "[结果审核员异常] 连续 2 次未生成有效的 `STATUS: PASS / RETRY_CODE / ESCALATE_ARCHITECT` 裁决。\n"
            "- 已按安全规则直接中止返工，**严禁将已通过审核并跑完（exit=0）的代码退回给 bio-engineer 重做**。\n"
            f"- 探针文件已完整保留: {probe_file}\n"
            f"- 恢复命令（仅重跑结果审核，不重提作业）: `python daemon_runner.py resume {task_dir}`\n\n"
            f"=== 审核员原始输出片段 ===\n{excerpt}\n"
        )
        write_text_utf8_lf(audit_file, err_doc)
        watch["phase"] = "AUDIT_ERROR"
        save_watch_state(task_dir, watch)
        return "STATUS: AUDIT_ERROR"

    return verdict
