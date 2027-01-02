"""工程师代码代表性方案走查、已确认 SHA 增量去重展示，以及 10 分钟无响应自动转架构师审核确认闭环。"""

from __future__ import annotations

import difflib
import json
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .agy_client import read_first_status_line, run_agy_agent
from .core import (
    DEFAULT_CODE_CONFIRM_TIMEOUT_SEC,
    MODEL_ARCHITECT,
    now_iso,
    read_text_utf8,
    resolve_dir_default,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .state import (
    calc_scripts_sha256,
    list_clean_script_files,
    load_watch_state,
    save_watch_state,
)

if TYPE_CHECKING:
    import argparse


WALKTHROUGH_FILENAME = "01b_code_walkthrough.md"
WALKTHROUGH_WAIT_NOTICE = "等待用户审核，10 min无用户，则由架构师审核确认并开展后续工作"
CONFIRM_RESPONSE_FILENAME = "code_confirm_response.json"
CONFIRMED_SNAPSHOT_FILENAME = "confirmed_scripts_snapshot.json"


def needs_code_walkthrough_confirmation(per_file_sha: dict[str, str], watch: dict[str, Any]) -> bool:
    """判断当前 scripts/* 是否存在尚未确认或 SHA 已变更的脚本；已全部确认并固定 SHA 时无需重复展示。"""
    if not per_file_sha:
        return False
    confirmed = watch.get("confirmed_file_shas")
    if isinstance(confirmed, dict) and confirmed and dict(confirmed) == dict(per_file_sha):
        return False
    return True


def classify_walkthrough_file_changes(
    per_file_sha: dict[str, str],
    confirmed_shas: dict[str, str] | None,
) -> dict[str, list[str]]:
    """对比已确认并锁定 SHA 的文件清单，拆分为 locked_unchanged / modified / added / deleted。"""
    prev = dict(confirmed_shas or {})
    locked_unchanged: list[str] = []
    modified: list[str] = []
    added: list[str] = []
    deleted: list[str] = []
    for rel in sorted(set(per_file_sha) | set(prev)):
        in_cur = rel in per_file_sha
        in_prev = rel in prev
        if in_cur and in_prev:
            if per_file_sha[rel] == prev[rel]:
                locked_unchanged.append(rel)
            else:
                modified.append(rel)
        elif in_cur:
            added.append(rel)
        else:
            deleted.append(rel)
    return {
        "locked_unchanged": locked_unchanged,
        "modified": modified,
        "added": added,
        "deleted": deleted,
    }


def build_engineer_walkthrough_prompt_hint(task_dir: Path, watch: dict[str, Any]) -> str:
    """生成注入给 bio-engineer 的代码走查输出指令（区分首次完整走查 vs 审核纠错后的增量走查）。"""
    wt_path = task_dir / WALKTHROUGH_FILENAME
    confirmed = watch.get("confirmed_file_shas")
    if isinstance(confirmed, dict) and confirmed:
        locked_list = ", ".join(f"scripts/{k} ({v[:10]})" for k, v in sorted(confirmed.items()))
        return (
            f"【增量代码方案展示要求（严禁重复展示未改动文件）】\n"
            f"- 此前已确认并锁定 SHA 的文件: {locked_list}\n"
            f"- 本轮修复完代码并通过 smoke_test 后，请同步更新 `{wt_path}`：**凡未改动且 SHA 未变的文件一律跳过不重复展示**，"
            "仅针对本轮纠错/修改的文件展示：（1）纠错原因与逻辑变更说明；（2）修改处的代表性代码片段/前后对比；（3）对分析结果或性能的影响。\n"
            f"- `{wt_path}` 末尾必须原样附固定声明：`{WALKTHROUGH_WAIT_NOTICE}`"
        )
    return (
        f"【首次代码查看摘要生成要求（交代码审核员逐项验真后用于运行期面板展示）】\n"
        f"- 本轮写完代码并通过 smoke_test 后，请同步生成 `{wt_path}`（严禁写 `bash ./scripts/run.sh` 套壳，严禁把自写 `python xxx.py` 充当主软件命令，也不要贴 smoke_test 细节）：\n"
        "  （1）**核心生信软件命令**：针对真实执行的主生信软件（如 `verkko`、`hifiasm`、`meryl`、`codeml`、`iqtree` 等），写清 **目的**、**输入数据（概括生物学数据类型与代表文件名）**、**输出结果（概括产出内容与代表文件名，严禁写“写入结果目录”之类空话）**、**关键参数含义**，并给出精简掉冗长路径前缀的代表性命令；\n"
        "  （2）**自写脚本逐一说明**：对 `scripts/` 下每个自写 `.py`/`.R`/`.pl` 脚本，必须按四要素写清 **① 目的（纯正中文概括）**、**② 输入（归纳上游数据含义与文件类型，严禁写“读取上游输入”）**、**③ 输出（按产出表/报告类别归纳其统计内容，不要把单个子函数的局部列名硬贴在总表末尾）**、**④ 过滤/统计原则与实现方法**（代码审核员会逐字核验是否有遗漏或虚假，失真直接 REJECTED）。\n"
        f"- `{wt_path}` 末尾必须原样附固定声明：`{WALKTHROUGH_WAIT_NOTICE}`"
    )


def _load_confirmed_snapshot(state_dir: Path) -> dict[str, str]:
    snap_p = state_dir / CONFIRMED_SNAPSHOT_FILENAME
    if not snap_p.is_file():
        return {}
    try:
        data = json.loads(read_text_utf8(snap_p, lossy=True))
        files = data.get("files")
        if isinstance(files, dict):
            return {str(k): str(v) for k, v in files.items()}
    except Exception:
        pass
    return {}


def record_confirmed_shas(
    *,
    task_dir: Path,
    scripts_dir: Path,
    per_file_sha: dict[str, str],
    combined_sha: str,
    watch: dict[str, Any],
    confirmed_by: str,
    note: str = "",
) -> None:
    """记录已获用户（或 10 分钟超时架构师）确认的逐文件 SHA256 与源码快照，后续未变文件不再重复展示。"""
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    files_txt: dict[str, str] = {}
    for fp in list_clean_script_files(scripts_dir):
        rel = fp.relative_to(scripts_dir).as_posix()
        files_txt[rel] = read_text_utf8(fp, lossy=True)
    write_text_utf8_lf(
        state_dir / CONFIRMED_SNAPSHOT_FILENAME,
        json.dumps(
            {
                "combined_sha256": combined_sha,
                "per_file_sha256": per_file_sha,
                "confirmed_by": confirmed_by,
                "confirmed_at": now_iso(),
                "files": files_txt,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    watch["confirmed_file_shas"] = dict(per_file_sha)
    watch["confirmed_combined_sha256"] = combined_sha
    watch.pop("pending_confirm_sha256", None)
    watch.pop("pending_confirm_since", None)
    hist = watch.setdefault("code_confirm_history", [])
    if isinstance(hist, list):
        hist.append({
            "at": now_iso(),
            "by": confirmed_by,
            "combined_sha256": combined_sha[:16],
            "files_count": len(per_file_sha),
            "note": (note or "")[:240],
        })
    save_watch_state(task_dir, watch)


def _synthesize_fallback_walkthrough(
    scripts_dir: Path,
    state_dir: Path,
    target_rels: list[str],
    prev_files: dict[str, str],
    is_incremental: bool,
) -> str:
    """当工程师未生成或未刷新 01b_code_walkthrough.md 时，由 Python 确定性提取代表性片段/增量 diff 兜底。"""
    blocks: list[str] = []
    for rel in target_rels:
        fp = scripts_dir / rel
        if not fp.is_file():
            continue
        cur_txt = read_text_utf8(fp, lossy=True)
        if is_incremental and rel in prev_files:
            udiff = list(
                difflib.unified_diff(
                    prev_files[rel].splitlines(),
                    cur_txt.splitlines(),
                    fromfile=f"confirmed/scripts/{rel}",
                    tofile=f"updated/scripts/{rel}",
                    n=3,
                    lineterm="",
                )
            )
            blocks.append(f"### 修改文件：`scripts/{rel}` (增量 Diff)\n```diff\n" + "\n".join(udiff[:140]) + "\n```")
        else:
            lines = cur_txt.splitlines()
            excerpt = "\n".join(lines[:60])
            more = f"\n# ... (共 {len(lines)} 行，完整代码见 scripts/{rel})" if len(lines) > 60 else ""
            blocks.append(f"### 脚本代表性逻辑与入口：`scripts/{rel}`\n```\n{excerpt}{more}\n```")
    smoke_p = state_dir / "smoke_test.md"
    if smoke_p.is_file():
        blocks.append("### 实际环境 `smoke_test` 摘要\n" + read_text_utf8(smoke_p, lossy=True).strip()[:1200])
    return "\n\n".join(blocks)


def finalize_walkthrough_markdown(
    *,
    task_dir: Path,
    scripts_dir: Path,
    state_dir: Path,
    per_file_sha: dict[str, str],
    combined_sha: str,
    watch: dict[str, Any],
    prev_walkthrough_text: str = "",
    review_reason: str = "",
) -> tuple[Path, str]:
    """
    规范化生成 <task_dir>/01b_code_walkthrough.md：
    - 首次：完整展示步骤、逻辑与代表性代码示例；
    - 纠错返工：增量展示（已通过并固定 SHA 的未变文件只列 1 行摘要，绝不重复展开；附上本次变更文件的精确 diff）；
    - 每轮强制在末尾附上固定声明 WALKTHROUGH_WAIT_NOTICE。
    """
    wt_path = task_dir / WALKTHROUGH_FILENAME
    confirmed_shas = watch.get("confirmed_file_shas") if isinstance(watch.get("confirmed_file_shas"), dict) else {}
    is_incremental = bool(confirmed_shas)
    diff_info = classify_walkthrough_file_changes(per_file_sha, confirmed_shas)
    prev_files = _load_confirmed_snapshot(state_dir) if is_incremental else {}

    cur_wt_raw = read_text_utf8(wt_path, lossy=True).strip() if wt_path.is_file() else ""
    wt_updated_by_eng = bool(cur_wt_raw and cur_wt_raw != (prev_walkthrough_text or "").strip())

    header_lines: list[str] = []
    if is_incremental:
        header_lines.append(f"# 工程师代码方案增量确认（SHA={combined_sha[:12]}）")
        if diff_info["locked_unchanged"]:
            locked_str = ", ".join(f"`scripts/{r}` (`{per_file_sha[r][:10]}`)" for r in diff_info["locked_unchanged"])
            header_lines.append(f"- **已确认并固定 SHA（本次未改动，无需重复展示）**：{locked_str}")
        changed_rels = [*diff_info["modified"], *diff_info["added"]]
        if changed_rels:
            ch_str = ", ".join(f"`scripts/{r}` (`{per_file_sha[r][:10]}`)" for r in changed_rels)
            header_lines.append(f"- **本轮增量变更脚本**：{ch_str}")
        if diff_info["deleted"]:
            del_str = ", ".join(f"`scripts/{r}`" for r in diff_info["deleted"])
            header_lines.append(f"- **本轮移除脚本**：{del_str}")
        if review_reason.strip():
            short_reason = "\n".join(review_reason.strip().splitlines()[:12])
            header_lines.append(f"\n## 本轮纠错/调整触发原因\n{short_reason}")
    else:
        header_lines.append(f"# 工程师代码实现方案与代表性逻辑确认（SHA={combined_sha[:12]}）")
        all_str = ", ".join(f"`scripts/{r}` (`{h[:10]}`)" for r, h in sorted(per_file_sha.items()))
        header_lines.append(f"- **待确认脚本清单**：{all_str}")

    if wt_updated_by_eng:
        body = cur_wt_raw
    else:
        target_rels = [*diff_info["modified"], *diff_info["added"]] if is_incremental else sorted(per_file_sha.keys())
        body = _synthesize_fallback_walkthrough(scripts_dir, state_dir, target_rels, prev_files, is_incremental)

    # 增量轮次即使工程师手写了说明，也附上已锁定基线的精确 unified diff 供用户/架构师快速核对
    extra_diff_blocks: list[str] = []
    if is_incremental and wt_updated_by_eng:
        for rel in diff_info["modified"]:
            fp = scripts_dir / rel
            if fp.is_file() and rel in prev_files:
                udiff = list(
                    difflib.unified_diff(
                        prev_files[rel].splitlines(),
                        read_text_utf8(fp, lossy=True).splitlines(),
                        fromfile=f"confirmed/scripts/{rel}",
                        tofile=f"updated/scripts/{rel}",
                        n=3,
                        lineterm="",
                    )
                )
                if udiff:
                    extra_diff_blocks.append(f"### 附：`scripts/{rel}` 相对已锁定版本的精确 Diff\n```diff\n" + "\n".join(udiff[:100]) + "\n```")

    pieces = ["\n".join(header_lines), body]
    if extra_diff_blocks:
        pieces.append("\n\n".join(extra_diff_blocks))
    combined_doc = "\n\n".join(p.strip() for p in pieces if p.strip())
    if WALKTHROUGH_WAIT_NOTICE not in combined_doc:
        combined_doc = f"{combined_doc}\n\n---\n> **{WALKTHROUGH_WAIT_NOTICE}**\n"
    else:
        combined_doc = combined_doc.rstrip() + "\n"

    write_text_utf8_lf(wt_path, combined_doc)
    return wt_path, combined_doc


def run_architect_code_confirmation(
    *,
    task_dir: Path,
    prompts_dir: Path,
    architect_model: str,
    agy_bin: str,
    agy_mode: str,
    watch: dict[str, Any],
    per_file_sha: dict[str, str],
    agent_runner: Callable[..., str] = run_agy_agent,
) -> tuple[bool, str]:
    """10 分钟无用户响应时，唤醒总架构师 (bio-architect) 对照 01_spec.md 审核确认工程师的代码方案。"""
    spec_file = task_dir / "01_spec.md"
    wt_file = task_dir / WALKTHROUGH_FILENAME
    state_dir = task_dir / "state"
    out_file = state_dir / "architect_code_confirm.md"
    out_file.unlink(missing_ok=True)

    confirmed_shas = watch.get("confirmed_file_shas") if isinstance(watch.get("confirmed_file_shas"), dict) else {}
    diff_info = classify_walkthrough_file_changes(per_file_sha, confirmed_shas)
    focus_rels = [*diff_info["modified"], *diff_info["added"]] if confirmed_shas else sorted(per_file_sha.keys())
    scripts_dir = task_dir / "scripts"
    code_chunks: list[str] = []
    for rel in focus_rels:
        fp = scripts_dir / rel
        if fp.is_file():
            numbered = "\n".join(f"{i:03d}: {ln}" for i, ln in enumerate(read_text_utf8(fp, lossy=True).splitlines(), 1))
            code_chunks.append(f"=== scripts/{rel} ===\n{numbered}")

    instruction = (
        "MODE = CONFIRM_CODE\n"
        "工程师已完成脚本与极小数据 smoke_test 并提交代码方案走查，等待用户满 10 分钟无响应，现按规则交由你（总架构师）代为审核确认。\n"
        "请严格对照 `01_spec.md` 核查该代码方案的步骤、核心逻辑、统计/边缘语义与参数是否忠实无偏：\n"
        "- 若完全符合方案且可直接开展后续审码与执行：第一行输出 `STATUS: APPROVED`，其后用 2～4 行简要写明确认结论；\n"
        "- 若偏离了 `01_spec.md` 的科学意图、关键步骤、对照口径或核心参数：第一行输出 `STATUS: REJECTED`，逐条写明工程师必须修正的地方。\n"
        "（严禁对已内联文件重复调用 read_file。）\n\n"
        f"=== 01_spec.md ===\n{read_text_utf8(spec_file, lossy=True)}\n\n"
        f"=== 01b_code_walkthrough.md ===\n{read_text_utf8(wt_file, lossy=True) if wt_file.is_file() else ''}\n\n"
        + "\n\n".join(code_chunks)
    )
    raw = agent_runner(
        role="architect_confirm",
        model=architect_model,
        thinking="high",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
        instruction=instruction,
        session_key="architect",
        watch=watch,
        task_dir=task_dir,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
        expected_output_file=out_file,
    )
    verdict = read_first_status_line(out_file)
    body = read_text_utf8(out_file, lossy=True).strip() if out_file.is_file() else (raw or "").strip()
    if verdict == "STATUS: REJECTED" or body.startswith("STATUS: REJECTED"):
        return False, body
    if verdict == "STATUS: APPROVED" or body.startswith("STATUS: APPROVED"):
        return True, body
    # 若模型输出未严格带前缀但无 REJECTED，做一次明确重试防止静默放行错误代码
    out_file.unlink(missing_ok=True)
    raw2 = agent_runner(
        role="architect_confirm",
        model=architect_model,
        thinking="high",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
        instruction="【格式重试】第一行必须严格输出 `STATUS: APPROVED` 或 `STATUS: REJECTED`。\n\n" + instruction,
        task_dir=task_dir,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
        expected_output_file=out_file,
    )
    verdict2 = read_first_status_line(out_file)
    body2 = read_text_utf8(out_file, lossy=True).strip() if out_file.is_file() else (raw2 or "").strip()
    if verdict2 == "STATUS: APPROVED" or body2.startswith("STATUS: APPROVED"):
        return True, body2
    return False, body2 or "架构师代码确认未返回 STATUS: APPROVED，打回工程师复核。"


def write_confirm_response_signal(
    task_dir: Path,
    *,
    action: str,
    message: str = "",
    target_sha256: str = "*",
) -> Path:
    """原子写入用户代码确认信号文件（不抢占 TaskProcessLock，供正在等待 10 分钟倒计时的守护进程即时消费）。"""
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    resp_p = state_dir / CONFIRM_RESPONSE_FILENAME
    tmp_p = resp_p.with_suffix(".tmp")
    payload = {
        "action": action,
        "message": message,
        "target_sha256": target_sha256,
        "created_at": now_iso(),
    }
    write_text_utf8_lf(tmp_p, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    tmp_p.replace(resp_p)
    return resp_p


def _consume_matching_response(resp_p: Path, combined_sha: str) -> dict[str, str] | None:
    if not resp_p.is_file():
        return None
    try:
        data = json.loads(read_text_utf8(resp_p, lossy=True))
    except Exception:
        return None
    tgt = str(data.get("target_sha256") or "*")
    if tgt not in ("*", "", combined_sha):
        resp_p.unlink(missing_ok=True)
        return None
    resp_p.unlink(missing_ok=True)
    return {
        "action": str(data.get("action") or "").lower(),
        "message": str(data.get("message") or "").strip(),
    }


def confirm_engineer_walkthrough(
    *,
    task_dir: Path,
    scripts_dir: Path,
    state_dir: Path,
    prompts_dir: Path,
    per_file_sha: dict[str, str],
    combined_sha: str,
    watch: dict[str, Any],
    architect_model: str = MODEL_ARCHITECT,
    agy_bin: str = "agy",
    agy_mode: str = "stdin",
    prev_walkthrough_text: str = "",
    review_reason: str = "",
    confirm_timeout_sec: float = DEFAULT_CODE_CONFIRM_TIMEOUT_SEC,
    pause_on_walkthrough: bool = False,
    interactive_tty: bool = False,
    agent_runner: Callable[..., str] = run_agy_agent,
) -> tuple[str, str]:
    """
    工程师完成代码与 smoke_test 后的方案展示与确认关卡：
    - 若全部文件 SHA 已确认锁定 -> 返回 ("skip", "")，零重复展示；
    - 否则写入 01b_code_walkthrough.md（首轮全量 / 纠错后增量 + 固定 10 min 声明）：
      * pause_on_walkthrough=True：置为 WAITING_CODE_CONFIRM 并返回 ("paused", wt_path)，供主对话立即展示给用户并设 10 min 计时器；
      * 默认守护模式：等待最多 confirm_timeout_sec（默认 600s = 10 min）接收 confirm-code 或交互确认；超时自动唤醒架构师审核确认并继续。
    """
    if not needs_code_walkthrough_confirmation(per_file_sha, watch):
        return ("skip", "")

    wt_path, wt_doc = finalize_walkthrough_markdown(
        task_dir=task_dir,
        scripts_dir=scripts_dir,
        state_dir=state_dir,
        per_file_sha=per_file_sha,
        combined_sha=combined_sha,
        watch=watch,
        prev_walkthrough_text=prev_walkthrough_text,
        review_reason=review_reason,
    )
    resp_p = state_dir / CONFIRM_RESPONSE_FILENAME

    # 若外部已预先写入针对当前 SHA 的确认信号（如 confirm-code 后接 resume），直接零等待消费
    pre_sig = _consume_matching_response(resp_p, combined_sha)
    if pre_sig:
        if pre_sig["action"] == "approve":
            record_confirmed_shas(
                task_dir=task_dir,
                scripts_dir=scripts_dir,
                per_file_sha=per_file_sha,
                combined_sha=combined_sha,
                watch=watch,
                confirmed_by="user",
                note=pre_sig["message"],
            )
            return ("approved", pre_sig["message"])
        if pre_sig["action"] == "revise":
            return ("revise", pre_sig["message"] or "请按用户意见调整代码方案。")

    watch["phase"] = "WAITING_CODE_CONFIRM"
    watch["pending_confirm_sha256"] = combined_sha
    watch["pending_confirm_since"] = now_iso()
    save_watch_state(task_dir, watch)

    mode_tag = "增量纠错展示" if watch.get("confirmed_file_shas") else "完整代码方案展示"
    preview_lines = "\n".join(wt_doc.splitlines()[:45])
    print(
        f"\n================ [{mode_tag}] {wt_path} ================\n"
        f"{preview_lines}\n"
        + ("... (完整代码代表性示例与逻辑见 01b_code_walkthrough.md) ...\n" if len(wt_doc.splitlines()) > 45 else "")
        + f"\n>>> {WALKTHROUGH_WAIT_NOTICE} <<<\n"
        + f"  - 立即确认继续: python daemon_runner.py confirm-code \"{task_dir}\" --approve"
        + (" --resume" if pause_on_walkthrough else "")
        + f"\n  - 提出修改意见: python daemon_runner.py confirm-code \"{task_dir}\" -m \"你的修改要求\""
        + (" --resume" if pause_on_walkthrough else "")
        + "\n" + "=" * 64,
        flush=True,
    )

    if pause_on_walkthrough:
        return ("paused", str(wt_path))

    tty_box: list[str] = []
    if interactive_tty and sys.stdin.isatty():
        def _read_tty() -> None:
            try:
                ans = input("[交互确认] 直接回车或输入 y 确认执行；输入具体意见则打回工程师修改: ").strip()
                tty_box.append(ans)
            except EOFError:
                pass

        t = threading.Thread(target=_read_tty, daemon=True)
        t.start()

    deadline = time.monotonic() + max(0.0, float(confirm_timeout_sec))
    poll_step = min(1.0, max(0.05, float(confirm_timeout_sec) / 10.0)) if confirm_timeout_sec > 0 else 0.0
    while True:
        sig = _consume_matching_response(resp_p, combined_sha)
        if sig:
            if sig["action"] == "approve":
                record_confirmed_shas(
                    task_dir=task_dir,
                    scripts_dir=scripts_dir,
                    per_file_sha=per_file_sha,
                    combined_sha=combined_sha,
                    watch=watch,
                    confirmed_by="user",
                    note=sig["message"],
                )
                print("[代码方案已确认] 已收到用户确认并锁定脚本 SHA，继续后续流程。", flush=True)
                return ("approved", sig["message"])
            if sig["action"] == "revise":
                print("[代码方案需修改] 已收到用户修改意见，交回工程师调整。", flush=True)
                return ("revise", sig["message"] or "请按用户意见调整代码方案。")

        if tty_box:
            ans = tty_box.pop(0)
            if ans.lower() in ("", "y", "yes", "ok", "确认", "同意", "可以"):
                record_confirmed_shas(
                    task_dir=task_dir,
                    scripts_dir=scripts_dir,
                    per_file_sha=per_file_sha,
                    combined_sha=combined_sha,
                    watch=watch,
                    confirmed_by="user_tty",
                )
                print("[代码方案已确认] 用户交互确认通过并锁定脚本 SHA。", flush=True)
                return ("approved", "")
            return ("revise", ans)

        if time.monotonic() >= deadline:
            break
        time.sleep(poll_step)

    print("[10 min 无用户响应] 自动转交总架构师 (bio-architect) 审核确认工程师代码方案...", flush=True)
    ok, arch_body = run_architect_code_confirmation(
        task_dir=task_dir,
        prompts_dir=prompts_dir,
        architect_model=architect_model,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
        watch=watch,
        per_file_sha=per_file_sha,
        agent_runner=agent_runner,
    )
    if ok:
        record_confirmed_shas(
            task_dir=task_dir,
            scripts_dir=scripts_dir,
            per_file_sha=per_file_sha,
            combined_sha=combined_sha,
            watch=watch,
            confirmed_by="architect_timeout_10m",
            note=arch_body,
        )
        print("[架构师代审通过] 代码方案与 01_spec.md 一致，已锁定脚本 SHA 并继续开展后续工作。", flush=True)
        return ("approved", arch_body)

    print("[架构师代审打回] 架构师发现代码方案与 01_spec.md 存在偏差，交回工程师修正。", flush=True)
    return ("revise", f"10 分钟超时架构师代审未通过，请按架构师审核意见修正代码:\n{arch_body}")


def cmd_confirm_code(args: argparse.Namespace) -> None:
    """CLI 子命令：用户确认工程师代码走查、提修改意见，或满 10 分钟触发架构师自动代审并可选直接续跑。"""
    task_dir = Path(args.task_dir).resolve()
    scripts_dir = task_dir / "scripts"
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    combined_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
    if not combined_sha:
        raise RuntimeError(f"未在 {scripts_dir} 检测到任何脚本文件，无法确认代码方案。")

    msg = str(getattr(args, "message", "") or "").strip()
    arch_auto = bool(getattr(args, "architect_auto", False))
    approve = bool(getattr(args, "approve", False))
    do_resume = bool(getattr(args, "resume", False))

    if not approve and not msg and not arch_auto:
        raise RuntimeError("请指定 `--approve`（确认执行）、`-m \"修改意见\"`（要求工程师调整）或 `--architect-auto`（10分钟无响应由架构师代审）。")

    # 若未带 --resume 且守护进程正在后台等待 10 分钟倒计时，只写原子信号文件即可零锁唤醒
    if not do_resume and not arch_auto:
        action = "approve" if (approve and not msg) else "revise"
        sig_p = write_confirm_response_signal(task_dir, action=action, message=msg, target_sha256=combined_sha)
        print(f"[代码确认信号已写入] action={action} | sha={combined_sha[:12]} | signal={sig_p}", flush=True)
        return

    watch = load_watch_state(task_dir)
    if arch_auto:
        # 若这期间用户刚刚已经确认过同一 SHA，绝不覆盖用户决定
        if not needs_code_walkthrough_confirmation(per_file_sha, watch):
            print("[跳过架构师代审] 当前脚本 SHA 已完成确认。", flush=True)
        else:
            ok, arch_body = run_architect_code_confirmation(
                task_dir=task_dir,
                prompts_dir=prompts_dir,
                architect_model=getattr(args, "architect_model", MODEL_ARCHITECT),
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                watch=watch,
                per_file_sha=per_file_sha,
            )
            if ok:
                record_confirmed_shas(
                    task_dir=task_dir,
                    scripts_dir=scripts_dir,
                    per_file_sha=per_file_sha,
                    combined_sha=combined_sha,
                    watch=watch,
                    confirmed_by="architect_timeout_10m",
                    note=arch_body,
                )
                print(f"[10 min 无响应 -> 架构师代审确认通过] sha={combined_sha[:12]}", flush=True)
            else:
                write_confirm_response_signal(
                    task_dir,
                    action="revise",
                    message=f"10 分钟超时架构师代审未通过，请按架构师意见修复:\n{arch_body}",
                    target_sha256=combined_sha,
                )
                print("[10 min 无响应 -> 架构师代审要求修改] 已记录修复指令供工程师返工。", flush=True)
    elif approve and not msg:
        record_confirmed_shas(
            task_dir=task_dir,
            scripts_dir=scripts_dir,
            per_file_sha=per_file_sha,
            combined_sha=combined_sha,
            watch=watch,
            confirmed_by="user",
        )
        print(f"[用户确认通过] 已锁定当前脚本 SHA ({combined_sha[:12]})，后续未改动文件不再重复展示。", flush=True)
    else:
        write_confirm_response_signal(task_dir, action="revise", message=msg, target_sha256=combined_sha)
        print("[已记录用户修改意见] 即将交回工程师按要求增量修改。", flush=True)

    if do_resume:
        from .workflow import execute_workflow
        args.skip_architect = True
        execute_workflow(task_dir, args, is_resume=True)
