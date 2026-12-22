// AgentArchive zero-dependency viewer controller.

import {
  buildLineDiff,
  esc,
  highlightCode,
  renderAnsi,
  renderDiffOps,
  renderMarkdown,
  renderUnifiedPatch,
} from "./markdown.js";
import {
  cleanUserContent,
  displayValue,
  elapsed,
  formatTokens,
  groupItems,
  millis,
  parse,
  resultReceipts,
  thoughtPreview,
  toolModel,
} from "./model.js";

const $ = (id) => document.getElementById(id);

const SVG_CHEV = `<svg class="chev" width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 3.5 10.5 8 6 12.5"/></svg>`;
const SVG_THOUGHT = `<svg class="t-icon" width="14" height="14" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><path d="M10 3a5.5 5.5 0 0 0-3.5 9.7c.5.4.8 1 .9 1.6h5.2c.1-.6.4-1.2.9-1.6A5.5 5.5 0 0 0 10 3z"/><line x1="7.8" y1="16.8" x2="12.2" y2="16.8"/></svg>`;

const hashParams = () => new URLSearchParams(location.hash.replace(/^#/, ""));

const state = {
  tab: "sessions", // "sessions" | "evidence"
  query: "",
  harness: "",
  children: false,
  sessions: [],
  cursor: null,
  total: 0,
  hits: [],
  sourceId: hashParams().get("source") || "",
  focusLine: Number(hashParams().get("line") || 0),
  page: null,
  items: [],
  verbose: false,
  expandThinking: false, // Starts collapsed by default
  drawer: "", // "" | "related" | "turns" | "activity"
  usage: null,
  usageSource: "",
  collapsedGroups: new Set(),
  theme: localStorage.getItem("agentarchive_theme") || "dark",
  listAbort: null,
  loadAbort: null,
};

async function api(url, signal) {
  const res = await fetch(url, { signal, credentials: "same-origin" });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function showError(msg) {
  const el = $("error-banner");
  if (!msg) {
    el.hidden = true;
    el.textContent = "";
  } else {
    el.hidden = false;
    el.textContent = msg;
  }
}

function shortProject(value) {
  return String(value || "Other sessions").split("/").filter(Boolean).slice(-1)[0] || "Other sessions";
}

function applyTheme(theme) {
  state.theme = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = state.theme;
  try { localStorage.setItem("agentarchive_theme", state.theme); } catch {}
}

// ── Sidebar Rendering & Data Fetching ───────────────────────────────────────

let listTimer = null;
function scheduleListFetch(immediate = false) {
  clearTimeout(listTimer);
  listTimer = setTimeout(fetchSidebar, immediate ? 0 : 160);
}

async function fetchSidebar() {
  state.listAbort?.abort();
  const ctrl = new AbortController();
  state.listAbort = ctrl;
  try {
    if (state.tab === "evidence") {
      if (!state.query.trim()) {
        state.hits = [];
        renderSidebar();
        return;
      }
      const data = await api(`/api/search?q=${encodeURIComponent(state.query.trim())}&limit=30`, ctrl.signal);
      state.hits = data.hits || [];
      renderSidebar();
      return;
    }
    const qs = new URLSearchParams({
      q: state.query,
      harness: state.harness,
      children: state.children ? "1" : "0",
      limit: "100",
    });
    const data = await api(`/api/sessions?${qs}`, ctrl.signal);
    state.sessions = data.sessions || [];
    state.cursor = data.next_cursor || null;
    state.total = data.total || 0;
    renderSidebar();
  } catch (err) {
    if (err.name !== "AbortError") showError(err.message);
  }
}

async function fetchMoreSessions() {
  if (!state.cursor) return;
  try {
    const qs = new URLSearchParams({
      q: state.query,
      harness: state.harness,
      children: state.children ? "1" : "0",
      cursor: state.cursor,
      limit: "100",
    });
    const data = await api(`/api/sessions?${qs}`);
    state.sessions.push(...(data.sessions || []));
    state.cursor = data.next_cursor || null;
    renderSidebar();
  } catch (err) {
    showError(err.message);
  }
}

function renderSidebar() {
  const list = $("sidebar-list");
  const footer = $("sidebar-footer");
  $("session-filters").hidden = state.tab !== "sessions";
  $("search-input").placeholder = state.tab === "evidence" ? "Search all evidence" : "Search sessions";

  if (state.tab === "evidence") {
    if (!state.query.trim()) {
      list.innerHTML = `<div class="sidebar-footer" style="border:0;padding:12px 6px">Type a query to search archived evidence.</div>`;
      footer.textContent = "Evidence search · local archive";
      return;
    }
    if (!state.hits.length) {
      list.innerHTML = `<div class="sidebar-footer" style="border:0;padding:12px 6px">No evidence matches.</div>`;
      footer.textContent = "0 hits · local archive";
      return;
    }
    list.innerHTML = state.hits.map((hit, idx) => `
      <button class="hit-row" data-hit-idx="${idx}" ${hit.source_id ? "" : "disabled"}>
        <div class="hit-meta">
          <span class="s-dot ${esc(hit.harness || "")}"></span>
          <span>${esc(hit.harness || "")}</span>
          ${hit.line_no ? `<span>· L${esc(hit.line_no)}</span>` : ""}
        </div>
        <div class="hit-snippet">${esc(hit.text || hit.snippet || hit.title || "")}</div>
      </button>
    `).join("");
    footer.textContent = `${state.hits.length} evidence hits`;
    return;
  }

  const groups = new Map();
  for (const s of state.sessions) {
    const key = s.project || s.harness || "Other";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(s);
  }

  const chunks = [];
  for (const [key, rows] of groups) {
    const collapsed = state.collapsedGroups.has(key);
    chunks.push(`
      <button class="group-head" data-group="${esc(key)}" aria-expanded="${!collapsed}">
        <span>${esc(shortProject(key))}</span>
        ${SVG_CHEV}
      </button>
    `);
    if (!collapsed) {
      for (const s of rows) {
        const selected = s.source_id === state.sourceId ? " selected" : "";
        chunks.push(`
          <button class="session-row${selected}" data-source-id="${esc(s.source_id)}" title="${esc(s.title)}">
            <span class="s-dot ${esc(s.harness)}"></span>
            <span class="s-title">${esc(s.title || s.session_id)}</span>
          </button>
        `);
      }
    }
  }
  if (state.cursor) {
    chunks.push(`<button id="btn-more-sessions" class="load-more-btn">Load more sessions</button>`);
  }
  list.innerHTML = chunks.join("") || `<div class="sidebar-footer" style="border:0;padding:12px 6px">No matching sessions.</div>`;
  footer.textContent = `${state.sessions.length} of ${state.total} sessions · local archive`;
}

// ── Transcript Loading & Paging ─────────────────────────────────────────────

function rememberAnchor() {
  const box = $("thread-scroll");
  const top = box.getBoundingClientRect().top;
  const nodes = box.querySelectorAll("[data-event-line]");
  for (const el of nodes) {
    const rect = el.getBoundingClientRect();
    if (rect.bottom > top) {
      return { line: el.dataset.eventLine, offset: rect.top - top };
    }
  }
  return null;
}

function restoreAnchor(saved) {
  if (!saved) return;
  const box = $("thread-scroll");
  const el = box.querySelector(`[data-event-line="${CSS.escape(saved.line)}"]`);
  if (!el) return;
  box.scrollTop += el.getBoundingClientRect().top - box.getBoundingClientRect().top - saved.offset;
}

function scrollToLine(line) {
  if (!line) return;
  requestAnimationFrame(() => {
    const box = $("thread-scroll");
    let target = box.querySelector(`[data-event-line="${line}"]`);
    if (!target) {
      const all = [...box.querySelectorAll("[data-event-line]")];
      target = all.reverse().find((el) => Number(el.dataset.eventLine) <= line);
    }
    if (target) {
      // If inside a collapsed work-group, open it so the target is visible
      const wg = target.closest(".work-group");
      if (wg) wg.dataset.open = "true";
      target.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  });
}

async function loadSession(id, from = 1, where = "replace", focusLine = 0) {
  if (!id) return;
  state.loadAbort?.abort();
  const ctrl = new AbortController();
  state.loadAbort = ctrl;
  showError("");

  const saved = where !== "replace" ? rememberAnchor() : null;
  try {
    const qs = new URLSearchParams({
      from_line: String(from),
      limit: "350",
      focus_line: String(focusLine || 0),
    });
    const data = await api(`/api/transcripts/${encodeURIComponent(id)}?${qs}`, ctrl.signal);
    state.sourceId = id;
    if (where === "replace") {
      state.page = data;
      state.items = data.items || [];
      state.usage = null;
      state.usageSource = "";
      state.drawer = "";
      updateDrawers();
    } else {
      state.page = {
        ...data,
        previous_line: where === "earlier" ? data.previous_line : state.page.previous_line,
        next_line: where === "later" ? data.next_line : state.page.next_line,
      };
      const merged = new Map();
      for (const item of [...state.items, ...(data.items || [])]) {
        merged.set(`${item.line}:${item.index}`, item);
      }
      state.items = [...merged.values()].sort((a, b) => a.line - b.line || a.index - b.index);
    }

    history.replaceState(null, "", `#source=${encodeURIComponent(id)}&line=${focusLine || data.from_line || 1}`);
    updateHeader();
    renderThread();
    renderSidebar();

    if (where === "replace") {
      if (focusLine) scrollToLine(data.focus_line || focusLine);
      else $("thread-scroll").scrollTop = 0;
    } else {
      restoreAnchor(saved);
    }
    updateJumpButton();
  } catch (err) {
    if (err.name !== "AbortError") showError(err.message);
  }
}

function updateHeader() {
  const src = state.page?.source;
  if (!src) {
    $("session-title").textContent = "Select a session";
    $("session-meta").textContent = "Read-only local archive";
    $("btn-thinking").hidden = true;
    $("btn-related").hidden = true;
    $("btn-turns").hidden = true;
    $("btn-activity").hidden = true;
    $("btn-refresh-top").hidden = true;
    return;
  }
  $("session-title").textContent = state.page.title || src.title || src.session_id;
  const meta = [
    src.harness,
    state.page.model || src.model,
    shortProject(state.page.cwd || src.project),
  ].filter(Boolean);
  $("session-meta").textContent = meta.join(" · ");

  const thoughtCount = state.items.filter((i) => i.kind === "reasoning").length;
  $("btn-thinking").hidden = thoughtCount === 0;
  $("btn-thinking").classList.toggle("active", state.expandThinking);
  $("btn-thinking-label").textContent = state.expandThinking
    ? `Collapse thinking (${thoughtCount})`
    : `Thinking (${thoughtCount})`;

  const related = state.page.related || [];
  $("btn-related").hidden = related.length === 0;
  $("btn-related-label").textContent = `Related (${related.length})`;
  $("btn-turns").hidden = false;
  $("btn-activity").hidden = false;
  $("btn-refresh-top").hidden = false;
}

// ── Media / Lazy Item Fetch ─────────────────────────────────────────────────

function renderMediaCards(part) {
  const media = part?.media || [];
  if (!media.length || !state.sourceId) return "";
  const cards = media.map((m, idx) => {
    const url = `/api/transcripts/${encodeURIComponent(state.sourceId)}/media?line=${part.ref.line}&index=${part.ref.index}&asset=${idx}`;
    const mime = String(m.media_type || "");
    const label = m.label || mime || "Attachment";
    if (m.external) {
      return `<div class="media-card"><div class="media-caption">External media: <a href="${esc(m.url || "#")}" target="_blank" rel="noreferrer noopener">${esc(label)}</a></div></div>`;
    }
    if (mime.startsWith("image/")) {
      return `<div class="media-card"><img src="${url}" alt="${esc(label)}" loading="lazy"><div class="media-caption">${esc(label)}</div></div>`;
    }
    if (mime.startsWith("audio/")) {
      return `<div class="media-card"><audio controls src="${url}"></audio><div class="media-caption">${esc(label)}</div></div>`;
    }
    if (mime.startsWith("video/")) {
      return `<div class="media-card"><video controls src="${url}"></video><div class="media-caption">${esc(label)}</div></div>`;
    }
    if (mime === "application/pdf") {
      return `<div class="media-card"><iframe src="${url}" title="${esc(label)}"></iframe><div class="media-caption">${esc(label)} · <a href="${url}" target="_blank" rel="noreferrer noopener">Open PDF</a></div></div>`;
    }
    return `<div class="media-card"><div class="media-caption"><a href="${url}" target="_blank" rel="noreferrer noopener">${esc(label)}</a></div></div>`;
  }).join("");
  return `<div class="media-row">${cards}</div>`;
}

async function fetchFullItemText(ref) {
  let out = "";
  let offset = 0;
  for (let guard = 0; guard < 16; guard++) {
    const data = await api(`/api/transcripts/${encodeURIComponent(state.sourceId)}/item?line=${ref.line}&index=${ref.index}&offset=${offset}&limit=65536`);
    out += data.text || "";
    if (data.next_offset == null) break;
    offset = data.next_offset;
  }
  return out;
}

// ── Tool Step Detail Renderer (Lazy on expand) ──────────────────────────────

function buildStepDetailHtml(step) {
  const m = step.model;
  const parts = [];

  // Subtle metadata line (tool name, cwd, duration, exit status)
  const meta = [`<span>${esc(m.name)}</span>`];
  if (m.cwd) meta.push(`<span>${esc(m.cwd)}</span>`);
  if (m.timing) meta.push(`<span>${esc(elapsed(m.timing.ms))}</span>`);
  if (m.status === "error") meta.push(`<span class="badge-err">Failed</span>`);
  else if (m.status === "done") meta.push(`<span class="badge-ok">Done</span>`);
  meta.push(`<span>L${step.item.line}</span>`);
  parts.push(`<div class="tool-meta-line">${meta.join("<span>·</span>")}</div>`);

  // Edit / Patch Diff
  if (m.diffPair) {
    const ops = buildLineDiff(m.diffPair.oldStr, m.diffPair.newStr);
    parts.push(renderDiffOps(ops, m.diffPair.path));
  } else if (m.rawPatch) {
    parts.push(renderUnifiedPatch(m.rawPatch, m.filePath || "Patch"));
  } else if (m.code) {
    // Shell command or orchestration script
    const lang = m.kind === "script" ? "js" : "bash";
    const title = m.kind === "script" ? "Script" : "Command";
    parts.push(`
      <div class="cmd-box">
        <div class="cmd-bar"><span>${title}</span><button class="copy-btn" data-copy="${esc(m.code)}">Copy</button></div>
        <pre class="cmd-pre"><code>${highlightCode(m.code, lang)}</code></pre>
      </div>
    `);
  } else if (m.filePath && m.kind === "read") {
    parts.push(`<div class="tool-meta-line">File: <code>${esc(m.filePath)}</code></div>`);
  }

  // Output / Receipts
  for (const res of m.resultParts) {
    const text = res.text_preview || "";
    const receipts = resultReceipts(text);
    const bodyText = receipts.length === 1 && typeof receipts[0].output === "string"
      ? receipts[0].output
      : text;
    if (bodyText.trim()) {
      const rendered = m.kind === "shell" || /\x1b\[/.test(bodyText)
        ? renderAnsi(bodyText)
        : (m.kind === "read" && m.filePath
          ? highlightCode(bodyText, m.filePath.split(".").pop())
          : esc(bodyText));
      const truncBtn = res.truncated
        ? `<button class="copy-btn" data-load-full-line="${res.ref.line}" data-load-full-index="${res.ref.index}">Load all (${res.char_count.toLocaleString()} chars)</button>`
        : "";
      parts.push(`
        <div class="out-box">
          <div class="cmd-bar">
            <span>Output${res.truncated ? ` · showing first ${text.length.toLocaleString()} of ${res.char_count.toLocaleString()} chars` : ""}</span>
            <div>${truncBtn}<button class="copy-btn" data-copy="${esc(bodyText)}">Copy</button></div>
          </div>
          <pre class="out-pre" data-full-target="${res.ref.line}:${res.ref.index}">${rendered}</pre>
        </div>
      `);
    }
    const mediaHtml = renderMediaCards(res);
    if (mediaHtml) parts.push(mediaHtml);
  }

  // Raw receipt fallback
  const rawPayload = typeof m.input === "string" ? m.input : displayValue(m.input);
  parts.push(`
    <details class="raw-disclosure">
      <summary>Raw request JSON</summary>
      <div class="code-block"><pre><code>${highlightCode(rawPayload, "json")}</code></pre></div>
    </details>
  `);

  return `<div class="tool-detail">${parts.join("")}</div>`;
}

// ── Thread Renderer (Exact Claude Desktop Cadence + CoT) ────────────────────

// Cache step models by DOM key so lazy expansion is O(1)
let stepRegistry = new Map();

function renderThread() {
  const inner = $("thread-inner");
  stepRegistry = new Map();

  if (!state.page) {
    inner.innerHTML = `<div class="empty-state"><p class="empty-title">Choose a session from the sidebar</p><p class="empty-sub">Reads live from your retained JSONL transcripts, including historical chain-of-thought summaries.</p></div>`;
    return;
  }

  const blocks = groupItems(state.items, { verbose: state.verbose });
  const html = [];

  // Top pager only when earlier lines exist
  if (state.page.previous_line) {
    html.push(`<div class="pager-bar"><button class="pager-btn" id="btn-load-earlier">Load earlier</button></div>`);
  }

  let stepSeq = 0;

  for (const block of blocks) {
    if (block.type === "message" && block.item.role === "user") {
      const cleaned = cleanUserContent(block.item.text_preview || "");
      const media = renderMediaCards(block.item);
      const loadFull = block.item.truncated
        ? `<button class="show-more-btn" data-expand-user-line="${block.item.ref.line}" data-expand-user-index="${block.item.ref.index}">Load full prompt (${block.item.char_count.toLocaleString()} chars)</button>`
        : "";
      html.push(`
        <div class="user-turn" data-event-line="${block.line}">
          <div class="user-bubble">
            <div class="user-bubble-body" data-clamp-candidate="true">${renderMarkdown(cleaned)}</div>
            ${loadFull}
          </div>
          ${media}
        </div>
      `);
    } else if (block.type === "message" && block.item.role === "assistant") {
      const text = block.item.text_preview || "";
      const media = renderMediaCards(block.item);
      html.push(`
        <div class="assistant-prose" data-event-line="${block.line}">
          ${renderMarkdown(text)}
          ${media}
        </div>
      `);
    } else if (block.type === "thinking") {
      const item = block.item;
      const open = state.expandThinking ? "true" : "false";
      const preview = item.opaque ? "Plaintext unavailable" : thoughtPreview(item.text_preview || "");
      const body = item.opaque
        ? `<div class="thinking-opaque">${esc(item.text_preview || "Encrypted reasoning")}</div>`
        : renderMarkdown(item.text_preview || "");
      const key = `t-${stepSeq++}`;
      stepRegistry.set(key, { type: "thinking", item });
      html.push(`
        <div class="thinking-block" data-open="${open}" data-event-line="${block.line}" data-think-key="${key}">
          <button class="thinking-toggle" type="button">
            ${SVG_THOUGHT}
            <span class="t-label">Thought process</span>
            <span class="t-preview">${esc(preview)}</span>
            <span class="t-chev">${SVG_CHEV}</span>
          </button>
          <div class="thinking-body" data-think-body="${key}">${body}</div>
        </div>
      `);
    } else if (block.type === "work_group") {
      const openGroup = state.expandThinking && block.thoughts > 0 ? "true" : "false";
      const cotHint = block.thoughts
        ? `<span class="wg-cot-hint">· ${block.thoughts} ${block.thoughts === 1 ? "thought" : "thoughts"}</span>`
        : "";
      const rows = block.steps.map((step) => {
        const key = `s-${stepSeq++}`;
        stepRegistry.set(key, step);
        if (step.type === "thinking") {
          const item = step.item;
          const openRow = state.expandThinking ? "true" : "false";
          const preview = item.opaque ? "Plaintext unavailable" : thoughtPreview(item.text_preview || "", 110);
          const bodyHtml = openRow === "true"
            ? `<div class="step-thought-content">${item.opaque ? `<div class="thinking-opaque">${esc(item.text_preview || "")}</div>` : renderMarkdown(item.text_preview || "")}</div>`
            : "";
          return `
            <div class="step-row step-thinking" data-open="${openRow}" data-step-key="${key}" data-event-line="${item.line}">
              <button class="step-head" type="button">
                <span class="step-thought-icon">${SVG_THOUGHT}</span>
                <span class="step-title step-title-collapsed">${esc(preview || "Thought process")}</span>
                <span class="step-title step-title-open">Thought process</span>
                <span class="step-chev">${SVG_CHEV}</span>
              </button>
              <div class="step-body" data-rendered="${openRow}">${bodyHtml}</div>
            </div>
          `;
        }
        const m = step.model;
        const failed = m.status === "error" ? `<span class="step-failed">Failed</span>` : "";
        const dur = m.timing && m.timing.ms >= 100 ? `<span class="step-dur">${esc(elapsed(m.timing.ms))}</span>` : "";
        return `
          <div class="step-row" data-open="false" data-step-key="${key}" data-event-line="${step.item.line}">
            <button class="step-head" type="button">
              <span class="step-title">${esc(m.label)}</span>
              ${failed}
              <span class="step-chev">${SVG_CHEV}</span>
              ${dur}
            </button>
            <div class="step-body" data-rendered="false"></div>
          </div>
        `;
      }).join("");

      html.push(`
        <section class="work-group" data-open="${openGroup}" data-has-thoughts="${block.thoughts > 0}" data-event-line="${block.line}">
          <button class="work-group-summary" type="button">
            <span>${esc(block.summary)}</span>
            ${cotHint}
            <span class="wg-chev">${SVG_CHEV}</span>
          </button>
          <div class="work-card">${rows}</div>
        </section>
      `);
    } else if (block.type === "attachment") {
      html.push(`<div data-event-line="${block.line}">${renderMediaCards(block.item)}</div>`);
    } else if (block.type === "boundary") {
      html.push(`
        <div class="boundary-note" data-event-line="${block.line}">
          <div><strong>${esc(block.item.title || "System")}</strong>${block.item.text_preview ? renderMarkdown(block.item.text_preview) : ""}</div>
        </div>
      `);
    } else {
      html.push(`
        <details class="meta-disclosure" data-event-line="${block.line}">
          <summary>${esc(block.item.title || block.item.kind || "Metadata")} · L${block.line}</summary>
          <div class="code-block"><pre><code>${highlightCode(block.item.text_preview || "", "json")}</code></pre></div>
        </details>
      `);
    }
  }

  // Bottom pager
  if (state.page.next_line) {
    html.push(`<div class="pager-bar"><span></span><button class="pager-btn" id="btn-load-later">Load newer</button></div>`);
  }

  inner.innerHTML = html.join("");

  // Clamp long user bubbles (>204px) with gradient fade + "Show more" (exact Claude Desktop behavior)
  for (const body of inner.querySelectorAll("[data-clamp-candidate]")) {
    if (body.scrollHeight > 218) {
      body.classList.add("clamped");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "show-more-btn";
      btn.textContent = "Show more";
      btn.addEventListener("click", () => {
        const clamped = body.classList.toggle("clamped");
        btn.textContent = clamped ? "Show more" : "Show less";
      });
      body.parentElement.appendChild(btn);
    }
  }
}

// ── Drawers: Related / Turns / Activity ─────────────────────────────────────

function updateDrawers() {
  $("btn-related").classList.toggle("active", state.drawer === "related");
  $("btn-turns").classList.toggle("active", state.drawer === "turns");
  $("btn-activity").classList.toggle("active", state.drawer === "activity");

  $("related-drawer").hidden = state.drawer !== "related";
  $("turns-drawer").hidden = state.drawer !== "turns";
  $("activity-drawer").hidden = state.drawer !== "activity";

  if (state.drawer === "related") renderRelatedDrawer();
  else if (state.drawer === "turns") renderTurnsDrawer();
  else if (state.drawer === "activity") renderActivityDrawer();
}

function renderRelatedDrawer() {
  const el = $("related-drawer");
  const related = state.page?.related || [];
  el.innerHTML = `
    <div class="drawer-head"><span>Parent & subagent rollouts (${related.length})</span><button class="copy-btn" data-close-drawer>Close</button></div>
    <div class="related-grid">
      ${related.map((r) => `
        <button class="related-chip" data-open-source="${esc(r.source_id)}">
          <span class="tag">${esc(r.kind)}</span>
          <span class="r-title">${esc(r.title || r.session_id)}</span>
        </button>
      `).join("")}
    </div>
  `;
}

async function renderTurnsDrawer() {
  const el = $("turns-drawer");
  if (!state.sourceId) return;
  if (state.usageSource !== state.sourceId || !state.usage) {
    el.innerHTML = `<div class="drawer-head"><span>Loading turn token usage…</span><button class="copy-btn" data-close-drawer>Close</button></div>`;
    try {
      const line = state.items[0]?.line || 1;
      state.usage = await api(`/api/transcripts/${encodeURIComponent(state.sourceId)}/usage?line=${line}`);
      state.usageSource = state.sourceId;
    } catch (err) {
      el.innerHTML = `<div class="drawer-head"><span>Failed to load usage: ${esc(err.message)}</span><button class="copy-btn" data-close-drawer>Close</button></div>`;
      return;
    }
  }
  const turns = state.usage.turns || [];
  const agg = { input: 0, cached: 0, cache_write: 0, uncached: 0, output: 0, reasoning: 0, calls: 0, tools: 0 };
  for (const t of turns) {
    const tt = t.totals || {};
    agg.input += Number(tt.input || 0);
    agg.cached += Number(tt.cached || 0);
    agg.cache_write += Number(tt.cache_write || 0);
    agg.uncached += Number(tt.uncached || 0);
    agg.output += Number(tt.output || 0);
    agg.reasoning += Number(tt.reasoning || 0);
    agg.calls += Number(t.steps || 0);
    agg.tools += Number(t.tool_calls || 0);
  }
  const maxIn = Math.max(1, ...turns.map((t) => Number(t.totals?.input || 0)));
  el.innerHTML = `
    <div class="drawer-head"><span>Turn token analysis (${state.usage.turn_count ?? turns.length} turns · ${agg.calls} model calls · ${agg.tools} tools)</span><button class="copy-btn" data-close-drawer>Close</button></div>
    <div class="turns-summary">
      <div class="stat-box"><div class="stat-k">Total input</div><div class="stat-v">${formatTokens(agg.input)}</div></div>
      <div class="stat-box"><div class="stat-k">Cache read</div><div class="stat-v">${formatTokens(agg.cached)}</div></div>
      <div class="stat-box"><div class="stat-k">Cache write</div><div class="stat-v">${formatTokens(agg.cache_write)}</div></div>
      <div class="stat-box"><div class="stat-k">Uncached</div><div class="stat-v">${formatTokens(agg.uncached)}</div></div>
      <div class="stat-box"><div class="stat-k">Output</div><div class="stat-v">${formatTokens(agg.output)}</div></div>
      <div class="stat-box"><div class="stat-k">Thinking</div><div class="stat-v">${formatTokens(agg.reasoning)}</div></div>
    </div>
    <table class="turns-table">
      <thead><tr><th>Turn</th><th>Prompt</th><th class="num">Calls</th><th class="num">Tools</th><th class="num">Input</th><th></th><th class="num">Output</th></tr></thead>
      <tbody>
        ${turns.slice(-60).map((t, idx) => {
          const tin = Number(t.totals?.input || 0);
          const tout = Number(t.totals?.output || 0);
          const pct = Math.min(100, Math.round((tin / maxIn) * 100));
          const num = t.turn ?? t.index ?? (idx + 1);
          return `
            <tr class="clickable" data-jump-line="${t.line || 1}">
              <td>#${num}</td>
              <td>${esc(String(t.title || "").slice(0, 76))}</td>
              <td class="num">${t.steps ?? "—"}</td>
              <td class="num">${t.tool_calls ?? 0}</td>
              <td class="num">${formatTokens(tin)}</td>
              <td><span class="turn-bar-track"><span class="turn-bar-fill" style="width:${pct}%"></span></span></td>
              <td class="num">${formatTokens(tout)}</td>
            </tr>
          `;
        }).join("")}
      </tbody>
    </table>
  `;
}

function renderActivityDrawer() {
  const el = $("activity-drawer");
  const points = [];
  const bars = [];
  for (const item of state.items) {
    if (item.kind === "message" && item.timestamp) {
      const t = millis(item.timestamp);
      if (t != null) points.push({ line: item.line, t, label: `${item.role} · L${item.line}` });
    } else if (item.kind === "tool") {
      const m = toolModel(item);
      if (m.timing) {
        bars.push({ line: item.line, from: m.timing.from, to: m.timing.to, err: m.status === "error", label: `${m.label} (${elapsed(m.timing.ms)})` });
      }
    }
  }
  const allT = [...points.map((p) => p.t), ...bars.flatMap((b) => [b.from, b.to])];
  if (allT.length < 2) {
    el.innerHTML = `<div class="drawer-head"><span>No timed activity recorded in this page.</span><button class="copy-btn" data-close-drawer>Close</button></div>`;
    return;
  }
  const minT = Math.min(...allT);
  const span = Math.max(1, Math.max(...allT) - minT);
  const pct = (t) => (((t - minT) / span) * 100).toFixed(2);
  el.innerHTML = `
    <div class="drawer-head"><span>Loaded page activity (${elapsed(span)} span · ${points.length} messages · ${bars.length} timed tools)</span><button class="copy-btn" data-close-drawer>Close</button></div>
    <div class="activity-track">
      ${points.map((p) => `<div class="act-dot" style="left:${pct(p.t)}%" title="${esc(p.label)}" data-jump-line="${p.line}"></div>`).join("")}
      ${bars.map((b) => {
        const left = pct(b.from);
        const width = Math.max(0.4, ((b.to - b.from) / span) * 100).toFixed(2);
        return `<div class="act-bar${b.err ? " error" : ""}" style="left:${left}%;width:${width}%" title="${esc(b.label)}" data-jump-line="${b.line}"></div>`;
      }).join("")}
    </div>
  `;
}

// ── Jump-to-bottom visibility ───────────────────────────────────────────────

function updateJumpButton() {
  const box = $("thread-scroll");
  const far = box.scrollHeight - box.scrollTop - box.clientHeight > 260;
  $("btn-jump-bottom").hidden = !state.page || !far;
}

// ── Toggle all Thinking blocks ──────────────────────────────────────────────

function toggleAllThinking() {
  state.expandThinking = !state.expandThinking;
  updateHeader();
  const inner = $("thread-inner");
  for (const el of inner.querySelectorAll(".thinking-block")) {
    el.dataset.open = state.expandThinking ? "true" : "false";
    if (state.expandThinking) maybeHydrateThinkingBlock(el);
  }
  for (const wg of inner.querySelectorAll('.work-group[data-has-thoughts="true"]')) {
    if (state.expandThinking) wg.dataset.open = "true";
    for (const row of wg.querySelectorAll(".step-row.step-thinking")) {
      row.dataset.open = state.expandThinking ? "true" : "false";
      if (state.expandThinking) ensureStepRendered(row);
    }
  }
}

async function maybeHydrateThinkingBlock(el) {
  const key = el.dataset.thinkKey;
  const entry = stepRegistry.get(key);
  if (!entry || !entry.item.truncated || el.dataset.hydrated === "true") return;
  el.dataset.hydrated = "true";
  try {
    const full = await fetchFullItemText(entry.item.ref);
    const body = el.querySelector(`[data-think-body="${key}"]`);
    if (body) body.innerHTML = renderMarkdown(full);
  } catch {}
}

async function ensureStepRendered(row) {
  const body = row.querySelector(".step-body");
  if (!body || body.dataset.rendered === "true") return;
  const step = stepRegistry.get(row.dataset.stepKey);
  if (!step) return;
  body.dataset.rendered = "true";
  if (step.type === "thinking") {
    const item = step.item;
    body.innerHTML = `<div class="step-thought-content">${item.opaque ? `<div class="thinking-opaque">${esc(item.text_preview || "")}</div>` : renderMarkdown(item.text_preview || "")}</div>`;
    if (item.truncated && !item.opaque) {
      try {
        const full = await fetchFullItemText(item.ref);
        body.innerHTML = `<div class="step-thought-content">${renderMarkdown(full)}</div>`;
      } catch {}
    }
  } else {
    body.innerHTML = buildStepDetailHtml(step);
  }
}

// ── Event Delegation & Wiring ───────────────────────────────────────────────

function initEvents() {
  $("btn-sidebar-close").addEventListener("click", () => { $("app").dataset.sidebar = "false"; });
  $("btn-sidebar-open").addEventListener("click", () => { $("app").dataset.sidebar = "true"; });

  $("tab-sessions").addEventListener("click", () => {
    state.tab = "sessions";
    $("tab-sessions").classList.add("active");
    $("tab-evidence").classList.remove("active");
    $("tab-sessions").setAttribute("aria-selected", "true");
    $("tab-evidence").setAttribute("aria-selected", "false");
    scheduleListFetch(true);
  });

  $("tab-evidence").addEventListener("click", () => {
    state.tab = "evidence";
    $("tab-evidence").classList.add("active");
    $("tab-sessions").classList.remove("active");
    $("tab-evidence").setAttribute("aria-selected", "true");
    $("tab-sessions").setAttribute("aria-selected", "false");
    scheduleListFetch(true);
  });

  $("search-input").addEventListener("input", (e) => {
    state.query = e.target.value;
    scheduleListFetch(false);
  });

  document.querySelector(".harness-pills").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-harness]");
    if (!btn) return;
    state.harness = btn.dataset.harness;
    for (const p of document.querySelectorAll(".harness-pills .pill")) {
      p.classList.toggle("active", p === btn);
    }
    scheduleListFetch(true);
  });

  $("chk-children").addEventListener("change", (e) => {
    state.children = e.target.checked;
    scheduleListFetch(true);
  });

  $("sidebar-list").addEventListener("click", (e) => {
    const more = e.target.closest("#btn-more-sessions");
    if (more) { fetchMoreSessions(); return; }

    const grp = e.target.closest("[data-group]");
    if (grp) {
      const key = grp.dataset.group;
      if (state.collapsedGroups.has(key)) state.collapsedGroups.delete(key);
      else state.collapsedGroups.add(key);
      renderSidebar();
      return;
    }

    const row = e.target.closest("[data-source-id]");
    if (row) {
      loadSession(row.dataset.sourceId, 1, "replace", 0);
      if (window.innerWidth < 780) $("app").dataset.sidebar = "false";
      return;
    }

    const hitBtn = e.target.closest("[data-hit-idx]");
    if (hitBtn) {
      const hit = state.hits[Number(hitBtn.dataset.hitIdx)];
      if (hit?.source_id) loadSession(hit.source_id, 1, "replace", hit.line_no || 1);
    }
  });

  $("btn-thinking").addEventListener("click", toggleAllThinking);
  $("btn-related").addEventListener("click", () => {
    state.drawer = state.drawer === "related" ? "" : "related";
    updateDrawers();
  });
  $("btn-turns").addEventListener("click", () => {
    state.drawer = state.drawer === "turns" ? "" : "turns";
    updateDrawers();
  });
  $("btn-activity").addEventListener("click", () => {
    state.drawer = state.drawer === "activity" ? "" : "activity";
    updateDrawers();
  });
  $("btn-verbose").addEventListener("click", () => {
    state.verbose = !state.verbose;
    $("btn-verbose").classList.toggle("active", state.verbose);
    renderThread();
  });
  $("btn-refresh-top").addEventListener("click", () => {
    if (state.sourceId) loadSession(state.sourceId, state.page?.from_line || 1, "replace", 0);
  });
  $("btn-theme").addEventListener("click", () => {
    applyTheme(state.theme === "dark" ? "light" : "dark");
  });

  $("btn-jump-bottom").addEventListener("click", () => {
    const box = $("thread-scroll");
    box.scrollTo({ top: box.scrollHeight, behavior: "smooth" });
  });
  $("thread-scroll").addEventListener("scroll", updateJumpButton, { passive: true });

  // Drawers click delegation
  for (const id of ["related-drawer", "turns-drawer", "activity-drawer"]) {
    $(id).addEventListener("click", (e) => {
      if (e.target.closest("[data-close-drawer]")) {
        state.drawer = "";
        updateDrawers();
        return;
      }
      const openSrc = e.target.closest("[data-open-source]");
      if (openSrc) {
        loadSession(openSrc.dataset.openSource, 1, "replace", 0);
        return;
      }
      const jump = e.target.closest("[data-jump-line]");
      if (jump) {
        const line = Number(jump.dataset.jumpLine);
        if (line >= (state.page?.from_line || 1) && line <= (state.page?.to_line || 0)) {
          scrollToLine(line);
        } else {
          loadSession(state.sourceId, 1, "replace", line);
        }
      }
    });
  }

  // Thread click delegation
  $("thread-inner").addEventListener("click", async (e) => {
    const copyBtn = e.target.closest("[data-copy]");
    if (copyBtn) {
      try {
        await navigator.clipboard.writeText(copyBtn.dataset.copy);
        const orig = copyBtn.textContent;
        copyBtn.textContent = "Copied";
        setTimeout(() => { copyBtn.textContent = orig; }, 1200);
      } catch {}
      return;
    }

    const fullBtn = e.target.closest("[data-load-full-line]");
    if (fullBtn) {
      const line = Number(fullBtn.dataset.loadFullLine);
      const index = Number(fullBtn.dataset.loadFullIndex);
      fullBtn.textContent = "Loading…";
      fullBtn.disabled = true;
      try {
        const full = await fetchFullItemText({ line, index });
        const pre = $("thread-inner").querySelector(`[data-full-target="${line}:${index}"]`);
        if (pre) pre.innerHTML = renderAnsi(full);
        fullBtn.remove();
      } catch (err) {
        fullBtn.textContent = `Error: ${err.message}`;
      }
      return;
    }

    const userFull = e.target.closest("[data-expand-user-line]");
    if (userFull) {
      const line = Number(userFull.dataset.expandUserLine);
      const index = Number(userFull.dataset.expandUserIndex);
      userFull.textContent = "Loading…";
      try {
        const full = await fetchFullItemText({ line, index });
        const body = userFull.parentElement.querySelector(".user-bubble-body");
        if (body) {
          body.innerHTML = renderMarkdown(cleanUserContent(full));
          body.classList.remove("clamped");
        }
        userFull.remove();
      } catch (err) {
        userFull.textContent = `Error: ${err.message}`;
      }
      return;
    }

    if (e.target.closest("#btn-load-earlier") && state.page?.previous_line) {
      loadSession(state.sourceId, state.page.previous_line, "earlier", 0);
      return;
    }
    if (e.target.closest("#btn-load-later") && state.page?.next_line) {
      loadSession(state.sourceId, state.page.next_line, "later", 0);
      return;
    }
    if (e.target.closest("#btn-refresh") && state.sourceId) {
      loadSession(state.sourceId, state.page?.from_line || 1, "replace", 0);
      return;
    }

    const thinkToggle = e.target.closest(".thinking-toggle");
    if (thinkToggle) {
      const block = thinkToggle.closest(".thinking-block");
      const open = block.dataset.open !== "true";
      block.dataset.open = open ? "true" : "false";
      if (open) maybeHydrateThinkingBlock(block);
      return;
    }

    const wgSummary = e.target.closest(".work-group-summary");
    if (wgSummary) {
      const wg = wgSummary.closest(".work-group");
      wg.dataset.open = wg.dataset.open === "true" ? "false" : "true";
      return;
    }

    const stepHead = e.target.closest(".step-head");
    if (stepHead) {
      const row = stepHead.closest(".step-row");
      const open = row.dataset.open !== "true";
      row.dataset.open = open ? "true" : "false";
      if (open) ensureStepRendered(row);
    }
  });

  // Keyboard shortcuts
  window.addEventListener("keydown", (e) => {
    const tag = (e.target?.tagName || "").toLowerCase();
    const typing = tag === "input" || tag === "textarea";
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      $("app").dataset.sidebar = "true";
      $("search-input").focus();
      $("search-input").select();
      return;
    }
    if (!typing && !e.metaKey && !e.ctrlKey && !e.altKey && e.key.toLowerCase() === "t" && state.page) {
      toggleAllThinking();
      return;
    }
    if (e.key === "Escape") {
      if (state.drawer) { state.drawer = ""; updateDrawers(); }
      else if (window.innerWidth < 780) $("app").dataset.sidebar = "false";
    }
  });
}

// ── Boot ────────────────────────────────────────────────────────────────────

window.addEventListener("hashchange", () => {
  const params = hashParams();
  const nextId = params.get("source") || "";
  const nextLine = Number(params.get("line") || 0);
  if (nextId && (nextId !== state.sourceId || nextLine !== state.focusLine)) {
    state.focusLine = nextLine;
    loadSession(nextId, 1, "replace", nextLine);
  }
});

applyTheme(state.theme);
initEvents();
fetchSidebar();
if (state.sourceId) {
  loadSession(state.sourceId, 1, "replace", state.focusLine);
}
