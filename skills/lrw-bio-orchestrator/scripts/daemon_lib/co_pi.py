"""阶段二方法蓝图异构 Co-PI 红队预审闭环（Helium XHigh ↔ Neon High，最多 3 轮，早停 + 增量补丁）。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .agy_client import run_agy_agent
from .core import (
    AGY_EXHIGH_FLAG,
    DEFAULT_MAX_CO_PI_ROUNDS,
    MODEL_ARCHITECT,
    MODEL_CO_PI,
    now_iso,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .state import save_watch_state

if TYPE_CHECKING:
    from pathlib import Path


def is_stage2_method_draft(text: str) -> bool:
    """判断架构师输出是否为阶段二方法蓝图草稿（严格排除阶段一工作内容讨论）。"""
    t = (text or "").strip()
    if not t:
        return False
    head = "\n".join(t.splitlines()[:5])
    if "阶段一" in head and "阶段二" not in head:
        return False
    if "阶段二" in head or "方法细节" in head:
        return True
    markers = ("关键参数", "预期命令", "输入/输出", "输入输出", "命令骨架", "Step 1", "步骤 1")
    return sum(1 for m in markers if m in t) >= 3


def parse_co_pi_verdict(text: str) -> str:
    """解析 Co-PI 首行状态码（STATUS: APPROVED / STATUS: REVISE）。"""
    for ln in (text or "").splitlines()[:8]:
        s = ln.strip().lstrip("#>- ").strip().strip("`*")
        up = s.upper()
        if up.startswith("STATUS: APPROVED"):
            return "STATUS: APPROVED"
        if up.startswith("STATUS: REVISE"):
            return "STATUS: REVISE"
    return ""


def _strip_leading_status_line(text: str) -> str:
    lines = (text or "").strip().splitlines()
    if lines:
        head = lines[0].strip().lstrip("#>- ").strip().strip("`*").upper()
        if head.startswith("STATUS:"):
            return "\n".join(lines[1:]).lstrip()
    return (text or "").strip()


def _ensure_stage2_debate_header(text: str) -> str:
    """确保定稿蓝图仍以 STATUS: DEBATE [阶段二：方法细节确认] 开头，绝不绕过研究者确认直接签发 01_spec.md。"""
    stripped = (text or "").strip()
    if not stripped:
        return stripped
    first_ln = stripped.splitlines()[0].strip().lstrip("#>- ").strip().strip("`*")
    if first_ln.upper().startswith(("STATUS: DEBATE", "NEED_DEBATE:")):
        return stripped
    return f"STATUS: DEBATE [阶段二：方法细节确认]\n\n{stripped}"


def _append_co_pi_summary_block(
    draft_text: str,
    co_pi_text: str,
    *,
    rounds_used: int,
    co_pi_model: str,
    approved: bool,
) -> str:
    body = _strip_leading_status_line(co_pi_text)
    status_label = f"第 {rounds_used} 轮直接通过" if approved else f"已达 {rounds_used} 轮上限，残留争议供研究者裁决"
    block = (
        f"\n\n---\n\n### Co-PI 异构预审结论（`{co_pi_model} {AGY_EXHIGH_FLAG}`，{status_label}）\n\n"
        f"{body}\n"
    )
    return _ensure_stage2_debate_header(draft_text.rstrip() + block)


def run_co_pi_blueprint_review(
    *,
    task_dir: Path,
    draft_text: str,
    req_text: str,
    debate_text: str,
    docs_text: str,
    hint_block: str,
    pm_block: str,
    prompts_dir: Path,
    watch: dict[str, Any],
    architect_model: str = MODEL_ARCHITECT,
    co_pi_model: str = MODEL_CO_PI,
    agy_bin: str = "agy",
    agy_mode: str = "stdin",
    max_rounds: int = DEFAULT_MAX_CO_PI_ROUNDS,
) -> tuple[str, dict[str, Any]]:
    """
    在阶段二方法蓝图交付研究者前，执行最多 max_rounds（默认 3）轮异构 Co-PI 红队预审：
    - 第 1 轮若直接 STATUS: APPROVED，立即早停并把 Co-PI 结论/QUESTION 合并进蓝图（零额外架构师轮次）；
    - 中间轮次强制架构师只吐增量补丁（MODE: CO_PI_DELTA），禁止重写整份蓝图；
    - 第 2~3 轮 APPROVED 或达到上限时，由架构师一次性合并定稿为完整阶段二蓝图并列出残留分歧交用户拍板。
    """
    try:
        co_pi_prompt = resolve_role_prompt_file(prompts_dir, "co_pi")
    except FileNotFoundError as exc:
        print(f"[Co-PI 跳过] {exc}，直接保留架构师阶段二蓝图。", flush=True)
        return draft_text, {"completed": False, "skipped": True, "reason": str(exc)}

    arch_prompt = resolve_role_prompt_file(prompts_dir, "architect")
    eff_max = max(1, int(max_rounds or DEFAULT_MAX_CO_PI_ROUNDS))
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    review_log_file = state_dir / "co_pi_review.md"

    # 新蓝图预审清掉旧 co_pi 会话句柄，确保红队独立审视
    convs = watch.get("conversations")
    if isinstance(convs, dict):
        convs.pop("co_pi", None)
    watch["phase"] = "CO_PI_REVIEW"
    save_watch_state(task_dir, watch)

    log_blocks: list[str] = [
        f"# 阶段二方法蓝图 Co-PI 异构红队预审记录 ({now_iso()})",
        f"- Architect: `{architect_model} high` | Co-PI: `{co_pi_model} {AGY_EXHIGH_FLAG}` | MaxRounds: `{eff_max}`",
        f"\n## [架构师阶段二蓝图初稿]\n{draft_text.strip()}",
    ]
    write_text_utf8_lf(review_log_file, "\n\n".join(log_blocks) + "\n")

    print(
        f"[Co-PI 异构预审启动] {co_pi_model} ({AGY_EXHIGH_FLAG}) ↔ {architect_model} (high) | 最多 {eff_max} 轮（无硬伤即早停）...",
        flush=True,
    )

    last_arch_delta = ""
    last_co_pi_out = ""
    converged = False
    rounds_used = 0

    for rnd in range(1, eff_max + 1):
        rounds_used = rnd
        if rnd == 1:
            co_pi_instruction = (
                f"【Co-PI 异构红队预审 第 1/{eff_max} 轮】\n"
                "以下是研究者与架构师完成阶段一对齐后，架构师刚起草的阶段二方法蓝图初稿。"
                "请作为独立同行红队 Co-PI 深度审视“科学目的与解释力 + 创新切入点 + 思考盲区与方法学硬伤 + 项目推进取舍”：\n"
                "- 区分问题类型（证据缺口/资源限制/技术故障/解释分歧）与“材料未体现”vs“明确缺陷”，不凭空捏造漏洞；\n"
                "- 三维度拆开评估：① 解释力（跑完到底能讲通什么生物学机制/排除哪几个竞争假说，还是仅停留在描述性名单罗列）；"
                "② 创新性与非平庸洞见（是否充分利用了本课题独特数据结构/演化或实验对照，若过于套路平庸请提出 1~2 个更犀利的低成本切入点，并把凑数步骤砍进“暂不做”）；"
                "③ 证据强度与主张边界（样本/独立重复/对照/缺失值语义/校正真正能坐实哪句结论）；\n"
                "- 重点抓：解释链条断裂、统计/因果/伪重复/对照/泄漏硬伤、高成本低增益未标“暂不做”、遗漏更低成本先验判别或替代路径、"
                "漏接 PROJECT_MAP 历史未决/阴性线索、停止转向条件含糊与并发策略不合理。\n"
                "硬约束：全篇严控 ≤ 100 行；首行严格输出 `STATUS: APPROVED` 或 `STATUS: REVISE`；"
                "无阻塞硬伤和重大不合理设计时立即 `STATUS: APPROVED` 早停（需研究者取舍或核实项放 `QUESTION`）。\n\n"
                f"命令行/目标约束:\n{hint_block}\n\n"
                f"=== 00_request.md ===\n{req_text}{pm_block}\n\n"
                f"=== 阶段一已对齐记录 (01_debate.md) ===\n{debate_text or '(无前置记录)'}\n\n"
                f"=== 环境索引摘要 ===\n{docs_text}\n\n"
                f"=== 架构师阶段二方法蓝图初稿 ===\n{draft_text}"
            )
            co_pi_delta = None
        else:
            history_txt = "\n\n".join(log_blocks)
            co_pi_instruction = (
                f"【Co-PI 异构红队预审 第 {rnd}/{eff_max} 轮（独立回退完整上下文）】\n"
                "请核验架构师针对上一轮 Co-PI 意见给出的增量回应与补丁（`MODE: CO_PI_DELTA`），"
                "逐条核销上轮编号（[已解决]/[同意架构师反驳]/[未解决]），不重提已对齐项，全篇严控 ≤ 100 行，"
                "首行严格输出 `STATUS: APPROVED` 或 `STATUS: REVISE`。\n\n"
                f"=== 00_request.md ===\n{req_text}\n\n"
                f"=== 完整预审历程 ===\n{history_txt}"
            )
            co_pi_delta = (
                f"【Co-PI 异构红队预审 第 {rnd}/{eff_max} 轮（增量核验）】\n"
                "请仅针对架构师本轮增量回应与局部补丁逐条核销上一轮的 `BLOCKER` / `UNREASONABLE`"
                "（标 `[已解决]` / `[同意架构师反驳]` / `[未解决]`），严禁重复已对齐项，全篇严控 ≤ 100 行，"
                "首行严格输出 `STATUS: APPROVED`（若核心硬伤与重大不合理项均已解决或反驳成立）或 `STATUS: REVISE`。\n\n"
                f"=== 架构师第 {rnd - 1} 轮增量回应与补丁 ===\n{last_arch_delta}\n\n"
                f"完整历程锚点（仅在历史压缩时回读）: {review_log_file}"
            )

        verdict = ""
        for cp_try in (1, 2):
            if cp_try == 1:
                c_instr, c_delta = co_pi_instruction, co_pi_delta
            else:
                print(
                    f"[Co-PI 格式重试] 第 {rnd}/{eff_max} 轮未解析到有效 STATUS 裁决（{verdict!r}），仅重试 Co-PI 一次...",
                    flush=True,
                )
                retry_prefix = (
                    "【格式重试提醒】你上一轮未输出有效首行状态码。"
                    "本次禁止空回复或寒暄，首行必须严格输出 `STATUS: APPROVED` 或 `STATUS: REVISE`，全篇 ≤ 100 行。\n\n"
                )
                c_instr = retry_prefix + co_pi_instruction
                c_delta = (retry_prefix + co_pi_delta) if co_pi_delta else None
            last_co_pi_out = run_agy_agent(
                role="co_pi",
                model=co_pi_model,
                thinking=AGY_EXHIGH_FLAG,
                system_prompt_file=co_pi_prompt,
                instruction=c_instr,
                delta_instruction=c_delta,
                session_key="co_pi",
                watch=watch,
                task_dir=task_dir,
                agy_bin=agy_bin,
                agy_mode=agy_mode,
            )
            verdict = parse_co_pi_verdict(last_co_pi_out)
            if verdict in ("STATUS: APPROVED", "STATUS: REVISE"):
                break

        log_blocks.append(f"## [Co-PI 第 {rnd}/{eff_max} 轮审查 | {verdict or 'UNPARSED'}]\n{last_co_pi_out.strip()}")
        write_text_utf8_lf(review_log_file, "\n\n".join(log_blocks) + "\n")

        if verdict not in ("STATUS: APPROVED", "STATUS: REVISE"):
            if rnd == 1:
                meta = {
                    "completed": False,
                    "skipped": True,
                    "rounds": 1,
                    "verdict": "INVALID_OUTPUT",
                    "model": co_pi_model,
                    "log_file": str(review_log_file),
                    "updated_at": now_iso(),
                }
                watch["co_pi_review"] = meta
                save_watch_state(task_dir, watch)
                print(
                    "[Co-PI 告警] 连续 2 次未返回有效 STATUS: APPROVED/REVISE，直接保留架构师阶段二蓝图，不浪费额外轮次。",
                    flush=True,
                )
                return draft_text, meta
            print(
                f"[Co-PI 告警] 第 {rnd}/{eff_max} 轮连续 2 次未返回有效 STATUS 裁决，停止继续迭代并交架构师合并已有补丁。",
                flush=True,
            )
            break

        if verdict == "STATUS: APPROVED":
            converged = True
            if rnd == 1:
                final_draft = _append_co_pi_summary_block(
                    draft_text,
                    last_co_pi_out,
                    rounds_used=1,
                    co_pi_model=co_pi_model,
                    approved=True,
                )
                meta = {
                    "completed": True,
                    "rounds": 1,
                    "verdict": "APPROVED",
                    "model": co_pi_model,
                    "log_file": str(review_log_file),
                    "updated_at": now_iso(),
                }
                watch["co_pi_review"] = meta
                save_watch_state(task_dir, watch)
                print(
                    f"[Co-PI 预审通过] 第 1/{eff_max} 轮直接 APPROVED（无阻断硬伤，早停省额度），已并入阶段二蓝图。",
                    flush=True,
                )
                return final_draft, meta
            print(f"[Co-PI 预审通过] 第 {rnd}/{eff_max} 轮 APPROVED，交架构师一次性合并定稿蓝图...", flush=True)
            break

        if rnd == eff_max:
            print(f"[Co-PI 预审达上限] 已满 {eff_max} 轮仍存分歧，交架构师合并已采纳修改并列明残留分歧供研究者裁决...", flush=True)
            break

        # 中间轮次：强制架构师仅输出增量补丁，严禁重写整份蓝图
        history_txt = "\n\n".join(log_blocks)
        arch_delta_body = (
            f"MODE = CO_PI_DELTA（阶段二 Co-PI 异构预审 第 {rnd}/{eff_max} 轮 | 严禁重写全文）\n"
            "异构红队 Co-PI（Helium XHigh）对你的阶段二蓝图提出了以下问题理解、方法与项目推进审查意见。\n"
            "硬约束：\n"
            "1. **严禁重写整份 `01_method_draft.md`**；首行输出 `MODE: CO_PI_DELTA`；\n"
            "2. 逐条客观回应每条 `BLOCKER` 与 `UNREASONABLE`（明确标 `[采纳修改]` / `[部分采纳]` / `[有据反驳]` + 简明依据，涉及“材料未体现/待核实”的直接澄清或标待研究者拍板，不盲从也不敷衍）；\n"
            "3. 仅输出对应章节/步骤/参数表/暂不做/停止条件行的局部修改补丁（改前→改后），以便 Co-PI 快速核销。\n\n"
            f"=== Co-PI 第 {rnd} 轮审查意见 ===\n{last_co_pi_out}"
        )
        arch_full_fallback = (
            f"{arch_delta_body}\n\n"
            f"=== 00_request.md ===\n{req_text}{pm_block}\n\n"
            f"=== 完整预审历程 ===\n{history_txt}\n\n"
            f"{docs_text}"
        )
        last_arch_delta = run_agy_agent(
            role="architect_co_pi_delta",
            model=architect_model,
            thinking="high",
            system_prompt_file=arch_prompt,
            instruction=arch_full_fallback,
            delta_instruction=f"{arch_delta_body}\n\n完整历程锚点（仅在历史压缩时回读）: {review_log_file}",
            session_key="architect",
            watch=watch,
            task_dir=task_dir,
            agy_bin=agy_bin,
            agy_mode=agy_mode,
        )
        log_blocks.append(f"## [架构师第 {rnd} 轮增量补丁]\n{last_arch_delta.strip()}")
        write_text_utf8_lf(review_log_file, "\n\n".join(log_blocks) + "\n")

    # 收敛合并定稿：将多轮采纳补丁一次性合入完整阶段二方法蓝图，并列出 Co-PI 结论、残留分歧与 QUESTION
    consolidate_reason = (
        f"Co-PI（{co_pi_model} {AGY_EXHIGH_FLAG}）已在第 {rounds_used}/{eff_max} 轮输出 `STATUS: APPROVED` 收敛。"
        if converged
        else f"已完成 {rounds_used}/{eff_max} 轮上限互审，仍有未完全收敛的分歧项，需客观呈现双方理由交研究者裁决。"
    )
    history_txt = "\n\n".join(log_blocks)
    consolidate_core = (
        f"MODE = CO_PI_CONSOLIDATE（{consolidate_reason}）\n"
        "请完成阶段二方法蓝图一次性合并定稿（交付研究者审阅确认，**严禁跳过研究者直接输出正式 01_spec.md**）：\n"
        "1. 首行必须严格保持 `STATUS: DEBATE [阶段二：方法细节确认]`；\n"
        "2. 将前几轮已采纳的所有局部补丁干净合入完整的 6 块阶段二方法蓝图正文；\n"
        "3. 在「待研究者拍板项」前单列紧凑小节 `### Co-PI 异构预审结论与残留分歧（Helium XHigh）`，"
        "写清走了几轮、已修掉的关键硬伤/不合理点、双方仍存分歧项（各用 1 句客观陈述架构师与 Co-PI 双方理由），"
        "并将 Co-PI 提出的 `QUESTION` 一并并入「待研究者拍板项」。\n\n"
        f"=== Co-PI 最终轮（第 {rounds_used} 轮）意见 ===\n{last_co_pi_out}"
    )
    consolidated = run_agy_agent(
        role="architect_co_pi_consolidate",
        model=architect_model,
        thinking="high",
        system_prompt_file=arch_prompt,
        instruction=(
            f"{consolidate_core}\n\n"
            f"=== 00_request.md ===\n{req_text}{pm_block}\n\n"
            f"=== 完整预审历程 ===\n{history_txt}\n\n"
            f"{docs_text}"
        ),
        delta_instruction=f"{consolidate_core}\n\n完整历程锚点（仅在历史压缩时回读）: {review_log_file}",
        session_key="architect",
        watch=watch,
        task_dir=task_dir,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
    )

    if consolidated.strip():
        final_draft = _ensure_stage2_debate_header(consolidated)
    else:
        final_draft = _append_co_pi_summary_block(
            draft_text,
            last_co_pi_out,
            rounds_used=rounds_used,
            co_pi_model=co_pi_model,
            approved=converged,
        )

    log_blocks.append(f"## [架构师合并定稿蓝图（交付研究者）]\n{final_draft.strip()}")
    write_text_utf8_lf(review_log_file, "\n\n".join(log_blocks) + "\n")

    meta = {
        "completed": True,
        "rounds": rounds_used,
        "verdict": "APPROVED" if converged else "DISPUTED_MAX_ROUNDS",
        "model": co_pi_model,
        "log_file": str(review_log_file),
        "updated_at": now_iso(),
    }
    watch["co_pi_review"] = meta
    save_watch_state(task_dir, watch)
    return final_draft, meta
