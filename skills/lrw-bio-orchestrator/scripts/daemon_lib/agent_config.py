"""7 角色模型与思考强度可视化热配置（支持全局默认与单任务覆盖）及实时运行遥测（供 Swarm 风格侧边栏拓扑图驱动）。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .core import (
    AGY_EXHIGH_FLAG,
    AGY_MODEL_FAMILIES,
    MODEL_ARCHITECT,
    MODEL_CO_PI,
    MODEL_CODE_REVIEWER,
    MODEL_ENGINEER_BASE,
    MODEL_RESULT_AUDITOR,
    MODEL_VISUAL_DESIGNER,
    now_iso,
    read_text_utf8,
    resolve_agy_model_and_effort,
    write_text_utf8_lf,
)


MODEL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "neon",
        "label": "Gemini Neon",
        "short": "Neon",
        "prefix": "gemini-4-neon",
        "tiers": ["low", "medium", "high", "xhigh"],
        "desc": "逻辑严密、审视与批判能力强，适合总架构师、代码审核与结果终审",
    },
    {
        "id": "helium",
        "label": "Gemini Helium",
        "short": "Helium",
        "prefix": "gemini-helium",
        "tiers": ["low", "medium", "high", "xhigh"],
        "desc": "异构推理与工程生成快，适合红队 Co-PI、生信工程师、美工与轻量总结",
    },
    {
        "id": "hydrogen",
        "label": "Gemini Hydrogen",
        "short": "Hydrogen",
        "prefix": "gemini-4-hydrogen",
        "tiers": ["low", "medium", "high", "xhigh"],
        "desc": "均衡推理底座，可作为跨底座异构备选",
    },
    {
        "id": "carbon",
        "label": "Gemini Carbon",
        "short": "Carbon",
        "prefix": "gemini-4-carbon",
        "tiers": ["low", "medium", "high"],
        "desc": "稳健重型备选底座（最高支持 High 档）",
    },
]

TIER_LABELS: dict[str, str] = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "XHigh",
}

AGENT_SPECS: list[dict[str, Any]] = [
    {
        "key": "architect",
        "title": "bio-architect",
        "cn_name": "总架构师",
        "stage_idx": 0,
        "default_model": MODEL_ARCHITECT,
        "default_thinking": "high",
        "duty": "两段式立项追问（科学目的/解释力/创新点 → 方法蓝图）、10m 超时代审代码走查、熔断与数据异常诊断",
        "roles": [
            "architect_plan",
            "architect_debate",
            "architect_co_pi_delta",
            "architect_co_pi_consolidate",
            "architect_confirm",
            "architect_diagnose",
        ],
    },
    {
        "key": "co_pi",
        "title": "bio-co-pi",
        "cn_name": "异构红队 Co-PI",
        "stage_idx": 1,
        "default_model": MODEL_CO_PI,
        "default_thinking": AGY_EXHIGH_FLAG,
        "duty": "阶段二方法蓝图交付前最多 3 轮跨底座红队挑刺（盲区、竞争解释、判别力与停止条件，≤100行）",
        "roles": ["co_pi"],
    },
    {
        "key": "engineer",
        "title": "bio-engineer",
        "cn_name": "生信工程师",
        "stage_idx": 2,
        "default_model": MODEL_ENGINEER_BASE,
        "default_thinking": AGY_EXHIGH_FLAG,
        "duty": "前置只读数据探路（recon）、编写实验记录本式平铺代码、真实环境极小数据 smoke_test 与代码代表性走查",
        "roles": ["engineer", "engineer_recon"],
    },
    {
        "key": "code_reviewer",
        "title": "bio-code-reviewer",
        "cn_name": "代码与需求审核员",
        "stage_idx": 4,
        "default_model": MODEL_CODE_REVIEWER,
        "default_thinking": "medium",
        "auto_escalate_note": "默认首审 Medium，重修或第 3 轮自动升 High（手动指定档位后按选定档位执行）",
        "duty": "跨底座逐行排雷、核对 01_spec.md 生物学语义保真与并发性能，返工走增量 diff 复审，通过后锁 SHA256",
        "roles": ["code_reviewer"],
    },
    {
        "key": "result_auditor",
        "title": "bio-result-auditor",
        "cn_name": "结果审核与归档员",
        "stage_idx": 6,
        "default_model": MODEL_RESULT_AUDITOR,
        "default_thinking": "high",
        "duty": "核查产出完整性、拦截历史旧文件冒充、评估科学解释力与新线索，生成对账 README 与 1 页 PROJECT_MAP",
        "roles": ["result_auditor"],
    },
    {
        "key": "visual_designer",
        "title": "bio-visual-designer",
        "cn_name": "CNS 顶刊美工",
        "stage_idx": 6,
        "default_model": MODEL_VISUAL_DESIGNER,
        "default_thinking": AGY_EXHIGH_FLAG,
        "duty": "设计 2~3 套互补 CNS 顶刊级图表（矢量 PDF/SVG + 300 DPI PNG + 绘图底表），沉淀本地审美记忆",
        "roles": ["visual_designer", "visual_learn"],
    },
    {
        "key": "briefer",
        "title": "bio-briefer",
        "cn_name": "轻量结果总结员",
        "stage_idx": 5,
        "default_model": "helium",
        "default_thinking": "low",
        "duty": "侧边栏或 brief 命令按需单轮读取项目地图、表头抽样与日志，低消耗（~3k tokens）生成人话版实质结果总结",
        "roles": ["result_briefer"],
    },
]

PIPELINE_STAGES: list[dict[str, Any]] = [
    {"id": "plan", "index": 0, "label": "立项与探路", "short": "1.立项", "phases": ["INIT", "PLANNING", "DEBATING", "NEED_HUMAN", "SPEC_READY"]},
    {"id": "copi", "index": 1, "label": "Co-PI 红队", "short": "2.Co-PI", "phases": []},
    {"id": "code", "index": 2, "label": "写码与冒烟", "short": "3.写码", "phases": ["CODE_WRITING"]},
    {"id": "confirm", "index": 3, "label": "10m 走查确认", "short": "4.确认", "phases": ["WAITING_CODE_CONFIRM"]},
    {"id": "review", "index": 4, "label": "异构审码锁SHA", "short": "5.审码", "phases": ["CODE_REVIEWING", "APPROVED", "ESCALATED_STATIC_REVIEW"]},
    {"id": "exec", "index": 5, "label": "集群/本地执行", "short": "6.运行", "phases": ["RUNNING", "UNKNOWN_NEEDS_CHECK", "EXEC_FAILED", "ARRAY_COMPLETED", "CANCELLED"]},
    {"id": "audit", "index": 6, "label": "终审归档与出图", "short": "7.终审", "phases": ["PROBING", "AUDITING", "COMPLETED", "AUDIT_RETRY", "AUDIT_ERROR", "ESCALATED_DATA_ANOMALY", "CIRCUIT_BROKEN", "ESCALATED"]},
]

_ROLE_TO_AGENT_KEY: dict[str, str] = {
    r: spec["key"]
    for spec in AGENT_SPECS
    for r in spec["roles"]
}
_AGENT_BY_KEY: dict[str, dict[str, Any]] = {spec["key"]: spec for spec in AGENT_SPECS}
_CATALOG_BY_ID: dict[str, dict[str, Any]] = {m["id"]: m for m in MODEL_CATALOG}


def get_global_agent_config_path() -> Path:
    custom = os.environ.get("LRW_BIO_AGENT_CONFIG")
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".lrw-bio-orchestrator" / "agent_models.json").resolve()


def get_task_agent_config_path(task_dir: Path) -> Path:
    return (task_dir.resolve() / "state" / "agent_models.json").resolve()


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(read_text_utf8(path, lossy=True))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def normalize_model_and_tier(model: str, thinking: str) -> tuple[str, str]:
    """校验并归一化用户在面板中选择的模型家族与思考档位（如 Carbon 自动封顶到 High）。"""
    m = (model or "").strip().lower()
    t = (thinking or "high").strip().lower()
    if t == "exhigh":
        t = "xhigh"
    if m in _CATALOG_BY_ID:
        tiers = _CATALOG_BY_ID[m]["tiers"]
        if t not in tiers:
            t = tiers[-1]
        return m, t
    if m in AGY_MODEL_FAMILIES:
        _, supported = AGY_MODEL_FAMILIES[m]
        if t not in supported:
            t = supported[-1]
        return m, t
    if not m:
        raise ValueError("模型名称不能为空")
    if t not in ("low", "medium", "high", "xhigh"):
        t = "high"
    return m, t


def format_subagent_display_model(model: str, thinking: str) -> str:
    """转换为 Antigravity invoke_subagent 原生支持的 Model 显示名（如 'Gemini Neon (High)'）。"""
    m, t = normalize_model_and_tier(model, thinking)
    cat = _CATALOG_BY_ID.get(m)
    t_lbl = TIER_LABELS.get(t, t.capitalize())
    if cat:
        return f"{cat['label']} ({t_lbl})"
    return f"{m} ({t_lbl})"


def load_agent_overrides(task_dir: Path | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """读取 (global_overrides, task_overrides)。单测临时目录若未显式设 LRW_BIO_AGENT_CONFIG 则隔离全局配置以免干扰单测断言。"""
    in_temp_sandbox = False
    if task_dir is not None and not os.environ.get("LRW_BIO_AGENT_CONFIG"):
        try:
            rp = task_dir.resolve()
            tmp_root = Path(tempfile.gettempdir()).resolve()
            in_temp_sandbox = rp == tmp_root or tmp_root in rp.parents
        except Exception:
            in_temp_sandbox = False

    g_raw = {} if in_temp_sandbox else (_load_json_dict(get_global_agent_config_path()).get("agents") or {})
    t_raw = (_load_json_dict(get_task_agent_config_path(task_dir)).get("agents") or {}) if (task_dir and task_dir.is_dir()) else {}
    g_clean = {str(k): v for k, v in g_raw.items() if isinstance(v, dict)} if isinstance(g_raw, dict) else {}
    t_clean = {str(k): v for k, v in t_raw.items() if isinstance(v, dict)} if isinstance(t_raw, dict) else {}
    return g_clean, t_clean


def save_agent_override(
    *,
    agent_key: str,
    model: str | None = None,
    thinking: str | None = None,
    scope: str = "global",
    task_dir: Path | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """保存或重置某个 Agent 角色的模型与思考强度（支持 global 全局生效或 task 单任务覆盖，立即热生效）。"""
    if agent_key not in _AGENT_BY_KEY:
        raise ValueError(f"未知的 Agent 标识: {agent_key}")
    if scope == "task":
        if task_dir is None or not task_dir.is_dir():
            raise ValueError("设置单任务覆盖时必须先选中有效的任务目录")
        cfg_path = get_task_agent_config_path(task_dir)
    else:
        cfg_path = get_global_agent_config_path()

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    doc = _load_json_dict(cfg_path)
    agents_map = doc.get("agents")
    if not isinstance(agents_map, dict):
        agents_map = {}

    if reset:
        agents_map.pop(agent_key, None)
    else:
        spec = _AGENT_BY_KEY[agent_key]
        norm_m, norm_t = normalize_model_and_tier(
            model or spec["default_model"],
            thinking or spec["default_thinking"],
        )
        agents_map[agent_key] = {
            "model": norm_m,
            "thinking": norm_t,
            "updated_at": now_iso(),
        }

    doc["agents"] = agents_map
    doc["updated_at"] = now_iso()
    tmp = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.tmp")
    write_text_utf8_lf(tmp, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(cfg_path)
    return doc


def reset_all_agent_overrides(scope: str = "global", task_dir: Path | None = None) -> None:
    cfg_path = (
        get_task_agent_config_path(task_dir)
        if (scope == "task" and task_dir is not None)
        else get_global_agent_config_path()
    )
    if cfg_path.is_file():
        cfg_path.unlink(missing_ok=True)


def resolve_role_model_and_thinking(
    role: str,
    caller_model: str,
    caller_thinking: str,
    task_dir: Path | None = None,
) -> tuple[str, str, bool]:
    """
    在 run_agy_agent 入口统一解析本次调用实际生效的 `(model, thinking, has_user_override)`：
    - 优先级：单任务覆盖 (`<task_dir>/state/agent_models.json`) > 全局面板设置 (`~/.lrw-bio-orchestrator/agent_models.json`) > 调用方传入值；
    - 特殊子模式保护：`engineer_recon` 若用户仅改了 `engineer` 底座而未锁低档位，探路保持 `medium` 省额度（若用户将 `engineer` 显式设为 `low` 则用 `low`）。
    """
    agent_key = _ROLE_TO_AGENT_KEY.get(role)
    if not agent_key:
        return caller_model, caller_thinking, False

    g_ov, t_ov = load_agent_overrides(task_dir)
    ov = t_ov.get(agent_key) or g_ov.get(agent_key)
    if not ov:
        return caller_model, caller_thinking, False

    eff_m, eff_t = normalize_model_and_tier(
        str(ov.get("model") or caller_model),
        str(ov.get("thinking") or caller_thinking),
    )
    if role == "engineer_recon" and eff_t in ("high", "xhigh"):
        eff_t = "medium"
        eff_m, eff_t = normalize_model_and_tier(eff_m, eff_t)
    return eff_m, eff_t, True


def record_agent_activity(
    task_dir: Path | None,
    *,
    role: str,
    status: str,
    resolved_model: str,
    thinking: str,
    elapsed_sec: float | None = None,
    detail: str = "",
) -> None:
    """记录单个任务目录下各 Agent 的实时运行状态（working / done / error），驱动侧边栏架构图呼吸灯。"""
    if task_dir is None or not task_dir.is_dir():
        return
    agent_key = _ROLE_TO_AGENT_KEY.get(role, role)
    act_path = task_dir.resolve() / "state" / "agent_activity.json"
    act_path.parent.mkdir(parents=True, exist_ok=True)
    doc = _load_json_dict(act_path)
    agents_act = doc.get("agents")
    if not isinstance(agents_act, dict):
        agents_act = {}
    prev = agents_act.get(agent_key) if isinstance(agents_act.get(agent_key), dict) else {}
    runs = int(prev.get("runs") or 0) + (1 if status in ("done", "error") else 0)
    entry: dict[str, Any] = {
        "agent_key": agent_key,
        "last_role": role,
        "status": status,
        "resolved_model": resolved_model,
        "thinking": thinking,
        "runs": runs,
        "updated_at": now_iso(),
    }
    if elapsed_sec is not None:
        entry["elapsed_sec"] = round(float(elapsed_sec), 1)
    elif "elapsed_sec" in prev:
        entry["elapsed_sec"] = prev["elapsed_sec"]
    if detail:
        entry["detail"] = detail[:200]
    agents_act[agent_key] = entry
    doc["agents"] = agents_act
    doc["active_agent"] = agent_key if status == "working" else (doc.get("active_agent") if doc.get("active_agent") != agent_key else "")
    doc["updated_at"] = now_iso()
    tmp = act_path.with_name(f"agent_activity.{os.getpid()}.tmp")
    try:
        write_text_utf8_lf(tmp, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(act_path)
    except Exception:
        tmp.unlink(missing_ok=True)


def detect_co_pi_completed(
    task_dir: Path | None,
    watch: dict[str, Any] | None,
    *,
    session_has_co_pi: bool = False,
) -> bool:
    """
    综合判定 Co-PI 异构预审是否已完成（兼容 `daemon_runner.py co-pi` 与主会话原生 `invoke_subagent("bio-co-pi")` 两种路径）：
    1. 若显式标记 `--no-co-pi`（`co_pi_review.skipped == True` 且 `reason == "cli_no_co_pi"`）则返回 False；
    2. `co_pi_review.completed == True`、`state/co_pi_review.md` 落盘、`agent_activity.json` 记录过 `co_pi` 运行，或草稿/争辩/规格书含 Co-PI 预审痕迹则返回 True；
    3. 当 `01_spec.md` 已正式签发并进入写码/执行/归档阶段（且未显式禁用 `--no-co-pi`）时，说明立项双段过审与默认 Co-PI 关卡已通过，返回 True。
    """
    w = watch or {}
    co_pi_meta = w.get("co_pi_review") if isinstance(w.get("co_pi_review"), dict) else {}
    if co_pi_meta.get("completed"):
        return True
    if co_pi_meta.get("skipped") and str(co_pi_meta.get("reason") or "") == "cli_no_co_pi":
        return False

    if task_dir is not None and task_dir.is_dir():
        td = task_dir.resolve()
        if (td / "state" / "co_pi_review.md").is_file():
            return True
        act_doc = _load_json_dict(td / "state" / "agent_activity.json")
        act_cp = (act_doc.get("agents") or {}).get("co_pi") if isinstance(act_doc.get("agents"), dict) else None
        if isinstance(act_cp, dict) and int(act_cp.get("runs") or 0) > 0:
            return True
        for fn in ("01_method_draft.md", "01_debate.md", "01_spec.md"):
            fp = td / fn
            if fp.is_file():
                low = read_text_utf8(fp, lossy=True)[:16000].lower()
                if any(tok in low for tok in ("co-pi", "co_pi", "异构预审", "红队预审")):
                    return True
        has_spec = (td / "01_spec.md").is_file()
        phase = str(w.get("phase") or ("SPEC_READY" if has_spec else "INIT")).upper()
        if has_spec and not co_pi_meta.get("skipped"):
            if session_has_co_pi or phase not in ("INIT", "PLANNING", "DEBATING", "NEED_HUMAN"):
                return True
    return False


def build_agent_roster_snapshot(
    task_dir: Path | None = None,
    watch: dict[str, Any] | None = None,
    *,
    session_has_co_pi: bool = False,
) -> dict[str, Any]:
    """组装供 Swarm 风格侧边栏渲染的 7 角色完整编队、实时状态、生效模型/思考强度与异构健康提示。"""
    g_ov, t_ov = load_agent_overrides(task_dir)
    act_doc = _load_json_dict(task_dir.resolve() / "state" / "agent_activity.json") if (task_dir and task_dir.is_dir()) else {}
    act_agents = act_doc.get("agents") if isinstance(act_doc.get("agents"), dict) else {}
    phase = str((watch or {}).get("phase") or "INIT").upper()
    co_pi_meta = (watch or {}).get("co_pi_review") or {}
    co_pi_done = detect_co_pi_completed(task_dir, watch, session_has_co_pi=session_has_co_pi)

    phase_active_map = {
        "PLANNING": "architect",
        "DEBATING": "architect",
        "CO_PI_REVIEW": "co_pi",
        "CODE_WRITING": "engineer",
        "CODE_REVIEWING": "code_reviewer",
        "AUDITING": "result_auditor",
    }
    inferred_working = phase_active_map.get(phase, "")

    roster: list[dict[str, Any]] = []
    eff_families: dict[str, str] = {}
    for spec in AGENT_SPECS:
        key = spec["key"]
        scope_source = "default"
        raw_m = spec["default_model"]
        raw_t = spec["default_thinking"]
        if key in t_ov:
            scope_source = "task"
            raw_m = str(t_ov[key].get("model") or raw_m)
            raw_t = str(t_ov[key].get("thinking") or raw_t)
        elif key in g_ov:
            scope_source = "global"
            raw_m = str(g_ov[key].get("model") or raw_m)
            raw_t = str(g_ov[key].get("thinking") or raw_t)

        norm_m, norm_t = normalize_model_and_tier(raw_m, raw_t)
        eff_families[key] = norm_m
        resolved_cli_id, _ = resolve_agy_model_and_effort(norm_m, norm_t, respect_explicit_tier=(scope_source != "default"))
        cat = _CATALOG_BY_ID.get(norm_m)
        short_m = cat["short"] if cat else norm_m
        t_lbl = TIER_LABELS.get(norm_t, norm_t)

        act = act_agents.get(key) if isinstance(act_agents.get(key), dict) else {}
        st = str(act.get("status") or "idle")
        if st != "working" and inferred_working == key:
            st = "working"
        if key == "co_pi" and st == "idle" and co_pi_done:
            st = "done"
        if key == "architect" and st == "idle" and task_dir and (task_dir / "01_spec.md").is_file():
            st = "done"

        roster.append({
            "key": key,
            "title": spec["title"],
            "cn_name": spec["cn_name"],
            "stage_idx": spec["stage_idx"],
            "duty": spec["duty"],
            "auto_escalate_note": spec.get("auto_escalate_note", ""),
            "default_model": spec["default_model"],
            "default_thinking": spec["default_thinking"],
            "model": norm_m,
            "thinking": norm_t,
            "badge": f"{short_m} · {t_lbl}",
            "resolved_cli_model": resolved_cli_id,
            "subagent_label": format_subagent_display_model(norm_m, norm_t),
            "override_scope": scope_source,
            "has_task_override": key in t_ov,
            "has_global_override": key in g_ov,
            "status": st,
            "runs": int(act.get("runs") or (co_pi_meta.get("rounds") if key == "co_pi" and co_pi_meta.get("rounds") else (1 if key == "co_pi" and co_pi_done else 0))),
            "elapsed_sec": act.get("elapsed_sec"),
            "last_role": act.get("last_role") or "",
            "updated_at": act.get("updated_at") or "",
        })

    warnings: list[str] = []
    if eff_families.get("engineer") == eff_families.get("code_reviewer"):
        warnings.append(
            f"当前生信工程师与代码审核员同为 {eff_families['engineer'].capitalize()} 底座；跨底座异构（如 Helium + Neon）更利于避免同源盲区。"
        )
    if eff_families.get("architect") == eff_families.get("co_pi"):
        warnings.append(
            f"当前总架构师与红队 Co-PI 同为 {eff_families['architect'].capitalize()} 底座；建议保持异构红队互审。"
        )

    return {
        "catalog": MODEL_CATALOG,
        "tiers": [{"id": k, "label": v} for k, v in TIER_LABELS.items()],
        "roster": roster,
        "warnings": warnings,
    }


def compute_pipeline_stages_state(
    watch: dict[str, Any] | None,
    task_dir: Path | None,
    *,
    session_has_co_pi: bool = False,
) -> dict[str, Any]:
    """根据当前 phase 计算流程状态（含综合 Co-PI 完成检测），供架构图连线与任务状态页驱动。"""
    w = watch or {}
    phase = str(w.get("phase") or ("SPEC_READY" if (task_dir and (task_dir / "01_spec.md").is_file()) else "INIT")).upper()
    co_pi_done = detect_co_pi_completed(task_dir, w, session_has_co_pi=session_has_co_pi)
    has_spec = bool(task_dir and (task_dir / "01_spec.md").is_file())
    has_viz = bool(task_dir and (task_dir / "figures" / "VISUAL_DESIGN_NOTES.md").is_file())

    cur_idx = 0
    for st in PIPELINE_STAGES:
        if phase in st["phases"]:
            cur_idx = st["index"]
            break
    if phase in ("DEBATING", "PLANNING") and task_dir and (task_dir / "01_method_draft.md").is_file() and co_pi_done:
        cur_idx = 1

    alert_phases = {
        "WAITING_CODE_CONFIRM": "needs_you",
        "DEBATING": "needs_you",
        "NEED_HUMAN": "needs_you",
        "ESCALATED_STATIC_REVIEW": "error",
        "EXEC_FAILED": "error",
        "AUDIT_RETRY": "warn",
        "AUDIT_ERROR": "error",
        "ESCALATED_DATA_ANOMALY": "error",
        "CIRCUIT_BROKEN": "error",
        "UNKNOWN_NEEDS_CHECK": "warn",
        "CANCELLED": "warn",
    }
    cur_tone = alert_phases.get(phase, "done" if phase == "COMPLETED" else "running")

    stages_out: list[dict[str, Any]] = []
    for st in PIPELINE_STAGES:
        idx = st["index"]
        if phase == "COMPLETED":
            s_state = "done"
            if idx == 1 and not co_pi_done:
                s_state = "skipped"
        elif idx < cur_idx:
            if idx == 1 and not co_pi_done:
                s_state = "skipped"
            else:
                s_state = "done"
        elif idx == cur_idx:
            s_state = cur_tone
        else:
            s_state = "done" if (idx == 0 and has_spec) else "pending"
        stages_out.append({
            "id": st["id"],
            "index": idx,
            "label": st["label"],
            "short": st["short"],
            "state": s_state,
            "has_viz": has_viz if idx == 6 else False,
        })

    return {
        "phase": phase,
        "current_stage_index": cur_idx,
        "tone": cur_tone,
        "stages": stages_out,
    }
