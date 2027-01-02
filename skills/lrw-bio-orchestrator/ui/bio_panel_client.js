import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const PASSTHROUGH_SCHEMA = {
  "~standard": {
    version: 1,
    vendor: "lrw-bio",
    validate: (value) => ({ value }),
  },
};

const app = new App(
  { name: "LRW Bio Swarm Panel", version: "1.1.0" },
  {},
  { autoResize: true }
);

let state = {
  tab: "topology", // "topology" | "agents" | "brief" | "map"
  tasks: [],
  selected: null,
  pipeline: null,
  agentSystem: null,
  inspectedAgentKey: "architect",
  editScope: "global", // "global" | "task"
  liveFollow: true,
  busyBrief: false,
  busyConfirm: false,
  busyModelKey: "",
  notice: "",
  error: "",
  remainingSec: null,
  countdownBaseMs: 0,
  initialLoaded: false,
  userPickedAgent: false,
};

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatCountdown(sec) {
  if (sec === null || sec === undefined) return "";
  const s = Math.max(0, Math.floor(sec));
  const m = String(Math.floor(s / 60)).padStart(2, "0");
  const r = String(s % 60).padStart(2, "0");
  return `${m}:${r}`;
}

function getRemainingConfirmSec() {
  if (state.remainingSec === null) return null;
  const elapsed = Math.floor((Date.now() - state.countdownBaseMs) / 1000);
  return Math.max(0, state.remainingSec - elapsed);
}

function phaseMeta(phase) {
  const p = String(phase || "INIT").toUpperCase();
  if (p === "WAITING_CODE_CONFIRM") return { label: "待确认代码", tone: "warn" };
  if (p === "DEBATING" || p === "NEED_HUMAN") return { label: p, tone: "warn" };
  if (["RUNNING", "PROBING", "AUDITING", "CODE_WRITING", "CODE_REVIEWING", "PLANNING"].includes(p)) {
    return { label: p, tone: "info" };
  }
  if (["COMPLETED", "ARRAY_COMPLETED", "APPROVED", "SPEC_READY"].includes(p)) {
    return { label: p, tone: "ok" };
  }
  if (p === "INIT") return { label: "待启动", tone: "muted" };
  return { label: p, tone: "err" };
}

function formatInlineMd(line) {
  let out = esc(line);
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/`([^`]+)`/g, '<code class="ic">$1</code>');
  return out;
}

function renderMarkdownLite(mdText) {
  if (!mdText || !String(mdText).trim()) return "";
  const lines = String(mdText).replace(/\r\n/g, "\n").split("\n");
  const html = [];
  let inCode = false;
  let codeLang = "";
  let codeBuf = [];

  const flushCode = () => {
    if (!inCode) return;
    if (codeLang === "diff") {
      const dlines = codeBuf.map((ln) => {
        const e = esc(ln);
        if (ln.startsWith("+") && !ln.startsWith("+++")) return `<span class="d-add">${e}</span>`;
        if (ln.startsWith("-") && !ln.startsWith("---")) return `<span class="d-del">${e}</span>`;
        if (ln.startsWith("@@")) return `<span class="d-hunk">${e}</span>`;
        return e;
      });
      html.push(`<pre class="cb">${dlines.join("\n")}</pre>`);
    } else {
      html.push(`<pre class="cb">${esc(codeBuf.join("\n"))}</pre>`);
    }
    inCode = false;
    codeLang = "";
    codeBuf = [];
  };

  for (const raw of lines) {
    if (raw.trim().startsWith("```")) {
      if (inCode) flushCode();
      else {
        inCode = true;
        codeLang = raw.trim().slice(3).trim().toLowerCase();
        codeBuf = [];
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(raw);
      continue;
    }
    const t = raw.trim();
    if (!t) html.push('<div class="sp4"></div>');
    else if (t === "---") html.push('<hr class="sep" />');
    else if (t.startsWith("### ")) html.push(`<h4>${formatInlineMd(t.slice(4))}</h4>`);
    else if (t.startsWith("## ")) html.push(`<h3>${formatInlineMd(t.slice(3))}</h3>`);
    else if (t.startsWith("# ")) html.push(`<h2>${formatInlineMd(t.slice(2))}</h2>`);
    else if (t.startsWith("> ")) html.push(`<blockquote class="bq">${formatInlineMd(t.slice(2))}</blockquote>`);
    else if (t.startsWith("- ") || t.startsWith("* ")) {
      html.push(`<div class="li"><span class="dot">•</span><span>${formatInlineMd(t.slice(2))}</span></div>`);
    } else {
      html.push(`<p>${formatInlineMd(raw)}</p>`);
    }
  }
  flushCode();
  return html.join("\n");
}

function applySnapshot(snap, preserveScroll = false) {
  if (!snap || typeof snap !== "object") return;
  if (snap.error) {
    state.error = String(snap.error);
    render(preserveScroll);
    return;
  }
  state.initialLoaded = true;
  state.error = "";
  if (snap.notice) state.notice = String(snap.notice);
  if (Array.isArray(snap.tasks)) state.tasks = snap.tasks;
  state.selected = snap.selected || null;
  state.pipeline = snap.pipeline || null;
  state.agentSystem = snap.agent_system || null;

  if (state.selected && typeof state.selected.confirm_remaining_sec === "number") {
    state.remainingSec = state.selected.confirm_remaining_sec;
    state.countdownBaseMs = Date.now();
  } else {
    state.remainingSec = null;
  }

  // 未手动点选时，自动跟随当前正在工作的 Agent
  if (!state.userPickedAgent && state.agentSystem?.roster) {
    const working = state.agentSystem.roster.find((a) => a.status === "working");
    if (working) state.inspectedAgentKey = working.key;
  }
  if (!state.selected && state.editScope === "task") {
    state.editScope = "global";
  }
  render(preserveScroll);
}

async function callAppTool(name, args, preserveScroll = false) {
  state.error = "";
  const res = await app.callServerTool({ name, arguments: args || {} });
  if (res?.isError) {
    const msg = res?.structuredContent?.error || res?.content?.[0]?.text || "操作失败";
    throw new Error(msg);
  }
  if (res?.structuredContent) {
    applySnapshot(res.structuredContent, preserveScroll);
  }
  return res;
}

async function openFileInPane(uri, pathStr) {
  try {
    const res = await app.request(
      {
        method: "com.google.antigravity/toggle-aux-pane",
        params: { tabType: "fileView", uri },
      },
      PASSTHROUGH_SCHEMA
    );
    if (res && res.isError) {
      state.notice = `文件路径: ${pathStr}`;
      render(true);
    }
  } catch (_err) {
    state.notice = `文件路径: ${pathStr}`;
    render(true);
  }
}

function getAgentMap() {
  const map = {};
  for (const a of state.agentSystem?.roster || []) {
    map[a.key] = a;
  }
  return map;
}

function renderStageStepper() {
  const stages = state.pipeline?.stages || [];
  if (!stages.length) return "";
  const stageToAgent = {
    0: "architect",
    1: "co_pi",
    2: "engineer",
    3: "engineer",
    4: "code_reviewer",
    5: "briefer",
    6: "result_auditor",
  };
  const items = stages
    .map((st) => {
      const icon =
        st.state === "done"
          ? "✓"
          : st.state === "needs_you"
          ? "!"
          : st.state === "error"
          ? "✕"
          : st.state === "running"
          ? "●"
          : st.state === "skipped"
          ? "–"
          : String(st.index + 1);
      const targetAg = stageToAgent[st.index] || "architect";
      return `
        <button type="button" class="st-step st-${esc(st.state)}" data-pick-agent="${esc(targetAg)}" title="${esc(st.label)}（点击查看负责角色）">
          <span class="st-dot">${icon}</span>
          <span class="st-lbl">${esc(st.short.replace(/^\d+\./, ""))}</span>
        </button>
      `;
    })
    .join('<span class="st-conn"></span>');
  return `<div class="stepper" role="group" aria-label="任务阶段流水线">${items}</div>`;
}

function renderTopologySvg() {
  const amap = getAgentMap();
  const curStage = state.pipeline?.current_stage_index ?? 0;
  const phase = String(state.pipeline?.phase || "INIT").toUpperCase();
  const sel = state.selected;

  // SVG 坐标布局 (viewBox 0 0 540 430)，窄侧栏与全屏自适应无横向滚动
  const nodes = [
    { key: "architect", kind: "agent", x: 30, y: 16, w: 224, h: 74, icon: "🧭" },
    { key: "co_pi", kind: "agent", x: 286, y: 16, w: 224, h: 74, icon: "🛡️" },
    { key: "engineer", kind: "agent", x: 30, y: 126, w: 224, h: 74, icon: "⚙️" },
    {
      key: "__gate_confirm__",
      kind: "gate",
      x: 286,
      y: 126,
      w: 224,
      h: 74,
      cn_name: "10m 代码走查确认",
      title: "User / Architect Gate",
      badge: phase === "WAITING_CODE_CONFIRM" ? `倒计时 ${formatCountdown(getRemainingConfirmSec() ?? 600)}` : "用户优先 · 10m转代审",
      status: phase === "WAITING_CODE_CONFIRM" ? "needs_you" : curStage > 3 ? "done" : "idle",
    },
    { key: "code_reviewer", kind: "agent", x: 30, y: 236, w: 224, h: 74, icon: "🔬" },
    {
      key: "__runner__",
      kind: "gate",
      x: 286,
      y: 236,
      w: 224,
      h: 74,
      cn_name: "零 Token 执行与探针",
      title: sel ? `${sel.backend} · ${sel.workspace}` : "Local / Slurm · PBS",
      badge: sel && sel.handle_id !== "-" ? `句柄 ${sel.handle_id}` : "SHA256 锁 + 溯源账本",
      status: phase === "RUNNING" ? "working" : curStage > 5 || phase === "COMPLETED" ? "done" : "idle",
    },
    { key: "result_auditor", kind: "agent", x: 16, y: 344, w: 162, h: 74, icon: "📋" },
    { key: "visual_designer", kind: "agent", x: 189, y: 344, w: 162, h: 74, icon: "🎨" },
    { key: "briefer", kind: "agent", x: 362, y: 344, w: 162, h: 74, icon: "⚡" },
  ];

  const ePlanCopi = curStage === 1 || (phase === "DEBATING" && amap.co_pi?.runs > 0);
  const ePlanEng = curStage === 2;
  const eEngGate = curStage === 3;
  const eGateRev = curStage === 4;
  const eRevRun = curStage === 5;
  const eRunAud = curStage === 6;

  const edgeCls = (active, dashed = false) =>
    `edge ${dashed ? "edge-dash" : ""} ${active ? "edge-active" : ""}`.trim();

  const edgesSvg = `
    <!-- Architect <-> Co-PI 红队互审 -->
    <path d="M 254 44 L 286 44" class="${edgeCls(ePlanCopi)}" marker-end="url(#arr)" />
    <path d="M 286 64 L 254 64" class="${edgeCls(ePlanCopi, true)}" marker-end="url(#arr-muted)" />
    <text x="270" y="37" class="edge-lbl" text-anchor="middle">≤3轮互审</text>

    <!-- Architect -> Engineer (01_spec.md) -->
    <path d="M 142 90 L 142 126" class="${edgeCls(ePlanEng)}" marker-end="url(#arr)" />
    <text x="150" y="112" class="edge-lbl">01_spec</text>

    <!-- Engineer -> 10m Confirm Gate -->
    <path d="M 254 163 L 286 163" class="${edgeCls(eEngGate)}" marker-end="url(#arr)" />

    <!-- 10m Timeout Fallback Gate -> Architect -->
    <path d="M 480 126 C 480 104, 215 108, 215 90" class="${edgeCls(phase === "WAITING_CODE_CONFIRM", true)}" marker-end="url(#arr-warn)" />
    <text x="385" y="109" class="edge-lbl">10m无响应代审</text>

    <!-- 10m Gate -> Code Reviewer -->
    <path d="M 398 200 C 398 218, 142 216, 142 236" class="${edgeCls(eGateRev)}" marker-end="url(#arr)" />

    <!-- Code Reviewer --REJECTED--> Engineer -->
    <path d="M 62 236 L 62 200" class="edge edge-dash" marker-end="url(#arr-muted)" />
    <text x="68" y="221" class="edge-lbl">增量纠错</text>

    <!-- Code Reviewer -> Runner (SHA256 Locked) -->
    <path d="M 254 273 L 286 273" class="${edgeCls(eRevRun)}" marker-end="url(#arr)" />
    <text x="270" y="265" class="edge-lbl" text-anchor="middle">锁SHA</text>

    <!-- Runner -> Result Auditor -->
    <path d="M 350 310 C 350 328, 97 324, 97 344" class="${edgeCls(eRunAud)}" marker-end="url(#arr)" />

    <!-- Result Auditor -> Visual Designer -->
    <path d="M 178 381 L 189 381" class="${edgeCls(phase === "COMPLETED")}" marker-end="url(#arr)" />

    <!-- Runner -> Briefer (On-demand summary) -->
    <path d="M 443 310 L 443 344" class="${edgeCls(state.busyBrief, true)}" marker-end="url(#arr-muted)" />
    <text x="450" y="330" class="edge-lbl">按需总结</text>
  `;

  const nodesSvg = nodes
    .map((n) => {
      if (n.kind === "agent") {
        const a = amap[n.key] || {
          key: n.key,
          cn_name: n.key,
          title: n.key,
          badge: "-",
          status: "idle",
          override_scope: "default",
        };
        const isSelected = state.inspectedAgentKey === n.key;
        const isCustom = a.override_scope !== "default";
        const st = a.status || "idle";
        const compact = n.w < 180;
        const titleStr = compact ? a.cn_name : `${n.icon} ${a.cn_name}`;
        const subStr = a.title;
        return `
          <g class="g-node g-st-${esc(st)} ${isSelected ? "g-sel" : ""}" data-agent-node="${esc(n.key)}" tabindex="0" role="button" aria-label="${esc(a.cn_name)} (${esc(a.badge)})">
            <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="9" class="nd-box" />
            <circle cx="${n.x + n.w - 14}" cy="${n.y + 15}" r="4.5" class="nd-dot" />
            <text x="${n.x + 11}" y="${n.y + 21}" class="nd-title">${esc(titleStr)}</text>
            <text x="${n.x + 11}" y="${n.y + 37}" class="nd-sub">${esc(subStr)}</text>
            <rect x="${n.x + 10}" y="${n.y + 46}" width="${n.w - 20}" height="20" rx="5" class="nd-pill ${isCustom ? "nd-pill-custom" : ""}" />
            <text x="${n.x + 17}" y="${n.y + 60}" class="nd-badge">${esc(a.badge)}${isCustom ? " ★" : ""}</text>
          </g>
        `;
      }
      const gAction = n.key === "__gate_confirm__" ? 'data-jump-tab="brief"' : 'data-jump-tab="map"';
      return `
        <g class="g-node g-gate g-st-${esc(n.status)}" ${gAction} tabindex="0" role="button">
          <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="9" class="nd-box nd-box-gate" />
          <circle cx="${n.x + n.w - 14}" cy="${n.y + 15}" r="4.5" class="nd-dot" />
          <text x="${n.x + 11}" y="${n.y + 21}" class="nd-title">${esc(n.cn_name)}</text>
          <text x="${n.x + 11}" y="${n.y + 37}" class="nd-sub">${esc(n.title)}</text>
          <rect x="${n.x + 10}" y="${n.y + 46}" width="${n.w - 20}" height="20" rx="5" class="nd-pill" />
          <text x="${n.x + 17}" y="${n.y + 60}" class="nd-badge">${esc(n.badge)}</text>
        </g>
      `;
    })
    .join("\n");

  return `
    <div class="topo-wrap">
      <div class="topo-hint">
        <span>点击下方任意 Agent 节点可直接切换其模型底座与思考强度（★ 表示已自定义）</span>
      </div>
      <svg class="topo-svg" viewBox="0 0 540 430" preserveAspectRatio="xMidYMid meet" role="img" aria-label="多 Agent 协作拓扑图">
        <defs>
          <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-fill" />
          </marker>
          <marker id="arr-muted" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-muted" />
          </marker>
          <marker id="arr-warn" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-warn" />
          </marker>
        </defs>
        ${edgesSvg}
        ${nodesSvg}
      </svg>
    </div>
  `;
}

function renderAgentInspector(agent) {
  if (!agent) return "";
  const catalog = state.agentSystem?.catalog || [];
  const allTiers = state.agentSystem?.tiers || [];
  const curCat = catalog.find((c) => c.id === agent.model) || catalog[0];
  const supportedTiers = curCat ? curCat.tiers : ["low", "medium", "high", "xhigh"];
  const isBusy = state.busyModelKey === agent.key;

  const modelButtons = catalog
    .map((m) => {
      const on = m.id === agent.model ? "seg-on" : "";
      return `
        <button type="button" class="seg-btn ${on}" data-set-model="${esc(m.id)}" data-agent="${esc(agent.key)}" ${isBusy ? "disabled" : ""} title="${esc(m.desc)}">
          ${esc(m.short)}
        </button>
      `;
    })
    .join("");

  const tierButtons = allTiers
    .map((t) => {
      const allowed = supportedTiers.includes(t.id);
      const on = t.id === agent.thinking ? "seg-on" : "";
      return `
        <button type="button" class="seg-btn ${on}" data-set-tier="${esc(t.id)}" data-agent="${esc(agent.key)}" ${!allowed || isBusy ? "disabled" : ""} title="${allowed ? `思考强度: ${t.label}` : `${curCat?.label || agent.model} 不支持 ${t.label} 档位`}">
          ${esc(t.label)}
        </button>
      `;
    })
    .join("");

  const scopeLabel =
    agent.override_scope === "task"
      ? "当前任务覆盖"
      : agent.override_scope === "global"
      ? "全局自定义"
      : "插件推荐默认";

  const runStats = [];
  if (agent.runs > 0) runStats.push(`已调用 ${agent.runs} 次`);
  if (typeof agent.elapsed_sec === "number") runStats.push(`最近耗时 ${agent.elapsed_sec}s`);

  return `
    <section class="card inspector-card">
      <div class="ins-head">
        <div>
          <div class="ins-title-row">
            <span class="ins-cn">${esc(agent.cn_name)}</span>
            <code class="ic">${esc(agent.title)}</code>
            <span class="scope-tag scope-${esc(agent.override_scope)}">${esc(scopeLabel)}</span>
          </div>
          <div class="muted-xs">CLI 模型 ID: <code>${esc(agent.resolved_cli_model)}</code>${runStats.length ? ` · ${esc(runStats.join(" · "))}` : ""}</div>
        </div>
        ${
          agent.override_scope !== "default"
            ? `<button type="button" class="btn-xs" id="btn-reset-agent" data-agent="${esc(agent.key)}" ${isBusy ? "disabled" : ""}>恢复默认 (${esc(agent.default_model)}·${esc(agent.default_thinking)})</button>`
            : ""
        }
      </div>

      <p class="ins-duty">${esc(agent.duty)}</p>
      ${agent.auto_escalate_note ? `<div class="muted-xs ins-note">💡 ${esc(agent.auto_escalate_note)}</div>` : ""}

      <div class="picker-grid">
        <div class="picker-row">
          <span class="picker-lbl">生效范围</span>
          <div class="seg-group">
            <button type="button" class="seg-btn ${state.editScope === "global" ? "seg-on" : ""}" data-set-scope="global">全局默认</button>
            <button type="button" class="seg-btn ${state.editScope === "task" ? "seg-on" : ""}" data-set-scope="task" ${!state.selected ? "disabled title='请先选择或启动一个任务'" : ""}>仅当前任务</button>
          </div>
        </div>
        <div class="picker-row">
          <span class="picker-lbl">选择模型</span>
          <div class="seg-group">${modelButtons}</div>
        </div>
        <div class="picker-row">
          <span class="picker-lbl">思考强度</span>
          <div class="seg-group">${tierButtons}</div>
        </div>
      </div>
    </section>
  `;
}

function renderConfirmActionCard(compact = false) {
  const sel = state.selected;
  if (!sel || (!sel.waiting_confirm && compact)) return "";
  if (!sel.waiting_confirm && !sel.walkthrough_text) return "";
  const curRemain = getRemainingConfirmSec();

  return `
    <section class="card ${sel.waiting_confirm ? "card-warn" : ""}">
      <div class="ins-head">
        <div>
          <span class="ins-cn">${sel.waiting_confirm ? "⏳ 等待你确认工程师代码方案" : "🛠️ 工程师代码代表性方案走查"}</span>
          ${
            sel.waiting_confirm && curRemain !== null
              ? `<span class="timer-pill" data-live-timer="1">${formatCountdown(curRemain)} 后转架构师代审</span>`
              : ""
          }
        </div>
        <span class="muted-xs">已锁脚本: ${sel.confirmed_count || 0} 个</span>
      </div>
      ${
        sel.waiting_confirm
          ? `
        <div class="confirm-actions">
          <div class="row-gap">
            <button type="button" id="btn-approve" class="btn btn-ok" ${state.busyConfirm ? "disabled" : ""}>
              ${state.busyConfirm ? "提交中..." : "✅ 确认方案并执行"}
            </button>
            <button type="button" id="btn-arch-auto" class="btn" ${state.busyConfirm ? "disabled" : ""} title="无需等满 10 分钟，立即交由总架构师审核确认">
              🤖 交架构师代审
            </button>
            ${
              compact
                ? `<button type="button" class="btn" data-jump-tab="brief">查看完整走查</button>`
                : ""
            }
          </div>
          <div class="row-gap">
            <input id="inp-revise" class="inp" type="text" placeholder="如需调整，输入修改意见（未变动的已锁 SHA 脚本不会重展示）..." />
            <button type="button" id="btn-revise" class="btn btn-warn" ${state.busyConfirm ? "disabled" : ""}>✏️ 打回修改</button>
          </div>
        </div>
      `
          : ""
      }
      ${
        !compact
          ? `<div class="md-box">${renderMarkdownLite(sel.walkthrough_text || "(尚无 01b_code_walkthrough.md)")}</div>`
          : ""
      }
    </section>
  `;
}

function renderAgentsRosterTab() {
  const roster = state.agentSystem?.roster || [];
  const warnings = state.agentSystem?.warnings || [];
  const anyCustom = roster.some((a) => a.override_scope !== "default");

  const warnHtml = warnings
    .map((w) => `<div class="banner banner-warn">💡 ${esc(w)}</div>`)
    .join("");

  const cards = roster
    .map((a) => {
      const isSel = state.inspectedAgentKey === a.key;
      return `
        <div class="member-row ${isSel ? "member-sel" : ""}" data-pick-agent-stay="${esc(a.key)}">
          <div class="member-left">
            <span class="m-dot m-st-${esc(a.status)}"></span>
            <div>
              <div class="m-name">${esc(a.cn_name)} <code class="ic">${esc(a.title)}</code></div>
              <div class="muted-xs">${esc(a.duty)}</div>
            </div>
          </div>
          <div class="member-right">
            <span class="m-badge ${a.override_scope !== "default" ? "m-badge-custom" : ""}">${esc(a.badge)}${a.override_scope !== "default" ? " ★" : ""}</span>
          </div>
        </div>
      `;
    })
    .join("");

  const activeAgent = roster.find((a) => a.key === state.inspectedAgentKey) || roster[0];

  return `
    ${warnHtml}
    <div class="roster-head">
      <span class="muted-xs">点击任意角色在下方切换模型与思考强度（守护进程热读取，无需重启任务）</span>
      ${
        anyCustom
          ? `<button type="button" id="btn-reset-all-agents" class="btn-xs">全部恢复推荐异构排班</button>`
          : ""
      }
    </div>
    <div class="members-list">${cards}</div>
    ${renderAgentInspector(activeAgent)}
  `;
}

function renderBriefAndCodeTab() {
  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">当前尚未选中任务目录。可在顶部点「+ 目录」添加已有项目，或等待任务启动后自动出现。</p></div>`;
  }
  const briefAgent = (state.agentSystem?.roster || []).find((a) => a.key === "briefer");
  const briefBadge = briefAgent ? briefAgent.badge : "Helium · Low";
  const briefBody = sel.brief_text
    ? renderMarkdownLite(sel.brief_text)
    : sel.readme_excerpt
    ? renderMarkdownLite(sel.readme_excerpt)
    : `<p class="muted">点击右上「✨ 生成结果总结」，由独立轻量 <code>${esc(briefBadge)}</code> (~3k tokens) 读取项目地图、表头抽样与日志输出实质分析结果总结，不消耗主对话上下文。</p>`;

  return `
    ${renderConfirmActionCard(false)}
    <section class="card">
      <div class="ins-head">
        <div>
          <span class="ins-cn">🧠 Agent 实质结果总结</span>
          <button type="button" class="pill-link" data-jump-agent="briefer" title="点击修改总结员的模型与思考强度">${esc(briefBadge)}</button>
        </div>
        ${sel.brief_updated_at ? `<span class="muted-xs">${esc(sel.brief_updated_at)}</span>` : ""}
      </div>
      <div class="row-gap">
        <input id="inp-brief-q" class="inp" type="text" placeholder="可选：想重点了解哪个指标、基因或科学结论？" />
        <button type="button" id="btn-brief" class="btn btn-primary" ${state.busyBrief ? "disabled" : ""}>
          ${state.busyBrief ? "⏳ 总结中..." : "✨ 生成结果总结"}
        </button>
      </div>
      <div class="md-box">${briefBody}</div>
    </section>
  `;
}

function renderMapAndFilesTab() {
  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">尚无任务目录；在顶部「+ 目录」填入项目文件夹即可浏览 <code>PROJECT_MAP.md</code> 与各阶段归档文件。</p></div>`;
  }
  const filesPills = (sel.files || [])
    .map(
      (f) =>
        `<button type="button" class="file-pill" data-uri="${esc(f.uri)}" data-path="${esc(f.path)}" title="${esc(f.path)}">📄 ${esc(f.label)}</button>`
    )
    .join("");

  return `
    <section class="card">
      <div class="ins-head">
        <span class="ins-cn">📂 阶段文档一键打开</span>
        <span class="muted-xs">${esc(sel.backend)} · ${esc(sel.workspace)}</span>
      </div>
      <div class="files-wrap">${filesPills || '<span class="muted-xs">暂无已落盘文档</span>'}</div>
    </section>
    <section class="card">
      <div class="ins-head">
        <span class="ins-cn">🗺️ 项目一页全局地图 (PROJECT_MAP.md)</span>
      </div>
      <div class="md-box">${
        sel.project_map_text
          ? renderMarkdownLite(sel.project_map_text)
          : '<p class="muted">首阶段立项后将自动生成项目根目录 1 页 <code>PROJECT_MAP.md</code>。</p>'
      }</div>
    </section>
  `;
}

function render(preserveScroll = false) {
  const root = document.getElementById("app");
  if (!root) return;
  const prevWinY = preserveScroll ? window.scrollY : 0;

  const sel = state.selected;
  const pmeta = phaseMeta(sel?.phase || state.pipeline?.phase);
  const roster = state.agentSystem?.roster || [];
  const activeAgent = roster.find((a) => a.key === state.inspectedAgentKey) || roster[0];
  const warnings = state.agentSystem?.warnings || [];
  const customCount = roster.filter((a) => a.override_scope !== "default").length;

  const taskOpts = state.tasks
    .map((t) => {
      const selectedAttr = sel && t.task_dir === sel.task_dir ? "selected" : "";
      const icon = t.waiting_confirm ? "⏳ " : t.phase === "COMPLETED" ? "✅ " : t.phase === "RUNNING" ? "🏃 " : "";
      return `<option value="${esc(t.task_dir)}" ${selectedAttr}>${icon}[${esc(t.project)}] ${esc(t.name)} · ${esc(t.phase)}</option>`;
    })
    .join("");

  let tabContent = "";
  if (state.tab === "topology") {
    tabContent = `
      ${renderStageStepper()}
      ${warnings.map((w) => `<div class="banner banner-warn">💡 ${esc(w)}</div>`).join("")}
      ${renderConfirmActionCard(true)}
      ${renderTopologySvg()}
      ${renderAgentInspector(activeAgent)}
    `;
  } else if (state.tab === "agents") {
    tabContent = renderAgentsRosterTab();
  } else if (state.tab === "brief") {
    tabContent = renderBriefAndCodeTab();
  } else {
    tabContent = renderMapAndFilesTab();
  }

  root.innerHTML = `
    <header class="hdr">
      <div class="hdr-top">
        <select id="sel-task" class="sel" ${state.tasks.length === 0 ? "disabled" : ""}>
          ${taskOpts || "<option>全局架构预设（暂无活动任务）</option>"}
        </select>
        <span class="tone-pill tone-${esc(pmeta.tone)}">${esc(pmeta.label)}</span>
        <button type="button" id="btn-live" class="live-btn ${state.liveFollow ? "live-on" : ""}" title="自动同步任务阶段与活跃 Agent（0 Token）">
          <span class="live-dot"></span>Live
        </button>
        <button type="button" id="btn-toggle-add" class="btn-icon" title="添加已有项目或任务目录">+</button>
      </div>
      <div id="add-root-bar" class="row-gap hidden">
        <input id="inp-add-root" class="inp" type="text" placeholder="粘贴项目根目录或任务目录路径..." />
        <button type="button" id="btn-add-root" class="btn btn-primary">添加</button>
      </div>
      ${state.notice ? `<div class="banner banner-ok">${esc(state.notice)}</div>` : ""}
      ${state.error ? `<div class="banner banner-err">${esc(state.error)}</div>` : ""}
      <nav class="tabs" role="tablist">
        <button type="button" class="tab ${state.tab === "topology" ? "tab-on" : ""}" data-tab="topology">架构与阶段</button>
        <button type="button" class="tab ${state.tab === "agents" ? "tab-on" : ""}" data-tab="agents">
          角色与模型<span class="tab-cnt">${roster.length || 7}${customCount ? `·★${customCount}` : ""}</span>
        </button>
        <button type="button" class="tab ${state.tab === "brief" ? "tab-on" : ""}" data-tab="brief">
          总结与走查${sel?.waiting_confirm ? '<span class="attn-dot"></span>' : ""}
        </button>
        <button type="button" class="tab ${state.tab === "map" ? "tab-on" : ""}" data-tab="map">全局地图</button>
      </nav>
    </header>
    <main class="main">
      ${tabContent}
    </main>
  `;

  bindEvents();
  if (preserveScroll) window.scrollTo(0, prevWinY);
}

async function updateAgentModelConfig(agentKey, newModel, newTier, reset = false) {
  state.busyModelKey = agentKey;
  state.notice = "";
  render(true);
  try {
    await callAppTool(
      "panel_set_agent_model",
      {
        agent_key: agentKey,
        model: newModel,
        thinking: newTier,
        scope: state.editScope,
        reset,
        task_dir: state.selected?.task_dir || "",
      },
      true
    );
  } catch (e) {
    state.error = e.message;
  } finally {
    state.busyModelKey = "";
    render(true);
  }
}

function bindEvents() {
  document.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.onclick = () => {
      state.tab = btn.getAttribute("data-tab");
      state.notice = "";
      render(false);
    };
  });

  document.querySelectorAll("[data-jump-tab]").forEach((el) => {
    el.onclick = () => {
      state.tab = el.getAttribute("data-jump-tab");
      render(false);
    };
  });

  document.querySelectorAll("[data-jump-agent]").forEach((el) => {
    el.onclick = () => {
      state.userPickedAgent = true;
      state.inspectedAgentKey = el.getAttribute("data-jump-agent");
      state.tab = "topology";
      render(false);
    };
  });

  document.querySelectorAll("[data-agent-node], [data-pick-agent]").forEach((el) => {
    const pick = () => {
      const k = el.getAttribute("data-agent-node") || el.getAttribute("data-pick-agent");
      if (!k) return;
      state.userPickedAgent = true;
      state.inspectedAgentKey = k;
      render(true);
    };
    el.onclick = pick;
    el.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        pick();
      }
    };
  });

  document.querySelectorAll("[data-pick-agent-stay]").forEach((el) => {
    el.onclick = () => {
      state.userPickedAgent = true;
      state.inspectedAgentKey = el.getAttribute("data-pick-agent-stay");
      render(true);
    };
  });

  document.querySelectorAll("[data-set-scope]").forEach((btn) => {
    btn.onclick = () => {
      state.editScope = btn.getAttribute("data-set-scope");
      render(true);
    };
  });

  document.querySelectorAll("[data-set-model]").forEach((btn) => {
    btn.onclick = () => {
      const agKey = btn.getAttribute("data-agent");
      const newModel = btn.getAttribute("data-set-model");
      const curAg = getAgentMap()[agKey];
      updateAgentModelConfig(agKey, newModel, curAg?.thinking || "high", false);
    };
  });

  document.querySelectorAll("[data-set-tier]").forEach((btn) => {
    btn.onclick = () => {
      const agKey = btn.getAttribute("data-agent");
      const newTier = btn.getAttribute("data-set-tier");
      const curAg = getAgentMap()[agKey];
      updateAgentModelConfig(agKey, curAg?.model || "neon", newTier, false);
    };
  });

  const btnResetOne = document.getElementById("btn-reset-agent");
  if (btnResetOne) {
    btnResetOne.onclick = () => {
      const agKey = btnResetOne.getAttribute("data-agent");
      updateAgentModelConfig(agKey, "", "", true);
    };
  }

  const btnResetAll = document.getElementById("btn-reset-all-agents");
  if (btnResetAll) {
    btnResetAll.onclick = () => updateAgentModelConfig("all", "", "", true);
  }

  const selEl = document.getElementById("sel-task");
  if (selEl) {
    selEl.onchange = async () => {
      state.notice = "";
      state.userPickedAgent = false;
      try {
        await callAppTool("panel_get_task", { task_dir: selEl.value });
      } catch (e) {
        state.error = e.message;
        render(true);
      }
    };
  }

  const btnLive = document.getElementById("btn-live");
  if (btnLive) {
    btnLive.onclick = async () => {
      state.liveFollow = !state.liveFollow;
      render(true);
      if (state.liveFollow) {
        try {
          const td = state.selected?.task_dir;
          await callAppTool(td ? "panel_get_task" : "panel_list_tasks", td ? { task_dir: td } : {}, true);
        } catch (_e) {}
      }
    };
  }

  const btnToggleAdd = document.getElementById("btn-toggle-add");
  const addBar = document.getElementById("add-root-bar");
  if (btnToggleAdd && addBar) {
    btnToggleAdd.onclick = () => addBar.classList.toggle("hidden");
  }

  const btnAddRoot = document.getElementById("btn-add-root");
  const inpAddRoot = document.getElementById("inp-add-root");
  if (btnAddRoot && inpAddRoot) {
    btnAddRoot.onclick = async () => {
      const val = inpAddRoot.value.trim();
      if (!val) return;
      try {
        await callAppTool("panel_add_root", { path: val });
      } catch (e) {
        state.error = e.message;
        render(true);
      }
    };
  }

  document.querySelectorAll(".file-pill").forEach((btn) => {
    btn.onclick = () => openFileInPane(btn.getAttribute("data-uri"), btn.getAttribute("data-path"));
  });

  const btnApprove = document.getElementById("btn-approve");
  if (btnApprove && state.selected) {
    btnApprove.onclick = async () => {
      state.busyConfirm = true;
      render(true);
      try {
        await callAppTool("panel_confirm_code", { task_dir: state.selected.task_dir, action: "approve" }, true);
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyConfirm = false;
        render(true);
      }
    };
  }

  const btnArch = document.getElementById("btn-arch-auto");
  if (btnArch && state.selected) {
    btnArch.onclick = async () => {
      state.busyConfirm = true;
      render(true);
      try {
        await callAppTool("panel_confirm_code", { task_dir: state.selected.task_dir, action: "architect_auto" }, true);
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyConfirm = false;
        render(true);
      }
    };
  }

  const btnRevise = document.getElementById("btn-revise");
  if (btnRevise && state.selected) {
    btnRevise.onclick = async () => {
      const inp = document.getElementById("inp-revise");
      const msg = inp ? inp.value.trim() : "";
      if (!msg) {
        state.error = "请先在输入框填写对代码方案的具体修改要求。";
        render(true);
        return;
      }
      state.busyConfirm = true;
      render(true);
      try {
        await callAppTool(
          "panel_confirm_code",
          { task_dir: state.selected.task_dir, action: "revise", message: msg },
          true
        );
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyConfirm = false;
        render(true);
      }
    };
  }

  const btnBrief = document.getElementById("btn-brief");
  if (btnBrief && state.selected) {
    btnBrief.onclick = async () => {
      const qEl = document.getElementById("inp-brief-q");
      const q = qEl ? qEl.value.trim() : "";
      state.busyBrief = true;
      state.notice = "";
      render(true);
      try {
        await callAppTool("panel_run_brief", { task_dir: state.selected.task_dir, question: q }, true);
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyBrief = false;
        render(true);
      }
    };
  }
}

// 1s live countdown updater (no DOM rebuild, preserves input typing)
setInterval(() => {
  const cur = getRemainingConfirmSec();
  if (cur === null) return;
  document.querySelectorAll("[data-live-timer]").forEach((el) => {
    el.textContent = cur > 0 ? `${formatCountdown(cur)} 后转架构师代审` : "已满 10m，正转总架构师代审...";
  });
}, 1000);

// 4s zero-token quiet Live sync (skips while user is typing in an input)
setInterval(async () => {
  if (!state.liveFollow || !state.initialLoaded || state.busyBrief || state.busyConfirm || state.busyModelKey) return;
  const activeTag = document.activeElement?.tagName;
  if (activeTag === "INPUT" || activeTag === "TEXTAREA" || activeTag === "SELECT") return;
  if (!app.getHostCapabilities()?.serverTools) return;
  try {
    const td = state.selected?.task_dir;
    const res = await app.callServerTool({
      name: td ? "panel_get_task" : "panel_list_tasks",
      arguments: td ? { task_dir: td } : {},
    });
    if (res?.structuredContent && !res.isError) {
      applySnapshot(res.structuredContent, true);
    }
  } catch (_e) {}
}, 4000);

app.addEventListener("toolinput", () => render(true));
app.addEventListener("toolresult", (result) => {
  if (result?.structuredContent) applySnapshot(result.structuredContent, false);
});
app.addEventListener("hostcontextchanged", (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
});

(async () => {
  render(false);
  try {
    await app.connect();
    const ctx = app.getHostContext();
    if (ctx?.theme) applyDocumentTheme(ctx.theme);
    if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    setTimeout(async () => {
      if (!state.initialLoaded && app.getHostCapabilities()?.serverTools) {
        try {
          await callAppTool("panel_list_tasks", {});
        } catch (_e) {}
      }
    }, 300);
  } catch (err) {
    state.error = `连接宿主失败: ${err?.message || err}`;
    render(false);
  }
})();
