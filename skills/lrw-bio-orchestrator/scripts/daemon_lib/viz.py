"""CNS 顶刊美工 Agent 与本地可演进审美记忆库（visual-memory/）。"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agy_client import run_agy_agent
from .backends import query_lrw_job_once
from .env_probe import extract_relevant_server_doc
from .core import (
    AGY_EXHIGH_FLAG,
    MODEL_VISUAL_DESIGNER,
    SCRIPT_ROOT,
    _is_helium_model,
    decode_bytes_safe,
    find_real_bash,
    now_iso,
    read_text_utf8,
    resolve_dir_default,
    resolve_role_prompt_file,
    utf8_child_env,
    write_text_utf8_lf,
)
from .mcp_bridge import LrwMcpBridge
from .provenance import verify_results_immutability_after_viz
from .state import (
    _filter_batch_options,
    build_effective_target,
    derive_default_jobname,
    list_clean_script_files,
    load_watch_state,
    parse_spec_header,
    resolve_server_doc_path,
)

if TYPE_CHECKING:
    import argparse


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
    spec_txt = spec_file.read_text(encoding="utf-8-sig") if spec_file.is_file() else ""
    srv_txt = extract_relevant_server_doc(
        server_doc,
        f"{spec_txt}\n{audit_txt}\nRscript python3 matplotlib ggplot2 patchwork cowplot ggrepel cairo pdf png",
    )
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
        + "请基于下方真实结果数据与本地 CNS 审美手册（严禁对下方已内联的审美手册、环境档案、01_spec.md、02_audit_result.md 与 probe_summary.txt 重复调用 read_file），在 `scripts/viz_run.py` 或 `scripts/viz_run.R`（远程 lrw 请提供统一入口 `scripts/viz_run.sh` 调用对应 Rscript/python3 绝对路径，将所有 PDF/PNG/plot_data.tsv 输出到当前工作目录 `results/figures/` 下）中编写 2~3 套不同呈现维度的 CNS 顶刊级可视化方案，"
        "并在输出文本中包含 `=== VISUAL_RATIONALE ===`、`=== DESIGN_ARCHIVE_ENTRY ===`"
        + (" 以及更新后的 `=== PLAYBOOK_UPDATE ===`" if feedback else "（如有新审美提炼可附 `=== PLAYBOOK_UPDATE ===`）")
        + "。\n\n"
        f"=== 本地持久审美手册 (cns_style_playbook.md) ===\n{playbook_file.read_text(encoding='utf-8-sig')}\n\n"
        f"=== 近期出图经验归档尾部 ===\n{recent_arch}\n\n"
        f"=== 目标环境已验证软件档案 ({server_doc.name}) ===\n{srv_txt}\n\n"
        f"=== 01_spec.md ===\n{spec_txt}\n\n"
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
        elif (scripts_dir / "viz_run.sh").is_file() and find_real_bash():
            viz_cmd = [find_real_bash() or "bash", str((scripts_dir / "viz_run.sh").resolve())]
        if viz_cmd:
            vres = subprocess.run(viz_cmd, cwd=work_dir, env=utf8_child_env(), capture_output=True, text=False)
            if vres.returncode != 0:
                print(f"[美工绘图警告] 本地绘图脚本返回非零 ({vres.returncode}):\n{decode_bytes_safe(vres.stderr)[:800]}")
            else:
                fig_src_root = work_dir / "results" / "figures"
                for fig in sorted(fig_src_root.rglob("*")):
                    if fig.is_file() and fig.name != "._fig_manifest.txt":
                        rel_fig = fig.relative_to(fig_src_root)
                        dst_fig = viz_notes_out.parent / rel_fig
                        dst_fig.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(fig, dst_fig)
                print(f"[美工出图完成] 多方案图表与底层绘图数据已归档至: {viz_notes_out.parent}")
                verify_results_immutability_after_viz(
                    task_dir=task_dir,
                    target=target,
                    state_dir=task_dir / "state",
                )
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
            viz_files = [
                p for p in list_clean_script_files(scripts_dir)
                if p.name.startswith("viz_")
                or (p.suffix.lower() in (".py", ".r", ".pl", ".sh") and p.name not in ("run.sh", "run.py", "run.ps1"))
            ]
            for vf in viz_files:
                rel_vf = vf.relative_to(scripts_dir).as_posix()
                bridge.call_tool("workspace_write_file", {
                    "workspace_id": ws_id,
                    "relative_path": f"{rel_dir}/scripts/{rel_vf}",
                    "local_path": str(vf.resolve()),
                    "transport": "auto",
                })
            if (scripts_dir / "viz_run.sh").is_file():
                r_root = str(ws_info.get("remote_work_dir", "")).rstrip("/")
                abs_rdir = f"{r_root}/{rel_dir}" if r_root else rel_dir
                v_cmd = (
                    f"cd {shlex.quote(abs_rdir)} && mkdir -p results/figures logs && "
                    f"rm -f results/figures/._fig_manifest.txt && "
                    f"export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 && "
                    f"LC_ALL=C awk 'NR==1{{sub(/^\\357\\273\\277/,\"\")}} {{sub(/\\r$/,\"\"); print}}' scripts/viz_run.sh > scripts/._viz_lf.sh && "
                    f"bash scripts/._viz_lf.sh; vrc=$?; rm -f scripts/._viz_lf.sh; [ \"$vrc\" -eq 0 ] || exit \"$vrc\"; "
                    f"find results/figures -maxdepth 2 -type f ! -name '._fig_manifest.txt' | sort > results/figures/._fig_manifest.txt"
                )
                node_mode = str(ws_info.get("node_execution_mode") or "submit_only")
                r_args: dict[str, Any] = {"workspace_id": ws_id, "command": v_cmd, "timeout_sec": 300}
                if node_mode in ("direct_compute", "single_server"):
                    r_args["force"] = "direct"
                    r_args["background"] = False
                elif node_mode == "submit_only":
                    r_args["force"] = "cluster"
                    r_args["execution_path"] = "submit"
                    viz_batch: dict[str, Any] = {
                        "cpu": 1,
                        "jobname": derive_default_jobname(task_dir, scheduler=ws_info.get("scheduler"), prefix="viz_"),
                    }
                    filtered_batch = _filter_batch_options(target.get("batch"))
                    for bkey in ("partition", "queue", "pbs_flavor"):
                        if filtered_batch.get(bkey):
                            viz_batch[bkey] = filtered_batch[bkey]
                    r_args["batch"] = viz_batch
                else:
                    r_args["force"] = "cluster"
                    r_args["background"] = False
                vres = bridge.call_tool("workspace_run", r_args)
                v_rc = (vres.get("result") or {}).get("exit_code")
                poll_aborted = False
                if vres.get("job_id") or vres.get("task_id"):
                    rec: dict[str, Any] = (
                        {"backend": "lrw", "handle_type": "scheduler_job", "workspace_id": ws_id, "job_id": str(vres["job_id"])}
                        if vres.get("job_id")
                        else {"backend": "lrw", "handle_type": "ssh_task", "workspace_id": ws_id, "task_id": str(vres["task_id"])}
                    )
                    waited, unknowns, poll_errors = 0, 0, 0
                    while True:
                        try:
                            snap = query_lrw_job_once(bridge, rec, tail_lines=120)
                            poll_errors = 0
                        except Exception as exc:
                            poll_errors += 1
                            if poll_errors >= 3 or waited >= 1800:
                                print(f"[远程美工告警] 绘图任务连续 {poll_errors} 次轮询异常，跳过自动拉回 ({exc})", flush=True)
                                poll_aborted = True
                                break
                            print(f"[远程美工轮询抖动重试 {poll_errors}/3] {exc}", flush=True)
                            time.sleep(15)
                            waited += 15
                            continue
                        if snap.get("done"):
                            v_rc = snap.get("exit_code")
                            if v_rc not in (0, None):
                                print(f"[远程美工告警] 绘图任务退出码={v_rc}:\n{snap.get('stderr_tail', '')}")
                            break
                        if snap.get("unknown"):
                            unknowns += 1
                            if unknowns >= 3:
                                print(f"[远程美工告警] 绘图任务连续 3 次状态 unknown，跳过自动拉回 ({rec})")
                                poll_aborted = True
                                break
                        else:
                            unknowns = 0
                        if waited >= 1800:
                            print(f"[远程美工告警] 绘图任务等待超时 (1800s)，跳过自动拉回 ({rec})")
                            poll_aborted = True
                            break
                        time.sleep(15)
                        waited += 15
                else:
                    if v_rc not in (0, None):
                        print(f"[远程美工告警] 绘图脚本退出码={v_rc}:\n{(vres.get('result') or {}).get('stderr', '')[:800]}")

                manifest_txt = ""
                if not poll_aborted and v_rc in (0, None):
                    try:
                        mf_res = bridge.call_tool("workspace_read_file", {
                            "workspace_id": ws_id,
                            "root": "work",
                            "relative_path": f"{rel_dir}/results/figures/._fig_manifest.txt",
                            "timeout_sec": 120,
                        })
                        manifest_txt = str(mf_res.get("content") or "")
                    except Exception as exc:
                        print(f"[远程美工告警] 读取图表清单 ._fig_manifest.txt 失败: {exc}")

                downloaded = 0
                for ln in manifest_txt.splitlines():
                    fig_rel = ln.strip().replace("\\", "/")
                    if not fig_rel or Path(fig_rel).name == "._fig_manifest.txt":
                        continue
                    r_rel = f"{rel_dir}/{fig_rel}"
                    sub_rel = fig_rel[len("results/figures/"):] if fig_rel.startswith("results/figures/") else Path(fig_rel).name
                    local_dst = (viz_notes_out.parent / sub_rel).resolve()
                    if viz_notes_out.parent.resolve() in local_dst.parents or local_dst.parent == viz_notes_out.parent.resolve():
                        local_dst.parent.mkdir(parents=True, exist_ok=True)
                        tmp_dst = local_dst.with_name(f".{local_dst.name}.{os.getpid()}.tmp")
                        tmp_dst.unlink(missing_ok=True)
                        try:
                            bridge.call_tool("workspace_download_file", {
                                "workspace_id": ws_id,
                                "root": "work",
                                "relative_path": r_rel,
                                "local_path": str(tmp_dst),
                                "transport": "auto",
                            })
                            tmp_dst.replace(local_dst)
                        except Exception:
                            tmp_dst.unlink(missing_ok=True)
                            raise
                        downloaded += 1
                if downloaded:
                    print(f"[远程美工出图并回传完成] 已拉回 {downloaded} 个文件至本地: {viz_notes_out.parent}")
                else:
                    print(f"[远程美工告警] 未检测到可拉回的图表文件（v_rc={v_rc}），请核查远端 {rel_dir}/results/figures/")
                verify_results_immutability_after_viz(
                    task_dir=task_dir,
                    target=target,
                    state_dir=task_dir / "state",
                    bridge=bridge,
                    ws_info=ws_info,
                )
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
