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
  { name: "LRW Bio Panel", version: "1.0.2" },
  {},
  { autoResize: true }
);

let state = {
  tasks: [],
  selected: null,
  busyBrief: false,
  busyConfirm: false,
  notice: "",
  error: "",
  remainingSec: null,
  countdownBaseMs: 0,
  initialLoaded: false,
};

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function phaseBadge(phase) {
  const p = String(phase || "INIT").toUpperCase();
  if (p === "WAITING_CODE_CONFIRM") return { text: "待确认代码", cls: "badge-warn" };
  if (p === "RUNNING" || p === "PROBING" || p === "AUDITING" || p === "CODE_WRITING" || p === "CODE_REVIEWING") {
    return { text: p, cls: "badge-info" };
  }
  if (p === "COMPLETED" || p === "ARRAY_COMPLETED" || p === "APPROVED") {
    return { text: p, cls: "badge-ok" };
  }
  if (p === "DEBATING" || p === "PLANNING" || p === "SPEC_READY") {
    return { text: p, cls: "badge-neutral" };
  }
  return { text: p, cls: "badge-err" };
}

function formatInlineMd(line) {
  let out = esc(line);
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/`([^`]+)`/g, '<code class="inline-code">$1</code>');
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
        if (ln.startsWith("+") && !ln.startsWith("+++")) return `<span class="diff-add">${e}</span>`;
        if (ln.startsWith("-") && !ln.startsWith("---")) return `<span class="diff-del">${e}</span>`;
        if (ln.startsWith("@@")) return `<span class="diff-hunk">${e}</span>`;
        return e;
      });
      html.push(`<pre class="code-block">${dlines.join("\n")}</pre>`);
    } else {
      html.push(`<pre class="code-block">${esc(codeBuf.join("\n"))}</pre>`);
    }
    inCode = false;
    codeLang = "";
    codeBuf = [];
  };

  for (const raw of lines) {
    if (raw.trim().startsWith("```")) {
      if (inCode) {
        flushCode();
      } else {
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
    if (!t) {
      html.push('<div class="sp-sm"></div>');
    } else if (t === "---") {
      html.push('<hr class="sep" />');
    } else if (t.startsWith("### ")) {
      html.push(`<h4>${formatInlineMd(t.slice(4))}</h4>`);
    } else if (t.startsWith("## ")) {
      html.push(`<h3>${formatInlineMd(t.slice(3))}</h3>`);
    } else if (t.startsWith("# ")) {
      html.push(`<h2>${formatInlineMd(t.slice(2))}</h2>`);
    } else if (t.startsWith("> ")) {
      html.push(`<blockquote class="quote">${formatInlineMd(t.slice(2))}</blockquote>`);
    } else if (t.startsWith("- ") || t.startsWith("* ")) {
      html.push(`<div class="li-row"><span class="li-dot">•</span><span>${formatInlineMd(t.slice(2))}</span></div>`);
    } else {
      html.push(`<p>${formatInlineMd(raw)}</p>`);
    }
  }
  flushCode();
  return html.join("\n");
}

function formatCountdown(sec) {
  if (sec === null || sec === undefined) return "";
  const s = Math.max(0, Math.floor(sec));
  const m = String(Math.floor(s / 60)).padStart(2, "0");
  const r = String(s % 60).padStart(2, "0");
  return `${m}:${r}`;
}

function applySnapshot(snap) {
  if (!snap || typeof snap !== "object") return;
  if (snap.error) {
    state.error = String(snap.error);
    render();
    return;
  }
  state.initialLoaded = true;
  state.error = "";
  if (snap.notice) state.notice = String(snap.notice);
  if (Array.isArray(snap.tasks)) state.tasks = snap.tasks;
  state.selected = snap.selected || null;
  if (state.selected && typeof state.selected.confirm_remaining_sec === "number") {
    state.remainingSec = state.selected.confirm_remaining_sec;
    state.countdownBaseMs = Date.now();
  } else {
    state.remainingSec = null;
  }
  render();
}

async function callAppTool(name, args) {
  state.error = "";
  const res = await app.callServerTool({ name, arguments: args || {} });
  if (res?.isError) {
    const msg = res?.structuredContent?.error || res?.content?.[0]?.text || "操作失败";
    throw new Error(msg);
  }
  if (res?.structuredContent) {
    applySnapshot(res.structuredContent);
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
      state.notice = `文件位置: ${pathStr}`;
      render();
    }
  } catch (_err) {
    state.notice = `文件位置: ${pathStr}`;
    render();
  }
}

function render() {
  const root = document.getElementById("app");
  if (!root) return;

  const sel = state.selected;
  const badge = sel ? phaseBadge(sel.phase) : null;

  const taskOptions = state.tasks
    .map((t) => {
      const isSel = sel && t.task_dir === sel.task_dir ? "selected" : "";
      const prefix = t.waiting_confirm ? "⏳ " : t.phase === "COMPLETED" ? "✅ " : t.phase === "RUNNING" ? "🏃 " : "";
      return `<option value="${esc(t.task_dir)}" ${isSel}>${prefix}[${esc(t.project)}] ${esc(t.name)} (${esc(t.phase)})</option>`;
    })
    .join("");

  let bodyHtml = "";
  if (!sel) {
    bodyHtml = `
      <div class="card empty-card">
        <div class="card-title">尚未发现生信任务目录</div>
        <p class="muted">当 <code>daemon_runner.py</code> 启动任务后会自动出现在这里；你也可以在上方点「+ 添加目录」填入已有的项目根目录或任务文件夹。</p>
      </div>
    `;
  } else {
    const filesBar = (sel.files || [])
      .map(
        (f) =>
          `<button class="pill-btn file-open-btn" data-uri="${esc(f.uri)}" data-path="${esc(f.path)}" title="${esc(f.path)}">📄 ${esc(f.label)}</button>`
      )
      .join("");

    let curRemain = state.remainingSec;
    if (curRemain !== null) {
      const elapsed = Math.floor((Date.now() - state.countdownBaseMs) / 1000);
      curRemain = Math.max(0, state.remainingSec - elapsed);
    }

    const confirmCard =
      sel.waiting_confirm || sel.walkthrough_text
        ? `
      <section class="card ${sel.waiting_confirm ? "card-highlight" : ""}">
        <div class="card-header">
          <div>
            <span class="card-title">${sel.waiting_confirm ? "⏳ 等待你确认工程师代码方案" : "🛠️ 工程师代码实现方案走查"}</span>
            ${
              sel.waiting_confirm && curRemain !== null
                ? `<span class="timer-pill" id="live-timer">倒计时 ${formatCountdown(curRemain)} 后转架构师代审</span>`
                : ""
            }
          </div>
          <span class="muted-xs">已锁脚本: ${sel.confirmed_count || 0} 个</span>
        </div>
        ${
          sel.waiting_confirm
            ? `
          <div class="action-box">
            <div class="btn-row">
              <button id="btn-approve" class="btn btn-success" ${state.busyConfirm ? "disabled" : ""}>
                ${state.busyConfirm ? "提交中..." : "✅ 确认方案并执行"}
              </button>
              <button id="btn-arch-auto" class="btn btn-ghost" ${state.busyConfirm ? "disabled" : ""} title="无需等满 10 分钟，立即交由总架构师对照 01_spec.md 代审确认">
                🤖 交架构师代审
              </button>
            </div>
            <div class="revise-row">
              <input id="inp-revise" class="inp" type="text" placeholder="如需调整，输入修改意见（未改动的已锁 SHA 脚本不会重展示）..." />
              <button id="btn-revise" class="btn btn-warn" ${state.busyConfirm ? "disabled" : ""}>✏️ 打回修改</button>
            </div>
          </div>
        `
            : ""
        }
        <div class="md-box">${renderMarkdownLite(sel.walkthrough_text || "(尚无 01b_code_walkthrough.md)")}</div>
      </section>
    `
        : "";

    const briefContent = sel.brief_text
      ? renderMarkdownLite(sel.brief_text)
      : sel.readme_excerpt
      ? renderMarkdownLite(sel.readme_excerpt)
      : '<p class="muted">点击下方按钮，由独立轻量 <code>Helium Low</code> (~3k tokens) 读取项目地图、产出表头抽样与日志生成实质分析结果总结（不消耗主对话上下文）。</p>';

    const briefCard = `
      <section class="card">
        <div class="card-header">
          <span class="card-title">🧠 Agent 实质结果总结</span>
          ${sel.brief_updated_at ? `<span class="muted-xs">更新于 ${esc(sel.brief_updated_at)}</span>` : ""}
        </div>
        <div class="revise-row">
          <input id="inp-brief-q" class="inp" type="text" placeholder="可选：想重点了解哪个指标、基因或科学结论？" />
          <button id="btn-brief" class="btn btn-primary" ${state.busyBrief ? "disabled" : ""}>
            ${state.busyBrief ? "⏳ Helium Low 总结中..." : "✨ 生成结果总结"}
          </button>
        </div>
        <div class="md-box">${briefContent}</div>
      </section>
    `;

    const pmCard = sel.project_map_text
      ? `
      <section class="card">
        <div class="card-header">
          <span class="card-title">🗺️ 项目一页全局地图 (PROJECT_MAP.md)</span>
        </div>
        <div class="md-box md-compact">${renderMarkdownLite(sel.project_map_text)}</div>
      </section>
    `
      : "";

    bodyHtml = `
      <div class="meta-card">
        <div class="meta-top">
          <div class="task-title">${esc(sel.name)}</div>
          <span class="badge ${badge.cls}">${esc(badge.text)}</span>
        </div>
        <div class="meta-sub">
          backend=<code>${esc(sel.backend)}</code> · workspace=<code>${esc(sel.workspace)}</code> · route=<code>${esc(sel.route)}</code> · handle=<code>${esc(sel.handle_id)}</code> · attempt=<code>${sel.attempt}</code>
          ${sel.daemon_alive ? ' · <span class="alive-dot">● 守护运行中</span>' : ""}
        </div>
        ${filesBar ? `<div class="files-bar">${filesBar}</div>` : ""}
      </div>
      ${confirmCard}
      ${briefCard}
      ${pmCard}
    `;
  }

  root.innerHTML = `
    <header class="topbar">
      <div class="top-row">
        <select id="sel-task" class="sel" ${state.tasks.length === 0 ? "disabled" : ""}>
          ${taskOptions || "<option>暂无任务</option>"}
        </select>
        <button id="btn-refresh" class="btn btn-ghost" title="刷新状态（0 Token）">🔄</button>
        <button id="btn-toggle-add" class="btn btn-ghost" title="添加已有项目或任务目录">+ 目录</button>
      </div>
      <div id="add-root-bar" class="add-bar hidden">
        <input id="inp-add-root" class="inp" type="text" placeholder="粘贴项目根目录或任务目录路径..." />
        <button id="btn-add-root" class="btn btn-primary">添加</button>
      </div>
      ${state.notice ? `<div class="banner banner-ok">${esc(state.notice)}</div>` : ""}
      ${state.error ? `<div class="banner banner-err">${esc(state.error)}</div>` : ""}
    </header>
    <main class="content">
      ${bodyHtml}
    </main>
  `;

  bindEvents();
}

function bindEvents() {
  const selEl = document.getElementById("sel-task");
  if (selEl) {
    selEl.onchange = async () => {
      state.notice = "";
      try {
        await callAppTool("panel_get_task", { task_dir: selEl.value });
      } catch (e) {
        state.error = e.message;
        render();
      }
    };
  }

  const btnRef = document.getElementById("btn-refresh");
  if (btnRef) {
    btnRef.onclick = async () => {
      state.notice = "";
      try {
        const td = state.selected?.task_dir;
        await callAppTool(td ? "panel_get_task" : "panel_list_tasks", td ? { task_dir: td } : {});
      } catch (e) {
        state.error = e.message;
        render();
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
        render();
      }
    };
  }

  document.querySelectorAll(".file-open-btn").forEach((btn) => {
    btn.onclick = () => openFileInPane(btn.getAttribute("data-uri"), btn.getAttribute("data-path"));
  });

  const btnApprove = document.getElementById("btn-approve");
  if (btnApprove && state.selected) {
    btnApprove.onclick = async () => {
      state.busyConfirm = true;
      render();
      try {
        await callAppTool("panel_confirm_code", { task_dir: state.selected.task_dir, action: "approve" });
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyConfirm = false;
        render();
      }
    };
  }

  const btnArch = document.getElementById("btn-arch-auto");
  if (btnArch && state.selected) {
    btnArch.onclick = async () => {
      state.busyConfirm = true;
      render();
      try {
        await callAppTool("panel_confirm_code", { task_dir: state.selected.task_dir, action: "architect_auto" });
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyConfirm = false;
        render();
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
        render();
        return;
      }
      state.busyConfirm = true;
      render();
      try {
        await callAppTool("panel_confirm_code", {
          task_dir: state.selected.task_dir,
          action: "revise",
          message: msg,
        });
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyConfirm = false;
        render();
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
      render();
      try {
        await callAppTool("panel_run_brief", { task_dir: state.selected.task_dir, question: q });
      } catch (e) {
        state.error = e.message;
      } finally {
        state.busyBrief = false;
        render();
      }
    };
  }
}

setInterval(() => {
  const el = document.getElementById("live-timer");
  if (!el || state.remainingSec === null) return;
  const elapsed = Math.floor((Date.now() - state.countdownBaseMs) / 1000);
  const cur = Math.max(0, state.remainingSec - elapsed);
  el.textContent = cur > 0 ? `倒计时 ${formatCountdown(cur)} 后转架构师代审` : "已满 10 min，正转交总架构师审核确认...";
}, 1000);

// Register handlers BEFORE app.connect() per SEP-1865 / Antigravity checklist
app.addEventListener("toolinput", () => {
  render();
});

app.addEventListener("toolresult", (result) => {
  if (result?.structuredContent) {
    applySnapshot(result.structuredContent);
  }
});

app.addEventListener("hostcontextchanged", (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
});

(async () => {
  render();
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
    }, 350);
  } catch (err) {
    state.error = `面板连接宿主失败: ${err?.message || err}`;
    render();
  }
})();
