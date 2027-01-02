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
  { name: "LRW Bio Session Panel", version: "1.6.0" },
  {},
  { autoResize: false, webMcpBridge: false }
);

let state = {
  tab: "arch", // "arch" | "map" | "code" | "status" | "result"
  viewScope: "task", // "task" | "overview"
  conversationId: "",
  cidConfirmed: false,
  agentLockedCid: false, // true only when explicitly bound by conversation's own agent toolinput/hostContext
  showProjectPicker: false,
  hostProjectId: "",
  candidateSessions: [],
  overview: null,
  serverActivity: null,
  tasks: [],
  selected: null,
  taskDetailCache: {},
  filePreview: null, // { label, path, uri, ext, size_kb, content }
  filePreviewCache: {},
  busyFilePath: "",
  expandedTaskDir: "",
  showFullProjectMap: false,
  pipeline: null,
  agentSystem: null,
  inspectedAgentKey: "architect",
  agentPaneMode: "output", // "output" | "model" (default click shows role output)
  mapFilter: "all", // "all" | "running" | "not_started" | "completed" | "error"
  resultFilter: "all", // "all" | "running" | "not_started" | "completed" | "error"
  editScope: "global", // "global" | "task"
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

const AGENT_OUTPUT_LABEL = {
  architect: "蓝图",
  co_pi: "评议",
  engineer: "代码",
  code_reviewer: "核验",
  briefer: "简报",
  result_auditor: "归档",
  visual_designer: "图稿",
};

function getAgentOutputLabel(key) {
  return AGENT_OUTPUT_LABEL[key] || "产出";
}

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

/* ==================== GFM 完整 Markdown 渲染（支持表格、分级列表、链接、行内代码、标题 H1-H5、Diff） ==================== */
function formatInlineMd(rawLine) {
  const codeSpans = [];
  let s = String(rawLine ?? "").replace(/`([^`]+)`/g, (_m, c) => {
    const idx = codeSpans.length;
    codeSpans.push(`<code class="ic">${esc(c)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  const linkSpans = [];
  s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_m, lbl, href) => {
    const idx = linkSpans.length;
    const cleanHref = href.trim();
    if (cleanHref.startsWith("file:///")) {
      linkSpans.push(`<button type="button" class="md-link" data-ext-uri="${esc(cleanHref)}">${esc(lbl)}</button>`);
    } else {
      linkSpans.push(`<span class="txt-ok"><strong>${esc(lbl)}</strong></span>`);
    }
    return `\u0000LINK${idx}\u0000`;
  });

  let out = esc(s);
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/(^|[\s(])\*([^*]+)\*(?=[\s).,;:!?]|$)/g, "$1<em>$2</em>");
  out = out.replace(/\u0000LINK(\d+)\u0000/g, (_m, i) => linkSpans[Number(i)] || "");
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_m, i) => codeSpans[Number(i)] || "");
  return out;
}

function splitPipeRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

function isTableSeparatorRow(line) {
  const t = line.trim();
  if (!t.includes("|") || !t.includes("-")) return false;
  const cells = splitPipeRow(t);
  return cells.length >= 2 && cells.every((c) => /^:?-{2,}:?$/.test(c));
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

  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const t = raw.trim();
    if (t.startsWith("```")) {
      if (inCode) flushCode();
      else {
        inCode = true;
        codeLang = t.slice(3).trim().toLowerCase();
        codeBuf = [];
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(raw);
      continue;
    }

    // GFM 表格解析
    if (t.includes("|") && i + 1 < lines.length && isTableSeparatorRow(lines[i + 1])) {
      const headers = splitPipeRow(t);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|") && !lines[i].trim().startsWith("```")) {
        bodyRows.push(splitPipeRow(lines[i]));
        i++;
      }
      i--;
      const ths = headers.map((h) => `<th>${formatInlineMd(h)}</th>`).join("");
      const trs = bodyRows
        .map((r) => `<tr>${headers.map((_h, ci) => `<td>${formatInlineMd(r[ci] ?? "")}</td>`).join("")}</tr>`)
        .join("");
      html.push(`<div class="md-tbl-wrap"><table class="md-tbl"><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`);
      continue;
    }

    if (!t) {
      html.push('<div class="sp4"></div>');
      continue;
    }
    if (/^(?:---|\*\*\*|___)$/.test(t)) {
      html.push('<hr class="sep" />');
      continue;
    }
    const mHead = t.match(/^(#{1,5})\s+(.+)$/);
    if (mHead) {
      const lvl = Math.min(5, mHead[1].length);
      html.push(`<h${lvl}>${formatInlineMd(mHead[2])}</h${lvl}>`);
      continue;
    }
    if (t.startsWith(">")) {
      html.push(`<blockquote class="bq">${formatInlineMd(t.replace(/^>\s?/, ""))}</blockquote>`);
      continue;
    }

    const indentSpaces = (raw.match(/^(\s*)/)?.[1]?.length || 0);
    const padPx = Math.min(36, Math.floor(indentSpaces / 2) * 12);

    const mUl = t.match(/^[-*•]\s+(.+)$/);
    if (mUl) {
      html.push(`<div class="li" style="padding-left:${padPx}px;"><span class="dot">•</span><span>${formatInlineMd(mUl[1])}</span></div>`);
      continue;
    }
    const mOl = t.match(/^(\d+[.)])\s+(.+)$/);
    if (mOl) {
      html.push(`<div class="li" style="padding-left:${padPx}px;"><span class="ol-num">${esc(mOl[1])}</span><span>${formatInlineMd(mOl[2])}</span></div>`);
      continue;
    }
    html.push(`<p>${formatInlineMd(t)}</p>`);
  }
  flushCode();
  return html.join("\n");
}

function computeSnapshotDigest(snap) {
  if (!snap || typeof snap !== "object") return "";
  const sel = snap.selected || {};
  const ov = snap.overview || {};
  const aoKeys = Object.entries(sel.agent_outputs || {}).map(([k, v]) => [
    k,
    v.has_output,
    v.status_badge,
    (v.files || []).length,
    (v.sections || []).length,
  ]);
  return JSON.stringify({
    cid: snap.conversation_id,
    cidConf: snap.cid_confirmed,
    cands: (snap.candidate_sessions || []).map((c) => [c.conversation_id, c.running_count, c.task_count]),
    srv: snap.server_activity,
    tasks: (snap.tasks || []).map((t) => [t.task_dir, t.phase, t.bucket, t.attempt, t.waiting_confirm, t.has_results]),
    selDir: sel.task_dir,
    selPhase: sel.phase,
    selBriefAt: sel.brief_updated_at,
    selLogLen: (sel.log_tail || "").length,
    selWait: sel.waiting_confirm,
    aoKeys,
    ovBriefAt: ov.views?.brief_updated_at,
    roster: (snap.agent_system?.roster || []).map((a) => [a.key, a.badge, a.status, a.override_scope]),
    notice: snap.notice || "",
  });
}

async function persistSessionBinding(cid, agentLocked = false) {
  if (!cid) return;
  try {
    if (typeof app.setViewState === "function") {
      await app.setViewState({ conversation_id: cid, cid_confirmed: true, agent_locked: agentLocked });
    }
  } catch (_e) {}
}

function extractHostContextHints(ctx) {
  if (!ctx || typeof ctx !== "object") return;
  if (ctx.viewState && typeof ctx.viewState === "object") {
    if (ctx.viewState.conversation_id && ctx.viewState.cid_confirmed) {
      state.conversationId = String(ctx.viewState.conversation_id);
      state.cidConfirmed = true;
      state.agentLockedCid = Boolean(ctx.viewState.agent_locked);
    }
  }
  for (const k of ["conversationId", "rootConversationId", "com.google.antigravity/conversationId"]) {
    if (ctx[k] && typeof ctx[k] === "string") {
      state.conversationId = ctx[k].trim();
      state.cidConfirmed = true;
      state.agentLockedCid = true;
      persistSessionBinding(state.conversationId, true);
      break;
    }
  }
  for (const pk of ["projectId", "com.google.antigravity/projectId"]) {
    if (ctx[pk] && typeof ctx[pk] === "string") {
      state.hostProjectId = ctx[pk].trim();
      break;
    }
  }
}

function applySnapshot(snap, preserveScroll = false, fromBackgroundPoll = false, isBootPreview = false) {
  if (!snap || typeof snap !== "object") return;
  if (snap.error) {
    state.error = String(snap.error);
    render(preserveScroll);
    return;
  }

  const newDigest = computeSnapshotDigest(snap);
  if ((fromBackgroundPoll || !isBootPreview) && state.initialLoaded && newDigest === state.lastDigest) {
    return;
  }
  state.lastDigest = newDigest;
  state.initialLoaded = true;
  state.error = "";
  if (snap.notice) state.notice = String(snap.notice);

  if (!isBootPreview && snap.cid_confirmed && snap.conversation_id) {
    state.conversationId = String(snap.conversation_id);
    state.cidConfirmed = true;
    persistSessionBinding(state.conversationId, state.agentLockedCid);
  } else if (!state.cidConfirmed) {
    state.conversationId = String(snap.conversation_id || "");
  }

  if (Array.isArray(snap.candidate_sessions) && snap.candidate_sessions.length > 0) {
    state.candidateSessions = snap.candidate_sessions;
  }
  state.overview = snap.overview || null;
  state.serverActivity = snap.server_activity || null;
  if (Array.isArray(snap.tasks)) state.tasks = snap.tasks;
  state.selected = snap.selected || null;
  if (state.selected?.task_dir) {
    state.taskDetailCache[state.selected.task_dir] = state.selected;
  }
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
  if (state.cidConfirmed && state.conversationId && !payload.conversation_id) {
    payload.conversation_id = state.conversationId;
    if (!state.agentLockedCid) payload.manual_switch = true;
  } else if (
    !state.cidConfirmed &&
    state.conversationId &&
    !payload.conversation_id &&
    name !== "panel_list_tasks"
  ) {
    payload.conversation_id = state.conversationId;
  }
  if (state.hostProjectId && name === "panel_list_tasks" && !payload.host_project_id) {
    payload.host_project_id = state.hostProjectId;
  }
  const res = await app.callServerTool({ name, arguments: payload });
  if (res?.isError) {
    const msg = res?.structuredContent?.error || res?.content?.[0]?.text || "操作失败";
    throw new Error(msg);
  }
  if (res?.structuredContent && !res.structuredContent.file_preview) {
    applySnapshot(res.structuredContent, preserveScroll, false);
  }
  return res;
}

async function bindToCandidateSession(cid) {
  if (!cid) return;
  state.conversationId = cid;
  state.cidConfirmed = true;
  state.agentLockedCid = false;
  state.showProjectPicker = false;
  state.mapFilter = "all";
  state.resultFilter = "all";
  state.filePreview = null;
  state.notice = "";
  await persistSessionBinding(cid, false);
  try {
    await callAppTool("panel_list_tasks", { conversation_id: cid, manual_switch: true }, false);
  } catch (e) {
    state.error = e.message;
    render(false);
  }
}

async function openOverviewTab(targetTab) {
  state.notice = "";
  state.filePreview = null;
  state.viewScope = "overview";
  state.tab = targetTab;
  render(false);
}

async function switchTaskInstant(taskDir, targetTab, preserveScroll = false) {
  state.notice = "";
  state.filePreview = null;
  state.viewScope = "task";
  state.expandedTaskDir = taskDir;
  if (targetTab) state.tab = targetTab;

  // 若本地已缓存该子任务详情，0ms 立即切换画面，后台静默同步最新状态
  if (state.taskDetailCache[taskDir]) {
    state.selected = state.taskDetailCache[taskDir];
    render(preserveScroll);
  }
  try {
    await callAppTool("panel_get_task", { task_dir: taskDir }, preserveScroll);
  } catch (e) {
    state.error = e.message;
    render(preserveScroll);
  }
}

/* 毫秒级内联文件预览（切换文件不再触发外部编辑器冷启动卡顿；仍支持点右上按钮在外部编辑器打开） */
async function previewFileInline(pathStr, uriStr) {
  if (!pathStr) return;
  if (state.filePreview && state.filePreview.path === pathStr) {
    state.filePreview = null;
    render(true);
    return;
  }
  if (state.filePreviewCache[pathStr]) {
    state.filePreview = state.filePreviewCache[pathStr];
    render(true);
    return;
  }
  state.busyFilePath = pathStr;
  render(true);
  try {
    const res = await callAppTool(
      "panel_read_file",
      { path: pathStr, task_dir: state.selected?.task_dir || "" },
      true
    );
    const fp = res?.structuredContent?.file_preview;
    if (fp) {
      state.filePreviewCache[pathStr] = fp;
      state.filePreview = fp;
    } else if (uriStr) {
      await openFileInExternalEditor(uriStr, pathStr);
    }
  } catch (_e) {
    if (uriStr) await openFileInExternalEditor(uriStr, pathStr);
  } finally {
    state.busyFilePath = "";
    render(true);
  }
}

async function openFileInExternalEditor(uri, pathStr) {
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

function renderInlineFilePreviewCard() {
  const fp = state.filePreview;
  if (!fp) return "";
  const isMd = fp.ext === "md";
  return `
    <section class="card inline-preview-card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("code", 15)}
          <span class="ins-cn">${esc(fp.label)}</span>
          <span class="muted-xs">${fp.size_kb} KB</span>
        </div>
        <div class="row-gap">
          <button type="button" class="btn-xs" data-ext-uri="${esc(fp.uri)}" data-path="${esc(fp.path)}">↗ 编辑器打开</button>
          <button type="button" class="btn-xs" id="btn-close-preview">✕ 关闭预览</button>
        </div>
      </div>
      ${
        isMd
          ? `<div class="md-box md-box-tall" data-scroll-key="fprev-${esc(fp.path)}">${renderMarkdownLite(fp.content)}</div>`
          : `<pre class="cb log-cb" style="max-height:440px;" data-scroll-key="fprev-${esc(fp.path)}">${esc(fp.content)}</pre>`
      }
    </section>
  `;
}

function getAgentMap() {
  const map = {};
  for (const a of state.agentSystem?.roster || []) {
    map[a.key] = a;
  }
  return map;
}

/* 判断当前哪个主体（Agent 卡片或计算服务器卡片）正处于运行态 —— 仅高亮主体卡片，绝不让连线闪烁滚动 */
function isSubjectActiveRunning(key) {
  const srv = state.serverActivity || { is_running: false };
  const amap = getAgentMap();
  const ph = String(state.selected?.phase || "").toUpperCase();
  if (key === "server") return Boolean(srv.is_running);
  if (key === "briefer") return Boolean(state.busyBrief || amap.briefer?.status === "working");
  if (amap[key]?.status === "working") return true;
  if (key === "architect" && (ph === "PLANNING" || ph === "DEBATING")) return true;
  if (key === "engineer" && (ph === "CODE_WRITING" || ph === "WAITING_CODE_CONFIRM")) return true;
  if (key === "code_reviewer" && ph === "CODE_REVIEWING") return true;
  if (key === "result_auditor" && ph === "AUDITING") return true;
  return false;
}

/* ==================== Tab 1: 架构（静稳连线 + 主体动态呼吸高亮 + 双按钮模型/产出） ==================== */
function renderArchitectureCanvas() {
  const amap = getAgentMap();
  const aoMap = state.selected?.agent_outputs || {};
  const isSrvRunning = isSubjectActiveRunning("server");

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
    { key: "architect", x: 18, y: 14, w: 244, h: 88 },
    { key: "co_pi", x: 378, y: 14, w: 244, h: 88 },
    { key: "engineer", x: 18, y: 140, w: 244, h: 88 },
    { key: "code_reviewer", x: 378, y: 140, w: 244, h: 88 },
    { key: "briefer", x: 378, y: 266, w: 244, h: 88 },
    { key: "result_auditor", x: 18, y: 392, w: 244, h: 88 },
    { key: "visual_designer", x: 378, y: 392, w: 244, h: 88 },
  ];
  const srvBox = { x: 18, y: 266, w: 244, h: 88 };

  // 所有流程线保持安静、静态、无闪烁滚动动画（动态高亮严格只落在运行中的 Agent 或服务器卡片主体上）
  const edgesSvg = `
    <path d="M 262 50 L 378 50" class="edge" marker-end="url(#arr)" />
    <path d="M 378 66 L 262 66" class="edge edge-dash" marker-end="url(#arr-soft)" />

    <path d="M 130 102 L 130 140" class="edge" marker-end="url(#arr)" />
    <path d="M 150 140 L 150 102" class="edge edge-dash" marker-end="url(#arr-soft)" />

    <path d="M 262 176 L 378 176" class="edge" marker-end="url(#arr)" />
    <path d="M 378 192 L 262 192" class="edge edge-dash" marker-end="url(#arr-soft)" />

    <path d="M 140 228 L 140 266" class="edge" marker-end="url(#arr)" />

    <path d="M 378 310 L 262 310" class="edge edge-dash" marker-end="url(#arr-soft)" />

    <path d="M 140 354 L 140 392" class="edge" marker-end="url(#arr)" />

    <path d="M 262 436 L 378 436" class="edge" marker-end="url(#arr)" />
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
      const ao = aoMap[n.key] || { has_output: false };
      const isSel = state.inspectedAgentKey === n.key;
      const isModelSel = isSel && state.agentPaneMode === "model";
      const isOutSel = isSel && state.agentPaneMode === "output";
      const isCustom = a.override_scope !== "default";
      const isSubjRun = isSubjectActiveRunning(n.key);
      const acc = accentColor[n.key] || "#4F46E5";
      const modelTxt = `${a.badge}${isCustom ? " ★" : ""}`;
      const baseOutLbl = getAgentOutputLabel(n.key);
      const outTxt = ao.has_output ? `${baseOutLbl} ✓` : baseOutLbl;

      return `
        <g class="arch-node ${isSel ? "arch-sel" : ""}" data-agent-node="${esc(n.key)}">
          ${isSubjRun ? `<rect x="${n.x - 2.5}" y="${n.y - 2.5}" width="${n.w + 5}" height="${n.h + 5}" rx="14" class="arch-halo-run" />` : `<rect x="${n.x}" y="${n.y + 2}" width="${n.w}" height="${n.h}" rx="12" class="arch-shadow" />`}
          <rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="12" class="arch-card ${isSubjRun ? "arch-card-run" : ""}" />
          <rect x="${n.x + 1}" y="${n.y + 12}" width="4" height="${n.h - 24}" rx="2" fill="${isSubjRun ? "#10B981" : acc}" />
          ${isSubjRun ? `<circle cx="${n.x + n.w - 14}" cy="${n.y + 15}" r="4" class="subj-live-dot" />` : ""}
          ${renderArchBadgeSvg(n.key, n.x + 14, n.y + 24, false)}
          <text x="${n.x + 63}" y="${n.y + 34}" class="arch-title">${esc(a.cn_name)}</text>

          <g class="arch-btn-grp" data-agent-btn="${esc(n.key)}" data-agent-pane="model" tabindex="0" role="button" aria-label="${esc(a.cn_name)} 模型控制">
            <rect x="${n.x + 62}" y="${n.y + 47}" width="108" height="25" rx="6.5" class="arch-pill ${isCustom ? "arch-pill-custom" : ""} ${isModelSel ? "arch-pill-active" : ""}" />
            <text x="${n.x + 116}" y="${n.y + 63.5}" text-anchor="middle" class="arch-badge ${isModelSel ? "arch-badge-active" : ""}">${esc(modelTxt)}</text>
          </g>

          <g class="arch-btn-grp" data-agent-btn="${esc(n.key)}" data-agent-pane="output" tabindex="0" role="button" aria-label="${esc(a.cn_name)} 查看${esc(baseOutLbl)}">
            <rect x="${n.x + 175}" y="${n.y + 47}" width="55" height="25" rx="6.5" class="arch-pill ${ao.has_output ? "arch-pill-ready" : ""} ${isOutSel ? "arch-pill-active" : ""}" />
            <text x="${n.x + 202.5}" y="${n.y + 63.5}" text-anchor="middle" class="arch-badge-out ${ao.has_output ? "arch-badge-out-ready" : ""} ${isOutSel ? "arch-badge-active" : ""}">${esc(outTxt)}</text>
          </g>
        </g>
      `;
    })
    .join("\n");

  const serverCardSvg = `
    <g class="arch-node arch-srv ${isSrvRunning ? "arch-srv-on" : ""}" id="svg-server-node" tabindex="0" role="button" aria-label="计算服务器（点击进入全局地图查看正在运行任务）">
      ${isSrvRunning ? `<rect x="${srvBox.x - 2.5}" y="${srvBox.y - 2.5}" width="${srvBox.w + 5}" height="${srvBox.h + 5}" rx="14" class="arch-halo-run" />` : `<rect x="${srvBox.x}" y="${srvBox.y + 2}" width="${srvBox.w}" height="${srvBox.h}" rx="12" class="arch-shadow" />`}
      <rect x="${srvBox.x}" y="${srvBox.y}" width="${srvBox.w}" height="${srvBox.h}" rx="12" class="arch-card ${isSrvRunning ? "arch-card-run" : ""}" />
      <rect x="${srvBox.x + 1}" y="${srvBox.y + 12}" width="4" height="${srvBox.h - 24}" rx="2" fill="${isSrvRunning ? "#10B981" : "#64748B"}" />
      ${isSrvRunning ? `<circle cx="${srvBox.x + srvBox.w - 14}" cy="${srvBox.y + 15}" r="4" class="subj-live-dot" />` : ""}
      ${renderArchBadgeSvg("server", srvBox.x + 14, srvBox.y + 24, isSrvRunning)}
      <text x="${srvBox.x + 63}" y="${srvBox.y + 34}" class="arch-title">计算服务器</text>
      <rect x="${srvBox.x + 62}" y="${srvBox.y + 47}" width="${srvBox.w - 76}" height="25" rx="6.5" class="arch-pill ${isSrvRunning ? "arch-pill-run" : ""}" />
      <text x="${srvBox.x + 72}" y="${srvBox.y + 63.5}" class="arch-badge ${isSrvRunning ? "arch-badge-run" : ""}">${isSrvRunning ? "正在运行 · 点击查看 ↗" : "待命 · 查看运行任务"}</text>
    </g>
  `;

  return `
    <div class="topo-wrap">
      <div class="topo-bar">
        <span class="muted-xs">点击任意角色直接查看其蓝图、评议、代码或图稿；点击左侧模型胶囊调整底座与思考强度</span>
        ${
          (state.agentSystem?.roster || []).some((a) => a.override_scope !== "default")
            ? `<button type="button" id="btn-reset-all-agents" class="btn-xs">恢复推荐默认</button>`
            : ""
        }
      </div>
      <svg class="topo-svg" viewBox="0 0 640 496" preserveAspectRatio="xMidYMid meet" role="img" aria-label="多 Agent 协作架构图">
        <defs>
          <marker id="arr" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="5.8" markerHeight="5.8" orient="auto-start-reverse">
            <path d="M 1 2 L 9 5 L 1 8 z" class="arr-fill" />
          </marker>
          <marker id="arr-soft" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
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

function renderCoreCommandsHtml(coreCommands) {
  return (coreCommands || [])
    .map(
      (cc) => `
      <div class="core-cmd-card">
        <div class="cscript-head">
          <div class="ins-title-row">
            <span class="tool-tag">${esc(cc.tool)}</span>
            <strong>${formatInlineMd(cc.purpose)}</strong>
          </div>
        </div>
        <div class="cscript-row"><strong>输入：</strong>${formatInlineMd(cc.inputs)}</div>
        <div class="cscript-row"><strong>输出：</strong>${formatInlineMd(cc.outputs)}</div>
        ${
          (cc.key_params || []).length
            ? `<div class="cscript-row"><strong>关键参数：</strong>${cc.key_params
                .map((p) => `<code class="ic">${esc(p)}</code>`)
                .join(" ")}</div>`
            : ""
        }
        <pre class="cb">${esc(cc.command)}</pre>
      </div>`
    )
    .join("");
}

function renderCustomScriptBlocksHtml(customScripts) {
  return (customScripts || [])
    .map(
      (cs) => `
      <div class="cscript-card">
        <div class="cscript-head">
          <button type="button" class="file-pill ${state.filePreview?.path === cs.path ? "file-pill-on" : ""}" data-preview-path="${esc(cs.path)}" data-uri="${esc(cs.uri)}">
            ${uiIcon("code", 12)} ${esc(cs.label)}
          </button>
          <span class="muted-xs">${cs.lines} 行</span>
        </div>
        <div class="cscript-row"><strong>目的：</strong>${formatInlineMd(cs.purpose)}</div>
        <div class="cscript-row"><strong>输入：</strong>${formatInlineMd(cs.inputs)}</div>
        <div class="cscript-row"><strong>输出：</strong>${formatInlineMd(cs.outputs)}</div>
        <div class="cscript-row"><strong>过滤/统计原则与方法：</strong>${formatInlineMd(cs.method)}</div>
      </div>`
    )
    .join("");
}

function renderFilePillBtn(f, extraLabel = "") {
  const isOpen = state.filePreview?.path === f.path;
  const isLoading = state.busyFilePath === f.path;
  return `<button type="button" class="file-pill ${isOpen ? "file-pill-on" : ""}" data-preview-path="${esc(f.path)}" data-uri="${esc(f.uri)}">${esc(f.label)}${extraLabel ? ` (${esc(extraLabel)})` : ""}${isLoading ? " …" : ""}</button>`;
}

function renderAgentOutputPane(agent) {
  const sel = state.selected;
  if (!sel) {
    return `<p class="muted" style="margin-top:8px;">当前会话暂无已落盘的任务产出。</p>`;
  }
  const ao = (sel.agent_outputs || {})[agent.key] || {
    has_output: false,
    status_badge: "暂无产出",
    files: [],
    sections: [],
  };

  const taskSelectorBar =
    state.tasks.length > 1
      ? `<div class="ins-task-bar">
          <span class="muted-xs">同项目任务：</span>
          ${state.tasks
            .map(
              (t) =>
                `<button type="button" class="task-mini-pill ${t.task_dir === sel.task_dir ? "task-mini-on" : ""}" data-ins-task="${esc(t.task_dir)}">${esc(t.name)}</button>`
            )
            .join("")}
        </div>`
      : "";

  const filePills = (ao.files || []).map((f) => renderFilePillBtn(f)).join("");

  const briefInputRow = ao.show_brief_controls
    ? `<div class="row-gap" style="margin:8px 0;">
        <input id="inp-brief-q" class="inp" type="text" placeholder="输入想了解的运行进展或指标，按回车直接刷新..." />
        <button type="button" id="btn-brief" class="btn btn-primary" ${state.busyBrief ? "disabled" : ""}>
          ${state.busyBrief ? "探查总结中..." : "刷新"}
        </button>
      </div>`
    : "";

  const sectionsHtml = (ao.sections || [])
    .map((sec, idx) => {
      if (sec.kind === "core_commands") {
        return `
          <div class="subsec-lbl">${esc(sec.title)}</div>
          <div class="cscript-list">${renderCoreCommandsHtml(sec.items || [])}</div>
        `;
      }
      if (sec.kind === "code") {
        return `
          <div class="subsec-lbl">${esc(sec.title)}</div>
          <pre class="cb" data-scroll-key="ao-${esc(agent.key)}-${idx}">${esc(sec.content || "")}</pre>
        `;
      }
      if (sec.kind === "custom_scripts") {
        return `
          <div class="subsec-lbl">${esc(sec.title)}</div>
          <div class="cscript-list">${renderCustomScriptBlocksHtml(sec.items || [])}</div>
        `;
      }
      if (sec.kind === "html_reports") {
        return renderHtmlReportSection(sec.items || []);
      }
      if (sec.kind === "figures") {
        const previewFigs = (sec.items || []).filter((f) => f.preview_data_uri);
        if (!previewFigs.length) return "";
        return `
          <div class="subsec-lbl">${esc(sec.title)}</div>
          <div class="fig-preview-grid">
            ${previewFigs
              .map(
                (f) => `
                <figure class="fig-white-frame">
                  <img src="${f.preview_data_uri}" alt="${esc(f.label)}" />
                  <figcaption>${esc(f.label)}</figcaption>
                </figure>`
              )
              .join("")}
          </div>
        `;
      }
      return `
        <div class="subsec-lbl">${esc(sec.title)}</div>
        <div class="md-box md-box-tall" data-scroll-key="ao-${esc(agent.key)}-${idx}">${renderMarkdownLite(sec.content || "")}</div>
      `;
    })
    .join("");

  return `
    ${taskSelectorBar}
    ${filePills ? `<div class="files-wrap" style="margin:8px 0;">${filePills}</div>` : ""}
    ${renderInlineFilePreviewCard()}
    ${briefInputRow}
    ${
      sectionsHtml ||
      (!filePills
        ? `<p class="muted" style="margin-top:8px;">当前阶段该角色尚未生成产出文件（状态：${esc(ao.status_badge)}）。</p>`
        : "")
    }
  `;
}

function renderAgentInspector(agent) {
  if (!agent) return "";
  const ao = (state.selected?.agent_outputs || {})[agent.key] || { has_output: false, status_badge: "待产出" };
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

  const modelBody = `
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
    ${
      agent.override_scope !== "default"
        ? `<div style="margin-top:8px;"><button type="button" class="btn-xs" id="btn-reset-agent" data-agent="${esc(agent.key)}" ${isBusy ? "disabled" : ""}>恢复默认 (${esc(agent.default_model)}·${esc(agent.default_thinking)})</button></div>`
        : ""
    }
  `;

  return `
    <section class="card inspector-card">
      <div class="ins-head">
        <div>
          <div class="ins-title-row">
            <span class="ins-cn">${esc(agent.cn_name)}</span>
            <code class="ic">${esc(agent.title)}</code>
            <span class="scope-tag scope-${esc(agent.override_scope)}">${
              state.agentPaneMode === "model" ? esc(scopeLabel) : esc(ao.status_badge)
            }</span>
          </div>
          <div class="muted-xs">当前模型: <code>${esc(agent.resolved_cli_model)}</code></div>
        </div>
        <div class="seg-group">
          <button type="button" class="seg-btn ${state.agentPaneMode === "output" ? "seg-on" : ""}" data-set-agent-pane="output">${esc(getAgentOutputLabel(agent.key))}${ao.has_output ? " ✓" : ""}</button>
          <button type="button" class="seg-btn ${state.agentPaneMode === "model" ? "seg-on" : ""}" data-set-agent-pane="model">模型控制</button>
        </div>
      </div>
      ${state.agentPaneMode === "model" ? modelBody : renderAgentOutputPane(agent)}
    </section>
  `;
}

/* ==================== Tab 2: 全局地图 ==================== */
function renderMasterDetailMapTab() {
  const ov = state.overview || {};
  const counts = ov.counts || { total: 0, running: 0, not_started: 0, completed: 0, error: 0 };

  if (!state.tasks.length) {
    return `
      <section class="card empty-card">
        <div class="ins-cn">正在监听当前会话的分析任务</div>
        <p class="muted">本面板自动定位<strong>当前会话所属项目</strong>及正在运行的任务（仅展示同一项目内的任务，不跨项目混排）。</p>
      </section>
    `;
  }

  const masterCard = `
    <section class="card master-card">
      <div class="master-badge-row">
        <span class="status-chip tone-info">${uiIcon("map", 13)} 总览 · 当前项目</span>
        ${
          ov.project_map_path
            ? `<button type="button" class="btn-xs" data-preview-path="${esc(ov.project_map_path)}" data-uri="${esc(ov.project_map_uri)}">PROJECT_MAP.md</button>`
            : ""
        }
      </div>
      <div class="master-title">${esc(ov.project_name || "当前会话分析课题")}</div>
      ${ov.scientific_goal ? `<p class="master-goal">${formatInlineMd(ov.scientific_goal)}</p>` : ""}
      <div class="kpi-row" role="group" aria-label="按任务状态筛选">
        <button type="button" class="kpi-pill kpi-run ${state.mapFilter === "running" ? "kpi-pill-on" : ""}" data-map-filter="running" aria-pressed="${state.mapFilter === "running"}">正在运行 <strong>${counts.running}</strong></button>
        <button type="button" class="kpi-pill kpi-idle ${state.mapFilter === "not_started" ? "kpi-pill-on" : ""}" data-map-filter="not_started" aria-pressed="${state.mapFilter === "not_started"}">未启动 <strong>${counts.not_started}</strong></button>
        <button type="button" class="kpi-pill kpi-ok ${state.mapFilter === "completed" ? "kpi-pill-on" : ""}" data-map-filter="completed" aria-pressed="${state.mapFilter === "completed"}">已完成 <strong>${counts.completed}</strong></button>
        <button type="button" class="kpi-pill ${counts.error || state.mapFilter === "error" ? "kpi-err" : ""} ${state.mapFilter === "error" ? "kpi-pill-on" : ""}" data-map-filter="error" aria-pressed="${state.mapFilter === "error"}">错误 <strong>${counts.error}</strong></button>
        ${
          state.mapFilter !== "all"
            ? `<button type="button" class="kpi-pill kpi-reset" data-map-filter="all">全部 ${state.tasks.length} ✕</button>`
            : ""
        }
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

  const filteredTasks =
    state.mapFilter === "all"
      ? state.tasks
      : state.tasks.filter((t) => t.bucket === state.mapFilter);

  const subCards = filteredTasks.length
    ? filteredTasks
        .map((t) => {
          const bmeta = bucketMeta(t.bucket);
          const isExpanded = state.expandedTaskDir === t.task_dir || filteredTasks.length === 1;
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
        .join("")
    : `
      <section class="card empty-card">
        <div class="muted">当前没有「${esc(bucketMeta(state.mapFilter).label)}」状态的任务。</div>
        <div style="margin-top:8px;">
          <button type="button" class="btn-xs" data-map-filter="all">显示全部任务 (${state.tasks.length})</button>
        </div>
      </section>
    `;

  const sublistHint =
    state.mapFilter === "all"
      ? "同项目分项任务（点击上方状态标签可筛选，按 正在运行 → 未启动 → 已完成 → 错误 排序）"
      : `筛选：${bucketMeta(state.mapFilter).label}（显示 ${filteredTasks.length} / ${state.tasks.length} 项，再次点击状态标签恢复全部）`;

  return `
    ${renderInlineFilePreviewCard()}
    ${masterCard}
    <div class="sublist-header">
      <span class="muted-xs">${esc(sublistHint)}</span>
    </div>
    <div class="sublist-grid">${subCards}</div>
  `;
}

function renderTargetHeaderBar() {
  if (state.viewScope === "overview") {
    const ov = state.overview || {};
    const v = ov.views || {};
    const desc = v.is_running_only
      ? `总览（正在运行的 ${v.focus_count || 0} 个任务）`
      : `总览（同项目汇总 · ${v.focus_count || 0} 个任务）`;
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

function renderSingleCodeDigestCard(cv, scrollKeyPrefix) {
  const coreCmdBlocks = renderCoreCommandsHtml(cv.core_commands || []);
  const customBlocks = renderCustomScriptBlocksHtml(cv.custom_scripts || []);
  const allPills = (cv.all_scripts || []).map((s) => renderFilePillBtn(s, `${s.lines}行`)).join("");

  return `
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("code", 16)}
          <span class="ins-cn">${esc(cv.task_name || "代表性有效代码与逻辑")}</span>
        </div>
        <span class="status-chip ${cv.reviewer_verified ? "tone-ok" : "tone-muted"}">${esc(cv.version_badge || "代码方案")}</span>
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
        coreCmdBlocks
          ? `
          <div class="subsec-lbl">核心生信软件命令、参数与目的</div>
          <div class="cscript-list">${coreCmdBlocks}</div>
        `
          : ""
      }

      ${
        customBlocks
          ? `
          <div class="subsec-lbl">自写脚本目的、输入输出与方法逻辑</div>
          <div class="cscript-list">${customBlocks}</div>
        `
          : ""
      }

      ${
        !cv.has_code
          ? `<p class="muted">该任务尚未生成可执行脚本。</p>`
          : allPills
          ? `<div class="subsec-lbl">点击文件名秒级内联预览源码</div><div class="files-wrap">${allPills}</div>`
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
    return `${renderTargetHeaderBar()}${renderInlineFilePreviewCard()}${items.map((cv, idx) => renderSingleCodeDigestCard(cv, `ov-code-${idx}`)).join("")}`;
  }

  const sel = state.selected;
  if (!sel) {
    return `<div class="card"><p class="muted">请先在「全局地图」选择一个任务。</p></div>`;
  }
  return `
    ${renderTargetHeaderBar()}
    ${renderConfirmGateBanner()}
    ${renderInlineFilePreviewCard()}
    ${renderSingleCodeDigestCard(sel.code_view || {}, `task-code-${sel.name}`)}
  `;
}

/* ==================== Tab 4: 任务状态 ==================== */
function renderBriefCard(briefText, briefUpdatedAt, scrollKey) {
  const briefAgent = (state.agentSystem?.roster || []).find((a) => a.key === "briefer");
  const briefBadge = briefAgent ? briefAgent.badge : "Helium · Low";
  return `
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("status", 16)}
          <span class="ins-cn">状态总结</span>
          <button type="button" class="pill-link" data-jump-agent="briefer" title="点击查看总结员设置">${esc(briefBadge)}</button>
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
          <span class="fact-lbl">代码签发 & 溯源</span>
          <span class="fact-val ${sel.sha_locked ? "txt-ok" : ""}">${sel.sha_locked ? "✓ 已签发锁定" : "待签发"}${sel.provenance_ready ? " · ✓ 已存证" : ""}</span>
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

/* ==================== Tab 5: 结果查看 ==================== */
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
                <button type="button" class="btn-xs" data-ext-uri="${esc(h.uri)}" data-path="${esc(h.path)}">侧栏查看</button>
              </div>
            </div>`
          )
          .join("")}
      </div>
    </section>
  `;
}

function renderResultCategoryNav() {
  if (!state.tasks.length) return "";
  const ov = state.overview || {};
  const counts = ov.counts || { total: state.tasks.length, running: 0, not_started: 0, completed: 0, error: 0 };
  const isOv = state.viewScope === "overview";
  const rf = state.resultFilter;
  const filteredTasks = rf === "all" ? state.tasks : state.tasks.filter((t) => t.bucket === rf);

  const taskChips = filteredTasks.length
    ? `<div class="ins-task-bar" style="margin:8px 0 0;padding-bottom:0;border-bottom:none;">
        <span class="muted-xs">${rf === "all" ? "选择任务：" : `${bucketMeta(rf).label}：`}</span>
        ${filteredTasks
          .map((t) => {
            const isSel = !isOv && state.selected?.task_dir === t.task_dir;
            return `<button type="button" class="task-mini-pill ${isSel ? "task-mini-on" : ""}" data-res-task="${esc(t.task_dir)}">${esc(t.name)}${t.has_results ? " ✓" : ""}</button>`;
          })
          .join("")}
      </div>`
    : `<div class="muted-xs" style="margin-top:7px;">当前没有「${esc(bucketMeta(rf).label)}」状态的任务。</div>`;

  return `
    <section class="card" style="padding:10px 12px;">
      <div class="kpi-row" role="group" aria-label="结果查看分类筛选" style="margin-bottom:0;">
        <button type="button" class="kpi-pill kpi-ov ${isOv ? "kpi-pill-on" : ""}" data-res-scope="overview" aria-pressed="${isOv}">项目总览</button>
        <button type="button" class="kpi-pill kpi-run ${!isOv && rf === "running" ? "kpi-pill-on" : ""}" data-res-filter="running" aria-pressed="${!isOv && rf === "running"}">正在运行 <strong>${counts.running}</strong></button>
        <button type="button" class="kpi-pill kpi-idle ${!isOv && rf === "not_started" ? "kpi-pill-on" : ""}" data-res-filter="not_started" aria-pressed="${!isOv && rf === "not_started"}">未启动 <strong>${counts.not_started}</strong></button>
        <button type="button" class="kpi-pill kpi-ok ${!isOv && rf === "completed" ? "kpi-pill-on" : ""}" data-res-filter="completed" aria-pressed="${!isOv && rf === "completed"}">已完成 <strong>${counts.completed}</strong></button>
        <button type="button" class="kpi-pill ${counts.error || (!isOv && rf === "error") ? "kpi-err" : ""} ${!isOv && rf === "error" ? "kpi-pill-on" : ""}" data-res-filter="error" aria-pressed="${!isOv && rf === "error"}">错误 <strong>${counts.error}</strong></button>
        ${
          isOv || rf !== "all"
            ? `<button type="button" class="kpi-pill kpi-reset" data-res-filter="all">全部 ${state.tasks.length}${!isOv && rf !== "all" ? " ✕" : ""}</button>`
            : ""
        }
      </div>
      ${taskChips}
    </section>
  `;
}

function renderResultViewTab() {
  const navBar = renderResultCategoryNav();

  if (state.viewScope === "overview") {
    const ov = state.overview || {};
    const htmls = ov.present_html_files || [];
    const comp = ov.views?.completed_results || [];
    return `
      ${navBar}
      ${renderInlineFilePreviewCard()}
      ${renderHtmlReportSection(htmls)}
      ${
        comp.length
          ? comp
              .map(
                (c, i) => `
              <section class="card">
                <div class="ins-head">
                  <span class="ins-cn">${esc(c.name)} · 已归档结论</span>
                  <button type="button" class="btn-xs" data-preview-path="${esc(c.path)}" data-uri="${esc(c.uri)}">预览 README.md</button>
                </div>
                <div class="md-box" data-scroll-key="ov-res-${i}">${renderMarkdownLite(c.excerpt)}</div>
              </section>`
              )
              .join("")
          : `<section class="card"><p class="muted">当前项目暂无已归档的子任务结论；你可在上方切换任意状态分类查看具体子任务，或打开项目已有 HTML 汇报。</p></section>`
      }
    `;
  }

  if (state.resultFilter !== "all" && !state.tasks.some((t) => t.bucket === state.resultFilter)) {
    return `
      ${navBar}
      <section class="card empty-card">
        <div class="muted">当前没有「${esc(bucketMeta(state.resultFilter).label)}」状态的任务。</div>
        <div style="margin-top:8px;">
          <button type="button" class="btn-xs" data-res-filter="all">显示全部任务 (${state.tasks.length})</button>
        </div>
      </section>
    `;
  }

  const sel = state.selected;
  if (!sel) {
    return `${navBar}<div class="card"><p class="muted">当前会话暂无可查看结果的任务。</p></div>`;
  }
  const rv = sel.result_view || {};
  const htmlFiles = rv.present_html_files || [];
  const figs = rv.figures || [];

  if (!rv.ready) {
    const bmeta = bucketMeta(sel.bucket);
    return `
      ${navBar}
      <section class="card empty-card">
        <div class="ins-cn">${esc(sel.name)} 尚未产出归档结果（当前：${esc(bmeta.label)}）</div>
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
        `<button type="button" class="file-pill" data-ext-uri="${esc(f.uri)}" data-path="${esc(f.path)}">${uiIcon("result", 12)} ${esc(f.label)} (${esc(f.ext)})</button>`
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

  const docPills = (sel.files || []).map((f) => renderFilePillBtn(f)).join("");

  return `
    ${navBar}
    ${renderInlineFilePreviewCard()}
    ${renderHtmlReportSection(htmlFiles)}
    <section class="card">
      <div class="ins-head">
        <div class="ins-title-row">
          ${uiIcon("result", 16)}
          <span class="ins-cn">${esc(sel.name)} · 文字结果与科学结论</span>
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

/* 可后退/重新选择的同项目锁定条（每个唯一项目仅 1 条，选择后顶栏始终保留「← 切换项目」后退入口） */
function renderProjectSwitchBar() {
  if (state.agentLockedCid || state.candidateSessions.length <= 1) return "";
  if (state.cidConfirmed && !state.showProjectPicker) return "";
  return `
    <div class="session-bind-bar">
      <span class="muted-xs">选择当前窗口所属项目（仅展示所选项目内的任务）：</span>
      ${state.candidateSessions
        .map((c) => {
          const on = c.conversation_id === state.conversationId ? "session-bind-on" : "";
          const label = c.title && c.title !== c.project_name ? `${c.project_name} (${c.title})` : c.project_name;
          const runTag = c.running_count > 0 ? ` · 运行中×${c.running_count}` : ` · ${c.task_count}项`;
          return `<button type="button" class="session-bind-pill ${on}" data-pin-cid="${esc(c.conversation_id)}">${esc(label)}${esc(runTag)}</button>`;
        })
        .join("")}
      ${
        state.cidConfirmed
          ? `<button type="button" class="btn-xs" id="btn-hide-proj-picker">收起</button>`
          : ""
      }
    </div>
  `;
}

function render(preserveScroll = false) {
  const root = document.getElementById("app");
  if (!root) return;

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
  const canSwitchProject = !state.agentLockedCid && state.candidateSessions.length > 1;

  root.innerHTML = `
    <header class="hdr">
      <div class="hdr-top">
        <div class="brand-session">
          <span class="brand-dot"></span>
          <span class="session-title">${esc(ov.project_name || "当前会话")}</span>
          <span class="muted-xs">(${state.tasks.length} 项)</span>
          ${
            canSwitchProject && state.cidConfirmed
              ? `<button type="button" class="btn-xs" id="btn-toggle-proj-picker" title="返回重新选择当前窗口对应的会话项目">${
                  state.showProjectPicker ? "收起选择" : "← 切换项目"
                }</button>`
              : ""
          }
        </div>
        <div class="hdr-right">
          <span class="live-indicator" aria-hidden="true">
            <span class="live-dot"></span>Live
          </span>
        </div>
      </div>
      ${renderProjectSwitchBar()}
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
  state.filePreview = null;
  state.notice = "";
  state.tab = "map";
  state.mapFilter = "running";
  render(false);
}

async function triggerBriefRefresh() {
  const qEl = document.getElementById("inp-brief-q");
  const q = qEl ? qEl.value.trim() : "";
  const isOv = state.tab === "status" && state.viewScope === "overview";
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
      state.filePreview = null;
      state.notice = "";
      render(false);
    };
  });

  const btnToggleProj = document.getElementById("btn-toggle-proj-picker");
  if (btnToggleProj) {
    btnToggleProj.onclick = () => {
      state.showProjectPicker = !state.showProjectPicker;
      render(true);
    };
  }
  const btnHideProj = document.getElementById("btn-hide-proj-picker");
  if (btnHideProj) {
    btnHideProj.onclick = () => {
      state.showProjectPicker = false;
      render(true);
    };
  }

  document.querySelectorAll("[data-pin-cid]").forEach((btn) => {
    btn.onclick = () => bindToCandidateSession(btn.getAttribute("data-pin-cid"));
  });

  const btnClosePrev = document.getElementById("btn-close-preview");
  if (btnClosePrev) {
    btnClosePrev.onclick = () => {
      state.filePreview = null;
      render(true);
    };
  }

  document.querySelectorAll("[data-preview-path]").forEach((btn) => {
    btn.onclick = () => previewFileInline(btn.getAttribute("data-preview-path"), btn.getAttribute("data-uri"));
  });

  document.querySelectorAll("[data-ext-uri]").forEach((btn) => {
    btn.onclick = () => openFileInExternalEditor(btn.getAttribute("data-ext-uri"), btn.getAttribute("data-path") || "");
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

  document.querySelectorAll("[data-overview-jump]").forEach((btn) => {
    btn.onclick = () => openOverviewTab(btn.getAttribute("data-overview-jump"));
  });

  document.querySelectorAll("[data-jump-agent]").forEach((el) => {
    el.onclick = () => {
      state.userPickedAgent = true;
      state.inspectedAgentKey = el.getAttribute("data-jump-agent");
      state.agentPaneMode = "model";
      state.tab = "arch";
      render(false);
    };
  });

  document.querySelectorAll("[data-agent-btn]").forEach((el) => {
    const pickBtn = (ev) => {
      ev.stopPropagation();
      const k = el.getAttribute("data-agent-btn");
      const pane = el.getAttribute("data-agent-pane") || "model";
      if (!k) return;
      state.userPickedAgent = true;
      if (state.inspectedAgentKey !== k) state.filePreview = null;
      state.inspectedAgentKey = k;
      state.agentPaneMode = pane;
      render(true);
    };
    el.onclick = pickBtn;
    el.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        pickBtn(ev);
      }
    };
  });

  document.querySelectorAll("[data-agent-node]").forEach((el) => {
    el.onclick = () => {
      const k = el.getAttribute("data-agent-node");
      if (!k) return;
      state.userPickedAgent = true;
      if (state.inspectedAgentKey !== k) state.filePreview = null;
      state.inspectedAgentKey = k;
      state.agentPaneMode = "output";
      render(true);
    };
  });

  document.querySelectorAll("[data-map-filter]").forEach((btn) => {
    btn.onclick = () => {
      const f = btn.getAttribute("data-map-filter") || "all";
      state.mapFilter = f === "all" || state.mapFilter === f ? "all" : f;
      render(true);
    };
  });

  document.querySelectorAll("[data-res-scope]").forEach((btn) => {
    btn.onclick = () => {
      state.filePreview = null;
      state.viewScope = "overview";
      render(true);
    };
  });

  document.querySelectorAll("[data-res-filter]").forEach((btn) => {
    btn.onclick = () => {
      const f = btn.getAttribute("data-res-filter") || "all";
      const nextFilter = state.viewScope === "task" && (f === "all" || state.resultFilter === f) ? "all" : f;
      state.filePreview = null;
      state.viewScope = "task";
      state.resultFilter = nextFilter;
      const pool = nextFilter === "all" ? state.tasks : state.tasks.filter((t) => t.bucket === nextFilter);
      if (pool.length > 0 && (!state.selected || !pool.some((t) => t.task_dir === state.selected.task_dir))) {
        switchTaskInstant(pool[0].task_dir, "result", true);
        return;
      }
      render(true);
    };
  });

  document.querySelectorAll("[data-res-task]").forEach((btn) => {
    btn.onclick = () => {
      const td = btn.getAttribute("data-res-task");
      if (!td) return;
      if (state.viewScope === "task" && state.selected?.task_dir === td) return;
      switchTaskInstant(td, "result", true);
    };
  });

  document.querySelectorAll("[data-set-agent-pane]").forEach((btn) => {
    btn.onclick = () => {
      state.agentPaneMode = btn.getAttribute("data-set-agent-pane") || "model";
      render(true);
    };
  });

  document.querySelectorAll("[data-ins-task]").forEach((btn) => {
    btn.onclick = () => {
      const td = btn.getAttribute("data-ins-task");
      if (!td || state.selected?.task_dir === td) return;
      switchTaskInstant(td, null, true);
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
      switchTaskInstant(td, targetTab, false);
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

// 4s zero-token background Live sync
setInterval(async () => {
  if (!state.initialLoaded || state.busyBrief || state.busyConfirm || state.busyModelKey || state.busyFilePath) return;
  const activeTag = document.activeElement?.tagName;
  if (activeTag === "INPUT" || activeTag === "TEXTAREA" || activeTag === "SELECT") return;
  const selText = typeof window.getSelection === "function" ? String(window.getSelection() || "") : "";
  if (selText.length > 0) return;
  if (!app.getHostCapabilities()?.serverTools) return;
  try {
    const td = state.selected?.task_dir;
    const args = {};
    if (state.cidConfirmed && state.conversationId) {
      args.conversation_id = state.conversationId;
      if (!state.agentLockedCid) args.manual_switch = true;
    } else if (state.hostProjectId) {
      args.host_project_id = state.hostProjectId;
    }
    if (td) args.task_dir = td;
    const toolName = td && state.cidConfirmed ? "panel_get_task" : "panel_list_tasks";
    const res = await app.callServerTool({
      name: toolName,
      arguments: args,
    });
    if (res?.structuredContent && !res.isError) {
      applySnapshot(res.structuredContent, true, true);
    }
  } catch (_e) {}
}, 4000);

let hostToolFlowSeen = false;
app.addEventListener("toolinput", (params) => {
  hostToolFlowSeen = true;
  const argCid = params?.arguments?.conversation_id;
  if (argCid) {
    state.conversationId = String(argCid);
    state.cidConfirmed = true;
    state.agentLockedCid = true;
    persistSessionBinding(state.conversationId, true);
  }
});
app.addEventListener("toolresult", (result) => {
  hostToolFlowSeen = true;
  if (result?.structuredContent) applySnapshot(result.structuredContent, false, false);
});
app.addEventListener("hostcontextchanged", (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  extractHostContextHints(ctx);
});

(async () => {
  // 第 0 帧零 IPC 等待直出：服务端在 resources/read 中预注入了热快照，打开瞬间即完整渲染真实数据，彻底消除白屏/空壳停顿
  const bootSnap = typeof window !== "undefined" ? window.__LRW_BOOT_SNAP__ : null;
  const bootCid = bootSnap && typeof bootSnap === "object" ? String(bootSnap.conversation_id || "") : "";
  if (bootSnap && typeof bootSnap === "object" && !bootSnap.error) {
    applySnapshot(bootSnap, false, false, true);
  } else {
    render(false);
  }
  try {
    await app.connect();
    const ctx = app.getHostContext();
    if (ctx?.theme) applyDocumentTheme(ctx.theme);
    if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    extractHostContextHints(ctx);
    // 若当前视图已绑定特定项目且与预注入快照不同，立即 0ms 切换，无需等待任何定时器
    if (state.cidConfirmed && state.conversationId && state.conversationId !== bootCid && app.getHostCapabilities()?.serverTools) {
      callAppTool("panel_list_tasks", { conversation_id: state.conversationId }, true).catch(() => {});
      return;
    }
    setTimeout(async () => {
      if (!state.initialLoaded && !hostToolFlowSeen && app.getHostCapabilities()?.serverTools) {
        try {
          await callAppTool("panel_list_tasks", {});
        } catch (_e) {}
      }
    }, 35);
  } catch (err) {
    state.error = `连接宿主失败: ${err?.message || err}`;
    render(false);
  }
})();
