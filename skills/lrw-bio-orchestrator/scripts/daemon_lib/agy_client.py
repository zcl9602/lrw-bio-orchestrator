"""AGY 异构角色调用层（stream-json 实时输出、会话复用续聊与单轮直喂回退）。"""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import threading
import time

from .core import (
    IS_WINDOWS,
    _normalize_thinking_tier,
    decode_bytes_safe,
    read_text_utf8,
    resolve_agy_model_and_effort,
    split_cli_command,
    strip_yaml_frontmatter,
    utf8_child_env,
    write_text_utf8_lf,
)
from .state import get_saved_conversation_id, list_clean_script_files, record_conversation_id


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
                alt_cmd = list(cmd)
                for idx_e in range(len(alt_cmd) - 1):
                    if alt_cmd[idx_e] == "--effort" and alt_cmd[idx_e + 1] == resolved_effort:
                        alt_cmd[idx_e + 1] = alt_effort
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
            # 说明：纯文本 --print 模式不返回 JSON conversation_id，仅 stream-json 模式支持记录并续聊复用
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
