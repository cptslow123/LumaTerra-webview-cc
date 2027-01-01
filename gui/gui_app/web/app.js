(() => {
  "use strict";
  const TOKEN = window.__GUI_TOKEN__;
  const _els = new Map();
  const $ = (id) => {
    const el = document.getElementById(id);
    if (el) return el;
    // Return a detached dummy element for legacy/removed IDs so missing elements never crash init
    if (!_els.has(id)) _els.set(id, document.createElement("div"));
    return _els.get(id);
  };
  const state = {
    seq: 0, running: false, goalMode: false, canResume: false, permissionMode: "workspace", enableTools: true,
    workspaceRoot: "", currentSessionId: "", sessionKind: "workspace", model: "", provider: "openai", base_url: "",
    effort: "default", theme: "light", sessions: [], modifiedFiles: [], maxSteps: 50, current_step: 0,
    pendingApprovalId: null, readonlyView: false, presets: [], session_title: "New chat", max_goal_rounds: 16,
    contextWindow: 128000, compactThreshold: 0.8,
  };
  let attachments = [], recentWorkspaces = [], knownProjects = [], fetchedModels = [];
  let curAssistant = null, activeTurnAssistant = null, curThinkingBox = null, curThinkingTextEl = null, curThinkingContent = "";
  let curProseEl = null, curProseText = "", curThinkingStartTs = 0, thinkingTimer = null;
  let lastUserBlock = null, pollTimer = null, pollBusy = false, renderScheduled = false;
  let todoCollapsed = false;
  let currentPlanCache = { todos: [], done: 0, total: 0, goal: { text: "", completed: false } };
  const toolCards = new Map(), toolArgsById = new Map(), approvalCards = new Map(), progressQueue = [];

  async function api(path, method = "GET", body = null) {
    const headers = { "X-GUI-Token": TOKEN };
    if (body !== null) headers["Content-Type"] = "application/json";
    const resp = await fetch(path, { method, headers, body: body !== null ? JSON.stringify(body) : undefined });
    const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
    if (!data.ok && data.error && method === "POST" && path !== "/api/test_connection") toast(data.error, true);
    return data;
  }

  function toast(msg, isError = false) {
    const el = document.createElement("div");
    el.className = "toast"; if (isError) el.style.borderColor = "var(--danger)";
    el.textContent = msg; $("toastStack").appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .25s"; setTimeout(() => el.remove(), 260); }, 3200);
  }

  // Built-in modal dialog replaces native window.prompt/confirm (which don't work reliably in Edge --app)
  function uiPrompt(title, msg, defaultValue = "", placeholder = "") {
    return new Promise((resolve) => {
      const modal = $("uiDialogModal"), inp = $("uiDialogInput");
      $("uiDialogTitle").textContent = title; $("uiDialogMsg").textContent = msg || "";
      inp.classList.remove("hidden"); inp.value = defaultValue || ""; inp.placeholder = placeholder || "";
      modal.classList.remove("hidden");
      setTimeout(() => { inp.focus(); inp.select(); }, 30);
      const ok = $("uiDialogOk"), cancel = $("uiDialogCancel");
      const cleanup = (val) => {
        modal.classList.add("hidden");
        ok.onclick = null; cancel.onclick = null; inp.onkeydown = null;
        resolve(val);
      };
      ok.onclick = () => cleanup(inp.value.trim() || null);
      cancel.onclick = () => cleanup(null);
      inp.onkeydown = (e) => {
        if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); cleanup(inp.value.trim() || null); }
        if (e.key === "Escape") { e.preventDefault(); cleanup(null); }
      };
    });
  }

  function uiConfirm(title, msg) {
    return new Promise((resolve) => {
      const modal = $("uiDialogModal");
      $("uiDialogTitle").textContent = title; $("uiDialogMsg").textContent = msg || "";
      $("uiDialogInput").classList.add("hidden"); modal.classList.remove("hidden");
      const ok = $("uiDialogOk"), cancel = $("uiDialogCancel");
      const cleanup = (val) => { modal.classList.add("hidden"); ok.onclick = null; cancel.onclick = null; resolve(val); };
      ok.onclick = () => cleanup(true); cancel.onclick = () => cleanup(false);
    });
  }

  function esc(s) { return String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }
  function parseCw(val, fallback = 128000) {
    if (val === null || val === undefined) return fallback;
    const s = String(val).trim().replace(/,/g, "").replace(/_/g, "").toLowerCase();
    if (!s) return fallback;
    const m = s.match(/^([0-9]+(?:\.[0-9]+)?)\s*([km])?$/);
    if (!m) return null;
    const mult = m[2] === "k" ? 1000 : (m[2] === "m" ? 1000000 : 1);
    const n = Math.round(parseFloat(m[1]) * mult);
    return Math.max(4096, Math.min(n, 2000000));
  }
  function formatCw(n) {
    n = Number(n || 128000);
    if (n >= 1000000 && n % 100000 === 0) return (n / 1000000).toFixed(1).replace(/\.0$/, "") + "m";
    if (n >= 1000 && n % 1000 === 0) return (n / 1000) + "k";
    return String(n);
  }
  function bindMultiChipBox(box, models, initiallySelected, renderFooter) {
    const selected = new Set(initiallySelected || []);
    box.innerHTML = `<div class="muted-small" style="padding:2px 4px 6px">可多选（点击标签切换选中，已选 <b class="mc-count">${selected.size}</b> 个）：</div>` +
      `<div class="mc-chips">` + models.map(m => `<span class="cfg-fetched-item ${selected.has(m) ? "selected" : ""}" data-mc="${esc(m)}">${esc(m)}</span>`).join("") + `</div>` +
      `<div class="mc-toolbar" style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;padding:4px;align-items:center"></div>`;
    const countEl = box.querySelector(".mc-count");
    const toolbar = box.querySelector(".mc-toolbar");
    const sync = () => {
      countEl.textContent = String(selected.size);
      box.querySelectorAll("[data-mc]").forEach(el => el.classList.toggle("selected", selected.has(el.dataset.mc)));
    };
    box.querySelectorAll("[data-mc]").forEach(el => el.onclick = () => {
      const m = el.dataset.mc;
      if (selected.has(m)) selected.delete(m); else selected.add(m);
      sync();
    });
    renderFooter(toolbar, selected, sync);
  }
  const COPY_ICON_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>';
  const CHECK_ICON_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>';

  function inlineMd(text) {
    const codes = [];
    let s = text.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(`<code>${esc(c)}</code>`); return `\u0000C${codes.length - 1}\u0000`; });
    s = esc(s);
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    s = s.replace(/(^|[\s(])(https?:\/\/[^\s<>)]+[^\s<>).,;，。！？])/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\u0000C(\d+)\u0000/g, (_, i) => codes[Number(i)] || "");
    return s;
  }

  function renderMarkdown(raw, isStreaming = false) {
    let text = String(raw || "");
    if (isStreaming) text += "STREAMCURSORPLACEHOLDER";
    const lines = text.split("\n"), out = [];
    let i = 0, inCode = false, codeLang = "", codeLines = [], listType = null;
    const flushList = () => { if (listType) { out.push(`</${listType}>`); listType = null; } };
    while (i < lines.length) {
      const line = lines[i];
      if (inCode) {
        if (line.trim().startsWith("```")) {
          out.push(`<div class="code-block-wrap"><div class="code-head"><span>${esc(codeLang || "code")}</span><button class="copy-code-btn">复制</button></div><pre><code>${esc(codeLines.join("\n"))}</code></pre></div>`);
          inCode = false; codeLines = []; codeLang = "";
        } else codeLines.push(line);
        i++; continue;
      }
      if (line.trim().startsWith("```")) { flushList(); inCode = true; codeLang = line.trim().slice(3).trim(); codeLines = []; i++; continue; }
      const hMatch = line.match(/^(#{1,3})\s+(.*)$/);
      if (hMatch) { flushList(); const lvl = hMatch[1].length; out.push(`<h${lvl}>${inlineMd(hMatch[2])}</h${lvl}>`); i++; continue; }
      const ulMatch = line.match(/^\s*[-*•]\s+(.*)$/);
      const olMatch = line.match(/^\s*(\d+)\.\s+(.*)$/);
      if (ulMatch) { if (listType !== "ul") { flushList(); listType = "ul"; out.push("<ul>"); } out.push(`<li>${inlineMd(ulMatch[1])}</li>`); i++; continue; }
      if (olMatch) { if (listType !== "ol") { flushList(); listType = "ol"; out.push("<ol>"); } out.push(`<li>${inlineMd(olMatch[2])}</li>`); i++; continue; }
      if (/^\s*>\s?/.test(line)) { flushList(); out.push(`<blockquote>${inlineMd(line.replace(/^\s*>\s?/, ""))}</blockquote>`); i++; continue; }
      if (line.trim() === "") { flushList(); i++; continue; }
      flushList();
      let para = [line]; i++;
      while (i < lines.length) {
        const nl = lines[i];
        if (nl.trim() === "" || nl.trim().startsWith("```") || /^\s*[-*•]\s+/.test(nl) || /^\s*\d+\.\s+/.test(nl) || /^(#{1,3})\s+/.test(nl) || /^\s*>/.test(nl)) break;
        para.push(nl); i++;
      }
      out.push(`<p>${inlineMd(para.join(" "))}</p>`);
    }
    if (inCode) out.push(`<div class="code-block-wrap"><div class="code-head"><span>${esc(codeLang || "code")}</span><button class="copy-code-btn">复制</button></div><pre><code>${esc(codeLines.join("\n"))}</code></pre></div>`);
    flushList();
    let html = out.join("");
    if (isStreaming) html = html.replace("STREAMCURSORPLACEHOLDER", '<span class="stream-cursor"></span>');
    return html;
  }

  function bindCopyButtons(root) {
    root.querySelectorAll(".copy-code-btn").forEach(btn => {
      if (btn.dataset.bound) return;
      btn.dataset.bound = "1";
      btn.onclick = (e) => {
        e.stopPropagation();
        const pre = btn.closest(".code-block-wrap").querySelector("code");
        navigator.clipboard.writeText(pre.textContent).then(() => { btn.textContent = "已复制"; setTimeout(() => btn.textContent = "复制", 1500); });
      };
    });
  }

  function scrollToBottom(force = false) {
    const sc = $("chatScroll");
    const nearBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 160;
    if (force || nearBottom) sc.scrollTop = sc.scrollHeight;
  }

  // Move composer between welcome center slot and bottom dock slot (strictly one place at a time)
  function setChatMode(isChat) {
    const welcomeSlot = $("welcomeComposerSlot"), dockSlot = $("dockComposerSlot");
    const card = $("composerCard");
    const chips = $("suggestionChips");
    if (isChat) {
      if (card.parentElement !== dockSlot) dockSlot.insertBefore(card, dockSlot.firstChild);
      $("welcomeBlock").classList.add("hidden");
      $("chatScroll").classList.remove("hidden");
      $("topHeader").classList.remove("hidden");
      $("suggestionChips").classList.add("hidden");
      $("composerFootnote").classList.remove("hidden");
      if ($("welcomeFloatingBar")) $("welcomeFloatingBar").classList.add("hidden");
    } else {
      if (card.parentElement !== welcomeSlot) welcomeSlot.insertBefore(card, chips || null);
      if (chips && chips.parentElement !== welcomeSlot) welcomeSlot.appendChild(chips);
      $("welcomeBlock").classList.remove("hidden");
      $("chatScroll").classList.add("hidden");
      $("topHeader").classList.add("hidden");
      $("suggestionChips").classList.remove("hidden");
      refreshGreeting();
      $("composerFootnote").classList.add("hidden");
      if ($("welcomeFloatingBar")) $("welcomeFloatingBar").classList.toggle("hidden", $("sidebar").classList.contains("collapsed"));
    }
    document.querySelector(".main-area").classList.toggle("is-welcome", !isChat);
    // Adjust dock composer zone styling when card is in dockSlot vs welcomeSlot
    dockSlot.classList.toggle("has-card", isChat);
    $("bottomDock").classList.toggle("welcome-mode", !isChat);
  }

  function resetStreamState() {
    curAssistant = null; activeTurnAssistant = null; curThinkingBox = null; curThinkingTextEl = null; curThinkingContent = "";
    curProseEl = null; curProseText = "";
    toolCards.clear(); approvalCards.clear(); progressQueue.length = 0;
    state.pendingApprovalId = null;
  }

  function cleanupEmptyAssistantBlocks() {
    document.querySelectorAll("#messagesContainer .msg-assistant").forEach(b => {
      const body = b.querySelector(".assistant-body");
      if (!body) return;
      const clone = body.cloneNode(true);
      clone.querySelectorAll(".thinking-live-status, .copy-msg-btn-ai").forEach(el => el.remove());
      if (!clone.textContent.trim() && !clone.querySelector("img, pre, .tool-card, .approval-card")) {
        if (b !== (curAssistant && curAssistant.el)) b.remove();
      }
    });
  }

  function ensureLiveStatus(a) {
    if (!a.statusEl || !document.body.contains(a.statusEl)) {
      a.statusEl = document.createElement("div");
      a.statusEl.className = "thinking-live-status";
      a.statusEl.setAttribute("role", "button");
      a.statusEl.title = "点击折叠 / 展开思考内容";
      a.statusEl.innerHTML = '<span class="t-chev">›</span><span class="t-label">thinking</span><span class="t-dots"><i>.</i><i>.</i><i>.</i></span><span class="t-preview"></span><span class="t-elapsed"></span>';
    }
    a.body.appendChild(a.statusEl);
    return a.statusEl;
  }

  function showLiveStatus() {
    if (!state.running) return;
    const a = ensureAssistantBlock();
    const st = ensureLiveStatus(a);
    st.classList.remove("hidden");
    st.style.display = "flex";
    if (!a.liveStartTs) {
      a.liveStartTs = Date.now();
      if (a.liveTimer) clearInterval(a.liveTimer);
      a.liveTimer = setInterval(() => {
        if (a.statusEl && a.statusEl.style.display !== "none") {
          const sec = ((Date.now() - a.liveStartTs) / 1000).toFixed(1);
          const el = a.statusEl.querySelector(".t-elapsed");
          if (el) el.textContent = `${sec}s`;
        } else if (a.liveTimer) {
          clearInterval(a.liveTimer); a.liveTimer = null;
        }
      }, 150);
    }
    scrollToBottom();
  }

  function hideLiveStatus(a = curAssistant || activeTurnAssistant) {
    if (!a) return;
    if (a.statusEl) { a.statusEl.classList.add("hidden"); a.statusEl.style.display = "none"; }
    if (a.liveTimer) { clearInterval(a.liveTimer); a.liveTimer = null; }
    a.liveStartTs = 0;
  }

  function ensureAssistantBlock() {
    if (curAssistant && curAssistant.el && document.body.contains(curAssistant.el)) return curAssistant;
    if (activeTurnAssistant && activeTurnAssistant.el && document.body.contains(activeTurnAssistant.el)) {
      curAssistant = activeTurnAssistant; return curAssistant;
    }
    setChatMode(true);
    const block = document.createElement("div");
    block.className = "msg-block msg-assistant";
    block.innerHTML = '<div class="assistant-avatar"><img src="/assets/icon.png" alt="" class="avatar-icon-img"></div><div class="assistant-body"></div>';
    $("messagesContainer").appendChild(block);
    curAssistant = { el: block, body: block.querySelector(".assistant-body") };
    activeTurnAssistant = curAssistant;
    return curAssistant;
  }

  function thinkingFirstLine(raw) {
    const lines = String(raw || "").split("\n").map(l => l.trim()).filter(Boolean);
    return lines[0] || "";
  }

  function updateThinkingPreview(box, raw) {
    if (!box) return;
    const prev = box.querySelector(".thinking-preview");
    if (prev) prev.textContent = thinkingFirstLine(raw);
  }

  function finalizeThinking() {
    if (thinkingTimer) { clearInterval(thinkingTimer); thinkingTimer = null; }
    if (curThinkingBox) {
      curThinkingBox.classList.add("done"); curThinkingBox.classList.remove("open", "live");
      curThinkingBox.classList.remove("user-collapsed");
      const hdr = curThinkingBox.querySelector(".thinking-header");
      if (hdr) hdr.style.display = "flex";
      const sp = curThinkingBox.querySelector(".thinking-spinner");
      if (sp) sp.style.display = "none";
      const label = curThinkingBox.querySelector(".thinking-title");
      if (label) label.remove();
      const prev = curThinkingBox.querySelector(".thinking-preview");
      if (prev) prev.style.display = "";
      const chev = curThinkingBox.querySelector(".thinking-chevron");
      if (chev) chev.style.display = "";
      updateThinkingPreview(curThinkingBox, curThinkingContent);
    }
    curThinkingBox = null; curThinkingTextEl = null; curThinkingContent = "";
    hideLiveStatus();
  }

  function appendThinkingChunk(chunk, skipRender = false) {
    const a = ensureAssistantBlock();
    if (!skipRender) showLiveStatus();
    if (!curThinkingBox) {
      curThinkingBox = document.createElement("div");
      curThinkingBox.className = "thinking-box open live";
      curThinkingBox.innerHTML = '<button class="thinking-header" type="button"><span class="thinking-spinner"></span><span class="thinking-preview"></span><span class="thinking-chevron">›</span></button><div class="thinking-scroll"></div>';
      const st = ensureLiveStatus(a);
      a.body.insertBefore(curThinkingBox, st.nextSibling);
      if (!skipRender) {
        // While thinking: live status line on top, streaming thinking content directly on next line
        curThinkingBox.querySelector(".thinking-header").style.display = "none";
      }
      curThinkingTextEl = curThinkingBox.querySelector(".thinking-scroll");
      curThinkingContent = "";
    }
    if (skipRender) return;
    curThinkingContent += chunk;
    curThinkingTextEl.textContent = curThinkingContent;
    if (curThinkingBox.classList.contains("user-collapsed")) {
      const pv = a.statusEl && a.statusEl.querySelector(".t-preview");
      if (pv) pv.textContent = thinkingFirstLine(curThinkingContent);
    } else {
      curThinkingTextEl.scrollTop = curThinkingTextEl.scrollHeight;
    }
    scrollToBottom();
  }

  function toggleLiveThinkingCollapse(statusEl) {
    if (!statusEl) return;
    const bodyEl = statusEl.parentElement;
    if (!bodyEl) return;
    const box = bodyEl.querySelector(".thinking-box.live");
    const collapsed = !statusEl.classList.contains("collapsed");
    statusEl.classList.toggle("collapsed", collapsed);
    statusEl.classList.toggle("has-preview", collapsed);
    if (box) box.classList.toggle("user-collapsed", collapsed);
    if (collapsed) {
      const txt = (box && curThinkingBox === box) ? curThinkingContent : (box && box.querySelector(".thinking-scroll") ? box.querySelector(".thinking-scroll").textContent : "");
      const pv = statusEl.querySelector(".t-preview");
      if (pv) pv.textContent = thinkingFirstLine(txt);
    }
  }

  function scheduleProseRender() {
    if (renderScheduled) return;
    renderScheduled = true;
    requestAnimationFrame(() => {
      renderScheduled = false;
      if (!curProseEl || !document.body.contains(curProseEl)) return;
      curProseEl.innerHTML = renderMarkdown(curProseText, true);
      bindCopyButtons(curProseEl);
      scrollToBottom();
    });
  }

  function appendTextChunk(chunk, skipMarkdown = false) {
    if (curThinkingBox && curThinkingContent.length > 0) finalizeThinking();
    const a = ensureAssistantBlock();
    hideLiveStatus(a);
    if (!curProseEl) { curProseEl = document.createElement("div"); curProseEl.className = "prose"; a.body.appendChild(curProseEl); curProseText = ""; }
    curProseText += chunk;
    if (!skipMarkdown) scheduleProseRender();
  }

  function attachAssistantCopyBtn(a) {
    if (!a) return;
    if (!a.copyBtn) {
      const btn = document.createElement("button");
      btn.className = "copy-msg-btn-ai";
      btn.type = "button"; btn.title = "复制回答";
      btn.innerHTML = COPY_ICON_SVG;
      btn.onclick = (e) => {
        e.stopPropagation();
        const txt = Array.from(a.body.querySelectorAll(".prose")).map(p => p.innerText).join("\n\n");
        navigator.clipboard.writeText(txt).then(() => { btn.innerHTML = CHECK_ICON_SVG; btn.classList.add("copied"); setTimeout(() => { btn.innerHTML = COPY_ICON_SVG; btn.classList.remove("copied"); }, 1400); });
      };
      a.copyBtn = btn;
    }
    if (a.copyBtn.parentNode !== a.body || a.body.lastElementChild !== a.copyBtn) a.body.appendChild(a.copyBtn);
  }

  function finalizeProse() {
    finalizeThinking();
    document.querySelectorAll("#messagesContainer .thinking-box.live").forEach(box => {
      box.classList.remove("open", "live"); box.classList.add("done");
      const hdr = box.querySelector(".thinking-header"); if (hdr) hdr.style.display = "flex";
      const lbl = box.querySelector(".thinking-title"); if (lbl) lbl.remove();
      const sp = box.querySelector(".thinking-spinner"); if (sp) sp.style.display = "none";
    });
    if (curProseEl && curProseText.trim()) {
      curProseEl.innerHTML = renderMarkdown(curProseText, false);
      bindCopyButtons(curProseEl);
    }
    if (curAssistant) attachAssistantCopyBtn(curAssistant);
    curProseEl = null; curProseText = "";
  }

  const TOOL_LABELS = { read_file: "Read", write_file: "Write", edit_file: "Edit", list_dir: "List", search_files: "Grep", apply_patch: "Patch", run_command: "Bash", web_search: "Search", web_scrape: "Fetch", "to-do-items": "Todo", goal: "Goal" };

  function renderDiffHtml(diffLines) {
    if (!diffLines || !diffLines.length) return "";
    return '<div class="diff-box">' + diffLines.map(d => {
      const cls = d.type === "add" ? "add" : (d.type === "del" ? "del" : "");
      const sign = d.type === "add" ? "+" : (d.type === "del" ? "-" : " ");
      const ln = d.type === "add" ? (d.new_no || "") : (d.old_no || "");
      return `<div class="diff-line ${cls}"><span class="ln">${ln}</span><span class="sign">${sign}</span><span>${esc(d.text)}</span></div>`;
    }).join("") + "</div>";
  }

  function buildToolDetail(name, args, ui, resultPreview) {
    const wrap = document.createElement("div");
    if (ui && ui.path) {
      const b = document.createElement("button");
      b.className = "detail-link-path"; b.textContent = ui.path;
      b.onclick = (e) => { e.stopPropagation(); openFileInInspector(ui.path); };
      wrap.appendChild(b);
    }
    if (ui && ui.kind === "diff") {
      wrap.innerHTML += renderDiffHtml(ui.diff_lines || []);
    } else if (ui && ui.kind === "patch" && Array.isArray(ui.items)) {
      ui.items.forEach(it => {
        if (it.kind === "diff") wrap.innerHTML += `<div class="mono-path">${esc(it.path)}</div>` + renderDiffHtml(it.diff_lines || []);
        else wrap.innerHTML += `<div class="mini-pre">${esc(it.error || "")}</div>`;
      });
    } else if (ui && ui.kind === "shell") {
      wrap.innerHTML += `<div class="mini-pre">❯ ${esc(ui.command || "")}\n\n${esc((ui.stdout || "") + (ui.stderr || "")) || "(无输出)"}</div>`;
    } else if (ui && ui.kind === "todo") {
      wrap.innerHTML += `<div class="mini-pre">${esc("已完成 " + (ui.done || 0) + "/" + (ui.total || 0))}</div>`;
    } else if (ui && ui.kind === "web" && ui.items) {
      const list = document.createElement("div");
      ui.items.forEach(it => {
        const d = document.createElement("div"); d.className = "web-result-item";
        d.innerHTML = `<a href="${esc(it.url)}" target="_blank" rel="noopener noreferrer">${esc(it.title)}</a><div class="url-line">${esc(it.url)}</div><p>${esc(it.snippet || "")}</p>`;
        list.appendChild(d);
      });
      wrap.appendChild(list);
    } else {
      const txt = (ui && (ui.preview || ui.text)) || resultPreview || JSON.stringify(args || {});
      wrap.innerHTML += `<div class="mini-pre">${esc(String(txt).slice(0, 4000))}</div>`;
    }
    return wrap;
  }

  function createToolCard({ id, name, args, summary, status, ui, resultPreview }) {
    const card = document.createElement("div");
    card.className = "tool-card" + (status === "running" ? " running" : "");
    const stClass = status === "ok" ? "ok" : (status === "denied" ? "denied" : "error");
    const icon = status === "running" ? '<span class="thinking-spinner"></span>' : `<span class="tool-status-icon ${stClass}">${status === "ok" ? "✓" : (status === "denied" ? "—" : "✕")}</span>`;
    card.innerHTML = `<button class="tool-row" type="button"><span>${icon}</span><span class="tool-name">${esc(TOOL_LABELS[name] || name)}</span><span class="tool-summary"></span><span class="tool-chevron">›</span></button><div class="tool-detail"></div>`;
    card.querySelector(".tool-summary").textContent = summary || "";
    card.querySelector(".tool-detail").appendChild(buildToolDetail(name, args, ui, resultPreview));
    card.querySelector(".tool-row").onclick = () => card.classList.toggle("open");
    toolCards.set(id, card);
    return card;
  }

  const progressCardsByIndex = new Map();
  function onToolProgress(ev) {
    finalizeProse();
    const a = ensureAssistantBlock();
    let card = progressCardsByIndex.get(ev.index);
    if (!card || !document.body.contains(card)) {
      card = document.createElement("div");
      card.className = "tool-card running";
      card.innerHTML = `<div class="tool-row"><span class="thinking-spinner"></span><span class="tool-name">Preparing</span><span class="tool-summary prog-txt"></span></div>`;
      a.body.appendChild(card);
      progressCardsByIndex.set(ev.index, card);
      progressQueue.push({ index: ev.index, name: ev.name || "", card });
    }
    card.querySelector(".tool-name").textContent = TOOL_LABELS[ev.name] || ev.name || "工具参数";
    card.querySelector(".prog-txt").textContent = `参数生成中 ${(ev.chars || 0).toLocaleString()} 字`;
    scrollToBottom();
  }

  function onToolStart(ev) {
    finalizeProse();
    toolArgsById.set(ev.id, ev.args || {});
    const card = createToolCard({ ...ev, status: "running" });
    let target = null;
    for (let i = 0; i < progressQueue.length; i++) {
      const item = progressQueue[i];
      if (!item.card || !document.body.contains(item.card)) { progressQueue.splice(i, 1); i--; continue; }
      if (!item.name || item.name === ev.name) { target = item; progressQueue.splice(i, 1); break; }
    }
    if (target) target.card.replaceWith(card); else ensureAssistantBlock().body.appendChild(card);
    scrollToBottom();
  }

  function onToolEnd(ev) {
    if (curAssistant && curAssistant.copyBtn) curAssistant.copyBtn.remove();
    const existing = toolCards.get(ev.id);
    const card = createToolCard({ id: ev.id, name: ev.name, args: toolArgsById.get(ev.id) || {}, summary: ev.summary, status: ev.status, ui: ev.ui, resultPreview: ev.result_preview });
    if (existing && document.body.contains(existing)) existing.replaceWith(card);
    else ensureAssistantBlock().body.appendChild(card);
    attachAssistantCopyBtn(curAssistant);
    updateDiffPanelFromModified();
    scrollToBottom();
  }

  function renderApprovalCard(ap) {
    if (!ap || !ap.approval_id || approvalCards.has(ap.approval_id)) return;
    state.pendingApprovalId = ap.approval_id;
    const a = ensureAssistantBlock();
    const card = document.createElement("div");
    card.className = "approval-card";
    card.dataset.tool = ap.tool || "";
    card.dataset.summary = (ap.preview && ap.preview.command) ? ap.preview.command : (ap.summary || "");
    let detailText = ap.detail || ap.summary || "";
    if (ap.preview && ap.preview.command) detailText = `工作目录：${ap.preview.cwd || state.workspaceRoot}\n命令：\n${ap.preview.command}`;
    card.innerHTML = `<div class="approval-head"><span>⚠</span><span>需要授权以继续</span><span class="approval-status-tag"></span></div><div class="approval-reason"></div><div class="approval-detail"></div><div class="approval-options"><button class="approval-opt" data-decision="allow_once"><span class="num">1</span><span>允许一次</span></button><button class="approval-opt" data-decision="allow_session"><span class="num">2</span><span>本次会话不再询问此类操作</span></button><button class="approval-opt" data-decision="deny"><span class="num">3</span><span>拒绝</span></button></div>`;
    card.querySelector(".approval-reason").textContent = `${ap.reason || ""} · ${ap.tool || ""}`;
    card.querySelector(".approval-detail").textContent = detailText.slice(0, 3000);
    card.querySelectorAll(".approval-opt").forEach(b => b.onclick = () => api("/api/approve", "POST", { approval_id: ap.approval_id, decision: b.dataset.decision }));
    approvalCards.set(ap.approval_id, card);
    if (a.copyBtn) a.copyBtn.remove();
    a.body.appendChild(card);
    attachAssistantCopyBtn(a);
    scrollToBottom(true);
  }

  function onApprovalResolved(ev) {
    const card = approvalCards.get(ev.approval_id);
    if (card) {
      const isDeny = ev.decision === "deny";
      approvalCards.delete(ev.approval_id);
      // tool_start already rendered the regular tool card right above; remove the approval card
      // so the command collapses seamlessly into the normal compact Bash/Edit card.
      const sibTools = card.parentElement ? Array.from(card.parentElement.children).filter(el => el !== card && el.classList.contains("tool-card")) : [];
      if (sibTools.length > 0) {
        card.remove();
      } else {
        card.classList.add("resolved");
        card.innerHTML = `<button class="tool-row" type="button"><span><span class="tool-status-icon ${isDeny ? "denied" : "ok"}">${isDeny ? "—" : "✓"}</span></span><span class="tool-name">${esc(TOOL_LABELS[card.dataset.tool] || card.dataset.tool || "操作")}</span><span class="tool-summary">${esc(card.dataset.summary || "")}</span><span class="approval-inline-tag ${isDeny ? "deny" : "ok"}">${isDeny ? "已拒绝" : "已允许"}</span></button>`;
      }
    }
    if (state.pendingApprovalId === ev.approval_id) state.pendingApprovalId = null;
  }

  function appendNotice(text) {
    finalizeProse();
    const el = document.createElement("div");
    el.className = "notice-pill"; el.textContent = text;
    const a = (activeTurnAssistant && document.body.contains(activeTurnAssistant.el)) ? activeTurnAssistant : null;
    if (a) {
      if (a.copyBtn) a.copyBtn.remove();
      a.body.appendChild(el); attachAssistantCopyBtn(a);
    } else {
      ensureAssistantBlock();
      if (curAssistant.copyBtn) curAssistant.copyBtn.remove();
      curAssistant.body.appendChild(el); attachAssistantCopyBtn(curAssistant);
    }
    scrollToBottom();
  }

  function addContinuationLine(text) {
    finalizeProse();
    const a = ensureAssistantBlock();
    const el = document.createElement("div");
    el.className = "continuation-line"; el.textContent = text || "已继续目标";
    if (a.copyBtn) a.copyBtn.remove();
    a.body.appendChild(el); attachAssistantCopyBtn(a);
    scrollToBottom(true);
  }

  function appendErrorBanner(msg) {
    finalizeProse();
    const el = document.createElement("div"); el.className = "error-banner"; el.textContent = msg;
    $("messagesContainer").appendChild(el); scrollToBottom(true);
  }

  function buildUserHtml(text, files) {
    let html = "";
    if (files && files.length) html += '<div class="user-files">' + files.map(f => f.preview ? `<span class="file-chip"><img src="${f.preview}">${esc(f.name)}</span>` : `<span class="file-chip">📄 ${esc(f.name)}</span>`).join("") + "</div>";
    if (text) html += `<div class="user-bubble-wrap"><div class="user-bubble">${esc(text)}</div><button class="copy-msg-btn" title="复制消息" data-copy="${esc(text)}">${COPY_ICON_SVG}</button></div>`;
    return html;
  }

  function appendUserBlock(text, files) {
    setChatMode(true);
    cleanupEmptyAssistantBlocks();
    curAssistant = null; activeTurnAssistant = null;
    const block = document.createElement("div");
    block.className = "msg-block msg-user"; block.innerHTML = buildUserHtml(text, files);
    $("messagesContainer").appendChild(block);
    scrollToBottom(true);
    lastUserBlock = block;
    return block;
  }

  function wrapTurnToolsIntoSummary() {
    if (!curAssistant || !document.body.contains(curAssistant.el)) return;
    const tools = Array.from(curAssistant.body.querySelectorAll(".tool-card"));
    if (tools.length < 2) return;
    const bar = document.createElement("div");
    bar.className = "tool-card";
    bar.innerHTML = `<button class="tool-row" type="button"><span style="color:var(--accent)">✳</span><span class="tool-summary">已完成 ${tools.length} 个工具调用 · 点击展开明细</span><span class="tool-chevron">›</span></button><div class="tool-detail"></div>`;
    const detail = bar.querySelector(".tool-detail");
    bar.querySelector(".tool-row").onclick = () => { bar.classList.toggle("open"); detail.style.display = bar.classList.contains("open") ? "flex" : "none"; detail.style.flexDirection = "column"; detail.style.gap = "6px"; };
    tools[0].before(bar);
    tools.forEach(t => detail.appendChild(t));
  }

  async function pollEvents() {
    if (pollBusy) return;
    pollBusy = true;
    try {
      const res = await api(`/api/events?since=${state.seq}`);
      if (res.ok) {
        for (const item of res.events) {
          if (item.seq <= state.seq) continue;
          state.seq = item.seq;
          if (!state.readonlyView) handleEvent(item.type, item.data);
        }
        state.seq = Math.max(state.seq, res.next_seq || state.seq);
        state.running = !!res.running;
        updateRunningUi(res);
      }
    } catch (e) {} finally { pollBusy = false; }
  }


  function updateRetryBadge(attempt, maxA, delay, rawMsg) {
    let badge = $("retryStatusBadge");
    if (!badge) {
      badge = document.createElement("div");
      badge.id = "retryStatusBadge";
      badge.style.cssText = "font-size:11.5px;color:var(--warning);background:var(--accent-soft);padding:4px 10px;border-radius:8px;margin-bottom:6px;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;";
      const dock = $("bottomDock");
      if (dock) dock.insertBefore(badge, dock.firstChild);
    }
    badge.textContent = `请求重试中 (第 ${attempt}/${maxA} 次)：${rawMsg || ""}`;
    badge.title = rawMsg || "";
    clearTimeout(badge._t);
    badge._t = setTimeout(() => { if (badge.parentNode) badge.remove(); }, (delay + 4) * 1000);
  }

  function updateRunningUi(res) {
    const btn = $("btnSend"), r = !!res.running;
    if (r) {
      btn.classList.add("stopping"); btn.textContent = "";
      $("stepIndicator").classList.remove("hidden");
      $("stepIndicator").textContent = `步骤 ${res.current_step || 0}/${res.max_steps || state.maxSteps}`;
    } else {
      btn.classList.remove("stopping"); btn.textContent = "↵";
      $("stepIndicator").classList.add("hidden");
    }
    if (res.pending_approval && !state.readonlyView) renderApprovalCard(res.pending_approval);
    if (!r) renderSessionList();
  }

  function handleEvent(type, data) {
    switch (type) {
      case "turn_start":
        finalizeProse();
        state.running = true;
        appendUserBlock(data.text, data.attachments || []);
        ensureAssistantBlock();
        showLiveStatus();
        $("sessionTitleLabel").textContent = data.text ? data.text.slice(0, 28) : "图片对话";
        $("btnResumeTask").classList.add("hidden");
        break;
      case "user_persisted":
        if (lastUserBlock && (data.files || []).some(f => f.preview)) {
          const fresh = document.createElement("div"); fresh.innerHTML = buildUserHtml(data.text, data.files || []);
          lastUserBlock.innerHTML = fresh.innerHTML;
        }
        break;
      case "thinking": appendThinkingChunk(data.chunk || ""); break;
      case "text": appendTextChunk(data.chunk || ""); break;
      case "tool_progress": onToolProgress(data); showLiveStatus(); break;
      case "tool_start": onToolStart(data); showLiveStatus(); break;
      case "tool_end":
        onToolEnd(data);
        if (data.ui && data.ui.kind === "todo") renderTodoPanel({ todos: data.ui.todos, done: data.ui.done, total: data.ui.total, goal: currentPlanCache.goal });
        break;
      case "plan_updated": renderTodoPanel(data); break;
      case "approval_required": renderApprovalCard(data); break;
      case "approval_resolved": onApprovalResolved(data); break;
      case "notice": appendNotice(data.text || ""); break;
      case "retrying":
        updateRetryBadge(data.attempt, data.max, data.delay, data.reason);
        break;
      case "continuation_marker": addContinuationLine("已继续任务"); break;
      case "goal_loop_round": addContinuationLine("已继续目标"); break;
      case "resume_start":
        activeTurnAssistant = null; curAssistant = null;
        addContinuationLine("已继续任务");
        break;
      case "step":
        state.current_step = data.current;
        if (state.running) $("stepIndicator").textContent = `步骤 ${data.current}/${data.max}`;
        break;
      case "compacted": {
        finalizeProse();
        const cc = document.createElement("div"); cc.className = "compact-card";
        cc.innerHTML = `<h4>已压缩 ${data.removed_count} 条早期对话为摘要</h4><pre>${esc(data.summary)}</pre>`;
        $("messagesContainer").appendChild(cc);
        if (data.stats) updateContextRing(data.stats.est_tokens, data.stats.messages);
        scrollToBottom(true);
        break;
      }
      case "session_title_updated":
        if (data.session_id === state.currentSessionId) { $("sessionTitleLabel").textContent = data.title; state.session_title = data.title; }
        refreshSessionsList();
        break;
      case "done":
        finalizeProse(); wrapTurnToolsIntoSummary(); state.running = false;
        hideLiveStatus();
        curAssistant = null; activeTurnAssistant = null;
        if (data.title) { $("sessionTitleLabel").textContent = data.title; state.session_title = data.title; }
        if (data.modified_files) { state.modifiedFiles = data.modified_files; refreshDiffPanel(); }
        if (data.can_resume) $("btnResumeTask").classList.remove("hidden"); else $("btnResumeTask").classList.add("hidden");
        cleanupEmptyAssistantBlocks();
        refreshSessionsList();
        break;
      case "error":
        state.running = false; hideLiveStatus(); appendErrorBanner(data.message || "发生错误");
        curAssistant = null; activeTurnAssistant = null;
        $("btnResumeTask").classList.remove("hidden");
        break;
      case "state_idle": state.running = false; break;
      default: break;
    }
  }


  function pickRandomGreeting(name) {
    const n = (name || "").trim();
    const hour = new Date().getHours();
    const pool = [
      "How can I help you today?",
      "What can I help you with today?",
    ];
    if (hour >= 5 && hour < 12) {
      pool.push("Good morning");
      if (n) pool.push(`Good morning, ${n}`);
    } else if (hour >= 12 && hour < 18) {
      pool.push("Good afternoon");
      if (n) pool.push(`Good afternoon, ${n}`);
    } else {
      pool.push("Good evening");
      if (n) pool.push(`Good evening, ${n}`);
    }
    if (n) pool.push(`${n} returns!`);
    pool.push("Coffee and Claude time?");
    return pool[Math.floor(Math.random() * pool.length)];
  }

  function refreshGreeting() {
    const g = pickRandomGreeting(state.user_name || "");
    const el = $("heroGreetingTitle");
    if (el) el.textContent = g;
    $("promptInput").placeholder = g;
  }

  function shortModelName(m) { return m && m.length > 24 ? m.slice(0, 24) + "…" : (m || "模型"); }
  const EFFORT_STEPS = [
    { key: "off", label: "Off", title: "Off" },
    { key: "default", label: "Default", title: "Default" },
    { key: "low", label: "Low", title: "Low" },
    { key: "medium", label: "Medium", title: "Medium" },
    { key: "high", label: "High", title: "High" },
    { key: "xhigh", label: "XHigh", title: "XHigh" },
    { key: "max", label: "Max", title: "Max" },
  ];
  function effortLabel(e) { const s = EFFORT_STEPS.find(x => x.key === e); return s ? s.label : (e || "Default"); }

  function contextLimitFor(m) {
    return state.contextWindow || 128000;
  }
  function updateContextRing(est, count) {
    const limit = contextLimitFor(state.model);
    const pct = Math.max(0, Math.min(100, (est || 0) * 100 / limit));
    const shown = pct < 1 && (est || 0) > 0 ? pct.toFixed(1) : String(Math.round(pct));
    const ring = $("ctxRingFill");
    if (ring) ring.setAttribute("stroke-dashoffset", String(47.1 * (1 - pct / 100)));
    $("ctxLabel").textContent = `${shown}%`;
    const th = Math.round((state.compactThreshold || 0.8) * 100);
    $("ctxPill").title = `上下文窗口 ${limit.toLocaleString()} tokens，估算占用 ${(est || 0).toLocaleString()}（${shown}%），自动压缩阈值 ${th}%，点击手动压缩`;
    if (state.contextStats) updateContextRingLast(est);
  }
  function updateContextRingLast() {}

  function applyPermissionBadge(mode) {
    state.permissionMode = mode;
    $("permLabel").textContent = mode === "unrestricted" ? "无限制" : "工作区";
    $("chipPermission").classList.toggle("danger-mode", mode === "unrestricted");
    $("cfgPermissionMode").value = mode;
  }

  function applyWebBadge(on) {
    $("webSwitchNav").classList.toggle("on", on);
    $("btnWebToggle").classList.toggle("active", on);
  }

  function applyState(st, nextSeq) {
    state.model = st.model; state.provider = st.provider; state.base_url = st.base_url;
    state.effort = st.effort || "default"; state.enableTools = !!st.enable_tools;
    state.workspaceRoot = st.workspace_root || ""; state.currentSessionId = st.session_id;
    state.sessionKind = st.session_kind || "workspace";
    state.sessions = st.sessions || []; state.modifiedFiles = st.modified_files || [];
    state.maxSteps = st.max_steps || 50; state.theme = st.theme || "light";
    state.session_title = st.session_title || "New chat";
    state.goalMode = !!st.goal_mode;
    state.user_name = st.user_name || "";
    recentWorkspaces = st.recent_workspaces || []; knownProjects = st.known_projects || [];
    if (nextSeq !== undefined && nextSeq !== null) state.seq = Math.max(state.seq, nextSeq);

    document.documentElement.setAttribute("data-theme", state.theme);
    $("modelLabel").textContent = shortModelName(st.model);
    $("effortLabel").textContent = effortLabel(state.effort);
    $("sessionTitleLabel").textContent = state.session_title;
    if ($("heroGreetingTitle") && $("welcomeBlock").style.display !== "none") refreshGreeting();
    applyWebBadge(state.enableTools);
    applyPermissionBadge(state.permissionMode);
    $("btnGoalMode").classList.toggle("active", state.goalMode);
    $("btnResumeTask").classList.toggle("hidden", !st.can_resume || state.running);

    const isGlobal = state.sessionKind === "chat";
    $("wsLabel").textContent = isGlobal ? "Chats" : (state.workspaceRoot ? state.workspaceRoot.split(/[\\/]/).filter(Boolean).pop() : "工作区");
    $("chipWorkspace").title = isGlobal ? "自由对话（不隶属于工作区）" : `工作区：${state.workspaceRoot}`;
    $("globalChatBadge").classList.toggle("hidden", !isGlobal);

    state.contextWindow = st.context_window || (st.context_stats && st.context_stats.context_window) || 128000;
    state.compactThreshold = st.compact_threshold || (st.context_stats && st.context_stats.compact_threshold) || 0.8;
    if (st.context_stats) {
      updateContextRing(st.context_stats.est_tokens, st.context_stats.messages);
      $("composerFootnote").textContent = `上下文约 ${st.context_stats.est_tokens.toLocaleString()} / ${state.contextWindow.toLocaleString()} tokens（${st.context_stats.messages} 条消息，阈值 ${Math.round(state.compactThreshold * 100)}%）`;
    }
    if (st.plan) { currentPlanCache = st.plan; renderTodoPanel(st.plan); }

    $("cfgProvider").value = st.provider || "openai";
    $("cfgBaseUrl").value = st.base_url || "";
    $("cfgModel").value = st.model || "";
    $("cfgEffort").value = state.effort;
    if ($("cfgContextWindow")) $("cfgContextWindow").value = formatCw(state.contextWindow);
    if ($("cfgCompactThreshold")) $("cfgCompactThreshold").value = Math.round(state.compactThreshold * 100);
    if (typeof renderSettingsEffortSlider === "function") renderSettingsEffortSlider();
    $("cfgMaskedKey").textContent = `当前 Key：${st.masked_key || "未设置"}`;
    if ($("cfgMaskedFcKey")) $("cfgMaskedFcKey").textContent = `当前 Firecrawl Key：${st.masked_firecrawl_key || "未设置"}`;
    $("cfgMaxSteps").value = st.max_steps || 50;
    $("cfgCommandTimeout").value = st.command_timeout || 120;
    $("cfgPwshPath").value = st.pwsh_path || "";
    $("connHint").textContent = `${st.model || ""} · ${st.base_url ? st.base_url.replace(/^https?:\/\//, "").slice(0, 18) : ""}`;

    renderSessionList();
    updateRunningUi({ running: state.running, current_step: st.current_step, max_steps: st.max_steps });
    refreshDiffPanel();
  }

  async function savePlanToBackend(partial) {
    const payload = {};
    if (partial.todos !== undefined) payload.todos = partial.todos;
    if (partial.goal !== undefined) payload.goal = partial.goal;
    const res = await api("/api/plan/update", "POST", payload);
    if (res.ok) { currentPlanCache = res.plan; renderTodoPanel(currentPlanCache); }
  }

  function renderTodoPanel(plan) {
    if (plan && plan.todos !== undefined) {
      currentPlanCache = { todos: plan.todos || [], done: plan.done || 0, total: plan.total !== undefined ? plan.total : (plan.todos || []).length, goal: plan.goal || currentPlanCache.goal };
    }
    const p = currentPlanCache, panel = $("todoPanel");
    if (!p.todos || !p.todos.length) {
      panel.classList.add("hidden");
    } else {
      panel.classList.remove("hidden");
      panel.classList.toggle("collapsed", todoCollapsed);
      $("todoCountText").textContent = `${p.done || 0} out of ${p.total || p.todos.length} tasks completed`;
      $("btnToggleTodoPanel").textContent = todoCollapsed ? "⌄" : "⌃";
      const ol = $("todoList"), prevScroll = ol.scrollTop;
      ol.innerHTML = "";
      p.todos.forEach((t, i) => {
        const st = t.status || "pending";
        const li = document.createElement("li"); li.className = st;
        const cb = document.createElement("input"); cb.type = "checkbox"; cb.className = "todo-checkbox"; cb.checked = st === "completed";
        cb.addEventListener("change", async () => {
          const arr = currentPlanCache.todos.map(x => ({ ...x }));
          arr[i].status = cb.checked ? "completed" : "pending";
          await savePlanToBackend({ todos: arr });
        });
        const num = document.createElement("span"); num.className = "todo-num"; num.textContent = `${i + 1}.`;
        const inp = document.createElement("input"); inp.type = "text"; inp.className = "todo-text-input"; inp.value = t.text || "";
        inp.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); inp.blur(); } });
        inp.addEventListener("change", async () => {
          const val = inp.value.trim();
          if (val) { const arr = currentPlanCache.todos.map(x => ({ ...x })); arr[i].text = val; await savePlanToBackend({ todos: arr }); }
        });
        const del = document.createElement("button"); del.className = "todo-del-btn"; del.textContent = "×";
        del.addEventListener("click", async () => { const arr = currentPlanCache.todos.filter((_, idx) => idx !== i); await savePlanToBackend({ todos: arr }); });
        li.append(cb, num, inp, del); ol.appendChild(li);
      });
      const addLi = document.createElement("li"); addLi.className = "todo-add-row";
      addLi.innerHTML = `<span class="todo-status-dot">＋</span><input type="text" class="todo-new-input" id="todoNewInput" placeholder="添加待办事项…（回车添加）">`;
      addLi.querySelector("input").addEventListener("keydown", async (e) => {
        if (e.key === "Enter" && !e.isComposing && e.target.value.trim()) {
          const arr = (currentPlanCache.todos || []).map(x => ({ ...x }));
          arr.push({ text: e.target.value.trim(), status: "pending" });
          await savePlanToBackend({ todos: arr });
        }
      });
      ol.appendChild(addLi); ol.scrollTop = prevScroll;
    }
    const goalB = $("goalBanner"), g = p.goal || {};
    if (g.text || state.goalMode) {
      goalB.classList.remove("hidden");
      if (document.activeElement !== goalB.querySelector("input")) {
        goalB.innerHTML = `<span class="goal-tag">goal</span><input type="text" class="goal-inline-input" value="${esc(g.text || "")}" placeholder="点击输入目标…">`;
        const gi = goalB.querySelector("input");
        gi.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); gi.blur(); } });
        gi.addEventListener("change", async () => { await savePlanToBackend({ goal: { text: gi.value.trim(), completed: false } }); });
      }
    } else goalB.classList.add("hidden");
  }

  // ---------------- Sidebar: Projects top, Free Chats bottom ----------------
  const collapsedProjects = new Set();

  function createSessionRow(s) {
    const item = document.createElement("div");
    const isCur = s.session_id === state.currentSessionId && !state.readonlyView;
    item.className = "session-item" + (isCur ? " current" : "");
    item.dataset.sid = s.session_id;
    const runningClass = (isCur && state.running) ? "running" : "";
    item.innerHTML = `<span class="session-dot ${runningClass}"></span><span class="session-item-title" title="${esc(s.title)}">${esc(s.title || "New chat")}</span><button class="sess-act-btn btn-rename" data-act="rename" title="重命名会话">✎</button><button class="sess-act-btn btn-delete" data-act="delete" title="删除会话">×</button>`;

    item.querySelector('[data-act="rename"]').addEventListener("click", async (e) => {
      e.stopPropagation(); e.preventDefault();
      await renameSessionPrompt(s.session_id, s.title);
    });
    item.querySelector('[data-act="delete"]').addEventListener("click", async (e) => {
      e.stopPropagation(); e.preventDefault();
      await deleteSessionPrompt(s.session_id, s.title);
    });
    item.querySelector(".session-item-title").addEventListener("dblclick", (e) => {
      e.stopPropagation(); renameSessionPrompt(s.session_id, s.title);
    });
    item.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      loadSession(s.session_id);
    });
    return item;
  }

  function renderSessionList() {
    const kw = ($("sessionSearch").value || "").trim().toLowerCase();
    const list = state.sessions.filter(s => !kw || (s.title || "").toLowerCase().includes(kw));
    const wsBox = $("workspaceGroups"), chatBox = $("chatGroups");
    wsBox.innerHTML = ""; chatBox.innerHTML = "";

    const projSet = [];
    knownProjects.forEach(p => { if (!projSet.includes(p)) projSet.push(p); });
    list.filter(s => (s.kind || "workspace") === "workspace").forEach(s => {
      const w = s.workspace_root || state.workspaceRoot || "";
      if (w && !projSet.includes(w)) projSet.push(w);
    });

    if (!projSet.length) wsBox.innerHTML = '<div class="empty-sub">还没有项目工作区</div>';
    else {
      projSet.forEach(ws => {
        const items = list.filter(s => (s.kind || "workspace") === "workspace" && (s.workspace_root || "") === ws);
        const block = document.createElement("div");
        block.className = "project-block" + (collapsedProjects.has(ws) ? " collapsed" : "");
        const projName = ws.split(/[\\/]/).filter(Boolean).pop() || ws;
        block.innerHTML = `<div class="project-head" title="${esc(ws)}"><span class="proj-chev">▾</span><span>📂</span><span class="proj-name">${esc(projName)}</span><button class="proj-add-icon" title="在此工作区新建对话">＋</button></div><div class="project-children"></div>`;
        block.querySelector(".project-head").onclick = (e) => {
          if (e.target.closest(".proj-add-icon")) return;
          block.classList.toggle("collapsed");
          if (collapsedProjects.has(ws)) collapsedProjects.delete(ws); else collapsedProjects.add(ws);
        };
        block.querySelector(".proj-add-icon").onclick = async (e) => {
          e.stopPropagation(); await newSessionOfKind("workspace", ws);
        };
        const children = block.querySelector(".project-children");
        if (!items.length) children.innerHTML = '<div class="empty-sub">暂无会话</div>';
        else items.forEach(s => children.appendChild(createSessionRow(s)));
        wsBox.appendChild(block);
      });
    }

    const chatSessions = list.filter(s => s.kind === "chat");
    if (!chatSessions.length) chatBox.innerHTML = '<div class="empty-sub">暂无对话</div>';
    else chatSessions.forEach(s => chatBox.appendChild(createSessionRow(s)));
  }

  async function renameSessionPrompt(sessionId, currentTitle) {
    const next = await uiPrompt("重命名会话", "请输入新的会话标题：", currentTitle || "");
    if (!next) return;
    const res = await api("/api/session/rename", "POST", { session_id: sessionId, title: next });
    if (res.ok) {
      if (sessionId === state.currentSessionId) { $("sessionTitleLabel").textContent = res.title; state.session_title = res.title; }
      await refreshSessionsList(); toast("已重命名会话");
    }
  }

  async function deleteSessionPrompt(sessionId, title) {
    const ok = await uiConfirm("删除会话", `确定删除会话「${title || "未命名"}」吗？本地聊天记录将被删除。`);
    if (!ok) return;
    const res = await api("/api/session/delete", "POST", { session_id: sessionId });
    if (res.ok) {
      if (sessionId === state.currentSessionId) { $("messagesContainer").innerHTML = ""; resetStreamState(); setChatMode(false); }
      applyState(res.state); toast("已删除会话");
    }
  }

  async function newSessionOfKind(kind, wsRoot) {
    const body = { kind };
    if (kind === "workspace" && wsRoot) body.workspace_root = wsRoot;
    const res = await api("/api/session/new", "POST", body);
    if (res.ok) {
      state.readonlyView = false;
      $("messagesContainer").innerHTML = "";
      resetStreamState();
      applyState(res.state);
      setChatMode(false);
      $("promptInput").focus();
    }
  }

  async function newSession(wsRoot) { return newSessionOfKind("workspace", wsRoot); }

  async function promptNewWorkspaceSession() {
    const path = await uiPrompt("创建工作区会话", "输入工作区文件夹路径（不存在的文件夹会自动创建）：", state.workspaceRoot || "");
    if (!path) return;
    const addRes = await api("/api/project/add", "POST", { path });
    if (!addRes.ok) { toast("无法创建工作区文件夹", true); return; }
    applyState(addRes.state);
    await newSessionOfKind("workspace", path);
  }

  async function loadSession(sessionId) {
    const res = await api("/api/session/load", "POST", { session_id: sessionId });
    if (!res.ok) return;
    state.readonlyView = !!res.readonly;
    applyState(res.state);
    state.currentSessionId = res.state.session_id;
    state.session_title = (res.meta && res.meta.title) || res.state.session_title || "会话";
    $("sessionTitleLabel").textContent = state.session_title;
    if ($("heroGreetingTitle") && $("welcomeBlock").style.display !== "none") refreshGreeting();
    renderHistoryItems(res.ui_items || []);
    const cur = await api("/api/state");
    if (cur.ok && cur.next_seq) state.seq = Math.max(state.seq, cur.next_seq);
    renderSessionList();
  }

  async function refreshSessionsList() {
    const res = await api("/api/state");
    if (res.ok) { state.sessions = res.state.sessions || []; knownProjects = res.state.known_projects || []; renderSessionList(); }
  }

  function renderHistoryItems(items) {
    $("messagesContainer").innerHTML = "";
    resetStreamState();
    if (!items || !items.length) { setChatMode(false); return; }
    setChatMode(true);
    for (const it of items) {
      if (it.type === "user" || it.role === "user") appendUserBlock(it.text || "", it.files || []);
      else if (it.type === "assistant") {
        const hasThink = it.thinking && it.thinking.trim(), hasText = it.text && it.text.trim();
        if (!hasThink && !hasText) continue;
        ensureAssistantBlock();
        if (hasThink) {
          appendThinkingChunk(it.thinking, true);
          curThinkingTextEl.textContent = it.thinking;
          curThinkingBox.classList.add("done"); curThinkingBox.classList.remove("open");
          const _tl = curThinkingBox.querySelector(".thinking-title"); if (_tl) _tl.remove();
          updateThinkingPreview(curThinkingBox, it.thinking);
          curThinkingBox = null; curThinkingTextEl = null; curThinkingContent = "";
        }
        hideLiveStatus(curAssistant);
        if (hasText) { appendTextChunk(it.text, true); finalizeProse(); }
      } else if (it.type === "tool") {
        ensureAssistantBlock().body.appendChild(createToolCard({ id: it.id, name: it.name, args: it.args, summary: it.summary, status: it.status || "ok", ui: it.ui, resultPreview: "" }));
      } else if (it.type === "continuation") addContinuationLine(it.text || "已继续目标");
      else if (it.type === "compact") { const cc = document.createElement("div"); cc.className = "compact-card"; cc.innerHTML = `<pre>${esc(it.summary || "")}</pre>`; $("messagesContainer").appendChild(cc); }
      else if (it.type === "error") appendErrorBanner(it.message || "");
    }
    wrapTurnToolsIntoSummary();
    curAssistant = null; activeTurnAssistant = null;
    cleanupEmptyAssistantBlocks();
    setTimeout(() => { $("chatScroll").scrollTop = $("chatScroll").scrollHeight; }, 30);
  }

  function closeAllMenus() { document.querySelectorAll(".dropdown-menu").forEach(m => m.classList.add("hidden")); }
  function toggleMenu(id, builder) {
    const m = $(id), hidden = m.classList.contains("hidden");
    closeAllMenus();
    if (hidden) { builder(m); m.classList.remove("hidden"); }
  }

  function openPermissionMenu(menu) {
    menu.innerHTML = `<button class="menu-item ${state.permissionMode === "workspace" ? "selected" : ""}" data-pm="workspace"><span>🛡 工作区模式</span><span class="sub">越界文件与非只读命令需审批</span></button><button class="menu-item ${state.permissionMode === "unrestricted" ? "selected" : ""}" data-pm="unrestricted"><span>⚠ 零沙箱无限制</span><span class="sub">不弹审批，直接执行</span></button>`;
    menu.querySelectorAll("[data-pm]").forEach(b => b.onclick = async (e) => { e.stopPropagation(); await setPermissionMode(b.dataset.pm); });
  }

  async function setPermissionMode(mode) {
    closeAllMenus();
    if (mode === "unrestricted") {
      const ok = await uiConfirm("启用零沙箱无限制？", "无限制模式下，Agent 可直接读写任意目录的文件并执行命令而不再询问。确认切换吗？");
      if (!ok) return;
    }
    const res = await api("/api/config", "POST", { permission_mode: mode, save_env: true });
    if (res.ok) { applyPermissionBadge(mode); toast(mode === "unrestricted" ? "已启用零沙箱无限制" : "已启用工作区沙箱规则"); }
  }

  async function setEffort(e, closeMenu = true) {
    const res = await api("/api/config", "POST", { effort: e, save_env: true });
    if (res.ok) {
      state.effort = e;
      $("effortLabel").textContent = effortLabel(e);
      if ($("cfgEffort")) $("cfgEffort").value = e;
      if (closeMenu) closeAllMenus();
      renderSettingsEffortSlider();
    }
  }

  function mountEffortSlider(container, initialVal, subHtml, opts = {}) {
    let curVal = EFFORT_STEPS.some(s => s.key === initialVal) ? initialVal : "default";
    container.classList.add("effort-slider-panel");
    container.innerHTML = `
      <div class="effort-title">${effortLabel(curVal)}</div>
      <div class="effort-sub">${subHtml || ""}</div>
      <div class="effort-track-wrap">
        <div class="effort-track"><div class="effort-fill"></div></div>
        <div class="effort-ticks">${EFFORT_STEPS.map(() => "<span></span>").join("")}</div>
      <div class="effort-thumb"></div>
      </div>`;
    const wrap = container.querySelector(".effort-track-wrap");
    const fill = container.querySelector(".effort-fill");
    const thumb = container.querySelector(".effort-thumb");
    const title = container.querySelector(".effort-title");
    const ticks = Array.from(container.querySelectorAll(".effort-ticks span"));
    const labels = [];
    const pctForIdx = (i) => 2.2 + (i / (EFFORT_STEPS.length - 1)) * 95.6;
    const paint = (val) => {
      const idx = Math.max(0, EFFORT_STEPS.findIndex(s => s.key === val));
      const pct = pctForIdx(idx);
      title.textContent = EFFORT_STEPS[idx].title;
      thumb.style.left = pct + "%";
      fill.style.width = Math.max(0, pct - 2.2) + "%";
      ticks.forEach((t, i) => t.classList.toggle("passed", i <= idx));
    };
    const idxFromEvent = (ev) => {
      const r = wrap.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (ev.clientX - r.left) / Math.max(1, r.width)));
      return Math.round(ratio * (EFFORT_STEPS.length - 1));
    };
    paint(curVal);
    wrap.addEventListener("pointerdown", (ev) => {
      ev.preventDefault(); ev.stopPropagation();
      wrap.setPointerCapture(ev.pointerId);
      let idx = idxFromEvent(ev);
      curVal = EFFORT_STEPS[idx].key;
      paint(curVal);
      const move = (me) => {
        const mi = idxFromEvent(me);
        if (mi !== idx) { idx = mi; curVal = EFFORT_STEPS[idx].key; paint(curVal); }
      };
      const up = () => {
        wrap.removeEventListener("pointermove", move);
        wrap.removeEventListener("pointerup", up);
        wrap.removeEventListener("pointercancel", up);
        if (opts.onChange) opts.onChange(curVal);
      };
      wrap.addEventListener("pointermove", move);
      wrap.addEventListener("pointerup", up);
      wrap.addEventListener("pointercancel", up);
    });
    labels.forEach((l, i) => l.addEventListener("click", (ev) => {
      ev.stopPropagation();
      curVal = EFFORT_STEPS[i].key;
      paint(curVal);
      if (opts.onChange) opts.onChange(curVal);
    }));
    return { set: (v) => { curVal = v; paint(v); } };
  }

  function renderSettingsEffortSlider() {
    const box = $("cfgEffortSlider");
    if (!box || !box.isConnected) return;
    const val = ($("cfgEffort") && $("cfgEffort").value) || state.effort || "default";
    mountEffortSlider(box, val, esc(state.model || "") + " · effort", {
      onChange: (v) => { if ($("cfgEffort")) $("cfgEffort").value = v; },
    });
  }

  async function toggleWebTools() {
    const next = !state.enableTools;
    const res = await api("/api/config", "POST", { enable_tools: next, save_env: true });
    if (res.ok) { state.enableTools = next; applyWebBadge(next); toast(next ? "已开启联网搜索" : "已关闭联网搜索"); }
  }

  function openWorkspaceMenu(menu) {
    let html = `<div class="menu-section-label">当前会话类型</div><div style="padding:4px 10px 8px;font-size:12.5px">${state.sessionKind === "chat" ? "全局对话（无沙箱）" : "工作区：" + esc(state.workspaceRoot)}</div>`;
    html += `<div class="menu-divider"></div><button class="menu-item" data-new-free="1">◌ 新建全局对话</button><button class="menu-item" data-new-ws="1">📁 新建/选择工作区会话</button>`;
    menu.innerHTML = html;
    menu.querySelector("[data-new-free]").onclick = () => { closeAllMenus(); newSessionOfKind("chat"); };
    menu.querySelector("[data-new-ws]").onclick = () => { closeAllMenus(); promptNewWorkspaceSession(); };
  }

  function openEffortMenu(menu) {
    menu.classList.add("effort-menu");
    mountEffortSlider(menu, state.effort, `${esc(shortModelName(state.model))} <span class="chev">›</span>`, {
      onChange: (v) => { setEffort(v, false); },
    });
  }

  async function openModelMenu(menu) {
    menu.innerHTML = '<div class="menu-section-label">加载中…</div>';
    menu.classList.remove("hidden");
    const pr = await api("/api/presets");
    await renderModelMenu(menu, pr.ok ? (pr.presets || []) : state.presets);
  }

  async function renderModelMenu(menu, presets, fetchedState = null) {
    if (presets) state.presets = presets;
    else {
      const pr = await api("/api/presets");
      if (pr.ok) state.presets = pr.presets || [];
    }
    if (!menu.classList.contains("hidden")) {
      let html = `<div class="menu-section-label">当前模型：${esc(state.model)}（${esc(state.provider)}）</div>`;
      html += `<button class="menu-item selected"><span>${esc(state.model)}</span><span class="sub">${esc(state.base_url)}</span></button>`;
      html += '<div class="menu-divider"></div><div class="menu-section-label">供应商（点击模型切换）</div>';
      for (const p of state.presets) {
        const models = (p.models && p.models.length) ? p.models : (p.model ? [p.model] : []);
        html += `<div class="menu-section-label" style="display:flex;justify-content:space-between;align-items:center;padding-top:7px"><span>✦ ${esc(p.name)}</span><span style="font-weight:400">${esc(p.key_tail || "")}</span></div>`;
        if (!models.length) html += '<div class="menu-section-label" style="opacity:.7">（暂无模型）</div>';
        for (const m of models) {
          const isSel = m === state.model && (p.base_url || "").replace(/\/$/, "") === (state.base_url || "").replace(/\/$/, "");
          const mc = (p.model_configs && p.model_configs[m]) || {};
          const ctxInfo = mc.context_window ? ` · ${(mc.context_window / 1000).toFixed(mc.context_window % 1000 ? 1 : 0)}k ctx` : "";
          html += `<div class="provider-menu-row"><button class="menu-item ${isSel ? "selected" : ""}" data-p="${esc(p.name)}" data-m="${esc(m)}"><span>${esc(m)}</span><span class="sub">${ctxInfo || esc(p.base_url).slice(0, 42)}</span></button></div>`;
        }
        html += `<div style="display:flex;gap:2px;padding:2px 4px 4px"><button class="mini-icon-btn" data-add-model-for="${esc(p.name)}" title="添加模型到此供应商">＋模型</button><button class="mini-icon-btn" data-fetch-for="${esc(p.name)}" title="拉取此供应商可用模型">↻ 拉取模型</button></div>`;
      }
      html += '<div class="menu-divider"></div>';
      if (fetchedState && fetchedState.models && fetchedState.models.length) {
        html += '<div class="menu-section-label">拉取到的模型（点击使用）</div><div class="prov-fetch-inline">' + fetchedState.models.map(m => `<button class="menu-item" data-raw-model="${esc(m)}" data-raw-preset="${esc(fetchedState.presetName || "")}"><span>${esc(m)}</span></button>`).join("") + '</div><div class="menu-divider"></div>';
      }
      html += '<button class="menu-item" data-fetch-cur="1">↻ 拉取当前接口模型列表</button>';
      html += '<button class="menu-item" data-compact="1">⟲ 压缩上下文</button>';
      html += '<button class="menu-item" data-open-prov="1">⚙ 管理供应商（多 URL / 多模型）…</button>';
      html += '<button class="menu-item" data-open-cfg="1">⚙ 当前模型上下文与接口设置…</button>';
      menu.innerHTML = html;

      menu.querySelectorAll("[data-p][data-m]").forEach(b => b.onclick = async (e) => {
        e.stopPropagation();
        const r = await api("/api/presets", "POST", { action: "apply", name: b.dataset.p, model: b.dataset.m });
        if (r.ok) { applyState(r.state); closeAllMenus(); toast(`已切换模型：${r.state.model}`); }
        else toast(r.error || "切换失败", true);
      });
      menu.querySelectorAll("[data-raw-model]").forEach(b => b.onclick = async (e) => {
        e.stopPropagation();
        const pname = b.dataset.rawPreset;
        if (pname) {
          await api("/api/presets", "POST", { action: "add_model", name: pname, model: b.dataset.rawModel });
          const r = await api("/api/presets", "POST", { action: "apply", name: pname, model: b.dataset.rawModel });
          if (r.ok) { applyState(r.state); closeAllMenus(); toast(`已加入并切换到 ${r.state.model}`); }
        } else {
          const r = await api("/api/config", "POST", { model: b.dataset.rawModel, save_env: true });
          if (r.ok) { applyState(r.state); closeAllMenus(); toast(`已切换模型 ${b.dataset.m || r.state.model}`); }
        }
      });
      menu.querySelectorAll("[data-add-model-for]").forEach(b => b.onclick = async (e) => {
        e.stopPropagation();
        const pname = b.dataset.addModelFor;
        const m = await uiPrompt("添加模型", `为供应商「${pname}」添加模型 ID：`, "");
        if (!m) return;
        const cw = await uiPrompt("上下文窗口（可选）", "输入该模型的上下文窗口（支持 K/M，如 128k、1m；直接确定默认 128k）：", "128k");
        const r = await api("/api/presets", "POST", { action: "add_model", name: pname, model: m, context_window: cw || "128k" });
        if (r.ok) { await renderModelMenu(menu, r.presets); toast(`已给「${pname}」添加模型 ${m}`); }
        else toast(r.error || "添加失败", true);
      });
      menu.querySelectorAll("[data-fetch-for]").forEach(b => b.onclick = async (e) => {
        e.stopPropagation();
        const pname = b.dataset.fetchFor;
        const pr = await api("/api/models", "POST", { preset_name: pname });
        if (pr.ok) {
          // Merge fetched models into preset list automatically? Keep in fetchedState for choosing
          const r = await api("/api/presets");
          await renderModelMenu(menu, r.ok ? r.presets : state.presets, { models: pr.models, presetName: pname });
          toast(`拉取到 ${pr.models.length} 个模型，点击即可加入并使用`);
        } else toast(pr.error || "拉取模型失败", true);
      });
      menu.querySelector("[data-fetch-cur]").onclick = async (e) => {
        e.stopPropagation();
        const r = await api("/api/models", "POST", {});
        if (r.ok) { fetchedModels = r.models || []; toast(`获取到 ${fetchedModels.length} 个模型`); await renderModelMenu(menu, state.presets, { models: fetchedModels, presetName: "" }); }
        else toast(r.error || "拉取失败", true);
      };
      menu.querySelector("[data-compact]").onclick = (e) => { e.stopPropagation(); closeAllMenus(); compactContext(); };
      menu.querySelector("[data-open-prov]").onclick = (e) => { e.stopPropagation(); closeAllMenus(); openSettings("presets"); };
      menu.querySelector("[data-open-cfg]").onclick = (e) => { e.stopPropagation(); closeAllMenus(); openSettings("llm"); };
    }
  }

  function openInspector(tab) { $("inspector").classList.remove("hidden"); switchInspectorTab(tab || "diff"); }
  function switchInspectorTab(tab) {
    document.querySelectorAll(".insp-tab").forEach(t => t.classList.toggle("active", t.dataset.tab === tab));
    ["diff", "file", "terminal"].forEach(k => $("pane-" + k).classList.toggle("hidden", k !== tab));
    if (tab === "diff") refreshDiffPanel();
  }
  function updateDiffPanelFromModified() {
    api("/api/state").then(res => { if (res.ok) { state.modifiedFiles = res.state.modified_files || []; refreshDiffPanel(); } });
  }
  function refreshDiffPanel() {
    const files = state.modifiedFiles || [];
    $("diffCountBadge").textContent = String(files.filter(f => f.changed).length || 0);
    const listEl = $("diffFileList");
    if (!files.length) { listEl.innerHTML = ""; $("diffDetail").innerHTML = '<div class="empty-hint">本次会话还没有文件修改。</div>'; return; }
    listEl.innerHTML = "";
    files.forEach(f => {
      const row = document.createElement("div"); row.className = "diff-file-item";
      row.innerHTML = `<span>${esc(f.path.split(/[\\/]/).slice(-2).join("/"))}</span><span style="color:var(--success)">+${f.added}</span>`;
      row.onclick = () => showCumulativeDiff(f.path); listEl.appendChild(row);
    });
  }
  async function showCumulativeDiff(p) {
    const res = await api("/api/diff?path=" + encodeURIComponent(p));
    if (res.ok) $("diffDetail").innerHTML = `<div class="mono-path">${esc(res.diff.path)}</div>` + renderDiffHtml(res.diff.diff_lines || []);
  }
  async function openFileInInspector(p) {
    openInspector("file");
    const res = await api("/api/file?path=" + encodeURIComponent(p));
    if (res.ok) { $("viewerPath").textContent = res.path; $("fileCodeViewer").textContent = res.content; }
  }

  function renderAttachmentTray() {
    const tray = $("attachmentTray"); tray.innerHTML = "";
    tray.classList.toggle("hidden", attachments.length === 0);
    attachments.forEach((att, idx) => {
      const pill = document.createElement("span"); pill.className = "file-chip";
      pill.innerHTML = `<span>${esc(att.name)}</span><button type="button">×</button>`;
      pill.querySelector("button").onclick = () => { attachments.splice(idx, 1); renderAttachmentTray(); };
      tray.appendChild(pill);
    });
  }
  async function handleFilesSelected(fileList) {
    for (const file of Array.from(fileList)) {
      if (file.type.startsWith("image/")) {
        const b64 = await new Promise(res => { const r = new FileReader(); r.onload = () => res(String(r.result).split(",")[1]); r.readAsDataURL(file); });
        attachments.push({ kind: "image", name: file.name, mime_type: file.type, data_b64: b64 });
      } else if (file.size < 1024 * 1024) attachments.push({ kind: "file_text", name: file.name, content: await file.text() });
    }
    renderAttachmentTray();
  }
  function autoResizeTextarea() {
    const ta = $("promptInput"); ta.style.height = "auto";
    ta.style.height = Math.min(200, Math.max(36, ta.scrollHeight)) + "px";
  }
  async function compactContext() { closeAllMenus(); const res = await api("/api/compact", "POST", {}); if (res.ok && res.message) toast(res.message); }

  async function sendMessage() {
    if (state.running) { await api("/api/stop", "POST", {}); return; }
    if (state.readonlyView) await newSessionOfKind("chat");
    const text = $("promptInput").value.trim();
    if (!text && !attachments.length) return;
    if (text === "/compact" && !attachments.length) { $("promptInput").value = ""; autoResizeTextarea(); await compactContext(); return; }
    const atts = attachments.slice();
    $("promptInput").value = ""; autoResizeTextarea(); attachments = []; renderAttachmentTray();
    finalizeProse();
    const res = await api("/api/chat", "POST", { text, attachments: atts });
    if (res.ok) { state.running = true; updateRunningUi({ running: true }); }
  }

  function openSettings(tab) { $("settingsModal").classList.remove("hidden"); switchSettingsTab(tab || "llm"); loadPresetsIntoSettings(); }
  function switchSettingsTab(tab) {
    document.querySelectorAll(".settings-tab").forEach(t => t.classList.toggle("active", t.dataset.stab === tab));
    document.querySelectorAll(".spane").forEach(p => p.classList.toggle("hidden", p.id !== "spane-" + tab));
    if (tab === "presets" || tab === "llm") loadPresetsIntoSettings();
  }
  async function loadPresetsIntoSettings() {
    const res = await api("/api/presets");
    if (!res.ok) return;
    state.presets = res.presets || [];
    const sel = $("cfgProviderPresetSel");
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = '<option value="">选择供应商快速载入…</option>' + state.presets.map(p => `<option value="${esc(p.name)}">${esc(p.name)} · ${esc(p.base_url)}</option>`).join("");
      sel.value = prev;
    }
    const box = $("presetList"); box.innerHTML = state.presets.length ? "" : '<div class="muted-text">暂无供应商预设，在上方添加第一个供应商。</div>';
    state.presets.forEach(p => {
      const models = (p.models && p.models.length) ? p.models : (p.model ? [p.model] : []);
      const row = document.createElement("div"); row.className = "provider-card";
      let chipsHtml = "";
      models.forEach(m => {
        const mc = (p.model_configs && p.model_configs[m]) || {};
        const cwLabel = mc.context_window ? ` (${Math.round(mc.context_window / 1000)}k)` : "";
        const active = (m === state.model && (p.base_url || "").replace(/\/$/, "") === (state.base_url || "").replace(/\/$/, "")) ? "active" : "";
        chipsHtml += `<span class="provider-model-chip ${active}" data-m="${esc(m)}"><span class="use-m">${esc(m)}${cwLabel}</span><span class="sub" data-cfg="1" title="设置此模型的上下文窗口与自动压缩阈值">⚙</span><span class="x" data-del-m="1" title="移除模型">×</span></span>`;
      });
      row.innerHTML = `
        <div class="provider-card-head"><span class="provider-card-title">✦ ${esc(p.name)}</span><span class="muted-small">${esc(p.provider || "openai")} · ${esc(p.key_tail || "")}</span></div>
        <div class="provider-card-url">${esc(p.base_url)}</div>
        <div style="margin-bottom:8px">${chipsHtml}</div>
        <div class="provider-card-actions">
          <button class="pill-btn" data-a="add-model">＋ 添加模型</button>
          <button class="pill-btn" data-a="fetch">↻ 拉取模型</button>
          <button class="pill-btn" data-a="edit">编辑 URL / 名称</button>
          <button class="pill-btn" data-a="del" style="color:var(--danger)">删除供应商</button>
        </div>
        <div class="cfg-fetched-box hidden" style="margin-top:8px"></div>`;
      row.querySelectorAll(".provider-model-chip").forEach(chip => {
        const mname = chip.dataset.m;
        chip.querySelector(".use-m").onclick = async () => {
          const r = await api("/api/presets", "POST", { action: "apply", name: p.name, model: mname });
          if (r.ok) { applyState(r.state); loadPresetsIntoSettings(); toast(`已切换到 ${mname}`); }
        };
        chip.querySelector('[data-cfg="1"]').onclick = async (e) => {
          e.stopPropagation();
          const mc = (p.model_configs && p.model_configs[mname]) || {};
          const cw = await uiPrompt(`「${mname}」上下文窗口`, "输入上下文窗口大小（支持 K/M，如 128k、1m 或 128000）：", formatCw(mc.context_window || p.context_window || 128000));
          if (!cw) return;
          const parsedCw = parseCw(cw, null);
          if (parsedCw === null) { toast("上下文窗口格式不正确，可填 128000、256k 或 1m", true); return; }
          const th = await uiPrompt("自动压缩阈值（%）", "当上下文估算 token 占用达到窗口的多少百分比时自动压缩早期历史（30–95）：", String(Math.round((mc.compact_threshold || p.compact_threshold || 0.8) * 100)));
          if (!th) return;
          const r = await api("/api/presets", "POST", { action: "add_model", name: p.name, model: mname, context_window: parsedCw, compact_threshold: Number(th) / 100 });
          if (r.ok) {
            toast("已保存该模型的上下文与阈值设置");
            if (mname === state.model) await api("/api/config", "POST", { context_window: parsedCw, compact_threshold: Number(th) / 100, save_env: true }).then(x => x.ok && applyState(x.state));
            loadPresetsIntoSettings();
          }
        };
        chip.querySelector('[data-del-m="1"]').onclick = async (e) => {
          e.stopPropagation();
          const ok = await uiConfirm("移除该模型", `从供应商「${p.name}」中移除模型 ${mname}？（不会删除其他配置）`);
          if (!ok) return;
          const r = await api("/api/presets", "POST", { action: "remove_model", name: p.name, model: mname });
          if (r.ok) { loadPresetsIntoSettings(); toast(`已移除模型 ${mname}`); }
          else toast(r.error || "移除失败", true);
        };
      });
      row.querySelector('[data-a="add-model"]').onclick = async () => {
        const m = await uiPrompt(`给「${p.name}」添加模型`, "输入模型 ID（可先在上方点“拉取模型”查看可用列表）：", "");
        if (!m) return;
        const r = await api("/api/presets", "POST", { action: "add_model", name: p.name, model: m });
        if (r.ok) { loadPresetsIntoSettings(); toast(`已添加模型 ${m}`); }
      };
      row.querySelector('[data-a="fetch"]').onclick = async () => {
        const fbox = row.querySelector(".cfg-fetched-box");
        fbox.classList.remove("hidden"); fbox.textContent = "正在拉取模型…";
        const r = await api("/api/models", "POST", { preset_name: p.name });
        if (!r.ok) { fbox.textContent = r.error || "拉取失败"; return; }
        const existing = (p.models && p.models.length) ? p.models.slice() : (p.model ? [p.model] : []);
        bindMultiChipBox(fbox, r.models, existing, (toolbar, selected, sync) => {
          toolbar.innerHTML = `<button type="button" class="pill-btn btn-apply">加入选中（已选 <span class="n">${selected.size}</span> 个）</button><button type="button" class="pill-btn btn-all">全选</button><button type="button" class="pill-btn btn-clear">清空</button>`;
          const mo = new MutationObserver(() => { toolbar.querySelector(".n").textContent = String(selected.size); });
          mo.observe(fbox.querySelector(".mc-count"), { childList: true });
          toolbar.querySelector(".btn-all").onclick = () => { r.models.forEach(m => selected.add(m)); sync(); toolbar.querySelector(".n").textContent = String(selected.size); };
          toolbar.querySelector(".btn-clear").onclick = () => { selected.clear(); sync(); toolbar.querySelector(".n").textContent = "0"; };
          toolbar.querySelector(".btn-apply").onclick = async () => {
            if (!selected.size) { toast("请先勾选要添加的模型"); return; }
            const rr = await api("/api/presets", "POST", { action: "add_models_batch", name: p.name, models: Array.from(selected) });
            if (rr.ok) { loadPresetsIntoSettings(); toast(`已给「${p.name}」批量添加模型`); }
            else toast(rr.error || "添加失败", true);
          };
        });
      };
      row.querySelector('[data-a="edit"]').onclick = async () => {
        const newName = await uiPrompt("供应商名称", "修改供应商显示名称：", p.name);
        if (!newName) return;
        const newUrl = await uiPrompt("Base URL", "修改接口地址：", p.base_url);
        if (!newUrl) return;
        const r = await api("/api/presets", "POST", { action: "rename", name: p.name, new_name: newName, base_url: newUrl });
        if (r.ok) { loadPresetsIntoSettings(); toast("已更新供应商信息"); }
        else toast(r.error || "更新失败", true);
      };
      row.querySelector('[data-a="del"]').onclick = async () => {
        const ok = await uiConfirm("删除供应商", `确定删除供应商「${p.name}」及其下全部模型预设吗？`);
        if (!ok) return;
        await api("/api/presets", "POST", { action: "delete", name: p.name });
        loadPresetsIntoSettings();
      };
      box.appendChild(row);
    });
  }

  const SLASH_COMMANDS = [
    { cmd: "/compact", label: "压缩上下文" }, { cmd: "/new", label: "新自由对话" }, { cmd: "/goal", label: "切换目标模式" },
    { cmd: "/web", label: "切换联网搜索" }, { cmd: "/model", label: "选择模型" }, { cmd: "/effort", label: "思考强度" },
  ];
  let slashMatches = [], slashIdx = 0;
  function updateSlashMenu() {
    const val = $("promptInput").value, menu = $("menuSlash");
    if (!val.startsWith("/") || val.includes(" ")) { menu.classList.add("hidden"); return; }
    slashMatches = SLASH_COMMANDS.filter(c => c.cmd.startsWith(val.trim().toLowerCase()));
    if (!slashMatches.length) { menu.classList.add("hidden"); return; }
    slashIdx = Math.min(slashIdx, slashMatches.length - 1);
    menu.innerHTML = slashMatches.map((c, i) => `<button class="menu-item ${i === slashIdx ? "selected" : ""}" data-c="${c.cmd}"><span>${esc(c.cmd)} · ${esc(c.label)}</span></button>`).join("");
    menu.classList.remove("hidden");
    menu.querySelectorAll("[data-c]").forEach(b => b.onclick = (e) => { e.preventDefault(); execSlash(b.dataset.c); });
  }
  function execSlash(cmd) {
    $("menuSlash").classList.add("hidden"); $("promptInput").value = ""; autoResizeTextarea();
    if (cmd === "/compact") compactContext();
    else if (cmd === "/new") newSessionOfKind("chat");
    else if (cmd === "/goal") $("btnGoalMode").click();
    else if (cmd === "/web") toggleWebTools();
    else if (cmd === "/model") toggleMenu("menuModel", openModelMenu);
    else if (cmd === "/effort") toggleMenu("menuEffort", openEffortMenu);
  }

  function bindEvents() {
    const ta = $("promptInput");
    ta.addEventListener("input", () => { autoResizeTextarea(); updateSlashMenu(); });
    ta.addEventListener("keydown", (e) => {
      if (!$("menuSlash").classList.contains("hidden") && slashMatches.length) {
        if (e.key === "ArrowDown") { e.preventDefault(); slashIdx = (slashIdx + 1) % slashMatches.length; updateSlashMenu(); return; }
        if (e.key === "ArrowUp") { e.preventDefault(); slashIdx = (slashIdx - 1 + slashMatches.length) % slashMatches.length; updateSlashMenu(); return; }
        if (e.key === "Enter" || e.key === "Tab") { e.preventDefault(); execSlash(slashMatches[slashIdx].cmd); return; }
      }
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
    });
    $("btnSend").onclick = sendMessage;
    document.querySelectorAll(".suggestion-chip").forEach(c => c.onclick = () => { ta.value = c.dataset.prompt; autoResizeTextarea(); ta.focus(); });

    $("btnCollapseSidebar").onclick = () => { $("sidebar").classList.add("collapsed"); $("btnShowSidebar").classList.remove("hidden"); $("btnShowSidebar2").classList.remove("hidden"); };
    const showSb = () => { $("sidebar").classList.remove("collapsed"); $("btnShowSidebar").classList.add("hidden"); $("btnShowSidebar2").classList.add("hidden"); };
    $("btnShowSidebar").onclick = showSb; $("btnShowSidebar2").onclick = showSb;

    $("navNewGlobalChat").onclick = () => newSessionOfKind("chat");
    $("btnNewFreeChat2").onclick = () => newSessionOfKind("chat");
    $("navChatsList").onclick = () => {
      const freeSessions = state.sessions.filter(s => s.kind === "chat");
      if (freeSessions.length) loadSession(freeSessions[0].session_id); else newSessionOfKind("chat");
    };
    $("btnAddProject").onclick = async () => {
      const p = await uiPrompt("创建工作区", "输入项目文件夹路径（不存在会自动创建）：", "");
      if (!p) return;
      const res = await api("/api/project/add", "POST", { path: p });
      if (res.ok) { applyState(res.state); toast("已添加工作区"); }
    };
    $("btnNewWorkspaceSession").onclick = promptNewWorkspaceSession;
    $("sessionSearch").addEventListener("input", renderSessionList);
    $("sessionTitleLabel").ondblclick = () => renameSessionPrompt(state.currentSessionId, $("sessionTitleLabel").textContent);

    $("chipPermission").onclick = (e) => { e.stopPropagation(); toggleMenu("menuPermission", openPermissionMenu); };
    $("chipWorkspace").onclick = (e) => { e.stopPropagation(); toggleMenu("menuWorkspace", openWorkspaceMenu); };
    $("chipEffort").onclick = (e) => { e.stopPropagation(); toggleMenu("menuEffort", openEffortMenu); };
    $("chipModel").onclick = (e) => { e.stopPropagation(); toggleMenu("menuModel", openModelMenu); };
    document.addEventListener("click", (e) => { if (!e.target.closest(".dropdown-wrap")) closeAllMenus(); });

    $("navWebSearch").onclick = toggleWebTools; $("btnWebToggle").onclick = toggleWebTools;
    $("ctxPill").onclick = compactContext;
    $("btnGoalMode").onclick = async () => {
      const next = !state.goalMode;
      const payload = { goal_mode: next, save_env: false };
      if (next) {
        const g = await uiPrompt("开启目标模式", "输入目标文本（留空则由 AI 通过 goal 工具创建）：", (currentPlanCache.goal && currentPlanCache.goal.text) || "");
        if (g === null) return;
        if (g) payload.goal_text = g;
      }
      const r = await api("/api/config", "POST", payload);
      if (r.ok) { applyState(r.state); toast(next ? "目标模式已开启（最多自动续跑 16 轮）" : "已关闭目标模式"); }
    };
    $("btnResumeTask").onclick = async () => {
      const r = await api("/api/resume", "POST", {});
      if (r.ok) { $("btnResumeTask").classList.add("hidden"); state.running = true; updateRunningUi({ running: true }); }
    };
    $("btnToggleTodoPanel").onclick = (e) => { e.stopPropagation(); todoCollapsed = !todoCollapsed; renderTodoPanel(); };
    $("todoHeader").onclick = () => { todoCollapsed = !todoCollapsed; renderTodoPanel(); };
    $("todoList").addEventListener("click", (e) => e.stopPropagation());
    $("todoList").addEventListener("change", (e) => e.stopPropagation());

    $("btnAttach").onclick = () => $("filePicker").click();
    $("filePicker").addEventListener("change", (e) => { handleFilesSelected(e.target.files); e.target.value = ""; });
    ta.addEventListener("paste", (e) => {
      const items = e.clipboardData && e.clipboardData.items; if (!items) return;
      const fs = []; for (const it of items) if (it.type && it.type.startsWith("image/")) { const f = it.getAsFile(); if (f) fs.push(f); }
      if (fs.length) { e.preventDefault(); handleFilesSelected(fs); }
    });

    $("btnOpenDiffPanel").onclick = () => openInspector("diff");
    $("btnOpenTerminalPanel").onclick = () => openInspector("terminal");
    $("btnCloseInspector").onclick = () => $("inspector").classList.add("hidden");
    document.querySelectorAll(".insp-tab").forEach(t => t.onclick = () => switchInspectorTab(t.dataset.tab));
    $("terminalForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const cmd = $("terminalInput").value.trim(); if (!cmd) return;
      $("terminalInput").value = "";
      const log = $("terminalLog");
      log.insertAdjacentHTML("beforeend", `<div class="term-block">执行中: ${esc(cmd)}</div>`);
      const r = await api("/api/shell/manual", "POST", { command: cmd });
      log.lastElementChild.remove();
      if (r.ok) { const u = r.result; log.insertAdjacentHTML("beforeend", `<div class="term-block"><div class="term-cmd">❯ ${esc(u.command)}</div><pre class="term-out">${esc(u.stdout || "")}</pre><div class="term-meta">Exit ${u.exit_code}</div></div>`); }
      log.scrollTop = log.scrollHeight;
    });

    $("btnOpenSettings").onclick = () => openSettings("llm");
    $("btnCloseSettings").onclick = () => $("settingsModal").classList.add("hidden");
    $("settingsModal").onclick = (e) => { if (e.target === $("settingsModal")) $("settingsModal").classList.add("hidden"); };
    document.querySelectorAll(".settings-tab").forEach(t => t.onclick = () => switchSettingsTab(t.dataset.stab));
    $("btnToggleTheme").onclick = async () => {
      state.theme = state.theme === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", state.theme);
      await api("/api/config", "POST", { theme: state.theme, save_env: true });
    };
    $("btnToggleKeyVisibility").onclick = () => { const i = $("cfgApiKey"); i.type = i.type === "password" ? "text" : "password"; };
    $("btnTestConnection").onclick = async () => {
      const box = $("testResultBox"); box.className = "test-result"; box.textContent = "测试连接中…";
      const r = await api("/api/test_connection", "POST", { provider: $("cfgProvider").value, base_url: $("cfgBaseUrl").value, api_key: $("cfgApiKey").value, model: $("cfgModel").value, effort: $("cfgEffort").value });
      box.classList.add(r.ok ? "ok" : "fail"); box.textContent = r.message;
    };
    $("btnSaveLlmConfig").onclick = async () => {
      const cw = parseCw($("cfgContextWindow").value, 128000);
      if (cw === null) { toast("上下文窗口格式不正确，可填 128000、256k 或 1m", true); return; }
      const th = Math.max(30, Math.min(95, Number($("cfgCompactThreshold").value || 80))) / 100;
      const r = await api("/api/config", "POST", { provider: $("cfgProvider").value, base_url: $("cfgBaseUrl").value, api_key: $("cfgApiKey").value, firecrawl_api_key: $("cfgFirecrawlKey").value, model: $("cfgModel").value, effort: $("cfgEffort").value, context_window: cw, compact_threshold: th, save_env: true });
      if (r.ok) { applyState(r.state); $("cfgApiKey").value = ""; $("cfgFirecrawlKey").value = ""; toast("已保存模型配置"); }
    };
    $("btnSavePermConfig").onclick = async () => {
      const r = await api("/api/config", "POST", { permission_mode: $("cfgPermissionMode").value, max_steps: Number($("cfgMaxSteps").value || 50), command_timeout: Number($("cfgCommandTimeout").value || 120), pwsh_path: $("cfgPwshPath").value, save_env: true });
      if (r.ok) { applyState(r.state); toast("已保存权限与执行配置"); }
    };
    $("provNewFetchBtn").onclick = async () => {
      const box = $("provNewFetchBox"); box.classList.remove("hidden"); box.textContent = "正在拉取模型…";
      const r = await api("/api/models", "POST", { base_url: $("provNewUrl").value.trim(), api_key: $("provNewKey").value.trim(), provider: $("provNewProto").value });
      if (!r.ok) { box.textContent = r.error || "拉取失败"; return; }
      const curModels = $("provNewModel").value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
      bindMultiChipBox(box, r.models, curModels, (toolbar, selected, sync) => {
        const applyBtn = document.createElement("button");
        applyBtn.type = "button"; applyBtn.className = "pill-btn";
        applyBtn.textContent = "填入选中的模型到上方输入框";
        applyBtn.onclick = () => {
          $("provNewModel").value = Array.from(selected).join(", ");
          toast(`已填入 ${selected.size} 个模型，点击“保存供应商”一次性全部加入`);
        };
        toolbar.appendChild(applyBtn);
      });
    };
    $("btnCreateProvider").onclick = async () => {
      const name = $("provNewName").value.trim(), url = $("provNewUrl").value.trim();
      const modelList = $("provNewModel").value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
      const model = modelList[0] || "";
      if (!name || !url || !model) { toast("请填写供应商名称、Base URL 和模型", true); return; }
      const r = await api("/api/presets", "POST", { action: "save", name, provider: $("provNewProto").value, base_url: url, api_key: $("provNewKey").value.trim() || null, model, models: modelList });
      if (r.ok) {
        $("provNewName").value = ""; $("provNewUrl").value = ""; $("provNewKey").value = ""; $("provNewModel").value = ""; $("provNewFetchBox").classList.add("hidden");
        loadPresetsIntoSettings(); toast(`已保存供应商「${name}」`);
      } else toast(r.error || "保存失败", true);
    };
    $("btnLoadProviderPreset").onclick = () => {
      const pname = $("cfgProviderPresetSel").value;
      if (!pname) { toast("请先在下拉框选择一个供应商"); return; }
      const p = state.presets.find(x => x.name === pname);
      if (!p) return;
      $("cfgProvider").value = p.provider || "openai";
      $("cfgBaseUrl").value = p.base_url || "";
      $("cfgModel").value = (p.models && p.models[0]) || p.model || "";
      $("cfgApiKey").value = ""; $("cfgApiKey").placeholder = `留空使用已存 Key（${p.key_tail || ""}）`;
      const mc = (p.model_configs && p.model_configs[$("cfgModel").value]) || {};
      $("cfgContextWindow").value = formatCw(mc.context_window || p.context_window || 128000);
      $("cfgCompactThreshold").value = Math.round((mc.compact_threshold || p.compact_threshold || 0.8) * 100);
      toast(`已载入「${pname}」参数，点击“保存并应用”生效（或点“拉取模型”选择模型）`);
    };
    $("btnCfgFetchModels").onclick = async () => {
      const box = $("cfgFetchedModelsBox"); box.classList.remove("hidden"); box.textContent = "正在拉取模型…";
      const selPreset = $("cfgProviderPresetSel").value;
      const body = selPreset ? { preset_name: selPreset } : { base_url: $("cfgBaseUrl").value.trim(), api_key: $("cfgApiKey").value.trim(), provider: $("cfgProvider").value };
      const r = await api("/api/models", "POST", body);
      if (!r.ok) { box.textContent = r.error || "拉取失败"; return; }
      bindMultiChipBox(box, r.models, [$("cfgModel").value.trim()], (toolbar, selected, sync) => {
        toolbar.innerHTML = `<button type="button" class="pill-btn b-add">批量加入供应商</button><button type="button" class="pill-btn b-set">设为当前模型（取首个选中）</button><button type="button" class="pill-btn b-all">全选</button>`;
        toolbar.querySelector(".b-all").onclick = () => { r.models.forEach(m => selected.add(m)); sync(); };
        toolbar.querySelector(".b-set").onclick = () => {
          const first = Array.from(selected)[0];
          if (!first) { toast("请先勾选至少一个模型"); return; }
          $("cfgModel").value = first;
          toast(`当前模型已设为 ${first}（点“保存并应用”生效）`);
        };
        toolbar.querySelector(".b-add").onclick = async () => {
          if (!selected.size) { toast("请先勾选要添加的模型"); return; }
          const url = $("cfgBaseUrl").value.trim();
          const pname = selPreset || $("cfgProviderPresetSel").value || await uiPrompt("加入供应商", "把这些模型加入哪个供应商？输入名称（同名自动合并）：", (url.replace(/^https?:\/\//, "").split("/")[0] || "供应商"));
          if (!pname) return;
          const mArr = Array.from(selected);
          const first = $("cfgModel").value.trim() || mArr[0];
          let rr = await api("/api/presets", "POST", { action: "save", name: pname, provider: $("cfgProvider").value, base_url: url, api_key: $("cfgApiKey").value.trim() || null, model: first, models: mArr });
          if (rr.ok) {
            loadPresetsIntoSettings();
            $("cfgModel").value = first;
            toast(`已把 ${mArr.length} 个模型加入供应商「${pname}」，当前模型设为 ${first}`);
          } else toast(rr.error || "加入失败", true);
        };
      });
    };
    $("btnCfgAddModel").onclick = async () => {
      const models = $("cfgModel").value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
      const model = models[0] || "", url = $("cfgBaseUrl").value.trim();
      if (!model || !url) { toast("请先填写 Base URL 和模型名称（可用逗号分隔多个模型批量添加）", true); return; }
      const pname = $("cfgProviderPresetSel").value || await uiPrompt("保存到供应商", "为这组 URL + 模型命名一个供应商名称（同名会合并追加模型）：", (url.replace(/^https?:\/\//, "").split("/")[0] || "供应商"));
      if (!pname) return;
      const cw = parseCw($("cfgContextWindow").value, 128000), th = Number($("cfgCompactThreshold").value || 80) / 100;
      if (cw === null) { toast("上下文窗口格式不正确，可填 128000、256k 或 1m", true); return; }
      let r = await api("/api/presets", "POST", { action: "save", name: pname, provider: $("cfgProvider").value, base_url: url, api_key: $("cfgApiKey").value.trim() || null, model, models, context_window: cw, compact_threshold: th });
      if (r.ok) {
        await api("/api/presets", "POST", { action: "add_model", name: pname, model, context_window: cw, compact_threshold: th });
        loadPresetsIntoSettings();
        toast(`已把 ${models.length} 个模型加入供应商「${pname}」`);
      }
    };

    $("messagesContainer").addEventListener("click", (e) => {
      const cp = e.target.closest("[data-copy]");
      if (cp) { navigator.clipboard.writeText(cp.dataset.copy).then(() => { cp.innerHTML = CHECK_ICON_SVG; cp.classList.add("copied"); setTimeout(() => { cp.innerHTML = COPY_ICON_SVG; cp.classList.remove("copied"); }, 1200); }); return; }
      const th = e.target.closest(".thinking-header");
      if (th && th.parentElement) th.parentElement.classList.toggle("open");
      const liveSt = e.target.closest(".thinking-live-status");
      if (liveSt) toggleLiveThinkingCollapse(liveSt);
    });

    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey && (e.key === "n" || e.key === "N")) { e.preventDefault(); newSessionOfKind("chat"); }
      if (e.key === "Escape") { closeAllMenus(); $("settingsModal").classList.add("hidden"); $("uiDialogModal").classList.add("hidden"); }
      if (state.pendingApprovalId && !e.target.matches("input, textarea")) {
        if (e.key === "1" || e.key === "2" || e.key === "3") {
          const map = { "1": "allow_once", "2": "allow_session", "3": "deny" };
          api("/api/approve", "POST", { approval_id: state.pendingApprovalId, decision: map[e.key] });
        }
      }
    });
  }


  let obNameCache = "";
  async function runOnboardingIfNeeded() {
    // First launch: user_name is empty AND .env has no explicit USER_NAME saved
    const needOb = !state.user_name;
    if (!needOb) return false;
    const ob = $("onboardingOverlay");
    ob.classList.remove("hidden");
    obNameCache = "";
    // Step 1: name
    await new Promise((resolve) => {
      const inp = $("obNameInput");
      $("obStep1").classList.remove("hidden"); $("obStep2").classList.add("hidden");
      setTimeout(() => inp.focus(), 80);
      const go = () => {
        obNameCache = inp.value.trim();
        inp.onkeydown = null;
        $("obStep1Next").onclick = null;
        resolve();
      };
      $("obStep1Next").onclick = go;
      inp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } };
    });

    // Step 2: URL / Key / Fetch models
    await new Promise((resolve) => {
      $("obStep1").classList.add("hidden"); $("obStep2").classList.remove("hidden");
      $("obBaseUrl").value = state.base_url || "https://api.deepseek.com";
      $("obApiKey").value = "";
      $("obProvider").value = state.provider || "openai";
      const statusBox = $("obStatusBox");
      const showStatus = (msg) => { statusBox.classList.remove("hidden"); statusBox.textContent = msg; };

      const fetchModels = async () => {
        // Apply URL/key/model temporarily (in memory + save_env true at end; for fetching we call /api/config save_env:false then /api/models)
        await api("/api/config", "POST", { base_url: $("obBaseUrl").value.trim(), api_key: $("obApiKey").value.trim(), provider: $("obProvider").value, save_env: false });
        showStatus("正在拉取模型列表…");
        const r = await api("/api/models", "POST", {});
        const sel = $("obModelSelect");
        if (r.ok && r.models && r.models.length) {
          sel.innerHTML = r.models.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
          showStatus(`成功拉取 ${r.models.length} 个可用模型，请选择或手动输入模型名`);
        } else {
          sel.innerHTML = '<option value="">未拉取到列表（请手动在下方填写模型名）</option>';
          showStatus("拉取失败：" + (r.error || "请检查地址与 Key") + "，可直接在下方手动填写模型名");
        }
      };
      $("obFetchModelsBtn").onclick = fetchModels;

      // Auto try fetch once if base_url present
      fetchModels();

      $("obStep2Back").onclick = () => {
        $("obStep1").classList.remove("hidden"); $("obStep2").classList.add("hidden");
      };
      $("obStep2Finish").onclick = async () => {
        const chosenModel = $("obModelManual").value.trim() || $("obModelSelect").value || "deepseek-chat";
        const r = await api("/api/config", "POST", {
          user_name: obNameCache || "朋友",
          provider: $("obProvider").value,
          base_url: $("obBaseUrl").value.trim(),
          api_key: $("obApiKey").value.trim(),
          model: chosenModel,
          save_env: true,
        });
        if (r.ok) {
          applyState(r.state);
          ob.classList.add("hidden");
          setChatMode(false);
          refreshGreeting();
          toast(`欢迎回来${obNameCache ? "，" + obNameCache : ""}！`);
          resolve();
        }
      };
    });
    return true;
  }

  async function init() {
    bindEvents();
    setChatMode(false);
    updateContextRing(0, 0);
    const res = await api("/api/state");
    if (res.ok) applyState(res.state, res.next_seq);
    const didOnboard = await runOnboardingIfNeeded();
    if (didOnboard) {
      setInterval(pollEvents, 180);
      return;
    }
    if (res.ok) {
      if (!res.state.running) {
        const sorted = (res.state.sessions || []).slice().sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
        for (const s of sorted) {
          const chk = await api("/api/session/ui?id=" + encodeURIComponent(s.session_id));
          if (chk.ok && chk.ui_items && chk.ui_items.length > 0) {
            if (s.session_id !== res.state.session_id) await loadSession(s.session_id);
            else renderHistoryItems(chk.ui_items);
            break;
          }
        }
      } else {
        await loadSession(res.state.session_id);
      }
    }
    setInterval(pollEvents, 180);
  }
  init();
})();
