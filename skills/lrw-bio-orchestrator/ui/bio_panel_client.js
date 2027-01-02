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
  { name: "LRW Bio Session Panel", version: "1.3.0" },
  {},
  { autoResize: true }
);

let state = {
  tab: "arch", // "arch" | "map" | "code" | "status" | "result"
  viewScope: "task", // "task" | "overview"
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
  lastDigest: "",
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

/* 四态映射：正在运行 / 未启动 / 已完成 / 错误 */
function bucketMeta(bucket) {
  const b = String(bucket || "not_started");
  if (b === "running") return { label: "正在运行", tone: "run", icon: "server" };
  if (b === "completed") return { label: "已完成", tone: "ok", icon: "check" };
  if (b === "error") return { label: "错误", tone: "err", icon: "alert" };
  return { label: "未启动", tone: "muted", icon: "idle" };
}

function uiIcon(kind, size = 14) {
  const base = `width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" class="ui-ico"`;
  if (kind === "arch") {
    return `<svg ${base}><rect x="3" y="3.5" width="7" height="7" rx="2" stroke="currentColor" stroke-width="2"/><rect x="14" y="3.5" width="7" height="7" rx="2" stroke="currentColor" stroke-width="2"/><rect x="8.5" y="13.5" width="7" height="7" rx="2" stroke="currentColor" stroke-width="2"/><path d="M10 7h4M7.5 10.5l3 3M16.5 10.5l-3 3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>`;
  }
  if (kind === "map") {
    return `<svg ${base}><path d="M3.5 6L9 4l6 2 5.5-2v14L15 20l-6-2-5.5 2V6z" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"/><path d="M9 4v14M15 6v14" stroke="currentColor" stroke-width="1.6"/></svg>`;
  }
  if (kind === "code") {
    return `<svg ${base}><path d="M8.5 8.5L4.5 12l4 3.5M15.5 8.5l4 3.5-4 3.5M13.5 6.5l-3 11" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (kind === "status" || kind === "server") {
    return `<svg ${base}><rect x="3" y="4" width="18" height="6.5" rx="2" stroke="currentColor" stroke-width="1.9"/><rect x="3" y="13.5" width="18" height="6.5" rx="2" stroke="currentColor" stroke-width="1.9"/><circle cx="7" cy="7.2" r="1.2" fill="currentColor"/><circle cx="7" cy="16.8" r="1.2" fill="currentColor"/><path d="M11.5 7.2h6M11.5 16.8h6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>`;
  }
  if (kind === "result" || kind === "check") {
    return `<svg ${base}><circle cx="12" cy="12" r="8.5" stroke="currentColor" stroke-width="2"/><path d="M8.3 12.2l2.5 2.5 4.9-5" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (kind === "html") {
    return `<svg ${base}><rect x="3" y="3.5" width="18" height="17" rx="3" stroke="currentColor" stroke-width="1.9"/><path d="M3 8.5h18" stroke="currentColor" stroke-width="1.7"/><rect x="6.5" y="11.5" width="11" height="5.5" rx="1.2" fill="currentColor" opacity="0.22"/></svg>`;
  }
  if (kind === "alert") {
    return `<svg ${base}><path d="M12 4L21 19.5H3L12 4z" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"/><path d="M12 9.8v4.2M12 16.8h.01" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/></svg>`;
  }
  return `<svg ${base}><circle cx="12" cy="12" r="5" stroke="currentColor" stroke-width="2"/></svg>`;
}

/* 架构图节点精致双色调矢量图标徽章（38x38 圆角方块，清爽现代不幼稚） */
function renderArchBadgeSvg(key, x, y, isRunning = false) {
  const palette = {
    architect: { bg: "#EEF2FF", fg: "#4F46E5", acc: "#818CF8" },
    co_pi: { bg: "#FEF2F2", fg: "#DC2626", acc: "#F87171" },
    engineer: { bg: "#ECFDF5", fg: "#059669", acc: "#34D399" },
    code_reviewer: { bg: "#F5F3FF", fg: "#7C3AED", acc: "#A78BFA" },
    server: isRunning
      ? { bg: "#D1FAE5", fg: "#047857", acc: "#10B981" }
      : { bg: "#F1F5F9", fg: "#475569", acc: "#94A3B8" },
    briefer: { bg: "#ECFEFF", fg: "#0891B2", acc: "#22D3EE" },
    result_auditor: { bg: "#FFFBEB", fg: "#D97706", acc: "#FBBF24" },
    visual_designer: { bg: "#FDF2F8", fg: "#DB2777", acc: "#F472B6" },
  }[key] || { bg: "#F1F5F9", fg: "#475569", acc: "#94A3B8" };

  let glyph = "";
  if (key === "architect") {
    glyph = `<path d="M19 8.5l6 19-6-3.6-6 3.6 6-19z" fill="${palette.acc}" fill-opacity="0.28" stroke="${palette.fg}" stroke-width="1.8" stroke-linejoin="round"/><circle cx="19" cy="14" r="1.8" fill="${palette.fg}"/>`;
  } else if (key === "co_pi") {
    glyph = `<path d="M19 8.5l8.5 3.3v5.7c0 5.3-3.6 9.3-8.5 11.4-4.9-2.1-8.5-6.1-8.5-11.4v-5.7L19 8.5z" fill="${palette.acc}" fill-opacity="0.24" stroke="${palette.fg}" stroke-width="1.8" stroke-linejoin="round"/><path d="M15.4 18.7l2.5 2.5 5-5.1" stroke="${palette.fg}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`;
  } else if (key === "engineer") {
    glyph = `<rect x="9.5" y="10.5" width="19" height="16.5" rx="3.2" fill="${palette.acc}" fill-opacity="0.22" stroke="${palette.fg}" stroke-width="1.8"/><path d="M13.8 16.3l3 2.5-3 2.5M19.2 21.5h4.8" stroke="${palette.fg}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>`;
  } else if (key === "code_reviewer") {
    glyph = `<circle cx="17.5" cy="17.5" r="6.5" fill="${palette.acc}" fill-opacity="0.24" stroke="${palette.fg}" stroke-width="1.8"/><path d="M22.3 22.3l5.2 5.2" stroke="${palette.fg}" stroke-width="2.2" stroke-linecap="round"/><path d="M15 17.6l1.8 1.8 3.5-3.6" stroke="${palette.fg}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`;
  } else if (key === "server") {
    glyph = `
      <rect x="9.5" y="10" width="19" height="7.5" rx="2.2" fill="${palette.acc}" fill-opacity="0.25" stroke="${palette.fg}" stroke-width="1.7"/>
      <rect x="9.5" y="20.5" width="19" height="7.5" rx="2.2" fill="${palette.acc}" fill-opacity="0.25" stroke="${palette.fg}" stroke-width="1.7"/>
      <circle cx="13.5" cy="13.8" r="1.4" fill="${palette.fg}" class="${isRunning ? "srv-led-1" : ""}"/>
      <circle cx="13.5" cy="24.2" r="1.4" fill="${palette.fg}" class="${isRunning ? "srv-led-2" : ""}"/>
      <path d="M18 13.8h6.5M18 24.2h6.5" stroke="${palette.fg}" stroke-width="1.7" stroke-linecap="round"/>
    `;
  } else if (key === "briefer") {
    glyph = `<path d="M20.5 9L12.5 20h5.8l-1 9L25.5 18h-5.8l.8-9z" fill="${palette.acc}" fill-opacity="0.32" stroke="${palette.fg}" stroke-width="1.75" stroke-linejoin="round"/>`;
  } else if (key === "result_auditor") {
    glyph = `<rect x="11" y="9.5" width="16" height="19" rx="2.6" fill="${palette.acc}" fill-opacity="0.24" stroke="${palette.fg}" stroke-width="1.8"/><path d="M14.5 14.5h9M14.5 18.5h6" stroke="${palette.fg}" stroke-width="1.7" stroke-linecap="round"/><path d="M15.5 23.2l2.1 2.1 4.2-4.3" stroke="${palette.fg}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>`;
  } else {
    glyph = `<circle cx="19" cy="19" r="9" fill="${palette.acc}" fill-opacity="0.24" stroke="${palette.fg}" stroke-width="1.8"/><circle cx="15.5" cy="16" r="1.5" fill="${palette.fg}"/><circle cx="19.5" cy="14.5" r="1.5" fill="${palette.fg}"/><circle cx="22.8" cy="17.5" r="1.5" fill="${palette.fg}"/><circle cx="16.5" cy="21.5" r="1.8" fill="${palette.fg}"/>`;
  }

  return `<g transform="translate(${x}, ${y})"><rect x="0" y="0" width="38" height="38" rx="10" fill="${palette.bg}" />${glyph}</g>`;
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

function computeSnapshotDigest(snap) {
  if (!snap || typeof snap !== "object") return "";
  const sel = snap.selected || {};
  const ov = snap.overview || {};
  return JSON.stringify({
    cid: snap.conversation_id,
    srv: snap.server_activity,
    tasks: (snap.tasks || []).map((t) => [t.task_dir, t.phase, t.bucket, t.attempt, t.waiting_confirm, t.has_results]),
    selDir: sel.task_dir,
    selPhase: sel.phase,
    selBriefAt: sel.brief_updated_at,
    selLogLen: (sel.log_tail || "").length,
    selWait: sel.waiting_confirm,
    ovBriefAt: ov.views?.brief_updated_at,
    roster: (snap.agent_system?.roster || []).map((a) => [a.key, a.badge, a.status, a.override_scope]),
    notice: snap.notice || "",
  });
}

async function persistSessionBinding(cid) {
  if (!cid) return;
  try {
    if (typeof app.setViewState === "function") {
      await app.setViewState({ conversation_id: cid });
    }
  } catch (_e) {}
}

function applySnapshot(snap, preserveScroll = false, fromBackgroundPoll = false) {
  if (!snap || typeof snap !== "object") return;
  if (snap.error) {
    state.error = String(snap.error);
    render(preserveScroll);
    return;
  }

  const newDigest = computeSnapshotDigest(snap);
  if (fromBackgroundPoll && state.initialLoaded && newDigest === state.lastDigest) {
    // 后台静默轮询数据未发生实质改变时绝不重建 DOM，彻底消除阅读时文字跳回顶部或选中丢失
    return;
  }
  state.lastDigest = newDigest;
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
    applySnapshot(res.structuredContent, preserveScroll, false);
  }
  return res;
}

async function openOverviewTab(targetTab) {
  state.notice = "";
  state.viewScope = "overview";
  state.tab = targetTab;
  render(false);
}

async function selectTaskAndOpenTab(taskDir, targetTab) {
  state.notice = "";
  state.viewScope = "task";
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

/* ==================== Tab 1: 架构（对称 2x4 宽通道零碰撞卡片图 + 纯净高亮服务器节点） ==================== */
function renderSvgEdgeLabel(cx, cy, text, width = 76) {
  const x = cx - width / 2;
  const y = cy - 9.5;
  return `
    <g class="edge-tag">
      <rect x="${x}" y="${y}" width="${width}" height="19" rx="9.5" class="edge-tag-bg" />
      <text x="${cx}" y="${cy + 3.5}" text-anchor="middle" class="edge-tag-txt">${esc(text)}</text>
    </g>
  `;
}

function renderArchitectureCanvas() {
  const amap = getAgentMap();
  const srv = state.serverActivity || { is_running: false };
  const isSrvRunning = Boolean(srv.is_running);

  // 对称 2x4 网格 (viewBox 0 0 640 482)：左列 x=20..256 (w=236)，中间 128px 宽阔连线通道，右列 x=384..620 (w=236)，行间距 44px
  const accentColor = {
    architect: "#4F46E5",
    co_pi: "#DC2626",
    engineer: "#059669",
    code_reviewer: "#7C3AED",
    briefer: "#0891B2",
    result_auditor: "#D97706",
    visual_designer: "#DB2777",
  };

  const agentLayout = [
    { key: "architect", x: 20, y: 16, w: 236, h: 80 },
    { key: "co_pi", x: 384, y: 16, w: 236, h: 80 },
    { key: "engineer", x: 20, y: 140, w: 236, h: 80 },
    { key: "code_reviewer", x: 384, y: 140, w: 236, h: 80 },
    { key: "briefer", x: 384, y: 264, w: 236, h: 80 },
    { key: "result_auditor", x: 20, y: 386, w: 236, h: 80 },
    { key: "visual_designer", x: 384, y: 386, w: 236, h: 80 },
  ];
  const srvBox = { x: 20, y: 264, w: 236, h: 80 };

  const edgeCls = (active, dashed = false) =>
    `edge ${dashed ? "edge-dash" : ""} ${active ? "edge-active" : ""}`.trim();

  const edgesSvg = `
    <!-- Row 1: 总架构师 <-> 红队 Co-PI -->
    <path d="M 256 48 L 384 48" class="${edgeCls(amap.architect?.status === "working")}" marker-end="url(#arr)" />
    <path d="M 384 65 L 256 65" class="${edgeCls(amap.co_pi?.status === "working", true)}" marker-end="url(#arr-soft)" />
    ${renderSvgEdgeLabel(320, 56, "红队互审 ≤3轮", 94)}

    <!-- Row 1 -> Row 2 Left: 总架构师 <-> 生信工程师 -->
    <path d="M 118 96 L 118 140" class="${edgeCls(amap.engineer?.status === "working")}" marker-end="url(#arr)" />
    <path d="M 158 140 L 158 96" class="edge edge-dash" marker-end="url(#arr-soft)" />
    ${renderSvgEdgeLabel(138, 118, "蓝图 / 10m代审", 104)}

    <!-- Row 2: 生信工程师 <-> 代码审核员 -->
    <path d="M 256 172 L 384 172" class="${edgeCls(amap.code_reviewer?.status === "working")}" marker-end="url(#arr)" />
    <path d="M 384 189 L 256 189" class="edge edge-dash" marker-end="url(#arr-soft)" />
    ${renderSvgEdgeLabel(320, 180, "审码验真 / 纠错", 102)}

    <!-- Row 2 Right -> Row 3 Left: 代码审核员 -> 计算服务器 -->
    <path d="M 502 220 C 502 243, 138 241, 138 264" class="${edgeCls(isSrvRunning)}" marker-end="url(#arr)" />
    ${renderSvgEdgeLabel(320, 242, "锁 SHA256 提交", 100)}

    <!-- Row 3: 计算服务器 -> 轻量总结员 -->
    <path d="M 256 304 L 384 304" class="${edgeCls(state.busyBrief, true)}" marker-end="url(#arr-soft)" />
    ${renderSvgEdgeLabel(320, 304, "实时探查总结", 88)}

    <!-- Row 3 Left -> Row 4 Left: 计算服务器 -> 结果归档员 -->
    <path d="M 138 344 L 138 386" class="${edgeCls(amap.result_auditor?.status === "working")}" marker-end="url(#arr)" />
    ${renderSvgEdgeLabel(138, 365, "探针与溯源终审", 102)}

    <!-- Row 4: 结果归档员 -> CNS 顶刊美工 -->
    <path d="M 256 426 L 384 426" class="${edgeCls(amap.visual_designer?.status === "working")}" marker-end="url(#arr)" />
    ${renderSvgEdgeLabel(320, 426, "多方案出图", 78)}
  `;

  const agentCardsSvg = agentLayout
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
      const isWork = a.status === "working";
      const acc = accentColor[n.key] || "#4F46E5";
      return `
        <g class="arch-node ${isSel ? "arch-sel" : ""} ${isWork ? "arch-work" : ""}" data-agent-node="${esc(n.key)}" tabindex="0" role="button" aria-label="${esc(a.cn_name)}">
          <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="12" class="arch-card" filter="url(#card-elev)" />
          <rect x="${n.x + 1}" y="${n.y + 12}" width="4" height="${n.h - 24}" rx="2" fill="${acc}" />
          ${renderArchBadgeSvg(n.key, n.x + 15, n.y + 21, false)}
          <text x="${n.x + 64}" y="${n.y + 32}" class="arch-title">${esc(a.cn_name)}</text>
          <rect x="${n.x + 63}" y="${n.y + 43}" width="${n.w - 78}" height="22" rx="6" class="arch-pill ${isCustom ? "arch-pill-custom" : ""}" />
          <text x="${n.x + 72}" y="${n.y + 58}" class="arch-badge">${esc(a.badge)}${isCustom ? " ★" : ""}</text>
        </g>
      `;
    })
    .join("\n");

  // 计算服务器节点：运行期清爽高亮，绝不展示具体任务名和作业 ID
  const serverCardSvg = `
    <g class="arch-node arch-srv ${isSrvRunning ? "arch-srv-on" : ""}" id="svg-server-node" tabindex="0" role="button" aria-label="计算服务器（点击跳转查看运行状态）">
      <rect x="${srvBox.x}" y="${srvBox.y}" width="${srvBox.w}" height="${srvBox.h}" rx="12" class="arch-card ${isSrvRunning ? "arch-card-run" : ""}" filter="${isSrvRunning ? "url(#srv-glow)" : "url(#card-elev)"}" />
      <rect x="${srvBox.x + 1}" y="${srvBox.y + 12}" width="4" height="${srvBox.h - 24}" rx="2" fill="${isSrvRunning ? "#10B981" : "#64748B"}" />
      ${renderArchBadgeSvg("server", srvBox.x + 15, srvBox.y + 21, isSrvRunning)}
      <text x="${srvBox.x + 64}" y="${srvBox.y + 32}" class="arch-title">计算服务器</text>
      <rect x="${srvBox.x + 63}" y="${srvBox.y + 43}" width="${srvBox.w - 78}" height="22" rx="6" class="arch-pill ${isSrvRunning ? "arch-pill-run" : ""}" />
      <text x="${srvBox.x + 72}" y="${srvBox.y + 58}" class="arch-badge ${isSrvRunning ? "arch-badge-run" : ""}">${isSrvRunning ? "正在运行 · 点击查看 ↗" : "待命 · 点击查看状态"}</text>
    </g>
  `;

  return `
    <div class="topo-wrap">
      <div class="topo-bar">
        <span class="muted-xs">点击任意角色调整模型与思考强度；服务器高亮时点击直达运行状态</span>
        ${
          (state.agentSystem?.roster || []).some((a) => a.override_scope !== "default")
            ? `<button type="button" id="btn-reset-all-agents" class="btn-xs">恢复推荐默认</button>`
            : ""
        }
      </div>
      <svg class="topo-svg" viewBox="0 0 640 482" preserveAspectRatio="xMidYMid meet" role="img" aria-label="多 Agent 协作架构图">
        <defs>
          <filter id="card-elev" x="-6%" y="-6%" width="112%" height="118%">
            <feDropShadow dx="0" dy="2" stdDeviation="2.5" flood-color="#0f172a" flood-opacity="0.07" />
          </filter>
          <filter id="srv-glow" x="-12%" y="-12%" width="124%" height="128%">
            <feDropShadow dx="0" dy="0" stdDeviation="5" flood-color="#10b981" flood-opacity="0.32" />
          </filter>
          <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-fill" />
          </marker>
          <marker id="arr-soft" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-muted" />
          </marker>
        </defs>
        ${edgesSvg}
        ${agentCardsSvg}
        ${serverCardSvg}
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
      ? "当前任务覆盖"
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
          <div class="muted-xs">生效模型: <code>${esc(agent.resolved_cli_model)}</code></div>
        </div>
        ${
          agent.override_scope !== "default"
            ? `<button type="button" class="btn-xs" id="btn-reset-agent" data-agent="${esc(agent.key)}" ${isBusy ? "disabled" : ""}>恢复默认 (${esc(agent.default_model)}·${esc(agent.default_thinking)})</button>`
            : ""
        }
      </div>
      <p class="ins-duty">${esc(agent.duty)}</p>
      <div class="picker-grid">
        <div class="picker-row">
          <span class="picker-lbl">生效范围</span>
          <div class="seg-group">
            <button type="button" class="seg-btn ${state.editScope === "global" ? "seg-on" : ""}" data-set-scope="global">全局默认</button>
            <button type="button" class="seg-btn ${state.editScope === "task" ? "seg-on" : ""}" data-set-scope="task" ${!state.selected ? "disabled" : ""}>仅当前任务</button>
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

/* ==================== Tab 2: 全局地图（总览含三选项 + 四态排序：正在运行 -> 未启动 -> 已完成 -> 错误） ==================== */
function renderMasterDetailMapTab() {
  const ov = state.overview || {};
  const counts = ov.counts || { total: 0, running: 0, not_started: 0, completed: 0, error: 0 };

  if (!state.tasks.length) {
    return `
      <section class="card empty-card">
        <div class="ins-cn">正在监听当前会话的分析任务</div>
        <p class="muted">本面板仅主动探测并展示<strong>当前会话内</strong>的任务。开始立项或执行后将在此呈现总-分全局地图。</p>
      </section>
    `;
  }

  const masterCard = `
    <section class="card master-card">
      <div class="master-badge-row">
        <span class="status-chip tone-info">${uiIcon("map", 13)} 总览 · 当前会话课题</span>
        ${
          ov.project_map_uri
            ? `<button type="button" class="btn-xs" data-uri="${esc(ov.project_map_uri)}" data-path="${esc(ov.project_map_path)}">PROJECT_MAP.md</button>`
            : ""
        }
      </div>
      <div class="master-title">${esc(ov.project_name || "当前会话分析课题")}</div>
      ${ov.scientific_goal ? `<p class="master-goal">${formatInlineMd(ov.scientific_goal)}</p>` : ""}
      <div class="kpi-row">
        <span class="kpi-pill kpi-run">正在运行 <strong>${counts.running}</strong></span>
        <span class="kpi-pill">未启动 <strong>${counts.not_started}</strong></span>
        <span class="kpi-pill kpi-ok">已完成 <strong>${counts.completed}</strong></span>
        <span class="kpi-pill ${counts.error ? "kpi-err" : ""}">错误 <strong>${counts.error}</strong></span>
      </div>
      ${
        ov.project_map_text
          ? `
          <div class="pm-toggle-row">
            <button type="button" id="btn-toggle-pm" class="btn-xs">
              ${state.showFullProjectMap ? "收起 PROJECT_MAP.md ▲" : "展开 PROJECT_MAP.md ▼"}
            </button>
          </div>
          ${state.showFullProjectMap ? `<div class="md-box" data-scroll-key="pm-full">${renderMarkdownLite(ov.project_map_text)}</div>` : ""}
        `
          : ""
      }
      <div class="subtask-actions">
        <button type="button" class="act-option" data-overview-jump="code">
          ${uiIcon("code", 14)} <span>代码查看</span>
        </button>
        <button type="button" class="act-option ${counts.running > 0 ? "act-option-run" : ""}" data-overview-jump="status">
          ${uiIcon("status", 14)} <span>任务状态</span>
        </button>
        <button type="button" class="act-option ${(ov.present_html_files || []).length || counts.completed > 0 ? "act-option-ok" : ""}" data-overview-jump="result">
          ${uiIcon("result", 14)} <span>结果查看</span>
        </button>
      </div>
    </section>
  `;

  // 按四态分组展示（后端已按 正在运行 -> 未启动 -> 已完成 -> 错误 严格排序）
  const subCards = state.tasks
    .map((t) => {
      const bmeta = bucketMeta(t.bucket);
      const isExpanded = state.expandedTaskDir === t.task_dir || state.tasks.length === 1;
      const isCurrent = state.viewScope === "task" && state.selected?.task_dir === t.task_dir;
      const envTag = t.backend === "lrw" ? `服务器 · ${t.workspace}` : t.backend === "local" ? "本地执行" : "待定环境";
      return `
        <article class="card subtask-card ${isCurrent ? "subtask-active" : ""}">
          <div class="subtask-main" data-toggle-task="${esc(t.task_dir)}" role="button" tabindex="0">
            <div class="subtask-top">
              <div class="subtask-left">
                <span class="stage-tag stage-${esc(t.bucket)}">${esc(t.stage_tag)}</span>
                <span class="subtask-name">${esc(t.name)}</span>
              </div>
              <span class="status-chip tone-${esc(bmeta.tone)}">${uiIcon(bmeta.icon, 13)} ${esc(bmeta.label)}</span>
            </div>
            <p class="subtask-sum">${formatInlineMd(t.summary)}</p>
            <div class="subtask-meta">
              <span class="meta-pill">${esc(envTag)}</span>
              <span class="meta-pill ${t.co_pi_done ? "meta-ok" : ""}">Co-PI ${t.co_pi_done ? "✓" : "待进行"}</span>
              ${t.bucket === "error" ? `<span class="meta-pill meta-err">原因: ${esc(t.phase)}</span>` : ""}
              ${t.present_html_count > 0 ? `<span class="meta-pill meta-pink">HTML 汇报 ×${t.present_html_count}</span>` : ""}
            </div>
          </div>
          ${
            isExpanded
              ? `
            <div class="subtask-actions">
              <button type="button" class="act-option" data-task-jump="${esc(t.task_dir)}" data-target-tab="code">
                ${uiIcon("code", 14)} <span>代码查看</span>
              </button>
              <button type="button" class="act-option ${t.bucket === "running" ? "act-option-run" : ""}" data-task-jump="${esc(t.task_dir)}" data-target-tab="status">
                ${uiIcon("status", 14)} <span>任务状态</span>
              </button>
              <button type="button" class="act-option ${t.has_results ? "act-option-ok" : ""}" data-task-jump="${esc(t.task_dir)}" data-target-tab="result">
                ${uiIcon("result", 14)} <span>结果查看</span>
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
      <span class="muted-xs">分项任务（按 正在运行 → 未启动 → 已完成 → 错误 排序，点击展开查看项）</span>
    </div>
    <div class="sublist-grid">${subCards}</div>
  `;
}

/* 详情页顶部极简一行目标定位栏（删除全部冗余任务切换胶囊墙） */
function renderTargetHeaderBar() {
  if (state.viewScope === "overview") {
    const ov = state.overview || {};
    const v = ov.views || {};
    const desc = v.is_running_only
      ? `总览（正在运行的 ${v.focus_count || 0} 个任务）`
      : `总览（项目汇总 · ${v.focus_count || 0} 个任务）`;
    return `
      <div class="target-bar">
        <button type="button" class="btn-xs" data-tab="map">← 全局地图</button>
        <span class="target-name">${esc(desc)}</span>
      </div>
    `;
  }
  if (!state.selected) return "";
  const bmeta = bucketMeta(state.selected.bucket);
  return `
    <div class="target-bar">
      <button type="button" class="btn-xs" data-tab="map">← 全局地图</button>
      <div class="target-right">
        <span class="target-name">${esc(state.selected.name)}</span>
        <span class="status-chip tone-${esc(bmeta.tone)}">${esc(bmeta.label)}</span>
      </div>
    </div>
  `;
}

function renderConfirmGateBanner() {
  if (state.viewScope === "overview") return "";
  const sel = state.selected;
  if (!sel || !sel.waiting_confirm) return "";
  const curRemain = getRemainingConfirmSec();
  return `
    <section class="card card-warn">
      <div class="ins-head">
        <div class="ins-title-row">
          <span class="ins-cn">等待确认代码方案</span>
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
          <input id="inp-revise" class="inp" type="text" placeholder="输入具体修改意见后按回车或点击打回..." />
          <button type="button" id="btn-revise" class="btn btn-warn" ${state.busyConfirm ? "disabled" : ""}>打回修改</button>
        </div>
      </div>
    </section>
  `;
}

/* 单个任务的「有效代表性命令 + 自写脚本目的/参数/原理」卡片渲染（供单任务与总览共用） */
function renderSingleCodeDigestCard(cv, scrollKeyPrefix) {
  const effCmds = cv.effective_commands || [];
  const customScripts = cv.custom_scripts || [];
  const allPills = (cv.all_scripts || [])
    .map(
      (s) =>
        `<button type="button" class="file-pill" data-uri="${esc(s.uri)}" data-path="${esc(s.path)}">${uiIcon("code", 12)} ${esc(s.label)} (${s.lines}行)</button>`
    )
    .join("");

  const customBlocks = customScripts
    .map(
      (cs) => `
      <div class="cscript-card">
        <div class="cscript-head">
          <button type="button" class="file-pill" data-uri="${esc(cs.uri)}" data-path="${esc(cs.path)}">${uiIcon("code", 12)} ${esc(cs.label)}</button>
          <span class="muted-xs">${cs.lines} 行${cs.sha ? ` · <code>${esc(cs.sha)}</code>` : ""}</span>
        </div>
        <div class="cscript-row"><strong>主要目的：</strong>${formatInlineMd(cs.purpose)}</div>
        ${
          (cs.io_hints || []).length || (cs.params || []).length
            ? `<div class="cscript-row"><strong>输入输出与关键参数：</strong>${[...(cs.io_hints || []), ...(cs.params || [])]
                .map((x) => `<code class="ic">${esc(x)}</code>`)
                .join(" ")}</div>`
            : ""
        }
        ${
          (cs.logic_points || []).length
            ? `<div class="cscript-row"><strong>功能实现原理与逻辑：</strong>` +
              `<div class="cscript-logic">${cs.logic_points.map((lp) => `<div class="li"><span class="dot">•</span><span>${formatInlineMd(lp)}</span></div>`).join("")}</div></div>`
            : ""
        }
      </div>`
    )
    .join("");

  return `
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("code", 16)}
          <span class="ins-cn">${esc(cv.task_name || "代表性有效代码与逻辑")}</span>
        </div>
        <span class="status-chip ${cv.reviewer_verified ? "tone-ok" : "tone-muted"}">${esc(cv.version_badge || "代码方案")}${cv.sha_short ? ` · ${esc(cv.sha_short)}` : ""}</span>
      </div>

      ${
        cv.walkthrough_md
          ? `
          <div class="subsec-lbl">工程师生成 · 代码审核员验真摘要</div>
          <div class="md-box md-box-tall" data-scroll-key="${esc(scrollKeyPrefix)}-wt">${renderMarkdownLite(cv.walkthrough_md)}</div>
        `
          : ""
      }

      ${
        effCmds.length
          ? `
          <div class="subsec-lbl">核心工具代表性有效命令</div>
          <pre class="cb">${esc(effCmds.join("\n"))}</pre>
        `
          : ""
      }

      ${
        customBlocks
          ? `
          <div class="subsec-lbl">自写脚本目的、参数与实现逻辑</div>
          <div class="cscript-list">${customBlocks}</div>
        `
          : ""
      }

      ${
        !cv.has_code
          ? `<p class="muted">该任务尚未生成可执行脚本。</p>`
          : allPills
          ? `<div class="files-wrap" style="margin-top:10px;">${allPills}</div>`
          : ""
      }
    </section>
  `;
}

/* ==================== Tab 3: 代码查看 ==================== */
function renderCodeViewTab() {
  if (state.viewScope === "overview") {
    const items = state.overview?.views?.code_items || [];
    if (!items.length) {
      return `${renderTargetHeaderBar()}<div class="card"><p class="muted">当前没有正在运行或已生成代码的任务。</p></div>`;
    }
    return `${renderTargetHeaderBar()}${items.map((cv, idx) => renderSingleCodeDigestCard(cv, `ov-code-${idx}`)).join("")}`;
  }

  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">请先在「全局地图」选择一个任务。</p></div>`;
  }
  return `
    ${renderTargetHeaderBar()}
    ${renderConfirmGateBanner()}
    ${renderSingleCodeDigestCard(sel.code_view || {}, `task-code-${sel.name}`)}
  `;
}

/* ==================== Tab 4: 任务状态（简洁“状态总结” + 回车立即刷新 + 远程实时探查 + 防跳顶） ==================== */
function renderBriefCard(briefText, briefUpdatedAt, scrollKey) {
  const briefAgent = (state.agentSystem?.roster || []).find((a) => a.key === "briefer");
  const briefBadge = briefAgent ? briefAgent.badge : "Helium · Low";
  return `
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("status", 16)}
          <span class="ins-cn">状态总结</span>
          <button type="button" class="pill-link" data-jump-agent="briefer" title="点击调整总结员模型">${esc(briefBadge)}</button>
        </div>
        ${briefUpdatedAt ? `<span class="muted-xs">${esc(briefUpdatedAt)}</span>` : ""}
      </div>
      <div class="row-gap">
        <input id="inp-brief-q" class="inp" type="text" placeholder="输入想了解的运行进展或指标，按回车直接刷新..." />
        <button type="button" id="btn-brief" class="btn btn-primary" ${state.busyBrief ? "disabled" : ""}>
          ${state.busyBrief ? "探查总结中..." : "刷新"}
        </button>
      </div>
      ${
        briefText
          ? `<div class="md-box md-box-tall" data-scroll-key="${esc(scrollKey)}">${renderMarkdownLite(briefText)}</div>`
          : `<p class="muted" style="margin-top:8px;">点击「刷新」或输入问题按回车，将实时连接服务器探查最新状态并汇总。</p>`
      }
    </section>
  `;
}

function renderTaskStatusTab() {
  if (state.viewScope === "overview") {
    const v = state.overview?.views || {};
    const sItems = v.status_items || [];
    const cards = sItems
      .map(
        (it, i) => `
        <div class="ov-stat-item">
          <div class="ov-stat-head">
            <strong>${esc(it.name)}</strong>
            <span class="muted-xs">${esc(it.backend)} · ${esc(it.workspace)}${it.handle_id !== "-" ? ` · #${esc(it.handle_id)}` : ""}${it.compute_node !== "-" ? ` @ ${esc(it.compute_node)}` : ""}</span>
          </div>
          ${it.log_tail ? `<pre class="cb log-cb" data-scroll-key="ov-log-${i}">${esc(it.log_tail)}</pre>` : ""}
        </div>`
      )
      .join("");

    return `
      ${renderTargetHeaderBar()}
      ${renderBriefCard(v.brief_text || "", v.brief_updated_at || "", "ov-brief-box")}
      <section class="card">
        <div class="ins-head">
          <span class="ins-cn">${v.is_running_only ? "全部正在运行任务实时句柄与日志" : "任务运行句柄概览"}</span>
        </div>
        <div class="ov-stat-list">${cards || '<p class="muted">当前暂无运行中的任务。</p>'}</div>
      </section>
    `;
  }

  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">请先在「全局地图」选择一个任务。</p></div>`;
  }
  const bmeta = bucketMeta(sel.bucket);

  return `
    ${renderTargetHeaderBar()}
    ${renderConfirmGateBanner()}
    ${renderBriefCard(sel.brief_text || "", sel.brief_updated_at || "", `task-brief-${sel.name}`)}
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("server", 16)}
          <span class="ins-cn">运行环境与质控状态</span>
        </div>
        <span class="status-chip tone-${esc(bmeta.tone)}">${esc(bmeta.label)} · 第 ${sel.attempt || 0} 轮</span>
      </div>
      <div class="status-facts">
        <div class="fact-box">
          <span class="fact-lbl">执行后端</span>
          <span class="fact-val">${esc(sel.backend)} · ${esc(sel.workspace)}</span>
        </div>
        <div class="fact-box">
          <span class="fact-lbl">作业句柄 / 节点</span>
          <span class="fact-val">${sel.handle_id !== "-" ? `#${esc(sel.handle_id)}` : "未提交"}${sel.compute_node !== "-" ? ` @ ${esc(sel.compute_node)}` : ""}</span>
        </div>
        <div class="fact-box">
          <span class="fact-lbl">Co-PI 预审</span>
          <span class="fact-val ${sel.co_pi_done ? "txt-ok" : ""}">${sel.co_pi_done ? "✓ 已完成" : "待进行"}</span>
        </div>
        <div class="fact-box">
          <span class="fact-lbl">代码锁 & 溯源</span>
          <span class="fact-val ${sel.sha_locked ? "txt-ok" : ""}">${sel.sha_locked ? "✓ 已锁 SHA" : "待锁定"}${sel.provenance_ready ? " · ✓ 已存证" : ""}</span>
        </div>
      </div>
      ${
        sel.escalation_text && sel.bucket === "error"
          ? `<div class="subsec-lbl">异常 / 熔断诊断记录</div><div class="md-box" data-scroll-key="esc-${esc(sel.name)}">${renderMarkdownLite(sel.escalation_text)}</div>`
          : ""
      }
      ${
        sel.log_tail
          ? `<div class="subsec-lbl">最近日志摘要</div><pre class="cb log-cb" data-scroll-key="log-${esc(sel.name)}">${esc(sel.log_tail)}</pre>`
          : ""
      }
    </section>
  `;
}

/* ==================== Tab 5: 结果查看（支持总览与单任务 + present-html 演示稿） ==================== */
function renderHtmlReportSection(htmlFiles) {
  if (!htmlFiles || !htmlFiles.length) return "";
  return `
    <section class="card html-showcase-card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("html", 16)}
          <span class="ins-cn">Present-HTML 汇报与额外结果文件</span>
        </div>
        <span class="muted-xs">共 ${htmlFiles.length} 份</span>
      </div>
      <div class="html-list">
        ${htmlFiles
          .map(
            (h) => `
            <div class="html-row">
              <div>
                <div class="html-name">${esc(h.label)}</div>
                <div class="muted-xs">${h.size_kb} KB · 静态 HTML 汇报稿</div>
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
  `;
}

function renderResultViewTab() {
  if (state.viewScope === "overview") {
    const ov = state.overview || {};
    const htmls = ov.present_html_files || [];
    const comp = ov.views?.completed_results || [];
    return `
      ${renderTargetHeaderBar()}
      ${renderHtmlReportSection(htmls)}
      ${
        comp.length
          ? comp
              .map(
                (c, i) => `
              <section class="card">
                <div class="ins-head">
                  <span class="ins-cn">${esc(c.name)} · 已归档结论</span>
                  <button type="button" class="btn-xs" data-uri="${esc(c.uri)}" data-path="${esc(c.path)}">打开 README.md</button>
                </div>
                <div class="md-box" data-scroll-key="ov-res-${i}">${renderMarkdownLite(c.excerpt)}</div>
              </section>`
              )
              .join("")
          : `<section class="card"><p class="muted">当前正在运行的任务尚未进入终审归档；你可在上方打开项目已有 HTML 汇报，或切至「任务状态」查看实时运行进展。</p></section>`
      }
    `;
  }

  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">请先在「全局地图」选择一个任务。</p></div>`;
  }
  const rv = sel.result_view || {};
  const htmlFiles = rv.present_html_files || [];
  const figs = rv.figures || [];

  if (!rv.ready) {
    const bmeta = bucketMeta(sel.bucket);
    return `
      ${renderTargetHeaderBar()}
      <section class="card empty-card">
        <div class="ins-cn">该任务尚未产出归档结果（当前：${esc(bmeta.label)}）</div>
        <p class="muted">任务运行完成并通过终审后，将在此展示文字结论、核心图表及 <code>present-html</code> 生成的结果文件。</p>
        <div style="margin-top:8px;">
          <button type="button" class="btn btn-primary" data-tab="status">查看任务状态 →</button>
        </div>
      </section>
    `;
  }

  const previewFigs = figs.filter((f) => f.preview_data_uri);
  const figPills = figs
    .map(
      (f) =>
        `<button type="button" class="file-pill" data-uri="${esc(f.uri)}" data-path="${esc(f.path)}">${uiIcon("result", 12)} ${esc(f.label)} (${esc(f.ext)})</button>`
    )
    .join("");

  const figsSection = figs.length
    ? `
      <section class="card">
        <div class="ins-head">
          <span class="ins-cn">核心统计图表</span>
          <span class="muted-xs">点击文件名在侧栏查看原图</span>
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
    ${renderTargetHeaderBar()}
    ${renderHtmlReportSection(htmlFiles)}
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("result", 16)}
          <span class="ins-cn">文字结果与科学结论</span>
        </div>
        <span class="muted-xs">${esc(rv.source_label || "")}</span>
      </div>
      <div class="md-box md-box-tall" data-scroll-key="res-md-${esc(sel.name)}">${
        rv.conclusion_md
          ? renderMarkdownLite(rv.conclusion_md)
          : '<p class="muted">已完成运行，可点击下方归档文件查看产出明细。</p>'
      }</div>
      ${docPills ? `<div class="files-wrap" style="margin-top:9px;">${docPills}</div>` : ""}
    </section>
    ${figsSection}
  `;
}

function render(preserveScroll = false) {
  const root = document.getElementById("app");
  if (!root) return;

  // 保存窗口滚动位置、所有内部滚动容器 scrollTop 以及输入框未提交草稿，彻底杜绝文字自动跳回开头
  const prevWinY = preserveScroll ? window.scrollY : 0;
  const savedScrollMap = {};
  if (preserveScroll) {
    document.querySelectorAll("[data-scroll-key]").forEach((el) => {
      savedScrollMap[el.getAttribute("data-scroll-key")] = el.scrollTop;
    });
  }
  const draftBriefQ = document.getElementById("inp-brief-q")?.value ?? "";
  const draftRevise = document.getElementById("inp-revise")?.value ?? "";

  const srv = state.serverActivity || { is_running: false };
  const roster = state.agentSystem?.roster || [];
  const activeAgent = roster.find((a) => a.key === state.inspectedAgentKey) || roster[0];
  const warnings = state.agentSystem?.warnings || [];
  const ov = state.overview || {};

  let tabContent = "";
  if (state.tab === "arch") {
    tabContent = `
      ${warnings.map((w) => `<div class="banner banner-warn">${esc(w)}</div>`).join("")}
      ${renderArchitectureCanvas()}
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
  const anyResults = state.tasks.some((t) => t.has_results) || (ov.present_html_files || []).length > 0;

  root.innerHTML = `
    <header class="hdr">
      <div class="hdr-top">
        <div class="brand-session">
          <span class="brand-dot"></span>
          <span class="session-title">${esc(ov.project_name || "当前会话")}</span>
          <span class="muted-xs">(${state.tasks.length} 项)</span>
        </div>
        <div class="hdr-right">
          ${
            srv.is_running
              ? `<button type="button" class="srv-top-pill" id="btn-top-server" title="点击查看服务器运行状态">${uiIcon("server", 12)} 运行中</button>`
              : ""
          }
          <button type="button" id="btn-live" class="live-btn ${state.liveFollow ? "live-on" : ""}" title="自动同步当前会话状态">
            <span class="live-dot"></span>Live
          </button>
        </div>
      </div>
      ${state.notice ? `<div class="banner banner-ok">${esc(state.notice)}</div>` : ""}
      ${state.error ? `<div class="banner banner-err">${esc(state.error)}</div>` : ""}
      <nav class="tabs" role="tablist">
        <button type="button" class="tab ${state.tab === "arch" ? "tab-on" : ""}" data-tab="arch">
          ${uiIcon("arch", 13)} 架构
        </button>
        <button type="button" class="tab ${state.tab === "map" ? "tab-on" : ""}" data-tab="map">
          ${uiIcon("map", 13)} 全局地图<span class="tab-cnt">${state.tasks.length}</span>
        </button>
        <button type="button" class="tab ${state.tab === "code" ? "tab-on" : ""}" data-tab="code">
          ${uiIcon("code", 13)} 代码查看
        </button>
        <button type="button" class="tab ${state.tab === "status" ? "tab-on" : ""}" data-tab="status">
          ${uiIcon("status", 13)} 任务状态${anyWaiting || srv.is_running ? '<span class="attn-dot"></span>' : ""}
        </button>
        <button type="button" class="tab ${state.tab === "result" ? "tab-on" : ""}" data-tab="result">
          ${uiIcon("result", 13)} 结果查看${anyResults ? '<span class="ok-dot"></span>' : ""}
        </button>
      </nav>
    </header>
    <main class="main">
      ${tabContent}
    </main>
  `;

  if (draftBriefQ && document.getElementById("inp-brief-q")) {
    document.getElementById("inp-brief-q").value = draftBriefQ;
  }
  if (draftRevise && document.getElementById("inp-revise")) {
    document.getElementById("inp-revise").value = draftRevise;
  }

  bindEvents();

  if (preserveScroll) {
    document.querySelectorAll("[data-scroll-key]").forEach((el) => {
      const k = el.getAttribute("data-scroll-key");
      if (k && typeof savedScrollMap[k] === "number") {
        el.scrollTop = savedScrollMap[k];
      }
    });
    window.scrollTo(0, prevWinY);
  }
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

function jumpFromServerNode() {
  const srv = state.serverActivity || {};
  if (srv.jump_scope === "overview") {
    openOverviewTab("status");
  } else if (srv.target_task_dir) {
    selectTaskAndOpenTab(srv.target_task_dir, "status");
  } else {
    state.tab = "status";
    render(false);
  }
}

async function triggerBriefRefresh() {
  const qEl = document.getElementById("inp-brief-q");
  const q = qEl ? qEl.value.trim() : "";
  const isOv = state.viewScope === "overview";
  if (!isOv && !state.selected) return;
  state.busyBrief = true;
  state.notice = "";
  render(true);
  try {
    await callAppTool(
      "panel_run_brief",
      {
        scope: isOv ? "overview" : "task",
        task_dir: state.selected?.task_dir || "",
        question: q,
      },
      true
    );
    const afterQ = document.getElementById("inp-brief-q");
    if (afterQ) afterQ.value = "";
  } catch (e) {
    state.error = e.message;
  } finally {
    state.busyBrief = false;
    render(true);
  }
}

async function triggerReviseSubmit() {
  if (!state.selected) return;
  const inp = document.getElementById("inp-revise");
  const msg = inp ? inp.value.trim() : "";
  if (!msg) {
    state.error = "请先输入对代码方案的具体修改要求。";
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
    const afterInp = document.getElementById("inp-revise");
    if (afterInp) afterInp.value = "";
  } catch (e) {
    state.error = e.message;
  } finally {
    state.busyConfirm = false;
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

  const svgSrv = document.getElementById("svg-server-node");
  if (svgSrv) {
    svgSrv.onclick = jumpFromServerNode;
    svgSrv.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        jumpFromServerNode();
      }
    };
  }

  const topSrv = document.getElementById("btn-top-server");
  if (topSrv) topSrv.onclick = jumpFromServerNode;

  document.querySelectorAll("[data-overview-jump]").forEach((btn) => {
    btn.onclick = () => openOverviewTab(btn.getAttribute("data-overview-jump"));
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
  if (btnRevise) btnRevise.onclick = triggerReviseSubmit;

  const inpRevise = document.getElementById("inp-revise");
  if (inpRevise) {
    inpRevise.onkeydown = (ev) => {
      if (ev.key === "Enter" && !ev.isComposing && !state.busyConfirm) {
        ev.preventDefault();
        triggerReviseSubmit();
      }
    };
  }

  const btnBrief = document.getElementById("btn-brief");
  if (btnBrief) btnBrief.onclick = triggerBriefRefresh;

  const inpBriefQ = document.getElementById("inp-brief-q");
  if (inpBriefQ) {
    inpBriefQ.onkeydown = (ev) => {
      if (ev.key === "Enter" && !ev.isComposing && !state.busyBrief) {
        ev.preventDefault();
        triggerBriefRefresh();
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

// 4s zero-token quiet Live sync (skips DOM rebuild if snapshot unchanged or user is typing/selecting text)
setInterval(async () => {
  if (!state.liveFollow || !state.initialLoaded || state.busyBrief || state.busyConfirm || state.busyModelKey) return;
  const activeTag = document.activeElement?.tagName;
  if (activeTag === "INPUT" || activeTag === "TEXTAREA" || activeTag === "SELECT") return;
  const selText = typeof window.getSelection === "function" ? String(window.getSelection() || "") : "";
  if (selText.length > 0) return;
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
      applySnapshot(res.structuredContent, true, true);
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
  if (result?.structuredContent) applySnapshot(result.structuredContent, false, false);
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
