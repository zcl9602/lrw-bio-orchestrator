"""任务级可读方法蓝图草稿、实际执行命令摘要与项目级 1 页 PROJECT_MAP.md 自动维护。"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .core import now_iso, read_text_utf8, write_text_utf8_lf
from .state import list_clean_script_files

_TASK_CONTAINER_NAMES = {"tasks", "lrw_tasks", "stages", "runs", "jobs", "subtasks"}

_STAGES_START = "<!-- PROJECT_STAGES_START -->"
_STAGES_END = "<!-- PROJECT_STAGES_END -->"
_DECISIONS_START = "<!-- PROJECT_DECISIONS_START -->"
_DECISIONS_END = "<!-- PROJECT_DECISIONS_END -->"
_PIVOTS_START = "<!-- PROJECT_PIVOTS_START -->"
_PIVOTS_END = "<!-- PROJECT_PIVOTS_END -->"


def _default_project_root(task_dir: Path) -> Path:
    resolved = task_dir.resolve()
    parent = resolved.parent
    if parent.name.lower() in _TASK_CONTAINER_NAMES and parent.parent != parent:
        return parent.parent
    return parent


def resolve_project_map_path(
    task_dir: Path,
    explicit_path: str | None = None,
    spec_meta: dict[str, str] | None = None,
) -> Path:
    """确定项目级唯一 PROJECT_MAP.md 的路径（显式指定 > 已有文件 > 推断项目根目录）。"""
    raw = (explicit_path or (spec_meta or {}).get("PROJECT_MAP") or "").strip()
    if raw:
        p = Path(raw)
        if not p.is_absolute():
            p = _default_project_root(task_dir) / p
        if p.suffix.lower() != ".md":
            p = p / "PROJECT_MAP.md"
        return p.resolve()

    resolved = task_dir.resolve()
    parent_map = resolved.parent / "PROJECT_MAP.md"
    if parent_map.is_file():
        return parent_map
    grand_map = resolved.parent.parent / "PROJECT_MAP.md"
    if resolved.parent.parent != resolved.parent and grand_map.is_file():
        return grand_map
    return (_default_project_root(resolved) / "PROJECT_MAP.md").resolve()


def load_project_map_excerpt(map_path: Path, max_chars: int = 3500) -> str:
    """若项目根目录已存在 PROJECT_MAP.md，返回精简摘录供架构师立项时接续全局上下文。"""
    if not map_path.is_file():
        return ""
    body = read_text_utf8(map_path, lossy=True).strip()
    if not body:
        return ""
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + f"\n... [完整内容见 {map_path}] ..."
    return f"=== 项目全局地图 ({map_path}) ===\n{body}"


def _looks_like_method_blueprint(debate_text: str) -> bool:
    first_lines = "\n".join(debate_text.splitlines()[:5])
    if "阶段一" in first_lines and "阶段二" not in first_lines:
        return False
    if "阶段二" in first_lines or "方法细节" in first_lines:
        return True
    markers = ("关键参数", "预期命令", "输入/输出", "输入输出", "命令骨架", "Step 1", "步骤 1")
    hits = sum(1 for m in markers if m in debate_text)
    return hits >= 3


def sync_method_draft_file(task_dir: Path, debate_text: str) -> Path | None:
    """阶段二方法细节讨论时，将可读 Markdown 蓝图草稿落盘到 01_method_draft.md 供编辑器审阅。"""
    text = (debate_text or "").strip()
    if not text or not _looks_like_method_blueprint(text):
        return None
    lines = text.splitlines()
    if lines and lines[0].strip().upper().startswith(("STATUS: DEBATE", "NEED_DEBATE:", "NEED_HUMAN:")):
        body = "\n".join(lines[1:]).lstrip()
    else:
        body = text
    draft_path = task_dir / "01_method_draft.md"
    doc = (
        f"# 方法蓝图草稿（待确认）：{task_dir.name}\n\n"
        f"> 更新时间：`{now_iso()}` | 说明：本文件为阶段二方法细节讨论草稿，确认后将升级为正式 `01_spec.md`。\n\n"
        f"{body}\n"
    )
    write_text_utf8_lf(draft_path, doc)
    return draft_path


def cleanup_method_draft_file(task_dir: Path) -> None:
    """正式 01_spec.md 签发后清理临时 01_method_draft.md，避免两份蓝图并存造成漂移。"""
    (task_dir / "01_method_draft.md").unlink(missing_ok=True)


def build_executed_scripts_digest(scripts_dir: Path, max_chars: int = 4500) -> str:
    """零 Token 确定性提取 scripts/ 的头部生效参数与核心执行命令摘录（供终审对账与 README 归档）。"""
    files = list_clean_script_files(scripts_dir)
    if not files:
        return "(scripts/ 目录为空)"
    chunks: list[str] = []
    for f in files:
        rel = f.relative_to(scripts_dir).as_posix()
        raw_lines = read_text_utf8(f, lossy=True).splitlines()
        head = "\n".join(raw_lines[:28]).rstrip()
        suffix = f.suffix.lower()
        body_lines = raw_lines[28:]
        exec_excerpt: list[str] = []
        if f.name == "commands.txt" or suffix == ".txt":
            non_empty = [ln.strip() for ln in raw_lines if ln.strip() and not ln.strip().startswith("#")]
            sample = non_empty[:10]
            if len(non_empty) > 10:
                sample.append(f"... (共 {len(non_empty)} 条命令)")
            chunks.append(f"### `scripts/{rel}` (共 {len(non_empty)} 行命令)\n```text\n" + "\n".join(sample) + "\n```")
            continue

        if suffix in (".sh", ".bash", ".ps1"):
            for ln in body_lines:
                s = ln.strip()
                if not s or s.startswith("#") or s in ("{", "}", "fi", "done", "esac", "else", "then", "do"):
                    continue
                if re.match(r"^(echo|printf|Write-Host)\s+['\"]?\[(INFO|DONE|WARN)\]", s):
                    continue
                exec_excerpt.append(ln.rstrip())
                if len(exec_excerpt) >= 35:
                    exec_excerpt.append("... [其余执行行略]")
                    break
        else:
            py_pat = re.compile(
                r"(subprocess\.|os\.system|system2?\(|read_csv|read_table|read\.table|to_csv|write\.table|"
                r"write_tsv|ggsave|savefig|^[A-Z][A-Z0-9_]{2,}\s*=)"
            )
            for ln in body_lines:
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                if py_pat.search(s):
                    exec_excerpt.append(ln.rstrip())
                    if len(exec_excerpt) >= 25:
                        exec_excerpt.append("... [其余关键行略]")
                        break

        block = f"### `scripts/{rel}`\n#### 头部生效参数\n```text\n{head}\n```"
        if exec_excerpt:
            block += "\n#### 核心执行命令摘录\n```text\n" + "\n".join(exec_excerpt) + "\n```"
        chunks.append(block)

    combined = "\n\n".join(chunks)
    if len(combined) > max_chars:
        combined = combined[:max_chars].rstrip() + "\n... [脚本摘录已截断，完整内容见 scripts/] ..."
    return combined


def parse_audit_sections(audit_text: str) -> tuple[str, dict[str, str]]:
    """拆解 02_audit_result.md 中的 ARCHIVE_NOTES 正文与 PROJECT_MAP_ENTRY 键值块。"""
    text = audit_text or ""
    entry_raw = ""
    if "=== PROJECT_MAP_ENTRY ===" in text:
        before_entry, entry_raw = text.split("=== PROJECT_MAP_ENTRY ===", 1)
    else:
        before_entry = text

    if "=== ARCHIVE_NOTES ===" in before_entry:
        archive_notes = before_entry.split("=== ARCHIVE_NOTES ===", 1)[1].strip()
    else:
        archive_notes = before_entry.strip()

    entry: dict[str, str] = {}
    if entry_raw:
        allowed = {"GOAL", "METHOD", "OUTPUTS", "FINDINGS", "DECISIONS", "NEXT_PIVOT", "OPEN_QUESTIONS"}
        for ln in entry_raw.splitlines():
            s = ln.strip()
            if not s or s.startswith("```"):
                continue
            if s.startswith("[PLUGIN_ISSUE]") or s.startswith("==="):
                break
            s = s.lstrip("-*").strip()
            if ":" not in s:
                continue
            k, v = s.split(":", 1)
            k = k.strip().strip("*`").upper()
            v = v.strip().strip("`").strip()
            if k in allowed and v:
                entry[k] = v
    return archive_notes, entry


def _clean_cell(val: str, max_len: int = 120) -> str:
    s = re.sub(r"\s+", " ", (val or "").strip()).replace("|", "／")
    if len(s) > max_len:
        return s[: max_len - 1].rstrip() + "…"
    return s


def extract_spec_fallback_summary(spec_file: Path, req_file: Path | None = None) -> tuple[str, str]:
    """从 01_spec.md（或 00_request.md）确定性提取简短目标与方法摘要，作为零 Token 回退。"""
    src = spec_file if spec_file.is_file() else (req_file if (req_file and req_file.is_file()) else None)
    if src is None:
        return "", ""
    lines = read_text_utf8(src, lossy=True).splitlines()
    goal = ""
    method = ""
    section = ""
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#"):
            low = s.lower()
            if any(k in low for k in ("目标", "目的", "goal", "需求")):
                section = "goal"
            elif any(k in low for k in ("流程", "方法", "软件", "step", "处理逻辑", "method")):
                section = "method"
            else:
                section = "other"
            continue
        if re.match(r"^[A-Z_]{3,}\s*:", s):
            continue
        clean = s.lstrip("-*0123456789. ").strip()
        if not clean or clean.startswith("|"):
            continue
        if section == "goal" and not goal:
            goal = _clean_cell(clean, 90)
        elif section == "method" and not method:
            method = _clean_cell(clean, 90)
        if goal and method:
            break
    return goal, method


def _render_initial_project_map(ts: str) -> str:
    return (
        "# 项目全局地图 (PROJECT_MAP)\n\n"
        f"> 最后更新：`{ts}` | 规则：每个项目仅维护此唯一 1 页总览，任务推进与归档时自动更新，开新阶段前供架构师与研究者快速对齐全局。\n\n"
        "## 一、课题总目标与全局说明\n"
        "<!-- PROJECT_GOAL_START -->\n"
        "- **课题目标**：（首次自动创建，可由研究者或架构师补充为 1～2 句课题总目标）\n"
        "- **全局主线与未决问题**：（随阶段推进补充）\n"
        "<!-- PROJECT_GOAL_END -->\n\n"
        "## 二、阶段总览与进展账\n\n"
        "| 阶段/任务 | 状态 | 科学目标 | 核心方法与关键参数 | 核心产出 | 关键结论（[事实]/[线索]） | 更新日期 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        f"{_STAGES_START}\n"
        f"{_STAGES_END}\n\n"
        "## 三、关键路线决策、偏差与待跟进风险\n"
        f"{_DECISIONS_START}\n"
        f"{_DECISIONS_END}\n\n"
        "## 四、未决问题、反常线索与下一阶段切入建议 (OPEN_QUESTIONS / NEXT_PIVOT)\n"
        f"{_PIVOTS_START}\n"
        f"{_PIVOTS_END}\n"
    )


def upsert_project_map(
    *,
    task_dir: Path,
    status_label: str,
    map_path: Path,
    goal: str = "",
    method: str = "",
    outputs: str = "",
    findings: str = "",
    decisions: str = "",
    next_pivot: str = "",
) -> Path:
    """原子更新项目根目录唯一 PROJECT_MAP.md（保留用户手写的课题总目标，按任务名原地更新行与决策）。"""
    ts = now_iso()
    date_short = ts[:10]
    stage_key = task_dir.name
    map_path.parent.mkdir(parents=True, exist_ok=True)
    text = read_text_utf8(map_path, lossy=True) if map_path.is_file() else _render_initial_project_map(ts)
    if _STAGES_START not in text or _STAGES_END not in text:
        text = text.rstrip() + "\n\n" + _render_initial_project_map(ts)

    # 更新顶部时间戳
    text = re.sub(r"> 最后更新：`[^`]+`", f"> 最后更新：`{ts}`", text, count=1)

    # 1. 原地更新阶段表行
    s_pre, s_rest = text.split(_STAGES_START, 1)
    s_mid, s_post = s_rest.split(_STAGES_END, 1)
    existing_rows = [ln for ln in s_mid.splitlines() if ln.strip().startswith("|")]
    stage_marker = f"| `{stage_key}` |"

    prev_cols = ["", "", "", "", "", "", ""]
    updated_rows: list[str] = []
    replaced = False
    for row in existing_rows:
        if row.strip().startswith(stage_marker):
            parts = [c.strip() for c in row.strip().strip("|").split("|")]
            while len(parts) < 7:
                parts.append("")
            prev_cols = parts[:7]
            new_row = (
                f"| `{stage_key}` | {_clean_cell(status_label, 24)} "
                f"| {_clean_cell(goal, 90) or prev_cols[2] or '-'} "
                f"| {_clean_cell(method, 100) or prev_cols[3] or '-'} "
                f"| {_clean_cell(outputs, 90) or prev_cols[4] or '-'} "
                f"| {_clean_cell(findings, 130) or prev_cols[5] or '-'} "
                f"| {date_short} |"
            )
            updated_rows.append(new_row)
            replaced = True
        else:
            updated_rows.append(row)
    if not replaced:
        updated_rows.append(
            f"| `{stage_key}` | {_clean_cell(status_label, 24)} "
            f"| {_clean_cell(goal, 90) or '-'} "
            f"| {_clean_cell(method, 100) or '-'} "
            f"| {_clean_cell(outputs, 90) or '-'} "
            f"| {_clean_cell(findings, 130) or '-'} "
            f"| {date_short} |"
        )
    stage_block = ("\n" + "\n".join(updated_rows) + "\n") if updated_rows else "\n"
    text = s_pre + _STAGES_START + stage_block + _STAGES_END + s_post

    # 2. 原地更新关键决策/偏差条目（若有实质内容）
    clean_dec = _clean_cell(decisions, 180)
    if clean_dec and clean_dec not in ("无", "无偏差", "-", "N/A", "none", "None"):
        if _DECISIONS_START in text and _DECISIONS_END in text:
            d_pre, d_rest = text.split(_DECISIONS_START, 1)
            d_mid, d_post = d_rest.split(_DECISIONS_END, 1)
            bullets = [ln for ln in d_mid.splitlines() if ln.strip().startswith("-")]
            bullet_prefix = f"- **`{stage_key}`**"
            new_bullet = f"- **`{stage_key}`** ({date_short}): {clean_dec}"
            found_b = False
            out_bullets: list[str] = []
            for b in bullets:
                if b.strip().startswith(bullet_prefix):
                    out_bullets.append(new_bullet)
                    found_b = True
                else:
                    out_bullets.append(b)
            if not found_b:
                out_bullets.append(new_bullet)
            dec_block = "\n" + "\n".join(out_bullets) + "\n"
            text = d_pre + _DECISIONS_START + dec_block + _DECISIONS_END + d_post

    # 3. 原地更新未决问题、反常线索与下一阶段切入建议（支撑阶段间科学复盘与方向校准）
    clean_piv = _clean_cell(next_pivot, 200)
    if clean_piv and clean_piv not in ("无", "无未决问题", "-", "N/A", "none", "None"):
        if _PIVOTS_START not in text or _PIVOTS_END not in text:
            text = (
                text.rstrip()
                + "\n\n## 四、未决问题、反常线索与下一阶段切入建议 (OPEN_QUESTIONS / NEXT_PIVOT)\n"
                + f"{_PIVOTS_START}\n{_PIVOTS_END}\n"
            )
        p_pre, p_rest = text.split(_PIVOTS_START, 1)
        p_mid, p_post = p_rest.split(_PIVOTS_END, 1)
        p_bullets = [ln for ln in p_mid.splitlines() if ln.strip().startswith("-")]
        p_prefix = f"- **`{stage_key}`**"
        new_p_bullet = f"- **`{stage_key}`** ({date_short}): {clean_piv}"
        found_p = False
        out_p_bullets: list[str] = []
        for pb in p_bullets:
            if pb.strip().startswith(p_prefix):
                out_p_bullets.append(new_p_bullet)
                found_p = True
            else:
                out_p_bullets.append(pb)
        if not found_p:
            out_p_bullets.append(new_p_bullet)
        piv_block = "\n" + "\n".join(out_p_bullets) + "\n"
        text = p_pre + _PIVOTS_START + piv_block + _PIVOTS_END + p_post

    tmp = map_path.with_name(f".{map_path.name}.{os.getpid()}.tmp")
    try:
        write_text_utf8_lf(tmp, text)
        tmp.replace(map_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return map_path


def update_project_map_on_start(task_dir: Path, spec_file: Path, map_path: Path) -> None:
    """立项定稿开始执行时，将任务登记为“🔄 进行中”（失败仅告警，绝不中断主流程）。"""
    try:
        goal, method = extract_spec_fallback_summary(spec_file, task_dir / "00_request.md")
        upsert_project_map(
            task_dir=task_dir,
            status_label="🔄 进行中",
            map_path=map_path,
            goal=goal,
            method=method,
        )
    except Exception as exc:
        print(f"[警告] 更新 PROJECT_MAP.md 失败（已忽略，不影响任务执行）: {exc}", flush=True)


def update_project_map_on_pass(task_dir: Path, spec_file: Path, audit_text: str, map_path: Path) -> None:
    """任务 PASS 归档时自动回写 PROJECT_MAP.md（优先用审核员 PROJECT_MAP_ENTRY，缺省确定性回退）。"""
    try:
        archive_notes, entry = parse_audit_sections(audit_text)
        fb_goal, fb_method = extract_spec_fallback_summary(spec_file, task_dir / "00_request.md")
        fb_findings = ""
        for ln in archive_notes.splitlines():
            s = ln.strip()
            if s and not s.startswith("#"):
                fb_findings = _clean_cell(s.lstrip("-* "), 120)
                break
        upsert_project_map(
            task_dir=task_dir,
            status_label="✅ 已完成",
            map_path=map_path,
            goal=entry.get("GOAL") or fb_goal,
            method=entry.get("METHOD") or fb_method,
            outputs=entry.get("OUTPUTS") or f"`{task_dir.name}/results/` (见 README.md)",
            findings=entry.get("FINDINGS") or fb_findings or "已通过验收（见 README.md）",
            decisions=entry.get("DECISIONS") or "",
            next_pivot=entry.get("NEXT_PIVOT") or entry.get("OPEN_QUESTIONS") or "",
        )
        print(f"[全局地图已更新] {map_path}", flush=True)
    except Exception as exc:
        print(f"[警告] 归档更新 PROJECT_MAP.md 失败（已忽略）: {exc}", flush=True)


def update_project_map_on_escalation(task_dir: Path, spec_file: Path, map_path: Path, reason: str) -> None:
    """触发数据异常上报或熔断时在 PROJECT_MAP.md 标注待决策状态。"""
    try:
        goal, method = extract_spec_fallback_summary(spec_file, task_dir / "00_request.md")
        upsert_project_map(
            task_dir=task_dir,
            status_label="⚠️ 待决策/异常",
            map_path=map_path,
            goal=goal,
            method=method,
            findings=f"已暂停：{reason}（见 {task_dir.name}/03_escalation.md）",
            decisions=f"触发 {reason}，待查看 03_escalation.md 后定夺",
        )
        print(f"[全局地图已标异常] {map_path}", flush=True)
    except Exception as exc:
        print(f"[警告] 异常状态更新 PROJECT_MAP.md 失败（已忽略）: {exc}", flush=True)
