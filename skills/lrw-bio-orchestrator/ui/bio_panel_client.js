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
  { name: "LRW Bio Session Panel", version: "1.2.0" },
  {},
  { autoResize: true }
);

let state = {
  tab: "arch", // "arch" | "map" | "code" | "status" | "result"
  conversationId: "",
  overview: null,
  serverActivity: null,
  tasks: [],
  selected: null,
  expandedTaskDir: "",
  showFullProjectMap: false,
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

function phaseStickerMeta(phase, isServerRunning = false) {
  const p = String(phase || "INIT").toUpperCase();
  if (isServerRunning || p === "RUNNING" || p === "PROBING") {
    return { label: "服务器运行中", tone: "run", kind: "server" };
  }
  if (p === "WAITING_CODE_CONFIRM") {
    return { label: "待确认代码", tone: "warn", kind: "clock" };
  }
  if (p === "COMPLETED" || p === "ARRAY_COMPLETED") {
    return { label: "已完成归档", tone: "ok", kind: "seal" };
  }
  if (p === "PLANNING" || p === "DEBATING" || p === "CO_PI_REVIEW" || p === "NEED_HUMAN") {
    return { label: p === "CO_PI_REVIEW" ? "Co-PI 互审中" : "立项讨论中", tone: "info", kind: "chat" };
  }
  if (p === "CODE_WRITING" || p === "CODE_REVIEWING" || p === "APPROVED" || p === "SPEC_READY") {
    const mapLbl = {
      SPEC_READY: "蓝图已定稿",
      CODE_WRITING: "编写与冒烟",
      CODE_REVIEWING: "异构审码中",
      APPROVED: "已锁 SHA 待跑",
    };
    return { label: mapLbl[p] || p, tone: "info", kind: "code" };
  }
  if (p === "AUDITING") {
    return { label: "结果终审中", tone: "info", kind: "seal" };
  }
  if (p === "INIT") {
    return { label: "待启动", tone: "muted", kind: "dot" };
  }
  return { label: p, tone: "err", kind: "alert" };
}

/* 精致矢量小贴纸图标（无原生丑 Emoji，跨 Windows/Linux 像素级一致） */
function miniStickerSvg(kind, size = 15) {
  const common = `width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" class="mini-stk-svg"`;
  if (kind === "arch") {
    return `<svg ${common}><rect x="2.5" y="3" width="7.5" height="7.5" rx="2.2" fill="#5C7CFA"/><rect x="14" y="3" width="7.5" height="7.5" rx="2.2" fill="#FF6B6B"/><rect x="8.2" y="13.5" width="7.5" height="7.5" rx="2.2" fill="#20C997"/><path d="M10 6.8h4M7.2 10.5l3.2 3M16.8 10.5l-3.2 3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>`;
  }
  if (kind === "map") {
    return `<svg ${common}><path d="M3.5 6.2L9 4l6 2.2L20.5 4v13.8L15 20l-6-2.2L3.5 20V6.2z" fill="#E7F5FF" stroke="#339AF0" stroke-width="1.8" stroke-linejoin="round"/><path d="M9 4v13.8M15 6.2V20" stroke="#339AF0" stroke-width="1.5"/></svg>`;
  }
  if (kind === "code") {
    return `<svg ${common}><rect x="2.5" y="3.5" width="19" height="17" rx="3.5" fill="#E6FCF5" stroke="#0CA678" stroke-width="1.8"/><path d="M8.5 9.5L5.8 12l2.7 2.5M15.5 9.5l2.7 2.5-2.7 2.5M13.2 8.5l-2.4 7" stroke="#0CA678" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (kind === "status" || kind === "server") {
    return `<svg ${common}><rect x="3" y="4" width="18" height="6.8" rx="2.2" fill="#D3F9D8" stroke="#2B8A3E" stroke-width="1.7"/><rect x="3" y="13.2" width="18" height="6.8" rx="2.2" fill="#E3FAFC" stroke="#0B7285" stroke-width="1.7"/><circle cx="7" cy="7.4" r="1.3" fill="#2B8A3E"/><circle cx="7" cy="16.6" r="1.3" fill="#0B7285"/><path d="M12 7.4h5.5M12 16.6h5.5" stroke="#495057" stroke-width="1.6" stroke-linecap="round"/></svg>`;
  }
  if (kind === "result" || kind === "seal") {
    return `<svg ${common}><circle cx="12" cy="10.5" r="6.8" fill="#FFF3BF" stroke="#F08C00" stroke-width="1.8"/><path d="M9.2 10.6l2 2.1 3.8-4" stroke="#E67700" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/><path d="M9 16.5L7.8 21l4.2-2 4.2 2-1.2-4.5" fill="#FFD43B" stroke="#F08C00" stroke-width="1.4" stroke-linejoin="round"/></svg>`;
  }
  if (kind === "html") {
    return `<svg ${common}><rect x="3" y="3" width="18" height="18" rx="3.5" fill="#FFF0F6" stroke="#D6336C" stroke-width="1.8"/><path d="M3 8.2h18" stroke="#D6336C" stroke-width="1.5"/><circle cx="6.2" cy="5.6" r="1" fill="#D6336C"/><circle cx="9.2" cy="5.6" r="1" fill="#F08C00"/><rect x="6.5" y="11" width="11" height="6.5" rx="1.4" fill="#F783AC" opacity="0.35"/></svg>`;
  }
  if (kind === "clock") {
    return `<svg ${common}><circle cx="12" cy="12" r="8.5" fill="#FFF9DB" stroke="#F08C00" stroke-width="1.8"/><path d="M12 7.5v4.8l3.2 1.9" stroke="#E67700" stroke-width="2" stroke-linecap="round"/></svg>`;
  }
  if (kind === "check") {
    return `<svg ${common}><circle cx="12" cy="12" r="8.8" fill="#D3F9D8" stroke="#2B8A3E" stroke-width="1.8"/><path d="M8.3 12.2l2.5 2.6 5-5.2" stroke="#2B8A3E" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (kind === "alert") {
    return `<svg ${common}><path d="M12 3.5L21 19.5H3L12 3.5z" fill="#FFE3E3" stroke="#E03131" stroke-width="1.8" stroke-linejoin="round"/><path d="M12 9.5v4.5M12 16.8h.01" stroke="#E03131" stroke-width="2.1" stroke-linecap="round"/></svg>`;
  }
  return `<svg ${common}><circle cx="12" cy="12" r="6" fill="#DEE2E6"/></svg>`;
}

/* 架构画布内嵌 8 枚多色模切贴画（Die-Cut Vinyl Stickers，纯矢量零外部请求） */
function renderRoleStickerArtwork(roleKey, x, y, isRunning = false) {
  const tx = `translate(${x}, ${y})`;
  switch (roleKey) {
    case "architect":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="20" fill="url(#grad-arch)" stroke="#ffffff" stroke-width="2.6" filter="url(#stk-mini)" />
          <path d="M15 15c5 0 11 16 16 16M31 15c-5 0-11 16-16 16" stroke="#DBE4FF" stroke-width="2.2" stroke-linecap="round"/>
          <path d="M23 10l6.5 19-6.5-3.8-6.5 3.8L23 10z" fill="#FFD43B" stroke="#1C3FAA" stroke-width="1.3" stroke-linejoin="round"/>
          <circle cx="23" cy="13.5" r="2.1" fill="#ffffff"/>
        </g>`;
    case "co_pi":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="20" fill="url(#grad-copi)" stroke="#ffffff" stroke-width="2.6" filter="url(#stk-mini)" />
          <path d="M23 10.5l10 3.8v6.5c0 6.2-4.2 10.8-10 13.2-5.8-2.4-10-7-10-13.2v-6.5l10-3.8z" fill="#FFF5F5" stroke="#C92A2A" stroke-width="1.4" stroke-linejoin="round"/>
          <path d="M18.6 21.8l3.1 3.1 6-6.2" stroke="#E03131" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
        </g>`;
    case "engineer":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="20" fill="url(#grad-eng)" stroke="#ffffff" stroke-width="2.6" filter="url(#stk-mini)" />
          <rect x="11.5" y="13" width="23" height="18" rx="3.8" fill="#083344" stroke="#E6FCF5" stroke-width="1.5"/>
          <path d="M16 19.2l3.4 2.8-3.4 2.8M22 25h5.5" stroke="#63E6BE" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/>
        </g>`;
    case "code_reviewer":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="20" fill="url(#grad-rev)" stroke="#ffffff" stroke-width="2.6" filter="url(#stk-mini)" />
          <circle cx="21" cy="20.5" r="7.5" fill="#F3F0FF" stroke="#5F3DC4" stroke-width="1.8"/>
          <path d="M26.5 26l5.5 5.5" stroke="#FFD43B" stroke-width="3" stroke-linecap="round"/>
          <path d="M18.2 20.6l2.1 2.1 4-4.2" stroke="#6741D9" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/>
        </g>`;
    case "server":
      return `
        <g transform="${tx}">
          <rect x="2" y="3" width="44" height="42" rx="13" fill="${isRunning ? "url(#grad-srv-on)" : "url(#grad-srv-idle)"}" stroke="#ffffff" stroke-width="2.8" filter="url(#stk-mini)" />
          <rect x="8.5" y="10" width="31" height="11" rx="3.2" fill="#0F172A" stroke="#E2E8F0" stroke-width="1.2"/>
          <rect x="8.5" y="25" width="31" height="11" rx="3.2" fill="#0F172A" stroke="#E2E8F0" stroke-width="1.2"/>
          <circle cx="13.5" cy="15.5" r="2.1" fill="${isRunning ? "#51CF66" : "#94A3B8"}" class="${isRunning ? "srv-led-1" : ""}"/>
          <circle cx="19.2" cy="15.5" r="1.8" fill="${isRunning ? "#FCC419" : "#64748B"}" class="${isRunning ? "srv-led-2" : ""}"/>
          <circle cx="13.5" cy="30.5" r="2.1" fill="${isRunning ? "#22B8CF" : "#94A3B8"}" class="${isRunning ? "srv-led-2" : ""}"/>
          <circle cx="19.2" cy="30.5" r="1.8" fill="${isRunning ? "#51CF66" : "#64748B"}" class="${isRunning ? "srv-led-1" : ""}"/>
          <path d="M25 15.5h9.5M25 30.5h9.5" stroke="#94A3B8" stroke-width="1.8" stroke-linecap="round"/>
        </g>`;
    case "briefer":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="19" fill="url(#grad-brf)" stroke="#ffffff" stroke-width="2.5" filter="url(#stk-mini)" />
          <path d="M24.8 11L15.5 24h6.8l-1.3 8.8L30.5 20h-6.8l1.1-9z" fill="#FFE066" stroke="#0B7285" stroke-width="1.3" stroke-linejoin="round"/>
        </g>`;
    case "result_auditor":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="19" fill="url(#grad-aud)" stroke="#ffffff" stroke-width="2.5" filter="url(#stk-mini)" />
          <rect x="13.5" y="11.5" width="19" height="23" rx="3" fill="#FFF9DB" stroke="#D9480F" stroke-width="1.4"/>
          <path d="M17.5 17h11M17.5 21.5h7" stroke="#E67700" stroke-width="1.8" stroke-linecap="round"/>
          <circle cx="27.5" cy="27.5" r="5" fill="#40C057" stroke="#ffffff" stroke-width="1.5"/>
          <path d="M25.3 27.5l1.6 1.6 3-3.1" stroke="#ffffff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
        </g>`;
    case "visual_designer":
      return `
        <g transform="${tx}">
          <circle cx="23" cy="23" r="19" fill="url(#grad-viz)" stroke="#ffffff" stroke-width="2.5" filter="url(#stk-mini)" />
          <path d="M23 11.5c-6.5 0-11.5 4.7-11.5 10.6 0 5.8 4.8 10.4 10.6 10.4 1.9 0 3.2-1.3 3.2-2.9 0-.8-.3-1.5-.7-2.1-.4-.6-.2-1.4.6-1.4h2.1c4 0 7.2-3 7.2-6.9 0-4.3-5.1-7.7-11.5-7.7z" fill="#FFF0F6" stroke="#A61E4D" stroke-width="1.3"/>
          <circle cx="17.5" cy="18.5" r="2" fill="#339AF0"/>
          <circle cx="23" cy="16.2" r="2" fill="#F08C00"/>
          <circle cx="28.2" cy="19" r="2" fill="#20C997"/>
          <circle cx="18" cy="24.5" r="2" fill="#E03131"/>
        </g>`;
    default:
      return "";
  }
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

async function persistSessionBinding(cid) {
  if (!cid) return;
  try {
    if (typeof app.setViewState === "function") {
      await app.setViewState({ conversation_id: cid });
    }
  } catch (_e) {}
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

  if (snap.conversation_id && !state.conversationId) {
    state.conversationId = String(snap.conversation_id);
    persistSessionBinding(state.conversationId);
  }

  state.overview = snap.overview || null;
  state.serverActivity = snap.server_activity || null;
  if (Array.isArray(snap.tasks)) state.tasks = snap.tasks;
  state.selected = snap.selected || null;
  state.pipeline = snap.pipeline || null;
  state.agentSystem = snap.agent_system || null;

  if (state.selected && !state.expandedTaskDir) {
    state.expandedTaskDir = state.selected.task_dir;
  }

  if (state.selected && typeof state.selected.confirm_remaining_sec === "number") {
    state.remainingSec = state.selected.confirm_remaining_sec;
    state.countdownBaseMs = Date.now();
  } else {
    state.remainingSec = null;
  }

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
  const payload = { ...(args || {}) };
  if (state.conversationId && !payload.conversation_id) {
    payload.conversation_id = state.conversationId;
  }
  const res = await app.callServerTool({ name, arguments: payload });
  if (res?.isError) {
    const msg = res?.structuredContent?.error || res?.content?.[0]?.text || "操作失败";
    throw new Error(msg);
  }
  if (res?.structuredContent) {
    applySnapshot(res.structuredContent, preserveScroll);
  }
  return res;
}

async function selectTaskAndOpenTab(taskDir, targetTab) {
  state.notice = "";
  state.expandedTaskDir = taskDir;
  if (targetTab) state.tab = targetTab;
  if (state.selected?.task_dir === taskDir) {
    render(false);
    return;
  }
  try {
    await callAppTool("panel_get_task", { task_dir: taskDir }, false);
  } catch (e) {
    state.error = e.message;
    render(false);
  }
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
      state.notice = `文件位置: ${pathStr}`;
      render(true);
    }
  } catch (_err) {
    state.notice = `文件位置: ${pathStr}`;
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

/* ==================== Tab 1: 架构（贴画风 Agent 关系拓扑 + 高亮服务器贴纸 + 模型调节） ==================== */
function renderArchitectureStickerCanvas() {
  const amap = getAgentMap();
  const srv = state.serverActivity || { is_running: false, badge: "计算服务器待命", hint: "点击查看任务状态" };
  const isSrvRunning = Boolean(srv.is_running);

  // 7 个可配置 Agent 贴画节点（viewBox 0 0 580 448）
  const agentNodes = [
    { key: "architect", x: 24, y: 18, w: 238, h: 78 },
    { key: "co_pi", x: 318, y: 18, w: 238, h: 78 },
    { key: "engineer", x: 24, y: 132, w: 238, h: 78 },
    { key: "code_reviewer", x: 318, y: 132, w: 238, h: 78 },
    { key: "briefer", x: 356, y: 246, w: 200, h: 80 },
    { key: "result_auditor", x: 24, y: 354, w: 246, h: 78 },
    { key: "visual_designer", x: 310, y: 354, w: 246, h: 78 },
  ];

  // 服务器贴纸（居中核心执行枢纽，正在运行时强高亮发光，点击直跳对应任务的「任务状态」）
  const srvBox = { x: 64, y: 244, w: 254, h: 84 };

  const edgeCls = (active, dashed = false) =>
    `edge ${dashed ? "edge-dash" : ""} ${active ? "edge-active" : ""}`.trim();

  const archWorking = amap.architect?.status === "working" || amap.co_pi?.status === "working";
  const codeWorking = amap.engineer?.status === "working" || amap.code_reviewer?.status === "working";
  const audWorking = amap.result_auditor?.status === "working";
  const vizWorking = amap.visual_designer?.status === "working";

  const edgesSvg = `
    <!-- 总架构师 <-> 红队 Co-PI -->
    <path d="M 262 47 L 318 47" class="${edgeCls(archWorking)}" marker-end="url(#arr)" />
    <path d="M 318 68 L 262 68" class="${edgeCls(amap.co_pi?.status === "working", true)}" marker-end="url(#arr-soft)" />
    <text x="290" y="39" class="edge-lbl" text-anchor="middle">≤3轮红队互审</text>

    <!-- 总架构师 -> 生信工程师 (01_spec) & 10m超时代审回环 -->
    <path d="M 122 96 L 122 132" class="${edgeCls(amap.engineer?.status === "working")}" marker-end="url(#arr)" />
    <text x="115" y="118" class="edge-lbl" text-anchor="end">01_spec蓝图</text>
    <path d="M 172 132 L 172 96" class="edge edge-dash" marker-end="url(#arr-soft)" />
    <text x="179" y="118" class="edge-lbl">10m代审确认</text>

    <!-- 生信工程师 <-> 代码审核员 -->
    <path d="M 262 161 L 318 161" class="${edgeCls(codeWorking)}" marker-end="url(#arr)" />
    <path d="M 318 182 L 262 182" class="edge edge-dash" marker-end="url(#arr-soft)" />
    <text x="290" y="153" class="edge-lbl" text-anchor="middle">提交审码</text>
    <text x="290" y="196" class="edge-lbl" text-anchor="middle">增量纠错</text>

    <!-- 代码审核员 -> 服务器贴纸 (锁 SHA256 执行) -->
    <path d="M 412 210 C 412 228, 220 225, 220 244" class="${edgeCls(isSrvRunning)}" marker-end="url(#arr)" />
    <text x="334" y="233" class="edge-lbl">锁 SHA256 提交</text>

    <!-- 服务器贴纸 -> 轻量总结员 (按需单轮状态总结) -->
    <path d="M 318 286 L 356 286" class="${edgeCls(state.busyBrief, true)}" marker-end="url(#arr-soft)" />
    <text x="337" y="278" class="edge-lbl" text-anchor="middle">单轮总结</text>

    <!-- 服务器贴纸 -> 结果归档员 -->
    <path d="M 158 328 L 158 354" class="${edgeCls(audWorking)}" marker-end="url(#arr)" />
    <text x="166" y="345" class="edge-lbl">探针与溯源终审</text>

    <!-- 结果归档员 -> CNS 顶刊美工 -->
    <path d="M 270 393 L 310 393" class="${edgeCls(vizWorking)}" marker-end="url(#arr)" />
    <text x="290" y="385" class="edge-lbl" text-anchor="middle">顶刊出图</text>
  `;

  const agentStickersSvg = agentNodes
    .map((n) => {
      const a = amap[n.key] || {
        key: n.key,
        cn_name: n.key,
        title: n.key,
        badge: "-",
        status: "idle",
        override_scope: "default",
      };
      const isSel = state.inspectedAgentKey === n.key;
      const isCustom = a.override_scope !== "default";
      const st = a.status || "idle";
      return `
        <g class="stk-node stk-st-${esc(st)} ${isSel ? "stk-sel" : ""}" data-agent-node="${esc(n.key)}" tabindex="0" role="button" aria-label="${esc(a.cn_name)} (${esc(a.badge)})">
          <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="18" class="stk-rim" filter="url(#stk-shadow)" />
          <rect x="${n.x + 3}" y="${n.y + 3}" width="${n.w - 6}" height="${n.h - 6}" rx="15" class="stk-card" />
          ${renderRoleStickerArtwork(n.key, n.x + 11, n.y + 16, false)}
          <circle cx="${n.x + n.w - 15}" cy="${n.y + 16}" r="4.8" class="stk-dot" />
          <text x="${n.x + 64}" y="${n.y + 27}" class="stk-title">${esc(a.cn_name)}</text>
          <text x="${n.x + 64}" y="${n.y + 42}" class="stk-sub">${esc(a.title)}</text>
          <rect x="${n.x + 62}" y="${n.y + 49}" width="${n.w - 76}" height="20" rx="10" class="stk-pill ${isCustom ? "stk-pill-custom" : ""}" />
          <text x="${n.x + 71}" y="${n.y + 63}" class="stk-badge">${esc(a.badge)}${isCustom ? " ★" : ""}</text>
        </g>
      `;
    })
    .join("\n");

  const srvTargetDir = srv.target_task_dir || state.selected?.task_dir || "";
  const serverStickerSvg = `
    <g class="stk-node stk-server ${isSrvRunning ? "stk-server-on" : ""}" data-jump-server="${esc(srvTargetDir)}" tabindex="0" role="button" aria-label="计算服务器运行贴纸（点击跳转到任务状态）">
      ${
        isSrvRunning
          ? `<rect x="${srvBox.x - 5}" y="${srvBox.y - 5}" width="${srvBox.w + 10}" height="${srvBox.h + 10}" rx="23" class="srv-halo" />`
          : ""
      }
      <rect x="${srvBox.x}" y="${srvBox.y}" width="${srvBox.w}" height="${srvBox.h}" rx="19" class="stk-rim ${isSrvRunning ? "stk-rim-run" : ""}" filter="url(#stk-shadow)" />
      <rect x="${srvBox.x + 3}" y="${srvBox.y + 3}" width="${srvBox.w - 6}" height="${srvBox.h - 6}" rx="16" class="stk-card ${isSrvRunning ? "stk-card-run" : ""}" />
      ${renderRoleStickerArtwork("server", srvBox.x + 11, srvBox.y + 18, isSrvRunning)}
      <text x="${srvBox.x + 66}" y="${srvBox.y + 27}" class="stk-title">${isSrvRunning ? "服务器正在运行" : "计算服务器 / 集群"}</text>
      <text x="${srvBox.x + 66}" y="${srvBox.y + 43}" class="stk-sub">${esc(srv.target_task_name || "点击查看任务状态")}</text>
      <rect x="${srvBox.x + 64}" y="${srvBox.y + 51}" width="${srvBox.w - 78}" height="21" rx="10.5" class="stk-pill ${isSrvRunning ? "stk-pill-run" : ""}" />
      <text x="${srvBox.x + 74}" y="${srvBox.y + 65}" class="stk-badge ${isSrvRunning ? "stk-badge-run" : ""}">${esc(srv.badge)} ↗</text>
    </g>
  `;

  return `
    <div class="topo-wrap">
      <div class="topo-bar">
        <span class="muted-xs">点选任意 Agent 贴画调整模型与思考强度；服务器贴纸高亮时点击直达任务状态</span>
        ${
          (state.agentSystem?.roster || []).some((a) => a.override_scope !== "default")
            ? `<button type="button" id="btn-reset-all-agents" class="btn-xs">全部恢复推荐默认</button>`
            : ""
        }
      </div>
      <svg class="topo-svg" viewBox="0 0 580 448" preserveAspectRatio="xMidYMid meet" role="img" aria-label="多 Agent 协作关系贴画图">
        <defs>
          <filter id="stk-shadow" x="-8%" y="-8%" width="118%" height="122%">
            <feDropShadow dx="0" dy="2.5" stdDeviation="2.4" flood-color="#0f172a" flood-opacity="0.14" />
          </filter>
          <filter id="stk-mini" x="-12%" y="-12%" width="124%" height="124%">
            <feDropShadow dx="0" dy="1.2" stdDeviation="1.2" flood-color="#0f172a" flood-opacity="0.18" />
          </filter>
          <linearGradient id="grad-arch" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#3B5BDB"/><stop offset="100%" stop-color="#748FFC"/></linearGradient>
          <linearGradient id="grad-copi" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#E03131"/><stop offset="100%" stop-color="#FF8787"/></linearGradient>
          <linearGradient id="grad-eng" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#099268"/><stop offset="100%" stop-color="#38D9A9"/></linearGradient>
          <linearGradient id="grad-rev" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#6741D9"/><stop offset="100%" stop-color="#B197FC"/></linearGradient>
          <linearGradient id="grad-srv-idle" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#475569"/><stop offset="100%" stop-color="#94A3B8"/></linearGradient>
          <linearGradient id="grad-srv-on" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#0CA678"/><stop offset="100%" stop-color="#15AABF"/></linearGradient>
          <linearGradient id="grad-brf" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#0B7285"/><stop offset="100%" stop-color="#3BC9DB"/></linearGradient>
          <linearGradient id="grad-aud" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#E67700"/><stop offset="100%" stop-color="#FCC419"/></linearGradient>
          <linearGradient id="grad-viz" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#C2255C"/><stop offset="100%" stop-color="#F783AC"/></linearGradient>
          <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-fill" />
          </marker>
          <marker id="arr-soft" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-muted" />
          </marker>
        </defs>
        ${edgesSvg}
        ${agentStickersSvg}
        ${serverStickerSvg}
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
        <button type="button" class="seg-btn ${on}" data-set-tier="${esc(t.id)}" data-agent="${esc(agent.key)}" ${!allowed || isBusy ? "disabled" : ""} title="${allowed ? `思考强度: ${t.label}` : `${curCat?.label || agent.model} 不支持 ${t.label}`}">
          ${esc(t.label)}
        </button>
      `;
    })
    .join("");

  const scopeLabel =
    agent.override_scope === "task"
      ? "仅当前任务覆盖"
      : agent.override_scope === "global"
      ? "全局自定义"
      : "推荐异构默认";

  return `
    <section class="card inspector-card">
      <div class="ins-head">
        <div>
          <div class="ins-title-row">
            <span class="ins-cn">${esc(agent.cn_name)}</span>
            <code class="ic">${esc(agent.title)}</code>
            <span class="scope-tag scope-${esc(agent.override_scope)}">${esc(scopeLabel)}</span>
          </div>
          <div class="muted-xs">生效模型 ID: <code>${esc(agent.resolved_cli_model)}</code></div>
        </div>
        ${
          agent.override_scope !== "default"
            ? `<button type="button" class="btn-xs" id="btn-reset-agent" data-agent="${esc(agent.key)}" ${isBusy ? "disabled" : ""}>恢复默认 (${esc(agent.default_model)}·${esc(agent.default_thinking)})</button>`
            : ""
        }
      </div>
      <p class="ins-duty">${esc(agent.duty)}</p>
      ${agent.auto_escalate_note ? `<div class="muted-xs ins-note">${esc(agent.auto_escalate_note)}</div>` : ""}
      <div class="picker-grid">
        <div class="picker-row">
          <span class="picker-lbl">生效范围</span>
          <div class="seg-group">
            <button type="button" class="seg-btn ${state.editScope === "global" ? "seg-on" : ""}" data-set-scope="global">全局默认</button>
            <button type="button" class="seg-btn ${state.editScope === "task" ? "seg-on" : ""}" data-set-scope="task" ${!state.selected ? "disabled title='当前会话尚无任务目录'" : ""}>仅当前子任务</button>
          </div>
        </div>
        <div class="picker-row">
          <span class="picker-lbl">模型底座</span>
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

/* ==================== Tab 2: 全局地图（当前会话 总-分 全景展示 + 点击弹出三选项） ==================== */
function renderMasterDetailMapTab() {
  const ov = state.overview || {};
  const counts = ov.counts || { total: 0, completed: 0, running: 0, waiting_confirm: 0, attention: 0 };
  const projHtmls = ov.present_html_files || [];

  if (!state.tasks.length) {
    return `
      <section class="card empty-sticker-card">
        <div class="empty-art">${miniStickerSvg("map", 36)}</div>
        <div class="ins-cn">正在监听当前会话的生信任务</div>
        <p class="muted">本面板仅主动探测并展示<strong>当前会话内</strong>创建或运行的项目与子任务，绝不混入其他会话的历史任务。在对话中开始立项或启动守护脚本后将自动呈现总-分视图。</p>
      </section>
    `;
  }

  const projHtmlButtons = projHtmls
    .map(
      (h) => `
      <div class="html-pill-group">
        <button type="button" class="btn btn-html" data-open-html="${esc(h.path)}">
          ${miniStickerSvg("html", 14)} 浏览器打开总演示稿 (${esc(h.label)})
        </button>
        <button type="button" class="btn-xs" data-uri="${esc(h.uri)}" data-path="${esc(h.path)}">侧栏查看</button>
      </div>`
    )
    .join("");

  const masterCard = `
    <section class="card master-card">
      <div class="master-badge-row">
        <span class="sticker-chip chip-master">${miniStickerSvg("map", 14)} 总 · 当前会话项目总览</span>
        ${
          ov.project_map_uri
            ? `<button type="button" class="btn-xs" data-uri="${esc(ov.project_map_uri)}" data-path="${esc(ov.project_map_path)}">打开 PROJECT_MAP.md</button>`
            : ""
        }
      </div>
      <div class="master-title">${esc(ov.project_name || "当前会话分析课题")}</div>
      ${ov.scientific_goal ? `<p class="master-goal">${esc(ov.scientific_goal)}</p>` : ""}
      <div class="kpi-row">
        <span class="kpi-pill">子任务总计 <strong>${counts.total}</strong></span>
        <span class="kpi-pill kpi-ok">已完成 <strong>${counts.completed}</strong></span>
        <span class="kpi-pill kpi-run">服务器运行中 <strong>${counts.running}</strong></span>
        ${counts.waiting_confirm ? `<span class="kpi-pill kpi-warn">待确认代码 <strong>${counts.waiting_confirm}</strong></span>` : ""}
      </div>
      ${projHtmlButtons ? `<div class="master-html-row">${projHtmlButtons}</div>` : ""}
      ${
        ov.project_map_text
          ? `
          <div class="pm-toggle-row">
            <button type="button" id="btn-toggle-pm" class="btn-xs">
              ${state.showFullProjectMap ? "收起 PROJECT_MAP.md 全文 ▲" : "展开 PROJECT_MAP.md 全文 ▼"}
            </button>
          </div>
          ${state.showFullProjectMap ? `<div class="md-box">${renderMarkdownLite(ov.project_map_text)}</div>` : ""}
        `
          : ""
      }
    </section>
  `;

  const subCards = state.tasks
    .map((t) => {
      const pmeta = phaseStickerMeta(t.phase, t.is_server_running);
      const isExpanded = state.expandedTaskDir === t.task_dir || (state.tasks.length === 1);
      const isCurrent = state.selected?.task_dir === t.task_dir;
      const envTag = t.backend === "lrw" ? `服务器 · ${t.workspace}` : t.backend === "local" ? "本地执行" : "待定环境";
      return `
        <article class="card subtask-card ${isCurrent ? "subtask-active" : ""}">
          <div class="subtask-main" data-toggle-task="${esc(t.task_dir)}" role="button" tabindex="0">
            <div class="subtask-top">
              <div class="subtask-left">
                <span class="stage-tag">${esc(t.stage_tag)}</span>
                <span class="subtask-name">${esc(t.name)}</span>
              </div>
              <span class="sticker-chip tone-stk-${esc(pmeta.tone)}">${miniStickerSvg(pmeta.kind, 13)} ${esc(pmeta.label)}</span>
            </div>
            <p class="subtask-sum">${esc(t.summary)}</p>
            <div class="subtask-meta">
              <span class="meta-pill">${esc(envTag)}${t.handle_id !== "-" ? ` · #${esc(t.handle_id)}` : ""}</span>
              <span class="meta-pill ${t.co_pi_done ? "meta-ok" : ""}">Co-PI ${t.co_pi_done ? "✓" : "待进行"}</span>
              ${t.has_results ? `<span class="meta-pill meta-ok">已产出结果 ✓</span>` : ""}
              ${t.present_html_count > 0 ? `<span class="meta-pill meta-pink">HTML 演示稿 ×${t.present_html_count}</span>` : ""}
            </div>
          </div>
          ${
            isExpanded
              ? `
            <div class="subtask-actions">
              <button type="button" class="act-option" data-task-jump="${esc(t.task_dir)}" data-target-tab="code">
                ${miniStickerSvg("code", 15)}
                <span>代码查看</span>
              </button>
              <button type="button" class="act-option ${t.waiting_confirm || t.is_server_running ? "act-option-hi" : ""}" data-task-jump="${esc(t.task_dir)}" data-target-tab="status">
                ${miniStickerSvg("status", 15)}
                <span>任务状态</span>
              </button>
              <button type="button" class="act-option ${t.has_results ? "act-option-ok" : ""}" data-task-jump="${esc(t.task_dir)}" data-target-tab="result">
                ${miniStickerSvg("result", 15)}
                <span>结果查看</span>
              </button>
            </div>
          `
              : ""
          }
        </article>
      `;
    })
    .join("");

  return `
    ${masterCard}
    <div class="sublist-header">
      <span class="sticker-chip">${miniStickerSvg("status", 13)} 分 · 本会话分阶段子任务（点击任务选择查看项）</span>
    </div>
    <div class="sublist-grid">${subCards}</div>
  `;
}

function renderSubtaskContextBar() {
  if (!state.selected) return "";
  const switcher =
    state.tasks.length > 1
      ? `<div class="sub-pills">` +
        state.tasks
          .map((t) => {
            const on = t.task_dir === state.selected.task_dir ? "sub-pill-on" : "";
            return `<button type="button" class="sub-pill ${on}" data-switch-subtask="${esc(t.task_dir)}">${esc(t.stage_tag)} · ${esc(t.name)}</button>`;
          })
          .join("") +
        `</div>`
      : "";

  return `
    <div class="ctx-bar">
      <div class="ctx-bar-top">
        <button type="button" class="btn-xs" data-tab="map">← 返回全局地图</button>
        <span class="muted-xs">当前子任务：<strong>${esc(state.selected.name)}</strong></span>
      </div>
      ${switcher}
    </div>
  `;
}

function renderConfirmGateBanner() {
  const sel = state.selected;
  if (!sel || !sel.waiting_confirm) return "";
  const curRemain = getRemainingConfirmSec();
  return `
    <section class="card card-warn">
      <div class="ins-head">
        <div class="ins-title-row">
          ${miniStickerSvg("clock", 18)}
          <span class="ins-cn">等待确认最终代码方案</span>
          ${
            curRemain !== null
              ? `<span class="timer-pill" data-live-timer="1">${formatCountdown(curRemain)} 后转架构师代审</span>`
              : ""
          }
        </div>
      </div>
      <div class="confirm-actions">
        <div class="row-gap">
          <button type="button" id="btn-approve" class="btn btn-ok" ${state.busyConfirm ? "disabled" : ""}>
            ${state.busyConfirm ? "提交中..." : "确认方案并执行"}
          </button>
          <button type="button" id="btn-arch-auto" class="btn" ${state.busyConfirm ? "disabled" : ""}>
            立即交架构师代审
          </button>
        </div>
        <div class="row-gap">
          <input id="inp-revise" class="inp" type="text" placeholder="如需调整，输入具体修改意见（未改动的已锁 SHA 脚本不会重复展示）..." />
          <button type="button" id="btn-revise" class="btn btn-warn" ${state.busyConfirm ? "disabled" : ""}>打回修改</button>
        </div>
      </div>
    </section>
  `;
}

/* ==================== Tab 3: 代码查看（最终提交版代表性命令 + 简要解释） ==================== */
function renderCodeViewTab() {
  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">当前会话暂无任务，请先在「全局地图」查看会话探测状态。</p></div>`;
  }
  const cv = sel.code_view || {};
  const scriptsRows = (cv.scripts || [])
    .map(
      (s) => `
      <div class="script-item">
        <div class="script-item-top">
          <button type="button" class="file-pill" data-uri="${esc(s.uri)}" data-path="${esc(s.path)}">${miniStickerSvg("code", 13)} ${esc(s.label)}</button>
          <span class="muted-xs"><code>${esc(s.sha || "-")}</code> · ${s.lines} 行</span>
        </div>
        ${s.summary ? `<div class="script-sum">${esc(s.summary)}</div>` : ""}
      </div>`
    )
    .join("");

  return `
    ${renderSubtaskContextBar()}
    ${renderConfirmGateBanner()}
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${miniStickerSvg("code", 18)}
          <span class="ins-cn">最终审核版代表性命令与简要解释</span>
        </div>
        <span class="sticker-chip tone-stk-ok">${esc(cv.version_badge || "代码方案")}${cv.sha_short ? ` · ${esc(cv.sha_short)}` : ""}</span>
      </div>

      ${
        cv.representative_commands
          ? `
          <div class="subsec-lbl">代表性主执行命令 ${cv.entry_source ? `(<code class="ic">${esc(cv.entry_source)}</code>)` : ""}</div>
          <pre class="cb">${esc(cv.representative_commands)}</pre>
        `
          : ""
      }

      ${
        cv.walkthrough_md
          ? `
          <div class="subsec-lbl">步骤逻辑与方案简要解释</div>
          <div class="md-box">${renderMarkdownLite(cv.walkthrough_md)}</div>
        `
          : !cv.has_code
          ? `<p class="muted">工程师尚未在该子任务目录下提交脚本代码。</p>`
          : ""
      }

      ${
        cv.architect_confirm_note
          ? `
          <div class="subsec-lbl">总架构师代码代审意见</div>
          <div class="md-box">${renderMarkdownLite(cv.architect_confirm_note)}</div>
        `
          : ""
      }

      ${
        scriptsRows
          ? `
          <div class="subsec-lbl">脚本清单与职责简述（点击在侧栏打开源码）</div>
          <div class="scripts-grid">${scriptsRows}</div>
        `
          : ""
      }
    </section>
  `;
}

/* ==================== Tab 4: 任务状态（替代原总结与走查，实时运行态 + 无状态单轮总结） ==================== */
function renderTaskStatusTab() {
  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">当前会话暂无正在跟踪的任务。</p></div>`;
  }
  const pmeta = phaseStickerMeta(sel.phase, sel.phase === "RUNNING" || sel.phase === "PROBING");
  const briefAgent = (state.agentSystem?.roster || []).find((a) => a.key === "briefer");
  const briefBadge = briefAgent ? briefAgent.badge : "Helium · Low";

  return `
    ${renderSubtaskContextBar()}
    ${renderConfirmGateBanner()}
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${miniStickerSvg(pmeta.kind, 18)}
          <span class="ins-cn">实时运行与质控关卡状态</span>
        </div>
        <span class="sticker-chip tone-stk-${esc(pmeta.tone)}">${esc(pmeta.label)} · 第 ${sel.attempt || 0} 轮</span>
      </div>
      <div class="status-facts">
        <div class="fact-box">
          <span class="fact-lbl">执行环境</span>
          <span class="fact-val">${esc(sel.backend)} · ${esc(sel.workspace)}</span>
        </div>
        <div class="fact-box">
          <span class="fact-lbl">服务器句柄 / 节点</span>
          <span class="fact-val">#${esc(sel.handle_id)}${sel.compute_node !== "-" ? ` @ ${esc(sel.compute_node)}` : ""}</span>
        </div>
        <div class="fact-box">
          <span class="fact-lbl">Co-PI 红队预审</span>
          <span class="fact-val ${sel.co_pi_done ? "txt-ok" : ""}">${sel.co_pi_done ? "✓ 已通过" : "待执行"}</span>
        </div>
        <div class="fact-box">
          <span class="fact-lbl">SHA256 锁 & 溯源</span>
          <span class="fact-val ${sel.sha_locked ? "txt-ok" : ""}">${sel.sha_locked ? "✓ 已锁代码" : "待锁定"}${sel.provenance_ready ? " · ✓ 已存证" : ""}</span>
        </div>
      </div>
      ${
        sel.log_tail
          ? `
          <div class="subsec-lbl">服务器 / 守护进程最新日志摘要</div>
          <pre class="cb log-cb">${esc(sel.log_tail)}</pre>
        `
          : ""
      }
    </section>

    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${miniStickerSvg("status", 17)}
          <span class="ins-cn">单轮无状态状态总结</span>
          <button type="button" class="pill-link" data-jump-agent="briefer" title="点击在架构页调整总结员模型">${esc(briefBadge)}</button>
        </div>
        ${sel.brief_updated_at ? `<span class="muted-xs">${esc(sel.brief_updated_at)}</span>` : ""}
      </div>
      <div class="muted-xs" style="margin-bottom:7px;">直接单轮读取磁盘当前快照与表头生成（不复用旧会话 ID，也不挂载 @会话历史，快速且不被旧日志带偏）。</div>
      <div class="row-gap">
        <input id="inp-brief-q" class="inp" type="text" placeholder="可选：当前想确认哪个步骤、输出表或异常现象？" />
        <button type="button" id="btn-brief" class="btn btn-primary" ${state.busyBrief ? "disabled" : ""}>
          ${state.busyBrief ? "总结中..." : "刷新状态总结"}
        </button>
      </div>
      ${
        sel.brief_text
          ? `<div class="md-box">${renderMarkdownLite(sel.brief_text)}</div>`
          : `<p class="muted" style="margin-top:8px;">尚未生成单轮总结，按需点击右上「刷新状态总结」即可。</p>`
      }
    </section>
  `;
}

/* ==================== Tab 5: 结果查看（文字科学结论 + 打开 present-html 生成的额外结果文件） ==================== */
function renderResultViewTab() {
  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">当前会话暂无任务。</p></div>`;
  }
  const rv = sel.result_view || {};
  const htmlFiles = rv.present_html_files || [];
  const figs = rv.figures || [];

  if (!rv.ready) {
    const pmeta = phaseStickerMeta(sel.phase);
    return `
      ${renderSubtaskContextBar()}
      <section class="card empty-sticker-card">
        <div class="empty-art">${miniStickerSvg("clock", 36)}</div>
        <div class="ins-cn">该子任务尚未产出终审结果（当前：${esc(pmeta.label)}）</div>
        <p class="muted">待任务运行完成并通过结果终审归档（或生成 <code>present-html</code> 演示稿）后，可在此直接阅读核心结论或一键打开 HTML 结果报告。</p>
        <div style="margin-top:8px;">
          <button type="button" class="btn btn-primary" data-tab="status">前往任务状态查看进展 →</button>
        </div>
      </section>
    `;
  }

  const htmlSection = htmlFiles.length
    ? `
      <section class="card html-showcase-card">
        <div class="ins-head">
          <div class="ins-title-row">
            ${miniStickerSvg("html", 18)}
            <span class="ins-cn">Present-HTML 演示稿与额外结果文件</span>
          </div>
          <span class="muted-xs">共 ${htmlFiles.length} 份静态汇报稿</span>
        </div>
        <div class="html-list">
          ${htmlFiles
            .map(
              (h) => `
              <div class="html-row">
                <div>
                  <div class="html-name">${esc(h.label)} <span class="scope-tag">${h.scope === "project" ? "项目总汇报" : "本阶段汇报"}</span></div>
                  <div class="muted-xs">${h.size_kb} KB · 零交互可打印静态 HTML</div>
                </div>
                <div class="row-gap">
                  <button type="button" class="btn btn-html" data-open-html="${esc(h.path)}">浏览器打开</button>
                  <button type="button" class="btn-xs" data-uri="${esc(h.uri)}" data-path="${esc(h.path)}">侧栏查看</button>
                </div>
              </div>`
            )
            .join("")}
        </div>
      </section>
    `
    : "";

  const previewFigs = figs.filter((f) => f.preview_data_uri);
  const figPills = figs
    .map(
      (f) =>
        `<button type="button" class="file-pill" data-uri="${esc(f.uri)}" data-path="${esc(f.path)}">${miniStickerSvg("result", 12)} ${esc(f.label)} (${esc(f.ext)})</button>`
    )
    .join("");

  const figsSection = figs.length
    ? `
      <section class="card">
        <div class="ins-head">
          <span class="ins-cn">核心图表与统计产出</span>
          <span class="muted-xs">点击文件名在侧栏打开高清原图/PDF</span>
        </div>
        ${
          previewFigs.length
            ? `<div class="fig-preview-grid">` +
              previewFigs
                .map(
                  (f) => `
                <figure class="fig-white-frame">
                  <img src="${f.preview_data_uri}" alt="${esc(f.label)}" />
                  <figcaption>${esc(f.label)}</figcaption>
                </figure>`
                )
                .join("") +
              `</div>`
            : ""
        }
        <div class="files-wrap" style="margin-top:8px;">${figPills}</div>
      </section>
    `
    : "";

  const docPills = (sel.files || [])
    .map((f) => `<button type="button" class="file-pill" data-uri="${esc(f.uri)}" data-path="${esc(f.path)}">${esc(f.label)}</button>`)
    .join("");

  return `
    ${renderSubtaskContextBar()}
    ${htmlSection}
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${miniStickerSvg("result", 18)}
          <span class="ins-cn">文字结果与科学结论</span>
        </div>
        <span class="muted-xs">${esc(rv.source_label || "")}</span>
      </div>
      <div class="md-box md-box-tall">${
        rv.conclusion_md
          ? renderMarkdownLite(rv.conclusion_md)
          : '<p class="muted">已完成运行，可点击下方归档文件直接查看产出明细。</p>'
      }</div>
      ${docPills ? `<div class="files-wrap" style="margin-top:9px;">${docPills}</div>` : ""}
    </section>
    ${figsSection}
  `;
}

function render(preserveScroll = false) {
  const root = document.getElementById("app");
  if (!root) return;
  const prevWinY = preserveScroll ? window.scrollY : 0;

  const sel = state.selected;
  const srv = state.serverActivity || { is_running: false };
  const roster = state.agentSystem?.roster || [];
  const activeAgent = roster.find((a) => a.key === state.inspectedAgentKey) || roster[0];
  const warnings = state.agentSystem?.warnings || [];
  const ov = state.overview || {};

  let tabContent = "";
  if (state.tab === "arch") {
    tabContent = `
      ${warnings.map((w) => `<div class="banner banner-warn">${esc(w)}</div>`).join("")}
      ${renderArchitectureStickerCanvas()}
      ${renderAgentInspector(activeAgent)}
    `;
  } else if (state.tab === "map") {
    tabContent = renderMasterDetailMapTab();
  } else if (state.tab === "code") {
    tabContent = renderCodeViewTab();
  } else if (state.tab === "status") {
    tabContent = renderTaskStatusTab();
  } else {
    tabContent = renderResultViewTab();
  }

  const anyWaiting = state.tasks.some((t) => t.waiting_confirm);
  const anyResults = state.tasks.some((t) => t.has_results);

  root.innerHTML = `
    <header class="hdr">
      <div class="hdr-top">
        <div class="brand-session">
          <span class="brand-dot"></span>
          <span class="session-title">${esc(ov.project_name || "当前会话")}</span>
          <span class="muted-xs">(${state.tasks.length} 个子任务)</span>
        </div>
        <div class="hdr-right">
          ${
            srv.is_running
              ? `<button type="button" class="srv-top-pill" data-jump-server="${esc(srv.target_task_dir || "")}" title="点击跳转到正在运行的任务状态">${miniStickerSvg("server", 13)} 服务器运行中</button>`
              : ""
          }
          <button type="button" id="btn-live" class="live-btn ${state.liveFollow ? "live-on" : ""}" title="自动同步当前会话内任务与服务器运行状态（0 Token）">
            <span class="live-dot"></span>Live
          </button>
        </div>
      </div>
      ${state.notice ? `<div class="banner banner-ok">${esc(state.notice)}</div>` : ""}
      ${state.error ? `<div class="banner banner-err">${esc(state.error)}</div>` : ""}
      <nav class="tabs" role="tablist">
        <button type="button" class="tab ${state.tab === "arch" ? "tab-on" : ""}" data-tab="arch">
          ${miniStickerSvg("arch", 13)} 架构
        </button>
        <button type="button" class="tab ${state.tab === "map" ? "tab-on" : ""}" data-tab="map">
          ${miniStickerSvg("map", 13)} 全局地图<span class="tab-cnt">${state.tasks.length}</span>
        </button>
        <button type="button" class="tab ${state.tab === "code" ? "tab-on" : ""}" data-tab="code">
          ${miniStickerSvg("code", 13)} 代码查看
        </button>
        <button type="button" class="tab ${state.tab === "status" ? "tab-on" : ""}" data-tab="status">
          ${miniStickerSvg("status", 13)} 任务状态${anyWaiting || srv.is_running ? '<span class="attn-dot"></span>' : ""}
        </button>
        <button type="button" class="tab ${state.tab === "result" ? "tab-on" : ""}" data-tab="result">
          ${miniStickerSvg("result", 13)} 结果查看${anyResults ? '<span class="ok-dot"></span>' : ""}
        </button>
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

  document.querySelectorAll("[data-jump-server]").forEach((el) => {
    const jumpSrv = () => {
      const td = el.getAttribute("data-jump-server") || state.selected?.task_dir || "";
      if (td) {
        selectTaskAndOpenTab(td, "status");
      } else {
        state.tab = "status";
        render(false);
      }
    };
    el.onclick = jumpSrv;
    el.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        jumpSrv();
      }
    };
  });

  document.querySelectorAll("[data-jump-agent]").forEach((el) => {
    el.onclick = () => {
      state.userPickedAgent = true;
      state.inspectedAgentKey = el.getAttribute("data-jump-agent");
      state.tab = "arch";
      render(false);
    };
  });

  document.querySelectorAll("[data-agent-node]").forEach((el) => {
    const pick = () => {
      const k = el.getAttribute("data-agent-node");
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

  document.querySelectorAll("[data-toggle-task]").forEach((el) => {
    const toggle = () => {
      const td = el.getAttribute("data-toggle-task");
      state.expandedTaskDir = state.expandedTaskDir === td ? "" : td;
      render(true);
    };
    el.onclick = toggle;
    el.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        toggle();
      }
    };
  });

  document.querySelectorAll("[data-task-jump]").forEach((btn) => {
    btn.onclick = (ev) => {
      ev.stopPropagation();
      const td = btn.getAttribute("data-task-jump");
      const targetTab = btn.getAttribute("data-target-tab") || "status";
      selectTaskAndOpenTab(td, targetTab);
    };
  });

  document.querySelectorAll("[data-switch-subtask]").forEach((btn) => {
    btn.onclick = () => {
      const td = btn.getAttribute("data-switch-subtask");
      selectTaskAndOpenTab(td, state.tab);
    };
  });

  const btnTogglePm = document.getElementById("btn-toggle-pm");
  if (btnTogglePm) {
    btnTogglePm.onclick = () => {
      state.showFullProjectMap = !state.showFullProjectMap;
      render(true);
    };
  }

  document.querySelectorAll("[data-open-html]").forEach((btn) => {
    btn.onclick = async () => {
      const p = btn.getAttribute("data-open-html");
      try {
        await callAppTool(
          "panel_open_html_report",
          { path: p, task_dir: state.selected?.task_dir || "" },
          true
        );
      } catch (e) {
        state.error = e.message;
        render(true);
      }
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
    btnResetOne.onclick = () => updateAgentModelConfig(btnResetOne.getAttribute("data-agent"), "", "", true);
  }

  const btnResetAll = document.getElementById("btn-reset-all-agents");
  if (btnResetAll) {
    btnResetAll.onclick = () => updateAgentModelConfig("all", "", "", true);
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

  document.querySelectorAll("[data-uri]").forEach((btn) => {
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

// 1s live countdown updater (no DOM rebuild)
setInterval(() => {
  const cur = getRemainingConfirmSec();
  if (cur === null) return;
  document.querySelectorAll("[data-live-timer]").forEach((el) => {
    el.textContent = cur > 0 ? `${formatCountdown(cur)} 后转架构师代审` : "已满 10m，正转总架构师代审...";
  });
}, 1000);

// 4s zero-token quiet Live sync strictly scoped to state.conversationId
setInterval(async () => {
  if (!state.liveFollow || !state.initialLoaded || state.busyBrief || state.busyConfirm || state.busyModelKey) return;
  const activeTag = document.activeElement?.tagName;
  if (activeTag === "INPUT" || activeTag === "TEXTAREA" || activeTag === "SELECT") return;
  if (!app.getHostCapabilities()?.serverTools) return;
  try {
    const td = state.selected?.task_dir;
    const args = {};
    if (state.conversationId) args.conversation_id = state.conversationId;
    if (td) args.task_dir = td;
    const res = await app.callServerTool({
      name: td ? "panel_get_task" : "panel_list_tasks",
      arguments: args,
    });
    if (res?.structuredContent && !res.isError) {
      applySnapshot(res.structuredContent, true);
    }
  } catch (_e) {}
}, 4000);

app.addEventListener("toolinput", (params) => {
  const argCid = params?.arguments?.conversation_id;
  if (argCid) {
    state.conversationId = String(argCid);
    persistSessionBinding(state.conversationId);
  }
  render(true);
});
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
    if (ctx?.viewState && typeof ctx.viewState === "object" && ctx.viewState.conversation_id) {
      state.conversationId = String(ctx.viewState.conversation_id);
    }
    setTimeout(async () => {
      if (!state.initialLoaded && app.getHostCapabilities()?.serverTools) {
        try {
          await callAppTool("panel_list_tasks", {});
        } catch (_e) {}
      }
    }, 280);
  } catch (err) {
    state.error = `连接宿主失败: ${err?.message || err}`;
    render(false);
  }
})();
