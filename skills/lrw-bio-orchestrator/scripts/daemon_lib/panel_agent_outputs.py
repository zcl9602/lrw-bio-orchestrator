"""提取 7 个角色（总架构师 / 红队 Co-PI / 生信工程师 / 代码审核员 / 轻量总结员 / 结果归档员 / CNS 美工）各自的真实产出文件与预览内容。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .core import read_text_utf8
from .walkthrough import WALKTHROUGH_FILENAME


def _file_link(label: str, path: Path) -> dict[str, str]:
    rp = path.resolve()
    return {"label": label, "path": str(rp), "uri": rp.as_uri()}


def _existing_links(pairs: list[tuple[str, Path]]) -> list[dict[str, str]]:
    return [_file_link(lbl, p) for lbl, p in pairs if p is not None and p.is_file()]


def _extract_co_pi_notes_from_markdown(text: str) -> str:
    if not text:
        return ""
    lines = text.splitlines()
    captured: list[str] = []
    in_blk = False
    for ln in lines:
        low = ln.lower()
        if ln.startswith("#") and ("co-pi" in low or "红队" in low or "互审" in low):
            in_blk = True
            captured.append(ln)
            continue
        if in_blk:
            if ln.startswith("## ") and not ("co-pi" in low or "红队" in low or "互审" in low):
                break
            captured.append(ln)
    return "\n".join(captured).strip()


def build_agent_outputs_map(
    td: Path | None,
    *,
    watch: dict[str, Any],
    pm_file: Path | None,
    code_view: dict[str, Any],
    brief_text: str,
    brief_updated_at: str,
    figures: list[dict[str, Any]],
    present_html_files: list[dict[str, Any]],
    co_pi_done: bool,
    co_pi_transcript_excerpt: str = "",
) -> dict[str, dict[str, Any]]:
    """按 Agent key 组装每个角色在当前任务下的产出文件链接与结构化内容块。"""
    if td is None or not td.is_dir():
        empty_keys = ("architect", "co_pi", "engineer", "code_reviewer", "briefer", "result_auditor", "visual_designer")
        return {
            k: {
                "has_output": False,
                "pill_label": "产出",
                "status_badge": "尚未选定任务",
                "files": [],
                "sections": [],
            }
            for k in empty_keys
        }

    td = td.resolve()
    state_dir = td / "state"

    # 1. 总架构师 (bio-architect)
    spec_f = td / "01_spec.md"
    draft_f = td / "01_method_draft.md"
    esc_f = td / "03_escalation.md"
    confirm_hist_f = state_dir / "code_confirm_history.md"
    arch_files = _existing_links([
        ("01_spec.md", spec_f),
        ("01_method_draft.md", draft_f),
        ("PROJECT_MAP.md", pm_file) if pm_file else ("", Path("__none__")),
        ("03_escalation.md", esc_f),
        ("code_confirm_history.md", confirm_hist_f),
    ])
    arch_sections: list[dict[str, Any]] = []
    if spec_f.is_file():
        arch_sections.append({
            "title": "01_spec.md · 立项规格书与命令蓝图",
            "kind": "markdown",
            "content": read_text_utf8(spec_f, lossy=True).strip()[:12000],
        })
    elif draft_f.is_file():
        arch_sections.append({
            "title": "01_method_draft.md · 方法学细节草案",
            "kind": "markdown",
            "content": read_text_utf8(draft_f, lossy=True).strip()[:10000],
        })
    if esc_f.is_file():
        arch_sections.append({
            "title": "03_escalation.md · 熔断/异常架构诊断",
            "kind": "markdown",
            "content": read_text_utf8(esc_f, lossy=True).strip()[:6000],
        })

    # 2. 异构红队 Co-PI (bio-co-pi)
    copi_candidates = [
        ("co_pi_review.md", state_dir / "co_pi_review.md"),
        ("01_co_pi_review.md", td / "01_co_pi_review.md"),
        ("01_debate.md", td / "01_debate.md"),
    ]
    copi_files = _existing_links(copi_candidates)
    copi_md = ""
    copi_src = ""
    for lbl, fp in copi_candidates:
        if fp.is_file():
            copi_md = read_text_utf8(fp, lossy=True).strip()[:10000]
            copi_src = lbl
            break
    if not copi_md and co_pi_transcript_excerpt:
        copi_md = co_pi_transcript_excerpt.strip()[:10000]
        copi_src = "会话红队审稿记录"
    if not copi_md:
        for fn in (draft_f, spec_f):
            if fn.is_file():
                ext = _extract_co_pi_notes_from_markdown(read_text_utf8(fn, lossy=True))
                if ext:
                    copi_md = ext[:8000]
                    copi_src = f"{fn.name} 互审章节"
                    break
    copi_sections: list[dict[str, Any]] = []
    if copi_md:
        copi_sections.append({"title": f"红队审稿意见 ({copi_src})", "kind": "markdown", "content": copi_md})
    elif co_pi_done:
        copi_sections.append({
            "title": "红队互审状态",
            "kind": "markdown",
            "content": "已完成异构红队 Co-PI 预审并合入最终 `01_spec.md` 立项规格书。",
        })

    # 3. 生信工程师 (bio-engineer)
    wt_f = td / WALKTHROUGH_FILENAME
    smoke_f = state_dir / "smoke_test.md"
    smoke_sh = state_dir / "smoke_test" / "run_smoke.sh"
    eng_files = [
        *_existing_links([("01b_code_walkthrough.md", wt_f)]),
        *(code_view.get("all_scripts") or []),
        *_existing_links([("smoke_test.md", smoke_f), ("run_smoke.sh", smoke_sh)]),
    ]
    eng_sections: list[dict[str, Any]] = []
    eff_cmds = code_view.get("effective_commands") or []
    if eff_cmds:
        eng_sections.append({
            "title": "核心工具代表性有效命令",
            "kind": "code",
            "content": "\n".join(eff_cmds),
        })
    if code_view.get("walkthrough_md"):
        eng_sections.append({
            "title": "01b_code_walkthrough.md · 工程师方案与逻辑说明",
            "kind": "markdown",
            "content": str(code_view["walkthrough_md"]),
        })
    if code_view.get("custom_scripts"):
        eng_sections.append({
            "title": "自写脚本目的、参数与实现逻辑",
            "kind": "custom_scripts",
            "items": code_view["custom_scripts"],
        })
    if smoke_f.is_file():
        eng_sections.append({
            "title": "smoke_test.md · 极小数据实测记录",
            "kind": "markdown",
            "content": read_text_utf8(smoke_f, lossy=True).strip()[:5000],
        })

    # 4. 代码与需求审核员 (bio-code-reviewer)
    rev_f = state_dir / "review_code.md"
    sha_f = state_dir / "approved.sha256"
    rev_files = _existing_links([("review_code.md", rev_f), ("approved.sha256", sha_f)])
    rev_sections: list[dict[str, Any]] = []
    rev_verdict = "待审核"
    if rev_f.is_file():
        rev_txt = read_text_utf8(rev_f, lossy=True).strip()
        first_ln = rev_txt.splitlines()[0].strip() if rev_txt else ""
        if "APPROVED" in first_ln.upper():
            rev_verdict = "APPROVED"
        elif "REJECTED" in first_ln.upper():
            rev_verdict = "REJECTED"
        rev_sections.append({
            "title": "state/review_code.md · 代码与需求保真审核意见",
            "kind": "markdown",
            "content": rev_txt[:12000],
        })
    elif sha_f.is_file() or watch.get("approved_sha256"):
        sha_val = str(watch.get("approved_sha256") or read_text_utf8(sha_f, lossy=True).strip())[:16]
        rev_verdict = f"已签发 · {sha_val}"
        rev_sections.append({
            "title": "签发状态",
            "kind": "markdown",
            "content": f"代码已通过异构审核并锁定 SHA256 (`{sha_val}`)。",
        })

    # 5. 轻量结果总结员 (bio-briefer)
    brief_f = state_dir / "latest_brief.md"
    briefer_files = _existing_links([("latest_brief.md", brief_f)])
    briefer_sections: list[dict[str, Any]] = []
    if brief_text:
        briefer_sections.append({
            "title": f"最新状态探查总结{f' ({brief_updated_at})' if brief_updated_at else ''}",
            "kind": "markdown",
            "content": brief_text,
        })

    # 6. 结果审核与归档员 (bio-result-auditor)
    audit_f = td / "02_audit_result.md"
    readme_f = td / "README.md"
    probe_f = state_dir / "probe_summary.txt"
    prov_f = state_dir / "provenance.json"
    aud_files = _existing_links([
        ("02_audit_result.md", audit_f),
        ("README.md", readme_f),
        ("probe_summary.txt", probe_f),
        ("provenance.json", prov_f),
    ])
    aud_sections: list[dict[str, Any]] = []
    if audit_f.is_file():
        aud_sections.append({
            "title": "02_audit_result.md · 终审科学验收意见",
            "kind": "markdown",
            "content": read_text_utf8(audit_f, lossy=True).strip()[:10000],
        })
    if readme_f.is_file():
        aud_sections.append({
            "title": "README.md · 阶段归档结论报告",
            "kind": "markdown",
            "content": read_text_utf8(readme_f, lossy=True).strip()[:12000],
        })

    # 7. CNS 顶刊美工 (bio-visual-designer)
    viz_notes_f = td / "figures" / "VISUAL_DESIGN_NOTES.md"
    viz_files = [
        *_existing_links([
            ("VISUAL_DESIGN_NOTES.md", viz_notes_f),
            ("scripts/viz_run.py", td / "scripts" / "viz_run.py"),
            ("scripts/viz_run.R", td / "scripts" / "viz_run.R"),
            ("scripts/viz_run.sh", td / "scripts" / "viz_run.sh"),
        ]),
        *[{"label": f["label"], "path": f["path"], "uri": f["uri"]} for f in figures],
    ]
    viz_sections: list[dict[str, Any]] = []
    if present_html_files:
        viz_sections.append({"title": "Present-HTML 静态演示稿", "kind": "html_reports", "items": present_html_files})
    if figures:
        viz_sections.append({"title": "多方案统计图表预览", "kind": "figures", "items": figures})
    if viz_notes_f.is_file():
        viz_sections.append({
            "title": "VISUAL_DESIGN_NOTES.md · 图表设计说明",
            "kind": "markdown",
            "content": read_text_utf8(viz_notes_f, lossy=True).strip()[:10000],
        })

    return {
        "architect": {
            "has_output": bool(arch_files or arch_sections),
            "pill_label": "产出 ✓" if (arch_files or arch_sections) else "产出",
            "status_badge": "已生成规格书" if spec_f.is_file() else ("草案拟定中" if draft_f.is_file() else "待立项"),
            "files": arch_files,
            "sections": arch_sections,
        },
        "co_pi": {
            "has_output": bool(copi_files or copi_sections),
            "pill_label": "产出 ✓" if (copi_files or copi_sections) else "产出",
            "status_badge": "已完成互审" if (copi_files or copi_sections) else "待审稿",
            "files": copi_files,
            "sections": copi_sections,
        },
        "engineer": {
            "has_output": bool(eng_files or eng_sections),
            "pill_label": "产出 ✓" if (eng_files or eng_sections) else "产出",
            "status_badge": f"{len(code_view.get('all_scripts') or [])} 份脚本" if code_view.get("has_code") else "待编码",
            "files": eng_files,
            "sections": eng_sections,
        },
        "code_reviewer": {
            "has_output": bool(rev_files or rev_sections),
            "pill_label": "产出 ✓" if (rev_files or rev_sections) else "产出",
            "status_badge": rev_verdict,
            "files": rev_files,
            "sections": rev_sections,
        },
        "briefer": {
            "has_output": bool(briefer_files or briefer_sections),
            "pill_label": "产出 ✓" if (briefer_files or briefer_sections) else "产出",
            "status_badge": "已有总结" if brief_text else "按需探查",
            "show_brief_controls": True,
            "files": briefer_files,
            "sections": briefer_sections,
        },
        "result_auditor": {
            "has_output": bool(aud_files or aud_sections),
            "pill_label": "产出 ✓" if (aud_files or aud_sections) else "产出",
            "status_badge": "已终审归档" if readme_f.is_file() else ("已有审核报告" if audit_f.is_file() else "待终审"),
            "files": aud_files,
            "sections": aud_sections,
        },
        "visual_designer": {
            "has_output": bool(viz_files or viz_sections),
            "pill_label": "产出 ✓" if (viz_files or viz_sections) else "产出",
            "status_badge": f"{len(figures)} 图 · {len(present_html_files)} 汇报" if (figures or present_html_files) else "待出图",
            "files": viz_files,
            "sections": viz_sections,
        },
    }
