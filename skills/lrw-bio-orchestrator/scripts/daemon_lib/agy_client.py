"""AGY 异构角色调用层（stream-json 实时输出、会话复用续聊与单轮直喂回退）。"""

from __future__ import annotations

import collections
import difflib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

from .agent_config import record_agent_activity, resolve_role_model_and_thinking
from .core import (
    DEFAULT_AGY_TURN_TIMEOUT_SEC,
    DEFAULT_SESSION_CACHE_TTL_SEC,
    DEFAULT_SESSION_MAX_TURNS,
    IS_WINDOWS,
    _normalize_thinking_tier,
    decode_bytes_safe,
    read_text_utf8,
    resolve_agy_model_and_effort,
    split_cli_command,
    strip_subagent_summary_section,
    strip_yaml_frontmatter,
    utf8_child_env,
    write_text_utf8_lf,
)
from .env_probe import extract_relevant_server_doc
from .state import (
    get_saved_conversation_state,
    list_clean_script_files,
    record_conversation_id,
    save_watch_state,
)

if TYPE_CHECKING:
    from pathlib import Path


def read_first_status_line(md_file: Path) -> str:
    if not md_file.is_file():
        return ""
    for ln in md_file.read_text(encoding="utf-8-sig").splitlines():
        s = ln.strip().lstrip("#>- ").strip().strip("`*")
        if s.startswith(("STATUS:", "NEED_HUMAN:", "NEED_DEBATE:", "NEED_ENV_PROBE", "NEED_DATA_RECON")):
            return s
    return ""


def pack_scripts_only_for_review(scripts_dir: Path) -> str:
    chunks: list[str] = []
    for f in list_clean_script_files(scripts_dir):
        rel = f.relative_to(scripts_dir).as_posix()
        numbered = "\n".join(
            f"{idx:03d}: {line}" for idx, line in enumerate(f.read_text(encoding="utf-8-sig").splitlines(), 1)
        )
        chunks.append(f"=== scripts/{rel} ===\n{numbered}")
    return "\n\n".join(chunks)


def pack_files_for_single_turn_review(spec_file: Path, scripts_dir: Path) -> str:
    spec_chunk = f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}"
    wt_file = spec_file.parent / "01b_code_walkthrough.md"
    wt_chunk = (
        f"\n\n=== 01b_code_walkthrough.md (工程师提交的面板代表性命令与自写脚本原理摘要，请按红线9核验有无遗漏/虚假/套壳) ===\n"
        f"{wt_file.read_text(encoding='utf-8-sig')}"
        if wt_file.is_file()
        else ""
    )
    scripts_chunk = pack_scripts_only_for_review(scripts_dir)
    return f"{spec_chunk}{wt_chunk}\n\n{scripts_chunk}" if scripts_chunk else f"{spec_chunk}{wt_chunk}"


def save_review_baseline(
    state_dir: Path,
    scripts_dir: Path,
    *,
    sha256: str,
    attempt: int,
    rev_round: int,
) -> None:
    """保存本轮代码审核的 scripts/ 文本快照，供后续返工增量复审计算 unified diff。"""
    files_map: dict[str, str] = {}
    for f in list_clean_script_files(scripts_dir):
        rel = f.relative_to(scripts_dir).as_posix()
        files_map[rel] = f.read_text(encoding="utf-8-sig")
    payload = {
        "sha256": sha256,
        "attempt": attempt,
        "rev_round": rev_round,
        "files": files_map,
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    write_text_utf8_lf(state_dir / "review_baseline.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def load_review_baseline(state_dir: Path) -> dict[str, Any] | None:
    """读取上次代码审核基线快照（损坏或缺失时返回 None，自动回退全量首审）。"""
    bf = state_dir / "review_baseline.json"
    if not bf.is_file():
        return None
    try:
        data = json.loads(bf.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("files"), dict):
        return data
    return None


def build_incremental_review_pack(
    *,
    spec_file: Path,
    scripts_dir: Path,
    baseline_files: dict[str, str],
    prev_review_text: str,
    smoke_context: str,
    server_doc: Path,
    target_backend: str,
    attempt: int,
    rev_round: int,
) -> dict[str, Any]:
    """
    对比上次审核基线生成增量复审包（unified diff + 最新 smoke_test + 仅改动文件回退包）：
    - 仅在有基线、未新增核心主入口脚本，且变更规模未超全量 35%（且 >=80 行）时启用增量复审；
    - 返回 `use_incremental`、`changed_lines`、`delta_instruction`（会话复用）与 `fallback_instruction`（会话失效兜底）。
    """
    cur_files: dict[str, str] = {}
    for f in list_clean_script_files(scripts_dir):
        rel = f.relative_to(scripts_dir).as_posix()
        cur_files[rel] = f.read_text(encoding="utf-8-sig")

    unchanged: list[str] = []
    modified: list[str] = []
    added: list[str] = []
    deleted: list[str] = []
    diff_blocks: list[str] = []
    added_blocks: list[str] = []
    changed_full_blocks: list[str] = []
    changed_lines = 0

    all_keys = sorted(set(cur_files) | set(baseline_files))
    for rel in all_keys:
        in_cur = rel in cur_files
        in_old = rel in baseline_files
        if in_cur and not in_old:
            added.append(rel)
            lines = cur_files[rel].splitlines()
            changed_lines += len(lines)
            numbered = "\n".join(f"{idx:03d}: {ln}" for idx, ln in enumerate(lines, 1))
            block = f"=== [新增文件] scripts/{rel} ===\n{numbered}"
            added_blocks.append(block)
            changed_full_blocks.append(block)
        elif in_old and not in_cur:
            deleted.append(rel)
            changed_lines += len(baseline_files[rel].splitlines())
        else:
            old_txt = str(baseline_files[rel])
            new_txt = cur_files[rel]
            if old_txt == new_txt:
                unchanged.append(rel)
                continue
            modified.append(rel)
            udiff = list(
                difflib.unified_diff(
                    old_txt.splitlines(),
                    new_txt.splitlines(),
                    fromfile=f"prev/scripts/{rel}",
                    tofile=f"curr/scripts/{rel}",
                    n=3,
                    lineterm="",
                )
            )
            file_delta = sum(
                1 for ln in udiff if (ln.startswith("+") and not ln.startswith("+++")) or (ln.startswith("-") and not ln.startswith("---"))
            )
            changed_lines += max(1, file_delta)
            diff_blocks.append(f"=== [改动 DIFF] scripts/{rel} ({file_delta} changed lines) ===\n" + "\n".join(udiff))
            numbered = "\n".join(f"{idx:03d}: {ln}" for idx, ln in enumerate(new_txt.splitlines(), 1))
            changed_full_blocks.append(f"=== [改动文件全文] scripts/{rel} ===\n{numbered}")

    total_cur_lines = sum(len(t.splitlines()) for t in cur_files.values())
    core_entries = {"run.sh", "run.py", "run.ps1", "commands.txt"}
    core_entry_added = any(os.path.basename(r) in core_entries for r in added)
    major_rewrite = changed_lines >= 80 and total_cur_lines > 0 and (changed_lines / total_cur_lines) > 0.35
    use_incremental = bool(baseline_files) and (not core_entry_added) and (not major_rewrite)

    summary_lines = [
        f"- 未改动文件 ({len(unchanged)}，无需重审): {', '.join(unchanged) if unchanged else '(无)'}",
        f"- 修改文件 ({len(modified)}): {', '.join(modified) if modified else '(无)'}",
        f"- 新增文件 ({len(added)}): {', '.join(added) if added else '(无)'}",
        f"- 删除文件 ({len(deleted)}): {', '.join(deleted) if deleted else '(无)'}",
    ]
    change_body = "\n\n".join([*diff_blocks, *added_blocks]) or "(scripts/ 与上一轮审核基线内容完全一致，请重点结合最新 smoke_test 复核)"

    wt_file = spec_file.parent / "01b_code_walkthrough.md"
    wt_excerpt = (
        f"\n\n=== 最新代码摘要 (01b_code_walkthrough.md，请同步核验与本次改动代码一致无虚假遗漏) ===\n"
        f"{wt_file.read_text(encoding='utf-8-sig')[:6000]}"
        if wt_file.is_file()
        else ""
    )
    delta_instruction = (
        f"【增量复审 | attempt={attempt}, review_round={rev_round} | BACKEND={target_backend}】\n"
        "请基于本会话已审过的代码基线，聚焦核验：\n"
        "1. 上一轮 REJECTED 列出的每条问题是否已真正修到位；\n"
        "2. 本次 diff 改动及上下游接口是否引入新的语法、坐标、吞错、并发竞态或路径红线问题；\n"
        "3. 最新 smoke_test 记录及 01b_code_walkthrough.md 代表性命令/自写脚本原理摘要是否真实可靠、与改动一致。\n"
        "首行仍必须严格输出 `STATUS: APPROVED` 或 `STATUS: REJECTED`。\n\n"
        + "\n".join(summary_lines)
        + f"\n\n=== 最新工程师 smoke_test 记录 (state/smoke_test.md) ===\n{smoke_context}"
        + wt_excerpt
        + f"\n\n{change_body}"
        + f"\n\n锚点路径（仅在上下文被压缩或需核实完整上下文时回读）: spec={spec_file} | env={server_doc} | scripts={scripts_dir}"
    )

    prev_rev_block = prev_review_text.strip() or "(无上一轮审核文本)"
    spec_text = spec_file.read_text(encoding="utf-8-sig")
    srv_txt = extract_relevant_server_doc(server_doc, spec_text + "\n" + "\n".join(changed_full_blocks))
    fallback_instruction = (
        f"【增量复审（独立回退会话） | attempt={attempt}, review_round={rev_round} | BACKEND={target_backend}】\n"
        "以下已内联 01_spec.md、相关环境路径、上一轮审核意见、最新 smoke_test、本次 unified diff 及改动文件带行号全文"
        "（严禁对已内联文件重复调用 read_file；未改动文件已在首轮通过且未变化）。\n"
        "请尽量在 1～2 轮内重点核验上轮问题是否彻底修净、改动是否引入新红线，首行严格输出 `STATUS: APPROVED` 或 `STATUS: REJECTED`。\n\n"
        + "\n".join(summary_lines)
        + f"\n\n=== 上一轮审核意见 (state/review_code.md) ===\n{prev_rev_block}\n\n"
        + f"=== 环境档案摘要 ({server_doc.name}) ===\n{srv_txt}\n\n"
        + f"=== 最新工程师 smoke_test 记录 (state/smoke_test.md) ===\n{smoke_context}\n\n"
        + f"=== 01_spec.md ===\n{spec_text}\n\n"
        + change_body
        + ("\n\n" + "\n\n".join(changed_full_blocks) if changed_full_blocks else "")
    )

    return {
        "use_incremental": use_incremental,
        "changed_lines": changed_lines,
        "total_cur_lines": total_cur_lines,
        "changed_files": modified + added + deleted,
        "unchanged_files": unchanged,
        "delta_instruction": delta_instruction,
        "fallback_instruction": fallback_instruction,
    }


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


def _resolve_agy_executable(first_token: str) -> str:
    found = shutil.which(first_token)
    if found:
        return found
    if first_token.lower() in ("agy", "agy.exe"):
        cands: list[Path] = []
        if IS_WINDOWS:
            lad = os.environ.get("LOCALAPPDATA")
            if lad:
                cands.append(Path(lad) / "agy" / "bin" / "agy.exe")
            cands.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
            cands.append(Path.home() / ".local" / "bin" / "agy.exe")
        else:
            cands.append(Path.home() / ".local" / "bin" / "agy")
        for c in cands:
            if c.is_file():
                return str(c)
    return first_token


def _run_agy_stream_json_live(
    *,
    cmd: list[str],
    stdin_bytes: bytes,
    cwd: Path,
    role: str,
    timeout_sec: int = DEFAULT_AGY_TURN_TIMEOUT_SEC,
    quiet: bool = False,
) -> tuple[int, str, str, dict[str, Any] | None]:
    """实时流式运行 `agy --input-format stream-json --output-format stream-json`，带超时看门狗、零额外 token/磁盘开销"""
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
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            time.sleep(2)
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass

    timer: threading.Timer | None = None
    if timeout_sec and timeout_sec > 0:
        timer = threading.Timer(float(timeout_sec), _on_timeout)
        timer.daemon = True
        timer.start()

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
            if not quiet:
                print("", flush=True)
            need_nl = False
        active_section = None

    def _emit_chunk(kind: str, text: str) -> None:
        nonlocal active_section, need_nl
        if not text or quiet:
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
                    if not quiet:
                        print(f"[{role} 步骤] {step_type}{extra} ({state})", flush=True)
        elif ev == "result" and isinstance(obj.get("result"), dict):
            final_result = obj["result"]

    _close_section()
    rc = proc.wait()
    if timer is not None:
        timer.cancel()
    t_in.join(timeout=2)
    t_err.join(timeout=2)
    if timed_out.is_set():
        stderr_lines.append(f"AGY CLI turn timed out after {timeout_sec}s (role={role})")
        rc = rc if rc != 0 else 124

    resp_val = final_result.get("response") if final_result is not None else None
    if isinstance(resp_val, str) and resp_val.strip():
        parsed_text = resp_val
    elif deltas:
        parsed_text = "".join(deltas)
    elif isinstance(resp_val, str):
        parsed_text = resp_val
    else:
        parsed_text = "\n".join(raw_fallback)

    return rc, parsed_text, "\n".join(stderr_lines), final_result


HEADLESS_CLI_MCP_GUARD = (
    "[无头守护模式硬约束] 你当前由 daemon_runner.py 在非交互 CLI 子进程中调用：\n"
    "- 严禁调用任何 lrworkspace MCP 工具（workspace_*）或读取 mcp/lrworkspace/*.json；"
    "所有远端上传、计算、smoke_test 与结果探针均由守护脚本负责并已落盘至本地路径。\n"
    "- 严禁对本提示词中已经完整内联的文件再次调用 read_file 重复读取。\n"
)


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
    quiet: bool = False,
) -> str:
    """
    调用本地 AGY CLI（自动剥离 subagent 摘要段并注入无头禁调 MCP 约束）：
    - 默认 `agy_mode=stdin` 使用 `--input-format stream-json --output-format stream-json` 经 UTF-8 NDJSON 管道传参；
    - 当传入 `session_key` 与 `watch` 时，记录并复用同一 `conversation_id`（`--conversation <id>`），
      续聊仅发 `delta_instruction`（不重贴 sys_prompt 与全文）；若旧会话闲置超缓存窗、达最大轮数或报错，自动切换轻量新会话并附 `@[conversation:...]` 按需引用；
    - 未传 `session_key`（如 result_auditor、architect_diagnose）时保持无历史独立新会话，防锚定与上下文雪球。
    """
    sys_prompt = strip_subagent_summary_section(strip_yaml_frontmatter(read_text_utf8(system_prompt_file)))
    full_prompt = (
        f"{sys_prompt}\n\n"
        f"{HEADLESS_CLI_MCP_GUARD}\n"
        f"==================== 任务上下文 ====================\n"
        f"本地任务根目录: {task_dir.resolve()}\n"
        f"{instruction}\n"
    )

    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    pre_mtime = expected_output_file.stat().st_mtime_ns if (expected_output_file and expected_output_file.is_file()) else None
    eff_model, eff_thinking, has_user_override = resolve_role_model_and_thinking(role, model, thinking, task_dir=task_dir)
    resolved_model, resolved_effort = resolve_agy_model_and_effort(
        eff_model,
        eff_thinking,
        respect_explicit_tier=has_user_override,
    )
    thinking_norm = _normalize_thinking_tier(eff_thinking)
    template = os.environ.get("AGY_CMD_TEMPLATE")
    turn_t0 = time.monotonic()
    record_agent_activity(
        task_dir,
        role=role,
        status="working",
        resolved_model=resolved_model,
        thinking=thinking_norm,
    )

    saved_cid: str | None = None
    expired_cid: str | None = None
    idle_sec: float | None = None
    rollover_turns = 0
    if not template and session_key and watch is not None:
        warm_cid, exp_cid, idle_sec = get_saved_conversation_state(watch, session_key, resolved_model)
        if delta_instruction and warm_cid:
            saved_cid = warm_cid
        elif exp_cid:
            expired_cid = exp_cid
            convs = watch.get("conversations")
            if isinstance(convs, dict) and isinstance(convs.get(session_key), dict):
                try:
                    rollover_turns = int(convs[session_key].get("turns") or 0)
                except Exception:
                    rollover_turns = 0

    def _log(msg: str) -> None:
        if not quiet:
            print(msg, flush=True)

    fresh_prompt = full_prompt
    if expired_cid:
        by_turns = (
            DEFAULT_SESSION_MAX_TURNS > 0
            and rollover_turns >= DEFAULT_SESSION_MAX_TURNS
            and (idle_sec is None or idle_sec <= DEFAULT_SESSION_CACHE_TTL_SEC)
        )
        idle_min = int(round((idle_sec or 0.0) / 60.0))
        if by_turns:
            reason_log = f"已连续复用 {rollover_turns} 轮（触及防膨胀上限）"
            reason_note = f"已连续复用 {rollover_turns} 轮，为防长会话上下文雪球已自动新开轻量会话"
        else:
            reason_log = f"已闲置约 {idle_min} 分钟（缓存窗口已过）"
            reason_note = f"已闲置约 {idle_min} 分钟（Prompt 缓存已过期），已自动新开轻量会话避免全价冷读历史"
        _log(
            f"[会话轻量切换] role={role} 旧会话 {expired_cid[:8]}... {reason_log}，"
            "新开轻量会话并附旧会话按需引用。"
        )
        handoff_note = (
            f"[旧会话按需引用] 该任务上一轮会话{reason_note}。\n"
            f"优先直接以当前任务目录磁盘文件（01_spec.md、scripts/*、state/*）为准；"
            f"仅当必须核对历史决策细节时，再按需查阅旧会话 @[conversation:{expired_cid}]（不要通读整个 transcript.jsonl）。\n\n"
        )
        fresh_prompt = (
            f"{sys_prompt}\n\n"
            f"{HEADLESS_CLI_MCP_GUARD}\n"
            f"==================== 任务上下文 ====================\n"
            f"{handoff_note}"
            f"本地任务根目录: {task_dir.resolve()}\n"
            f"{instruction}\n"
        )

    attempt_specs: list[tuple[str | None, str]] = []
    if saved_cid and delta_instruction:
        attempt_specs.append((saved_cid, f"本地任务根目录: {task_dir.resolve()}\n{delta_instruction}\n"))
    attempt_specs.append((None, fresh_prompt))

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
            exe = _resolve_agy_executable(base_parts[0])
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
                if DEFAULT_AGY_TURN_TIMEOUT_SEC > 0:
                    cmd.extend(["--print-timeout", f"{DEFAULT_AGY_TURN_TIMEOUT_SEC}s"])
                if os.environ.get("AGY_DISABLE_HEADLESS_SETTINGS", "").strip() != "1":
                    cmd.extend(["--settings", json.dumps({"statusLine": {"enabled": False}})])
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
                if DEFAULT_AGY_TURN_TIMEOUT_SEC > 0:
                    cmd.extend(["--print-timeout", f"{DEFAULT_AGY_TURN_TIMEOUT_SEC}s"])
                if os.environ.get("AGY_DISABLE_HEADLESS_SETTINGS", "").strip() != "1":
                    cmd.extend(["--settings", json.dumps({"statusLine": {"enabled": False}})])
                if resume_cid:
                    cmd.extend(["--conversation", resume_cid])
                if resolved_effort:
                    cmd.extend(["--effort", resolved_effort])
                cmd.append(f"--print={prompt_to_send}")
                mode_label = "arg-resume" if resume_cid else "arg"

        effort_label = f", effort={resolved_effort}" if resolved_effort else ""
        conv_label = f", conv={resume_cid[:8]}..." if resume_cid else ""
        _log(
            f"[Agent 唤醒] role={role} | model={resolved_model} (tier={thinking_norm}{effort_label}{conv_label}) | mode={mode_label}"
        )
        t0 = time.monotonic()

        if use_stream_json:
            assert stdin_bytes is not None
            stream_kw: dict[str, Any] = {"quiet": True} if quiet else {}
            rc, parsed_text, raw_stderr, final_result = _run_agy_stream_json_live(
                cmd=cmd,
                stdin_bytes=stdin_bytes,
                cwd=task_dir,
                role=role,
                **stream_kw,
            )
            if rc != 0 and resolved_effort in ("xhigh", "exhigh") and not template:
                alt_effort = "exhigh" if resolved_effort == "xhigh" else "high"
                alt_cmd = list(cmd)
                for idx_e in range(len(alt_cmd) - 1):
                    if alt_cmd[idx_e] == "--effort" and alt_cmd[idx_e + 1] == resolved_effort:
                        alt_cmd[idx_e + 1] = alt_effort
                rc, parsed_text, raw_stderr, final_result = _run_agy_stream_json_live(
                    cmd=alt_cmd,
                    stdin_bytes=stdin_bytes,
                    cwd=task_dir,
                    role=role,
                    **stream_kw,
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
            _log(
                f"[Agent 完成] role={role} | model={resolved_model} | status={status_s} | time={dur_s} | "
                f"tokens=({' '.join(tok_parts) if tok_parts else 'n/a'})"
            )
            if rc != 0 or (final_result is not None and final_result.get("status") not in (None, "SUCCESS")):
                err_detail = (final_result or {}).get("error") or raw_stderr.strip() or parsed_text[:800]
                last_err = RuntimeError(
                    f"AGY 调用失败 (role={role}, model={resolved_model}, exit={rc}):\n"
                    f"ERROR: {err_detail}\nSTDERR: {raw_stderr.strip()[:600]}"
                )
                if resume_cid and idx_try + 1 < len(attempt_specs):
                    _log(f"[会话回退] role={role} 旧会话 {resume_cid[:8]}... 不可用，自动新建会话并重发完整上下文")
                    continue
                record_agent_activity(
                    task_dir,
                    role=role,
                    status="error",
                    resolved_model=resolved_model,
                    thinking=thinking_norm,
                    elapsed_sec=time.monotonic() - turn_t0,
                    detail=str(last_err)[:160],
                )
                raise last_err
            stdout_clean = parsed_text.strip()
            new_cid = str((final_result or {}).get("conversation_id") or resume_cid or "").strip() or None
            if session_key and new_cid:
                record_conversation_id(task_dir, watch, session_key, new_cid, resolved_model)
            elif session_key and (saved_cid or expired_cid) and resume_cid is None and watch is not None:
                convs = watch.get("conversations")
                if isinstance(convs, dict) and session_key in convs:
                    convs.pop(session_key, None)
                    save_watch_state(task_dir, watch)
            break
        else:
            run_timeout = float(DEFAULT_AGY_TURN_TIMEOUT_SEC) if DEFAULT_AGY_TURN_TIMEOUT_SEC > 0 else None
            res = subprocess.run(
                cmd,
                input=stdin_bytes,
                cwd=task_dir,
                env=utf8_child_env(),
                capture_output=True,
                text=False,
                timeout=run_timeout,
            )
            raw_stdout = decode_bytes_safe(res.stdout)
            raw_stderr = decode_bytes_safe(res.stderr)

            # 兼容个别 CLI 版本仅接受旧档位名（仅在显式携带 --effort 且报错时降级重试一次）
            if res.returncode != 0 and resolved_effort in ("xhigh", "exhigh") and not template:
                alt_effort = "exhigh" if resolved_effort == "xhigh" else "high"
                alt_cmd = list(cmd)
                for idx_e in range(len(alt_cmd) - 1):
                    if alt_cmd[idx_e] == "--effort" and alt_cmd[idx_e + 1] == resolved_effort:
                        alt_cmd[idx_e + 1] = alt_effort
                res = subprocess.run(
                    alt_cmd,
                    input=stdin_bytes,
                    cwd=task_dir,
                    env=utf8_child_env(),
                    capture_output=True,
                    text=False,
                    timeout=run_timeout,
                )
                raw_stdout = decode_bytes_safe(res.stdout)
                raw_stderr = decode_bytes_safe(res.stderr)

            if res.returncode != 0:
                last_err = RuntimeError(
                    f"AGY 调用失败 (role={role}, model={resolved_model}, exit={res.returncode}):\n"
                    f"STDERR: {raw_stderr.strip()}\nSTDOUT: {raw_stdout[:800]}"
                )
                if resume_cid and idx_try + 1 < len(attempt_specs):
                    _log(f"[会话回退] role={role} 旧会话 {resume_cid[:8]}... 不可用，自动新建会话并重发完整上下文")
                    continue
                record_agent_activity(
                    task_dir,
                    role=role,
                    status="error",
                    resolved_model=resolved_model,
                    thinking=thinking_norm,
                    elapsed_sec=time.monotonic() - turn_t0,
                    detail=str(last_err)[:160],
                )
                raise last_err
            stdout_clean = raw_stdout.strip()
            if stdout_clean:
                _log(f"[{role} 输出]\n{stdout_clean}")
            # 说明：纯文本 --print 模式不返回 JSON conversation_id，仅 stream-json 模式支持记录并续聊复用
            if session_key and (saved_cid or expired_cid) and resume_cid is None and watch is not None:
                convs = watch.get("conversations")
                if isinstance(convs, dict) and session_key in convs:
                    convs.pop(session_key, None)
                    save_watch_state(task_dir, watch)
            _log(
                f"[Agent 完成] role={role} | model={resolved_model} | status=SUCCESS | "
                f"time={time.monotonic() - t0:.1f}s | chars={len(stdout_clean)}"
            )
            break

    if expected_output_file is not None:
        post_mtime = expected_output_file.stat().st_mtime_ns if expected_output_file.is_file() else None
        if (post_mtime is None or post_mtime == pre_mtime) and stdout_clean:
            expected_output_file.parent.mkdir(parents=True, exist_ok=True)
            write_text_utf8_lf(expected_output_file, stdout_clean + "\n")
            _log(f"[已落盘] {expected_output_file}")
    elif role in ("engineer", "visual_designer") and stdout_clean:
        # 若工程师/美工通过工具直接写了 scripts/ 则保留；若只输出了文本块则自动解包
        written_n = extract_fenced_files_fallback(stdout_clean, task_dir)
        if written_n:
            _log(f"[已解包脚本] {written_n} 个文件 -> {task_dir / 'scripts'}")

    record_agent_activity(
        task_dir,
        role=role,
        status="done",
        resolved_model=resolved_model,
        thinking=thinking_norm,
        elapsed_sec=time.monotonic() - turn_t0,
    )
    return stdout_clean
