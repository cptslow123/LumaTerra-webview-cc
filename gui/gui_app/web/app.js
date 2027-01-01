(() => {
  "use strict";
  const TOKEN = window.__GUI_TOKEN__;
  const $ = (id) => document.getElementById(id);
  const state = {
    seq: 0, running: false, permissionMode: "workspace", enableTools: true,
    workspaceRoot: "", currentSessionId: "", model: "", provider: "openai", effort: "default",
    theme: "light", goalMode: false, canResume: false, sessions: [], modifiedFiles: [], maxSteps: 50, current_step: 0,
    pendingApprovalId: null, readonlyView: false, presets: [], terminalItems: [], session_title: "New chat",
  };
  let attachments = [];
  let curAssistant = null, curThinkingBox = null, curThinkingTextEl = null, curThinkingContent = "";
  let curProseEl = null, curProseText = "", curThinkingStartTs = 0, thinkingTimer = null, stoppedByUser = false;
  const toolCards = new Map(), approvalCards = new Map();
  let pollTimer = null, pollBusy = false;
  let recentWorkspaces = [], fetchedModels = [];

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
    el.className = "toast";
    if (isError) el.style.borderColor = "var(--danger)";
    el.textContent = msg;
    $("toastStack").appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .25s"; setTimeout(() => el.remove(), 260); }, 3200);
  }

  function esc(s) {
    return String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function inlineMd(text) {
    const codes = [];
    let s = text.replace(/`([^`\n]+)`/g, (_, c) => {
      codes.push(`<code>${esc(c)}</code>`);
      return `\u0000C${codes.length - 1}\u0000`;
    });
    s = esc(s);
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    s = s.replace(/(^|[\s(])(https?:\/\/[^\s<>)]+[^\s<>).,;，。！？])/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    s = s.replace(/\u0000C(\d+)\u0000/g, (_, i) => codes[Number(i)] || "");
    return s;
  }

  function renderMarkdown(raw, isStreaming = false) {
    let text = String(raw || "");
    if (isStreaming) text += "STREAMCURSORPLACEHOLDER";
    const lines = text.split("\n");
    const out = [];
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
      if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|?\s*$/.test(lines[i + 1]) && lines[i + 1].includes("-")) {
        flushList();
        const headerCells = line.replace(/^\||\|$/g, "").split("|").map(c => c.trim());
        out.push("<table><thead><tr>" + headerCells.map(h => `<th>${inlineMd(h)}</th>`).join("") + "</tr></thead><tbody>");
        i += 2;
        while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
          const cells = lines[i].replace(/^\||\|$/g, "").split("|").map(c => c.trim());
          out.push("<tr>" + cells.map(c => `<td>${inlineMd(c)}</td>`).join("") + "</tr>");
          i++;
        }
        out.push("</tbody></table>");
        continue;
      }
      const hMatch = line.match(/^(#{1,3})\s+(.*)$/);
      if (hMatch) { flushList(); const lvl = hMatch[1].length; out.push(`<h${lvl}>${inlineMd(hMatch[2])}</h${lvl}>`); i++; continue; }
      const ulMatch = line.match(/^\s*[-*•]\s+(.*)$/);
      const olMatch = line.match(/^\s*(\d+)\.\s+(.*)$/);
      if (ulMatch) { if (listType !== "ul") { flushList(); listType = "ul"; out.push("<ul>"); } out.push(`<li>${inlineMd(ulMatch[1])}</li>`); i++; continue; }
      if (olMatch) { if (listType !== "ol") { flushList(); listType = "ol"; out.push("<ol>"); } out.push(`<li>${inlineMd(olMatch[2])}</li>`); i++; continue; }
      if (/^\s*>\s?/.test(line)) { flushList(); out.push(`<blockquote>${inlineMd(line.replace(/^\s*>\s?/, ""))}</blockquote>`); i++; continue; }
      if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) { flushList(); out.push("<hr>"); i++; continue; }
      if (line.trim() === "") { flushList(); i++; continue; }
      flushList();
      let para = [line]; i++;
      while (i < lines.length) {
        const nl = lines[i];
        if (nl.trim() === "" || nl.trim().startsWith("```") || /^\s*[-*•]\s+/.test(nl) || /^\s*\d+\.\s+/.test(nl) || /^(#{1,3})\s+/.test(nl) || /^\s*>/.test(nl)) break;
        if (nl.includes("|") && i + 1 < lines.length && lines[i + 1].includes("-")) break;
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

  function setChatMode(isChat) {
    $("chatScroll").classList.toggle("is-chat", isChat);
    $("chatScroll").classList.toggle("is-welcome", !isChat);
    document.querySelector(".main-area").classList.toggle("is-welcome", !isChat);
    $("messagesContainer").classList.toggle("hidden", !isChat);
    $("welcomeHero").classList.toggle("hidden", isChat);
    $("topHeader").classList.toggle("hidden", !isChat);
    $("welcomeFloatingBar").classList.toggle("hidden", isChat);
    if ($("suggestionChips")) $("suggestionChips").classList.toggle("hidden", isChat);
  }

  function resetStreamState() {
    curAssistant = null; activeTurnAssistant = null; curThinkingBox = null; curThinkingTextEl = null; curThinkingContent = "";
    curProseEl = null; curProseText = "";
    toolCards.clear(); approvalCards.clear(); progressCards.clear();
    state.pendingApprovalId = null;
  }

  function attachAssistantCopyBtn(a) {
    if (!a) return;
    if (!a.copyRow) {
      const row = document.createElement("div");
      row.className = "msg-actions-row";
      const btn = document.createElement("button");
      btn.className = "copy-msg-btn-ai";
      btn.textContent = "复制回答";
      btn.title = "复制本次回答内容";
      btn.onclick = (e) => {
        e.stopPropagation();
        const holder = a.body;
        const txt = Array.from(holder.querySelectorAll(".prose")).map(p => p.innerText).join("\n\n");
        navigator.clipboard.writeText(txt).then(() => {
          btn.textContent = "已复制 ✓";
          setTimeout(() => btn.textContent = "复制回答", 1500);
        });
      };
      row.appendChild(btn);
      a.copyBtnAdded = true;
      a.copyRow = row;
    }
    if (a.copyRow.parentNode !== a.body || a.body.lastElementChild !== a.copyRow) {
      a.body.appendChild(a.copyRow);
    }
  }

  let activeTurnAssistant = null;
  function ensureAssistantBlock() {
    if (curAssistant && curAssistant.el && document.body.contains(curAssistant.el)) return curAssistant;
    if (activeTurnAssistant && activeTurnAssistant.el && document.body.contains(activeTurnAssistant.el)) {
      curAssistant = activeTurnAssistant;
      return curAssistant;
    }
    setChatMode(true);
    const block = document.createElement("div");
    block.className = "msg-block msg-assistant";
    block.innerHTML = '<div class="assistant-avatar"><img src="/assets/icon.png" alt="" class="avatar-icon-img"></div><div class="assistant-body"></div>';
    $("messagesContainer").appendChild(block);
    curAssistant = { el: block, body: block.querySelector(".assistant-body"), avatar: block.querySelector(".assistant-avatar") };
    activeTurnAssistant = curAssistant;
    return curAssistant;
  }

  function cleanupEmptyAssistantBlocks() {
    document.querySelectorAll("#messagesContainer .msg-assistant").forEach(b => {
      const body = b.querySelector(".assistant-body");
      if (!body || !body.children.length || !(body.textContent || "").trim()) {
        if (b !== (curAssistant && curAssistant.el)) b.remove();
      }
    });
  }

  function finalizeThinking() {
    if (thinkingTimer) { clearInterval(thinkingTimer); thinkingTimer = null; }
    if (curThinkingBox) {
      curThinkingBox.classList.add("done");
      curThinkingBox.classList.remove("open");
      const label = curThinkingBox.querySelector(".thinking-label");
      if (label) {
        const secs = ((Date.now() - curThinkingStartTs) / 1000).toFixed(1);
        label.textContent = Number(secs) < 0.5 ? "思考" : `思考了 ${secs} 秒`;
      }
    }
    curThinkingBox = null; curThinkingTextEl = null; curThinkingContent = "";
  }

  function appendThinkingChunk(chunk, skipRender = false) {
    const a = ensureAssistantBlock();
    if (!curThinkingBox) {
      curThinkingBox = document.createElement("div");
      curThinkingBox.className = "thinking-box open";
      curThinkingBox.innerHTML = '<button class="thinking-header"><span class="thinking-spinner"></span><span class="thinking-label">正在思考…</span><span class="thinking-chevron">›</span></button><div class="thinking-scroll"></div>';
      const boxRef = curThinkingBox;

      a.body.appendChild(curThinkingBox);
      curThinkingTextEl = curThinkingBox.querySelector(".thinking-scroll");
      curThinkingContent = "";
      curThinkingStartTs = Date.now();
      if (thinkingTimer) clearInterval(thinkingTimer);
      thinkingTimer = setInterval(() => {
        if (curThinkingBox) {
          const s = ((Date.now() - curThinkingStartTs) / 1000).toFixed(1);
          const label = curThinkingBox.querySelector(".thinking-label");
          if (label) label.textContent = `正在思考… ${s}s`;
        }
      }, 120);
    }
    if (skipRender) return;
    curThinkingContent += chunk;
    curThinkingTextEl.textContent = curThinkingContent;
    curThinkingTextEl.scrollTop = curThinkingTextEl.scrollHeight;
    scrollToBottom();
  }

  function appendTextChunk(chunk, skipMarkdown = false) {
    const a = ensureAssistantBlock();
    if (curThinkingBox && curThinkingContent.length > 0) finalizeThinking();
    if (!curProseEl) { curProseEl = document.createElement("div"); curProseEl.className = "prose"; a.body.appendChild(curProseEl); curProseText = ""; }
    curProseText += chunk;
    if (!skipMarkdown) {
      scheduleProseRender();
    }
  }


  let renderScheduled = false;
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

  function finalizeProse() {
    finalizeThinking();
    if (curProseEl && curProseText.trim()) {
      curProseEl.innerHTML = renderMarkdown(curProseText, false);
      bindCopyButtons(curProseEl);
    }
    if (curAssistant) attachAssistantCopyBtn(curAssistant);
    curProseEl = null; curProseText = "";
  }

  const TOOL_LABELS = { read_file: "Read", write_file: "Write", edit_file: "Edit", list_dir: "List", search_files: "Grep", apply_patch: "Patch", run_command: "Bash", web_search: "Search", web_scrape: "Fetch" };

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
      const pathBtn = document.createElement("button");
      pathBtn.className = "detail-link-path"; pathBtn.textContent = ui.path;
      pathBtn.onclick = (e) => { e.stopPropagation(); openFileInInspector(ui.path); };
      wrap.appendChild(pathBtn);
    }
    if (ui && ui.kind === "diff") {
      wrap.innerHTML += renderDiffHtml(ui.diff_lines || []);
      if (ui.truncated) wrap.innerHTML += '<div class="muted-small">…diff 过长，完整改动请打开右侧 Diff 面板</div>';
    } else if (ui && ui.kind === "patch" && Array.isArray(ui.items)) {
      ui.items.forEach(item => {
        if (item.kind === "diff") {
          wrap.innerHTML += `<div class="mono-path" style="margin-top:6px">${esc(item.action)}: ${esc(item.path)} (+${item.added} / -${item.removed})</div>` + renderDiffHtml(item.diff_lines || []);
        } else wrap.innerHTML += `<div class="mini-pre">${esc(item.error || JSON.stringify(item))}</div>`;
      });
    } else if (ui && ui.kind === "shell") {
      wrap.innerHTML += `<div class="mini-pre">❯ ${esc(ui.command || (args && args.command) || "")}\n\n${esc((ui.stdout || "") + (ui.stderr ? "\n[stderr]\n" + ui.stderr : "")) || "(无输出)"}</div>`;
    } else if (ui && ui.kind === "web" && ui.mode === "search") {
      if (ui.items && ui.items.length) {
        const list = document.createElement("div"); list.className = "web-result-list";
        ui.items.forEach(it => {
          const item = document.createElement("div"); item.className = "web-result-item";
          item.innerHTML = `<a href="${esc(it.url)}" target="_blank" rel="noopener noreferrer">${esc(it.title)}</a><div class="url-line">${esc(it.url)}</div><p>${esc(it.snippet || "")}</p>`;
          list.appendChild(item);
        });
        wrap.appendChild(list);
      } else wrap.innerHTML += `<div class="mini-pre">${esc(ui.error || resultPreview || "无结果")}</div>`;
    } else if (ui && ui.kind === "web" && ui.mode === "scrape") {
      wrap.innerHTML += `<div class="mini-pre">${esc(ui.preview || "")}</div>`;
    } else if (ui && ui.preview) {
      wrap.innerHTML += `<div class="mini-pre">${esc(ui.preview)}</div>`;
    } else if (ui && ui.text) {
      wrap.innerHTML += `<div class="mini-pre">${esc(ui.text)}</div>`;
    } else {
      const txt = resultPreview || JSON.stringify(args || {});
      wrap.innerHTML += `<div class="mini-pre">${esc(txt.slice(0, 4000))}</div>`;
    }
    return wrap;
  }

  function createToolCard({ id, name, args, summary, status, ui, resultPreview }) {
    const card = document.createElement("div");
    card.className = "tool-card" + (status === "running" ? " running" : "");
    card.dataset.toolId = id;
    const toolLabel = TOOL_LABELS[name] || name;
    const stClass = status === "ok" ? "ok" : (status === "denied" ? "denied" : "error");
    const iconHtml = status === "running" ? '<span class="thinking-spinner" style="width:12px;height:12px;border-width:2px"></span>'
      : `<span class="tool-status-icon ${stClass}">${status === "ok" ? "✓" : (status === "denied" ? "—" : "✕")}</span>`;
    card.innerHTML = `
      <button class="tool-row">
        <span class="tool-icon">${iconHtml}</span>
        <span class="tool-name">${esc(toolLabel)}</span>
        <span class="tool-summary"></span>
        <span class="tool-chevron">›</span>
      </button>
      <div class="tool-detail"></div>`;
    card.querySelector(".tool-summary").textContent = summary || "";
    card.querySelector(".tool-detail").appendChild(buildToolDetail(name, args, ui, resultPreview));
    card.querySelector(".tool-row").onclick = () => card.classList.toggle("open");
    toolCards.set(id, card);
    return card;
  }

  const toolArgsById = new Map();
  const progressCards = new Map();
  const progressQueue = [];
  function onToolProgress(ev) {
    finalizeProse();
    const a = ensureAssistantBlock();
    let card = progressCards.get(ev.index);
    if (!card || !document.body.contains(card)) {
      card = document.createElement("div");
      card.className = "tool-card running";
      card.innerHTML = `
        <div class="tool-row">
          <span class="tool-icon"><span class="thinking-spinner" style="width:12px;height:12px;border-width:2px"></span></span>
          <span class="tool-name">Preparing</span>
          <span class="tool-summary progress-summary"></span>
          <span class="tool-chevron"></span>
        </div>`;
      a.body.appendChild(card);
      progressCards.set(ev.index, card);
      progressQueue.push({ index: ev.index, name: ev.name || "", card });
    } else {
      // Keep existing queue entry name updated
      const qItem = progressQueue.find(x => x.index === ev.index && x.card === card);
      if (qItem && ev.name) qItem.name = ev.name;
    }
    const label = TOOL_LABELS[ev.name] || (ev.name ? ev.name : "工具参数");
    const pretty = prettyProgressLabel(ev.preview || "");
    card.querySelector(".tool-name").textContent = label;
    card.querySelector(".progress-summary").textContent = pretty || `正在生成调用参数（已输出 ${(ev.chars || 0).toLocaleString()} 字符）…`;
    if (ev.name && ev.chars > 10) card.querySelector(".tool-name").textContent = label;
    if (ev.name) card.querySelector(".progress-summary").textContent = (pretty ? pretty + " · " : "") + `参数生成中 ${(ev.chars || 0).toLocaleString()} 字`;
    scrollToBottom();
  }

  function prettyProgressLabel(preview) {
    if (!preview) return "";
    const m = preview.match(/"(?:path|query|command|url)"\s*:\s*"([^"\n]{1,80})/);
    return m ? m[1] : "";
  }

  function onToolStart(ev) {
    finalizeProse();
    if (curAssistant && curAssistant.copyRow && document.body.contains(curAssistant.copyRow)) curAssistant.copyRow.remove();
    toolArgsById.set(ev.id, ev.args || {});
    const card = createToolCard({ ...ev, status: "running" });
    // FIFO: replace the earliest pending parameter-progress card for this tool (or name match)
    let targetProgress = null;
    for (let i = 0; i < progressQueue.length; i++) {
      const item = progressQueue[i];
      if (!item || !document.body.contains(item.card)) { progressQueue.splice(i, 1); i--; continue; }
      if (!item.name || item.name === ev.name) { targetProgress = item; progressQueue.splice(i, 1); break; }
    }
    if (targetProgress) targetProgress.card.replaceWith(card);
    else ensureAssistantBlock().body.appendChild(card);
    scrollToBottom();
  }

  function onToolEnd(ev) {
    if (curAssistant) attachAssistantCopyBtn(curAssistant);
    const existing = toolCards.get(ev.id);
    const args = toolArgsById.get(ev.id) || {};
    const card = createToolCard({ id: ev.id, name: ev.name, args, summary: ev.summary, status: ev.status, ui: ev.ui, resultPreview: ev.result_preview });
    if (existing && document.body.contains(existing)) {
      existing.replaceWith(card);
    } else {
      ensureAssistantBlock().body.appendChild(card);
    }
    updateDiffPanelFromModified();
    scrollToBottom();
  }

  function renderApprovalCard(ap) {
    if (!ap || !ap.approval_id || approvalCards.has(ap.approval_id)) return;
    state.pendingApprovalId = ap.approval_id;
    const a = ensureAssistantBlock();
    const card = document.createElement("div");
    card.className = "approval-card";
    card.dataset.approvalId = ap.approval_id;
    let detailText = ap.detail || ap.summary || "";
    if (ap.preview && ap.preview.command) detailText = `工作目录：${ap.preview.cwd || state.workspaceRoot}\n超时：${ap.preview.timeout || 120}s\n\n命令：\n${ap.preview.command}`;
    if (ap.preview && ap.preview.path) detailText = `目标路径：${ap.preview.path}\n\n` + detailText;
    card.innerHTML = `
      <div class="approval-head"><span>⚠</span><span>需要授权以继续</span><span class="approval-status-tag"></span></div>
      <div class="approval-reason"></div>
      <div class="approval-detail"></div>
      <div class="approval-options">
        <button class="approval-opt" data-decision="allow_once"><span class="num">1</span><span>允许一次</span></button>
        <button class="approval-opt" data-decision="allow_session"><span class="num">2</span><span>本次会话不再询问此类操作</span></button>
        <button class="approval-opt" data-decision="deny"><span class="num">3</span><span>拒绝（告诉 Agent 换一种方式）</span></button>
      </div>`;
    card.querySelector(".approval-reason").textContent = `${ap.reason || ""} · 工具 ${ap.tool || ""}`;
    card.querySelector(".approval-detail").textContent = detailText.slice(0, 3000);
    card.querySelectorAll(".approval-opt").forEach(btn => btn.onclick = () => submitApproval(ap.approval_id, btn.dataset.decision));
    approvalCards.set(ap.approval_id, card);
    a.body.appendChild(card);
    updateSessionDots(true, true);
    scrollToBottom(true);
  }

  async function submitApproval(approvalId, decision) {
    await api("/api/approve", "POST", { approval_id: approvalId, decision });
    if (state.pendingApprovalId === approvalId) state.pendingApprovalId = null;
    updateSessionDots(false, false);
  }

  function onApprovalResolved(ev) {
    const card = approvalCards.get(ev.approval_id);
    if (card && !card.classList.contains("resolved")) {
      card.classList.add("resolved");
      const tag = card.querySelector(".approval-status-tag");
      const labels = { allow_once: "已允许一次", allow_session: "已允许（本会话）", deny: "已拒绝" };
      tag.textContent = labels[ev.decision] || ev.decision;
      tag.style.color = ev.decision === "deny" ? "var(--danger)" : "var(--success)";
    }
    if (state.pendingApprovalId === ev.approval_id) state.pendingApprovalId = null;
    updateSessionDots(false, false);
  }


  function wrapTurnToolsIntoSummary() {
    if (!curAssistant || !document.body.contains(curAssistant.el)) return;
    const body = curAssistant.body;
    const tools = Array.from(body.querySelectorAll(".tool-card"));
    if (tools.length < 2) return; // only collapse groups of >=2 tool calls like Claude Desktop grouped activity
    const bar = document.createElement("div");
    bar.className = "turn-summary-bar";
    const failedCount = tools.filter(t => t.querySelector(".tool-status-icon.error")).length;
    const summaryText = `已完成 ${tools.length} 个工具调用${failedCount ? `（${failedCount} 个未成功）` : ""} · 点击展开查看明细`;
    bar.innerHTML = `<button class="turn-summary-head"><span style="color:var(--accent)">✳</span><span>${esc(summaryText)}</span><span class="thinking-chevron" style="margin-left:auto">›</span></button><div class="turn-summary-body"></div>`;
    const bodyBox = bar.querySelector(".turn-summary-body");
    bar.querySelector(".turn-summary-head").onclick = () => bar.classList.toggle("open");
    tools[0].before(bar);
    tools.forEach(t => bodyBox.appendChild(t));
    curAssistant = null;
  }

  function appendNotice(text) {
    finalizeProse();
    const el = document.createElement("div");
    el.className = "notice-pill"; el.textContent = text;
    const a = (activeTurnAssistant && document.body.contains(activeTurnAssistant.el)) ? activeTurnAssistant : ensureAssistantBlock();
    if (a.copyRow) a.copyRow.remove();
    a.body.appendChild(el);
    if (a.copyRow) a.body.appendChild(a.copyRow);
    scrollToBottom();
  }

  function appendErrorBanner(msg) {
    finalizeProse();
    const el = document.createElement("div");
    el.className = "error-banner"; el.textContent = msg;
    $("messagesContainer").appendChild(el);
    scrollToBottom(true);
  }

  let lastUserBlock = null;
  function buildUserHtml(text, files) {
    // returns inner HTML of .msg-user
    let html = "";
    if (files && files.length) {
      html += '<div class="user-files">' + files.map(f => f.preview
        ? `<span class="file-chip"><img src="${f.preview}" alt="">${esc(f.name)}</span>`
        : `<span class="file-chip">📄 ${esc(f.name)}</span>`).join("") + "</div>";
    }
    if (text) html += `<div class="user-bubble-wrap"><div class="user-bubble">${esc(text)}</div><button class="copy-msg-btn" data-copy-text="${esc(text)}" title="复制问题">复制</button></div>`;
    return html;
  }

  function appendUserBlock(text, files) {
    setChatMode(true);
    const block = document.createElement("div");
    block.className = "msg-block msg-user";
    block.innerHTML = buildUserHtml(text, files);
    cleanupEmptyAssistantBlocks();
    curAssistant = null;
    $("messagesContainer").appendChild(block);
    scrollToBottom(true);
    return block;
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

  function updateRunningUi(res) {
    const btn = $("btnSend");
    const r = !!res.running;
    if (r) {
      btn.classList.add("stopping"); btn.title = "停止当前任务"; btn.textContent = "";
      $("stepIndicator").classList.remove("hidden");
      $("stepIndicator").textContent = `步骤 ${res.current_step || 0}/${res.max_steps || state.maxSteps}`;
    } else {
      btn.classList.remove("stopping"); btn.title = "发送 (Enter)"; btn.textContent = "↵";
      $("stepIndicator").classList.add("hidden");
    }
    if (res.pending_approval && !state.readonlyView) renderApprovalCard(res.pending_approval);
  }

  function updateSessionDots(running, waiting) {
    document.querySelectorAll(".session-dot").forEach(dot => {
      if (dot.dataset.sessionId === state.currentSessionId) dot.className = "session-dot " + (running ? (waiting ? "waiting" : "running") : "");
    });
  }

  function handleEvent(type, data) {
    switch (type) {
      case "turn_start":
        finalizeProse();
        curAssistant = null; activeTurnAssistant = null;
        state.running = true; setChatMode(true);
        lastUserBlock = appendUserBlock(data.text, data.attachments || []);
        updateSessionDots(true, false);
        $("sessionTitleLabel").textContent = data.text ? data.text.slice(0, 28) : "图片对话";
        break;
      case "user_persisted":
        if (lastUserBlock && (data.files || []).some(f => f.preview)) {
          const fresh = document.createElement("div");
          fresh.innerHTML = buildUserHtml(data.text, data.files || []);
          lastUserBlock.replaceWith(fresh.firstElementChild);
        }
        break;
      case "thinking": appendThinkingChunk(data.chunk || ""); break;
      case "text": appendTextChunk(data.chunk || ""); break;
      case "tool_progress": onToolProgress(data); break;
      case "tool_start": onToolStart(data); break;
      case "tool_end":
        onToolEnd(data);
        if (data.ui && data.ui.kind === "todo") renderTodoPanel({ todos: data.ui.todos, done: data.ui.done, total: data.ui.total, goal: state.goalCache || {} });
        break;
      case "approval_required": renderApprovalCard(data); break;
      case "approval_resolved": onApprovalResolved(data); break;
      case "notice": appendNotice(data.text || ""); break;
      case "plan_updated": state.goalCache = data.goal || state.goalCache; renderTodoPanel(data); break;
      case "continuation_marker": addContinuationLine(data.text || "已继续任务"); break;
      case "goal_loop_round": addContinuationLine("已继续目标"); break;
      case "resume_start": activeTurnAssistant = null; curAssistant = null; state.running = true; $("btnResumeTask").classList.add("hidden"); updateRunningUi({ running: true, current_step: 0, max_steps: state.maxSteps }); break;
      case "step":
        state.current_step = data.current;
        if (state.running) $("stepIndicator").textContent = `步骤 ${data.current}/${data.max}`;
        break;
      case "compacted": {
        finalizeProse();
        const tokLine = data.pre_tokens ? ` · 约 ${data.pre_tokens.toLocaleString()} → ${data.post_tokens.toLocaleString()} tokens` : "";
        if (data.stats) { $("composerFootnote").textContent = `上下文约 ${data.stats.est_tokens.toLocaleString()} tokens（${data.stats.messages} 条消息） · 已压缩`; updateContextRing(data.stats.est_tokens, data.stats.messages); }
        const cc = document.createElement("div");
        cc.className = "compact-card";
        cc.innerHTML = `<h4>⟲ 已将 ${data.removed_count} 条早期对话压缩为摘要${tokLine}（保留最近 ${data.kept_count} 条消息）</h4><pre>${esc(data.summary)}</pre>`;
        $("messagesContainer").appendChild(cc);
        appendNotice("上下文压缩完成");
        scrollToBottom(true);
        break;
      }
      case "session_title_updated":
        if (data.session_id === state.currentSessionId) {
          $("sessionTitleLabel").textContent = data.title;
          state.session_title = data.title;
        }
        refreshSessionsList();
        break;
      case "done":
        finalizeProse(); wrapTurnToolsIntoSummary(); state.running = false;
        if (data.can_resume) $("btnResumeTask").classList.remove("hidden"); else $("btnResumeTask").classList.add("hidden"); curAssistant = null; activeTurnAssistant = null; cleanupEmptyAssistantBlocks();
        if (data.stopped) appendNotice("已停止生成（已生成的部分保留在上下文中）");
        api('/api/state').then(r => { if (r.ok && r.state.context_stats) { $('composerFootnote').textContent = `上下文约 ${r.state.context_stats.est_tokens.toLocaleString()} tokens（${r.state.context_stats.messages} 条消息）`; updateContextRing(r.state.context_stats.est_tokens, r.state.context_stats.messages); } });
        if (data.title) { $("sessionTitleLabel").textContent = data.title; state.session_title = data.title; }
        if (data.modified_files) { state.modifiedFiles = data.modified_files; refreshDiffPanel(); }
        updateSessionDots(false, false);
        refreshSessionsList();
        break;
      case "error":
        state.running = false; appendErrorBanner(data.message || "发生错误"); $("btnResumeTask").classList.remove("hidden");
        updateSessionDots(false, false);
        break;
      case "state_idle":
        state.running = false; updateSessionDots(false, false);
        if (data.modified_files) { state.modifiedFiles = data.modified_files; refreshDiffPanel(); }
        break;
      case "config_updated":
        if (data.model) $("modelLabel").textContent = shortModelName(data.model);
        if (data.effort) $("effortLabel").textContent = effortLabel(data.effort);
        if (data.permission_mode) applyPermissionBadge(data.permission_mode);
        if (typeof data.enable_tools === "boolean") applyWebBadge(data.enable_tools);
        break;
      default: break;
    }
  }

  function startPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollEvents, 180);
  }

  function shortModelName(m) { return m && m.length > 24 ? m.slice(0, 24) + "…" : (m || "Model"); }

  function contextLimitFor(model) {
    const m = (model || "").toLowerCase();
    if (m.includes("claude")) return 200000;
    if (m.includes("gpt-4o") || m.includes("gpt-4.1") || m.includes("gpt-5")) return 128000;
    if (m.includes("qwen")) return 131072;
    return 128000;
  }

  function updateContextRing(estTokens, msgCount) {
    const limit = contextLimitFor(state.model);
    const pct = Math.max(0, Math.min(100, Math.round((estTokens || 0) * 100 / limit)));
    const circumference = 2 * Math.PI * 7.5;
    const ring = $("ctxRingFill");
    if (ring) ring.setAttribute("stroke-dashoffset", String(Math.max(0, circumference * (1 - pct / 100))));
    const label = $("ctxLabel");
    if (label) label.textContent = pct > 0 ? `${pct}%` : "0%";
    const pill = $("ctxPill");
    if (pill) {
      pill.classList.toggle("warn", pct >= 60 && pct < 85);
      pill.classList.toggle("danger", pct >= 85);
      pill.title = `上下文占用约 ${pct}%（估算 ${(estTokens || 0).toLocaleString()} / ${limit.toLocaleString()} tokens，${msgCount || 0} 条消息）\n点击可压缩早期对话`;
    }
  }

  function effortLabel(e) { return ({ default: "默认", off: "关思考", low: "低思考", medium: "中思考", high: "高思考" })[e] || e; }

  function applyState(st, nextSeq) {
    state.model = st.model; state.provider = st.provider;
    state.effort = st.effort || "default"; state.enableTools = !!st.enable_tools;
    state.permissionMode = st.permission_mode || "workspace";
    state.workspaceRoot = st.workspace_root || "";
    state.base_url = st.base_url || state.base_url || "";
    state.currentSessionId = st.session_id;
    state.sessions = st.sessions || [];
    state.modifiedFiles = st.modified_files || [];
    state.maxSteps = st.max_steps || 50;
    state.theme = st.theme || "light";
    state.session_title = st.session_title || "New chat";
    recentWorkspaces = st.recent_workspaces || [];
    if (nextSeq !== undefined && nextSeq !== null) state.seq = Math.max(state.seq, nextSeq);

    document.documentElement.setAttribute("data-theme", state.theme);
    $("modelLabel").textContent = shortModelName(st.model);
    $("effortLabel").textContent = effortLabel(state.effort);
    applyWebBadge(state.enableTools);
    applyPermissionBadge(state.permissionMode);
    const wsBase = state.workspaceRoot ? state.workspaceRoot.split(/[\\/]/).filter(Boolean).pop() : "工作区";
    $("wsLabel").textContent = wsBase || "工作区";
    $("wsLabel").parentElement.title = `工作区：${state.workspaceRoot}（点击切换）`;
    $("sessionTitleLabel").textContent = state.session_title;
    if (st.context_stats) { $("composerFootnote").textContent = `上下文约 ${st.context_stats.est_tokens.toLocaleString()} tokens（${st.context_stats.messages} 条消息）`; updateContextRing(st.context_stats.est_tokens, st.context_stats.messages); }
    $("connHint").textContent = `${st.model || ""} · ${st.base_url ? st.base_url.replace(/^https?:\/\//, "").slice(0, 20) : ""}`;
    $("diffCountBadge").textContent = String(state.modifiedFiles.filter(f => f.changed).length || 0);

    $("cfgProvider").value = st.provider || "openai";
    $("cfgBaseUrl").value = st.base_url || "";
    $("cfgModel").value = st.model || "";
    $("cfgEffort").value = state.effort;
    $("cfgMaskedKey").textContent = `当前 Key：${st.masked_key || "未设置"}`;
    $("cfgPermissionMode").value = state.permissionMode;
    $("cfgMaxSteps").value = st.max_steps || 50;
    $("cfgCommandTimeout").value = st.command_timeout || 120;
    $("cfgPwshPath").value = st.pwsh_path || "";
    if ($("cfgMaskedFcKey")) $("cfgMaskedFcKey").textContent = `当前 Firecrawl Key：${st.masked_firecrawl_key || "未设置"}`;

    applyGoalAndResumeState(st);
    renderSessionList();
    updateRunningUi({ running: st.running, current_step: st.current_step, max_steps: st.max_steps });
    refreshDiffPanel();
  }

  function applyWebBadge(on) {
    $("webSwitchNav").classList.toggle("on", on);
    $("btnWebToggle").classList.toggle("active", on);
    $("btnWebToggle").title = on ? "联网搜索已开启（点击关闭）" : "联网搜索已关闭（点击开启）";
  }

  function applyPermissionBadge(mode) {
    state.permissionMode = mode;
    $("permLabel").textContent = mode === "unrestricted" ? "无限制" : "权限";
    $("chipPermission").classList.toggle("danger-mode", mode === "unrestricted");
  }

  async function toggleWebTools() {
    const next = !state.enableTools;
    const res = await api("/api/config", "POST", { enable_tools: next, save_env: true });
    if (res.ok) { applyWebBadge(next); state.enableTools = next; toast(next ? "已开启联网搜索（模型可调用 Firecrawl）" : "已关闭联网搜索工具"); }
  }

  async function setPermissionMode(mode) {
    if (mode === "unrestricted" && !window.confirm("切换到「零沙箱无限制」模式后，Agent 可直接修改任意目录的文件、运行任意命令且不再弹审批。\n\n确认切换吗？")) return;
    const res = await api("/api/config", "POST", { permission_mode: mode, save_env: true });
    if (res.ok) { applyPermissionBadge(mode); closeAllMenus(); toast(mode === "unrestricted" ? "已进入零沙箱无限制模式" : "已切回工作区模式"); }
  }

  async function setEffort(e) {
    const res = await api("/api/config", "POST", { effort: e, save_env: true });
    if (res.ok) { state.effort = e; $("effortLabel").textContent = effortLabel(e); closeAllMenus(); }
  }

  async function switchModel(provider, baseUrl, model, presetName) {
    if (presetName) {
      const res = await api("/api/presets", "POST", { action: "apply", name: presetName });
      if (res.ok) {
        applyState(res.state);
        state.presets = res.presets || state.presets;
        closeAllMenus(); toast(`已切换到预设：${presetName}`);
      }
      return;
    }
    const body = { model, save_env: true };
    if (provider) body.provider = provider;
    if (baseUrl) body.base_url = baseUrl;
    const res = await api("/api/config", "POST", body);
    if (res.ok) { applyState(res.state); closeAllMenus(); toast(`模型已切换为 ${res.state.model}`); }
  }


  let todoCollapsed = false;
  let currentPlanCache = { todos: [], done: 0, total: 0, goal: { text: "", completed: false } };

  async function savePlanToBackend(partial) {
    const payload = {};
    if (partial.todos !== undefined) payload.todos = partial.todos;
    if (partial.goal !== undefined) payload.goal = partial.goal;
    const res = await api("/api/plan/update", "POST", payload);
    if (res.ok) {
      currentPlanCache = res.plan;
      renderTodoPanel(currentPlanCache);
    }
  }

  function renderTodoPanel(plan) {
    if (plan && plan.todos !== undefined) {
      currentPlanCache = { todos: plan.todos || [], done: plan.done || 0, total: plan.total !== undefined ? plan.total : (plan.todos || []).length, goal: plan.goal || currentPlanCache.goal };
    }
    const p = currentPlanCache;
    const panel = $("todoPanel");
    if (!p.todos || !p.todos.length) {
      panel.classList.add("hidden");
    } else {
      panel.classList.remove("hidden");
      panel.classList.toggle("collapsed", todoCollapsed);
      $("todoCountText").textContent = `${p.done || 0} out of ${p.total || p.todos.length} tasks completed`;
      $("btnToggleTodoPanel").textContent = todoCollapsed ? "⌄" : "⌃";
      const ol = $("todoList");
      const prevScroll = ol.scrollTop;
      ol.innerHTML = "";
      p.todos.forEach((t, i) => {
        const st = t.status || "pending";
        const li = document.createElement("li");
        li.className = st;
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.className = "todo-checkbox";
        cb.checked = st === "completed";
        cb.title = "勾选完成/取消完成";
        cb.addEventListener("change", async () => {
          const arr = currentPlanCache.todos.map(x => ({ ...x }));
          arr[i].status = cb.checked ? "completed" : "pending";
          await savePlanToBackend({ todos: arr });
        });
        const num = document.createElement("span");
        num.className = "todo-num"; num.textContent = `${i + 1}.`;
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "todo-text-input";
        inp.value = t.text || "";
        inp.spellcheck = false;
        inp.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); inp.blur(); }
          if (e.key === "Escape") { inp.value = currentPlanCache.todos[i].text; inp.blur(); }
        });
        inp.addEventListener("change", async () => {
          const val = inp.value.trim();
          if (val && val !== currentPlanCache.todos[i].text) {
            const arr = currentPlanCache.todos.map(x => ({ ...x }));
            arr[i].text = val;
            await savePlanToBackend({ todos: arr });
          } else inp.value = currentPlanCache.todos[i].text;
        });
        const del = document.createElement("button");
        del.className = "todo-del-btn"; del.textContent = "×"; del.title = "删除此待办";
        del.addEventListener("click", async () => {
          const arr = currentPlanCache.todos.filter((_, idx) => idx !== i);
          await savePlanToBackend({ todos: arr });
        });
        li.append(cb, num, inp, del);
        ol.appendChild(li);
      });
      const addLi = document.createElement("li");
      addLi.className = "todo-add-row";
      addLi.innerHTML = `<span class="todo-status-dot">＋</span><input type="text" class="todo-new-input" id="todoNewInput" placeholder="添加待办事项…（回车添加）" spellcheck="false">`;
      addLi.querySelector("input").addEventListener("keydown", async (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          const val = e.target.value.trim();
          if (val) {
            const arr = (currentPlanCache.todos || []).map(x => ({ ...x }));
            arr.push({ text: val, status: "pending" });
            todoCollapsed = false;
            await savePlanToBackend({ todos: arr });
            setTimeout(() => { const ni = document.getElementById("todoNewInput"); if (ni) ni.focus(); }, 50);
          }
        }
      });
      ol.appendChild(addLi);
      ol.scrollTop = prevScroll;
    }

    const goalB = $("goalBanner");
    const g = p.goal || {};
    if (g.text || state.goalMode) {
      goalB.classList.remove("hidden");
      if (!goalB.querySelector("#goalInlineInput") || document.activeElement !== goalB.querySelector("#goalInlineInput")) {
        goalB.innerHTML = `<span class="goal-tag">goal</span><input type="text" class="goal-inline-input" id="goalInlineInput" value="${esc(g.text || "")}" placeholder="点击输入目标…" spellcheck="false"><span class="goal-state-badge">${g.completed ? "已完成" : ""}</span>`;
        const ginp = goalB.querySelector("#goalInlineInput");
        ginp.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); ginp.blur(); }
        });
        ginp.addEventListener("change", async () => {
          const v = ginp.value.trim();
          await savePlanToBackend({ goal: { text: v, completed: false } });
        });
      }
    } else {
      goalB.classList.add("hidden");
    }
  }

  function applyGoalAndResumeState(st) {
    state.goalMode = !!st.goal_mode;
    $("btnGoalMode").classList.toggle("active", state.goalMode);
    $("btnGoalMode").title = state.goalMode ? "目标模式已开启（自动续跑，最多16轮；点击关闭）" : "目标模式：开启后自动注入 goal 并在未完成时自动续跑（最多16轮）";
    const cr = !!st.can_resume && !state.running;
    $("btnResumeTask").classList.toggle("hidden", !cr);
    if (st.plan) { state.goalCache = st.plan.goal; renderTodoPanel(st.plan); }
  }

  function addContinuationLine(text) {
    setChatMode(true);
    finalizeProse();
    const a = ensureAssistantBlock();
    const el = document.createElement("div");
    el.className = "continuation-line";
    el.textContent = text || "已继续目标";
    // Move copy button below continuation line
    if (a.copyRow && document.body.contains(a.copyRow)) a.copyRow.remove();
    a.body.appendChild(el);
    if (a.copyRow && document.body.contains(a.body)) a.body.appendChild(a.copyRow);
    scrollToBottom(true);
  }

  function closeAllMenus() { document.querySelectorAll(".dropdown-menu").forEach(m => m.classList.add("hidden")); }

  function toggleMenu(id, builder) {
    const menu = $(id);
    const wasHidden = menu.classList.contains("hidden");
    closeAllMenus();
    if (wasHidden) {
      builder(menu);
      menu.classList.remove("hidden");
    }
  }

  function openWorkspaceMenu(menu) {
    const wsList = Array.from(new Set([state.workspaceRoot, ...recentWorkspaces].filter(Boolean)));
    let html = '<div class="menu-section-label">选择工作区（切换后开启新会话）</div>';
    wsList.forEach(w => { html += `<button class="menu-item" data-ws="${esc(w)}"><span>${esc(w)}</span></button>`; });
    html += '<div class="menu-divider"></div><button class="menu-item" data-custom-ws="1">输入自定义路径…</button>';
    menu.innerHTML = html;
    const switchWs = async (wsVal) => {
      closeAllMenus();
      const res = await api("/api/config", "POST", { workspace_root: wsVal, save_env: true });
      if (res.ok) { applyState(res.state); $("messagesContainer").innerHTML = ""; resetStreamState(); setChatMode(false); toast("已切换工作区并开启新会话"); }
    };
    menu.querySelectorAll("[data-ws]").forEach(b => b.onclick = () => switchWs(b.dataset.ws));
    menu.querySelector("[data-custom-ws]").onclick = () => {
      closeAllMenus();
      const p = window.prompt("输入工作区文件夹的绝对路径：", state.workspaceRoot);
      if (p) switchWs(p);
    };
  }

  function openPermissionMenu(menu) {
    menu.innerHTML = `
      <button class="menu-item ${state.permissionMode === "workspace" ? "selected" : ""}" data-pm="workspace"><span>🛡 工作区模式</span><span class="sub">工作区内读写自动；越界文件与危险命令需审批</span></button>
      <button class="menu-item ${state.permissionMode === "unrestricted" ? "selected" : ""}" data-pm="unrestricted"><span>⚠ 零沙箱无限制</span><span class="sub">不限制目录、不弹审批，所有操作直接执行</span></button>`;
    menu.querySelectorAll("[data-pm]").forEach(b => b.onclick = () => setPermissionMode(b.dataset.pm));
  }

  function openEffortMenu(menu) {
    const opts = [["default", "默认（由模型决定）"], ["low", "低（low）"], ["medium", "中（medium）"], ["high", "高（high）"], ["off", "关闭思考（off）"]];
    menu.innerHTML = '<div class="menu-section-label">思考强度（不支持的接口自动回退）</div>' + opts.map(([k, label]) => `<button class="menu-item ${state.effort === k ? "selected" : ""}" data-ef="${k}"><span>${label}</span></button>`).join("");
    menu.querySelectorAll("[data-ef]").forEach(b => b.onclick = () => setEffort(b.dataset.ef));
  }

  let urlModelMap = JSON.parse(localStorage.getItem("url_model_map_v1") || "{}");
  function rememberModelForUrl(url, model) {
    if (!url || !model) return;
    const u = url.replace(/\/$/, "");
    const arr = urlModelMap[u] || [];
    if (!arr.includes(model)) arr.unshift(model);
    urlModelMap[u] = arr.slice(0, 30);
    localStorage.setItem("url_model_map_v1", JSON.stringify(urlModelMap));
  }

  async function openModelMenu(menu) {
    menu.innerHTML = '<div class="menu-section-label">加载模型列表…</div>';
    menu.style.maxHeight = 'min(360px, calc(100vh - 210px))';
    menu.classList.remove("hidden");
    const pr = await api("/api/presets");
    if (pr.ok) state.presets = pr.presets || [];
    const curUrl = state.base_url || (window._lastBaseUrl || "");
    // Fetch latest base_url from state if not tracked
    const stRes = await api("/api/state");
    const curBase = stRes.ok ? stRes.state.base_url : curUrl;
    const curProvider = stRes.ok ? stRes.state.provider : state.provider;

    // Remember current model under its URL
    rememberModelForUrl(curBase, state.model);
    // Also remember models from presets that share URLs
    state.presets.forEach(p => rememberModelForUrl(p.base_url, p.model));

    let html = "";

    // Group 1: Same Base URL models (multi-model per URL quick switch)
    const sameUrlModels = urlModelMap[(curBase || "").replace(/\/$/, "")] || [];
    if (curBase) {
      html += `<div class="menu-section-label" title="${esc(curBase)}">当前接口下的模型（${esc(curBase.replace(/^https?:\/\//, "").slice(0, 28))}）</div>`;
      const toShow = Array.from(new Set([state.model, ...sameUrlModels].filter(Boolean)));
      toShow.slice(0, 15).forEach(m => {
        html += `<button class="menu-item ${m === state.model ? "selected" : ""}" data-switch-url-model="${esc(m)}"><span>${esc(m)}</span><span class="sub">共用当前接口地址与 Key</span></button>`;
      });
      html += `<button class="menu-item" data-add-model-same-url="1">＋ 给当前接口添加另一个模型…</button>`;
    }

    // Group 2: Presets grouped by URL
    if (state.presets.length) {
      html += '<div class="menu-divider"></div><div class="menu-section-label">供应商预设（按接口地址分组）</div>';
      const byUrl = {};
      state.presets.forEach(p => {
        const u = (p.base_url || "").replace(/\/$/, "");
        (byUrl[u] = byUrl[u] || []).push(p);
      });
      Object.keys(byUrl).forEach(u => {
        html += `<div class="menu-section-label" style="padding-top:4px;color:var(--text-secondary)">🔗 ${esc(u.replace(/^https?:\/\//, "").slice(0, 34))}</div>`;
        byUrl[u].forEach(p => {
          html += `<button class="menu-item" data-preset="${esc(p.name)}"><span>✦ ${esc(p.name)}</span><span class="sub">${esc(p.model)} · ${esc(p.provider)}</span></button>`;
        });
      });
    }

    // Group 3: Fetched models from server
    if (fetchedModels.length) {
      html += '<div class="menu-divider"></div><div class="menu-section-label">从接口拉取的可用模型（点击直接在当前 URL 下切换）</div>';
      fetchedModels.slice(0, 40).forEach(m => {
        html += `<button class="menu-item ${m === state.model ? "selected" : ""}" data-switch-url-model="${esc(m)}"><span>${esc(m)}</span></button>`;
      });
    }

    html += `<div class="menu-divider"></div>
      <button class="menu-item" data-fetch-models="1">↻ 拉取当前接口的全部模型列表</button>
      <button class="menu-item" data-compact-item="1">⟲ 压缩上下文</button>
      <button class="menu-item" data-open-settings="1">⚙ 管理接口与供应商预设…</button>`;
    menu.innerHTML = html;

    // Switch model under current URL without touching Key/base_url
    const switchSameUrl = async (modelName) => {
      const r = await api("/api/config", "POST", { model: modelName, save_env: true });
      if (r.ok) { applyState(r.state); closeAllMenus(); toast(`已切换模型为 ${modelName}`); }
    };
    menu.querySelectorAll("[data-switch-url-model]").forEach(b => b.onclick = () => switchSameUrl(b.dataset.switchUrlModel));
    menu.querySelectorAll("[data-preset]").forEach(b => b.onclick = () => switchModel(null, null, null, b.dataset.preset));

    menu.querySelector("[data-add-model-same-url]").onclick = async () => {
      closeAllMenus();
      const m = window.prompt("给当前接口地址添加/切换到另一个模型名：", "");
      if (m && m.trim()) {
        rememberModelForUrl(curBase, m.trim());
        await switchSameUrl(m.trim());
      }
    };
    menu.querySelector("[data-fetch-models]").onclick = async () => {
      const btn = menu.querySelector("[data-fetch-models]");
      btn.textContent = "正在拉取模型列表…";
      const r = await api("/api/models", "POST", {});
      if (r.ok) {
        fetchedModels = r.models || [];
        fetchedModels.forEach(m => rememberModelForUrl(curBase, m));
        toast(`获取到 ${fetchedModels.length} 个可用模型，已归入当前接口列表`);
        openModelMenu(menu);
      } else {
        toast(r.error || "拉取失败，请检查 URL 和 Key", true);
        openModelMenu(menu);
      }
    };
    menu.querySelector("[data-compact-item]").onclick = () => { closeAllMenus(); compactContext(); };
    menu.querySelector("[data-open-settings]").onclick = () => { closeAllMenus(); openSettings("llm"); };
  }

  function renderSessionList() {
    const kw = ($("sessionSearch").value || "").trim().toLowerCase();
    const list = state.sessions.filter(s => !kw || (s.title || "").toLowerCase().includes(kw));
    $("sessionCountLabel").textContent = String(state.sessions.length || "");
    const groups = new Map();
    list.forEach(s => {
      const ws = s.workspace_root || state.workspaceRoot || "";
      if (!groups.has(ws)) groups.set(ws, []);
      groups.get(ws).push(s);
    });
    const container = $("sessionList");
    container.innerHTML = "";
    groups.forEach((items, ws) => {
      if (groups.size > 1) {
        const g = document.createElement("div"); g.className = "session-group-title";
        g.textContent = "📁 " + (ws.split(/[\\/]/).filter(Boolean).pop() || ws); g.title = ws;
        container.appendChild(g);
      }
      items.forEach(s => {
        const item = document.createElement("div");
        const isCur = s.session_id === state.currentSessionId && !state.readonlyView;
        item.className = "session-item" + (isCur ? " current" : "");
        const runningClass = (isCur && state.running) ? (state.pendingApprovalId ? "waiting" : "running") : "";
        item.innerHTML = `<span class="session-dot ${runningClass}" data-session-id="${esc(s.session_id)}"></span><span class="session-item-title">${esc(s.title || "New chat")}</span><button class="session-del-btn session-ren-btn" title="重命名">✎</button><button class="session-del-btn" title="删除会话">×</button>`;
        item.onclick = (e) => { if (!e.target.classList.contains("session-del-btn")) loadSession(s.session_id); };
        item.querySelector(".session-ren-btn").onclick = (e) => { e.stopPropagation(); renameSessionPrompt(s.session_id, s.title); };
        item.querySelector(".session-item-title").ondblclick = (e) => { e.stopPropagation(); renameSessionPrompt(s.session_id, s.title); };
        item.querySelector(".session-del-btn").onclick = async (e) => {
          e.stopPropagation();
          if (!window.confirm(`删除会话「${s.title || ""}」？`)) return;
          const res = await api("/api/session/delete", "POST", { session_id: s.session_id });
          if (res.ok) {
            if (s.session_id === state.currentSessionId) { $("messagesContainer").innerHTML = ""; resetStreamState(); setChatMode(false); }
            applyState(res.state); refreshSessionsList();
          }
        };
        container.appendChild(item);
      });
    });
  }


  async function renameSessionPrompt(sessionId, currentTitle) {
    const next = window.prompt("重命名会话（10~40字内均可）：", currentTitle || "");
    if (!next || !next.trim()) return;
    const res = await api("/api/session/rename", "POST", { session_id: sessionId, title: next.trim() });
    if (res.ok) {
      if (sessionId === state.currentSessionId) {
        $("sessionTitleLabel").textContent = res.title;
        state.session_title = res.title;
      }
      refreshSessionsList();
      toast("会话已重命名");
    }
  }

  async function refreshSessionsList() {
    const res = await api("/api/state");
    if (res.ok) {
      state.sessions = res.state.sessions || [];
      renderSessionList();
      $("diffCountBadge").textContent = String((res.state.modified_files || []).filter(f => f.changed).length || 0);
    }
  }

  function renderHistoryItems(items) {
    $("messagesContainer").innerHTML = "";
    resetStreamState();
    if (!items || !items.length) { setChatMode(false); return; }
    setChatMode(true);
    for (const it of items) {
      if (it.type === "user" || it.role === "user") {
        finalizeProse();
        curAssistant = null; activeTurnAssistant = null;
        appendUserBlock(it.text || "", it.files || []);
      } else if (it.type === "assistant") {
        const hasThinking = it.thinking && it.thinking.trim(), hasText = it.text && it.text.trim();
        if (!hasThinking && !hasText) continue;
        ensureAssistantBlock();
        if (hasThinking) {
          appendThinkingChunk(it.thinking, true);
          curThinkingTextEl.textContent = it.thinking;
          curThinkingBox.classList.add("done"); curThinkingBox.classList.remove("open");
          curThinkingBox.querySelector(".thinking-label").textContent = "思考";
          curThinkingBox = null; curThinkingTextEl = null; curThinkingContent = "";
        }
        if (hasText) { appendTextChunk(it.text, true); finalizeProse(); }
      } else if (it.type === "tool") {
        ensureAssistantBlock().body.appendChild(createToolCard({ id: it.id, name: it.name, args: it.args, summary: it.summary, status: it.status || "ok", ui: it.ui, resultPreview: "" }));
      } else if (it.type === "error") appendErrorBanner(it.message || "");
      else if (it.type === "compact") {
        const cc = document.createElement("div"); cc.className = "compact-card";
        cc.innerHTML = `<h4>⟲ 历史摘要（压缩了 ${it.removed_count || ""} 条早期消息）</h4><pre>${esc(it.summary || "")}</pre>`;
        $("messagesContainer").appendChild(cc);
      }
    }
    state.terminalItems = items.filter(x => x.type === "tool" && x.ui && x.ui.kind === "shell").map(x => x.ui);
    renderTerminalLog();
    setTimeout(() => { $("chatScroll").scrollTop = 0; }, 0);
  }

  async function loadSession(sessionId) {
    const res = await api("/api/session/load", "POST", { session_id: sessionId });
    if (!res.ok) return;
    state.readonlyView = !!res.readonly;
    applyState(res.state);
    state.currentSessionId = res.state.session_id;
    state.session_title = (res.meta && res.meta.title) || res.state.session_title || "会话";
    $("sessionTitleLabel").textContent = state.session_title;
    renderHistoryItems(res.ui_items || []);
    state.running = !res.readonly && !!res.state.running;
    if (res.state.running) updateRunningUi({ running: true, current_step: res.state.current_step, max_steps: res.state.max_steps });
    renderSessionList();
    const cur = await api("/api/state");
    if (cur.ok && cur.next_seq) state.seq = Math.max(state.seq, cur.next_seq);
  }

  async function newSession(wsRoot) {
    const res = await api("/api/session/new", "POST", wsRoot ? { workspace_root: wsRoot } : {});
    if (res.ok) {
      state.readonlyView = false;
      $("messagesContainer").innerHTML = "";
      resetStreamState(); state.terminalItems = []; renderTerminalLog();
      applyState(res.state); setChatMode(false); $("promptInput").focus();
    }
  }

  function openInspector(tab) {
    $("inspector").classList.remove("hidden");
    switchInspectorTab(tab || "diff");
  }
  function switchInspectorTab(tab) {
    document.querySelectorAll(".insp-tab").forEach(t => t.classList.toggle("active", t.dataset.tab === tab));
    ["diff", "file", "terminal"].forEach(k => $("pane-" + k).classList.toggle("hidden", k !== tab));
    if (tab === "diff") refreshDiffPanel();
    if (tab === "terminal") renderTerminalLog();
  }

  function updateDiffPanelFromModified() {
    api("/api/state").then(res => {
      if (res.ok) {
        state.modifiedFiles = res.state.modified_files || [];
        $("diffCountBadge").textContent = String(state.modifiedFiles.filter(f => f.changed).length || 0);
        if (!$("inspector").classList.contains("hidden") && !$("pane-diff").classList.contains("hidden")) refreshDiffPanel();
      }
    });
  }

  let selectedDiffPath = null;
  function refreshDiffPanel() {
    const files = state.modifiedFiles || [];
    $("diffCountBadge").textContent = String(files.filter(f => f.changed).length || 0);
    const listEl = $("diffFileList");
    if (!files.length) {
      listEl.innerHTML = "";
      selectedDiffPath = null;
      $("diffDetail").innerHTML = '<div class="empty-hint">本次会话还没有文件修改。<br>让 Agent 修改代码后，这里会显示累计 Diff 与一键恢复。</div>';
      return;
    }
    listEl.innerHTML = "";
    files.forEach(f => {
      const row = document.createElement("div"); row.className = "diff-file-item";
      const shortName = f.path.split(/[\\/]/).slice(-2).join("/");
      row.innerHTML = `<span>${esc(shortName)}</span><span><span style="color:var(--success)">+${f.added}</span> <span style="color:var(--danger)">-${f.removed}</span></span>`;
      row.title = f.path;
      row.onclick = () => {
        listEl.querySelectorAll(".diff-file-item").forEach(x => x.classList.remove("selected"));
        selectedDiffPath = f.path;
        row.classList.add("selected"); showCumulativeDiff(f.path);
      };
      listEl.appendChild(row);
    });
    const target = files.find(f => f.path === selectedDiffPath) || files[0];
    if (target && !$("inspector").classList.contains("hidden") && !$("pane-diff").classList.contains("hidden")) {
      selectedDiffPath = target.path;
      const matchRow = listEl.querySelector(`[data-path="${CSS.escape(target.path)}"]`);
      if (matchRow) matchRow.classList.add("selected");
      showCumulativeDiff(target.path);
    }
  }

  async function showCumulativeDiff(filePath) {
    const res = await api("/api/diff?path=" + encodeURIComponent(filePath));
    if (!res.ok) { toast(res.error || "读取 diff 失败", true); return; }
    const d = res.diff, detail = $("diffDetail");
    detail.innerHTML = "";
    const bar = document.createElement("div"); bar.className = "diff-detail-toolbar";
    bar.innerHTML = `<span class="mono-path">${esc(d.path)}</span>`;
    const btns = document.createElement("div"); btns.style.display = "flex"; btns.style.gap = "6px";
    const viewBtn = document.createElement("button"); viewBtn.className = "pill-btn"; viewBtn.textContent = "查看文件";
    viewBtn.onclick = () => openFileInInspector(d.path);
    btns.appendChild(viewBtn);
    if (d.tracked) {
      const restoreBtn = document.createElement("button"); restoreBtn.className = "pill-btn"; restoreBtn.style.color = "var(--danger)";
      restoreBtn.textContent = "恢复原版";
      restoreBtn.onclick = async () => {
        if (!window.confirm(`把 ${d.path} 恢复到本次会话开始前的内容？\n（恢复前的当前版本也会自动备份）`)) return;
        const rr = await api("/api/diff/restore", "POST", { path: d.path });
        if (rr.ok) {
          toast(rr.result.message); state.modifiedFiles = rr.modified_files || [];
          refreshDiffPanel(); showCumulativeDiff(filePath);
        }
      };
      btns.appendChild(restoreBtn);
    }
    bar.appendChild(btns); detail.appendChild(bar);
    detail.innerHTML += renderDiffHtml(d.diff_lines || []);
  }

  async function openFileInInspector(filePath) {
    openInspector("file");
    const res = await api("/api/file?path=" + encodeURIComponent(filePath));
    if (!res.ok) { toast(res.error || "无法打开文件", true); return; }
    $("viewerPath").textContent = res.path;
    const lines = (res.content || "").split("\n");
    $("fileCodeViewer").textContent = lines.map((l, i) => `${String(i + 1).padStart(4, " ")}  ${l}`).join("\n") + (res.truncated ? "\n...[文件过大已截断显示]" : "");
  }

  function renderShellEntry(ui) {
    const block = document.createElement("div"); block.className = "term-block";
    block.innerHTML = `<div class="term-cwd">${esc(ui.cwd || "")}</div><div class="term-cmd">❯ ${esc(ui.command || "")}</div><pre class="term-out">${esc(((ui.stdout || "") + (ui.stderr ? "\n" + ui.stderr : "")).trim() || "(无输出)")}</pre><div class="term-meta">Exit ${ui.exit_code} · ${ui.duration_ms || 0}ms ${ui.timed_out ? "· 已超时终止" : ""} ${ui.denied ? "· 被拒绝" : ""}</div>`;
    return block;
  }

  function renderTerminalLog() {
    const log = $("terminalLog"); log.innerHTML = "";
    state.terminalItems.forEach(ui => log.appendChild(renderShellEntry(ui)));
    log.scrollTop = log.scrollHeight;
  }

  function renderAttachmentTray() {
    const tray = $("attachmentTray"); tray.innerHTML = "";
    tray.classList.toggle("hidden", attachments.length === 0);
    attachments.forEach((att, idx) => {
      const pill = document.createElement("span"); pill.className = "attach-pill";
      if (att.kind === "image" && att.data_b64) pill.innerHTML = `<img src="data:${att.mime_type};base64,${att.data_b64}" alt=""><span>${esc(att.name)}</span>`;
      else pill.innerHTML = `<span>📄 ${esc(att.name)}</span>`;
      const rm = document.createElement("button"); rm.className = "rm"; rm.textContent = "×";
      rm.onclick = () => { attachments.splice(idx, 1); renderAttachmentTray(); };
      pill.appendChild(rm); tray.appendChild(pill);
    });
  }

  async function handleFilesSelected(fileList) {
    for (const file of Array.from(fileList)) {
      try {
        if (file.type.startsWith("image/")) {
          const b64 = await readFileBase64(file);
          attachments.push({ kind: "image", name: file.name, mime_type: file.type || "image/png", data_b64: b64 });
        } else {
          if (file.size > 1024 * 1024) { toast(`文件 ${file.name} 超过 1MB，未附加`); continue; }
          const text = await file.text();
          attachments.push({ kind: "file_text", name: file.name, content: text });
        }
      } catch (e) { toast(`读取附件失败：${file.name}`); }
    }
    renderAttachmentTray();
  }

  function readFileBase64(file) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result).split(",")[1] || "");
      r.onerror = reject; r.readAsDataURL(file);
    });
  }

  function autoResizeTextarea() {
    const ta = $("promptInput"); ta.style.height = "auto";
    ta.style.height = Math.min(220, Math.max(54, ta.scrollHeight)) + "px";
  }


  function handleSlashCommand(text) {
    const cmd = text.trim().toLowerCase();
    if (cmd === "/compact") { compactContext(); return true; }
    if (cmd === "/clear" || cmd === "/new") { newSession(); return true; }
    if (cmd === "/web") { toggleWebTools(); return true; }
    if (cmd === "/model") { openModelMenu($("menuModel")); return true; }
    if (cmd === "/help") {
      appendNotice("快捷命令：/compact 压缩上下文 · /new 新会话 · /web 切换联网 · /model 选模型 · /help 帮助");
      setChatMode(true);
      return true;
    }
    return false;
  }

  async function sendMessage() {
    if (state.running) { await api("/api/stop", "POST", {}); return; }
    if (state.readonlyView) { toast("当前是历史会话只读浏览，已为你新建会话发送"); await newSession(); }
    const text = $("promptInput").value.trim();
    if (!text && !attachments.length) return;
    if (text.startsWith("/") && !text.includes(" ") && !attachments.length && handleSlashCommand(text)) { $("promptInput").value = ""; autoResizeTextarea(); return; }
    const attPayload = attachments.slice();
    $("promptInput").value = ""; autoResizeTextarea();
    attachments = []; renderAttachmentTray();
    finalizeProse();
    const res = await api("/api/chat", "POST", { text, attachments: attPayload });
    if (res.ok) {
      state.running = true;
      updateRunningUi({ running: true, current_step: 0, max_steps: state.maxSteps });
    }
  }

  async function compactContext() {
    closeAllMenus();
    const res = await api("/api/compact", "POST", {});
    if (res.ok && res.message) toast(res.message);
  }

  function openSettings(tab) {
    $("settingsModal").classList.remove("hidden"); closeAllMenus();
    switchSettingsTab(tab || "llm"); loadPresetsIntoSettings();
  }

  function switchSettingsTab(tab) {
    document.querySelectorAll(".settings-tab").forEach(t => t.classList.toggle("active", t.dataset.stab === tab));
    document.querySelectorAll(".spane").forEach(p => p.classList.toggle("hidden", p.id !== "spane-" + tab));
    if (tab === "presets") loadPresetsIntoSettings();
  }

  async function loadPresetsIntoSettings() {
    const res = await api("/api/presets");
    if (!res.ok) return;
    state.presets = res.presets || [];
    const box = $("presetList");
    box.innerHTML = state.presets.length ? "" : '<div class="muted-text">还没有保存预设。填好模型与接口后，点上方按钮保存。</div>';
    state.presets.forEach(p => {
      const row = document.createElement("div"); row.className = "preset-item";
      row.innerHTML = `<div><div class="preset-item-info">${esc(p.name)}</div><div class="preset-item-sub">${esc(p.provider)} · ${esc(p.model)} · ${esc(p.base_url)}</div></div><div style="display:flex;gap:8px"><button class="pill-btn" data-act="apply">应用</button><button class="pill-btn" data-act="del" style="color:var(--danger)">删除</button></div>`;
      row.querySelector('[data-act="apply"]').onclick = async () => {
        const r = await api("/api/presets", "POST", { action: "apply", name: p.name });
        if (r.ok) { applyState(r.state); $("cfgApiKey").value = ""; toast(`已应用预设 ${p.name}`); }
      };
      row.querySelector('[data-act="del"]').onclick = async () => {
        const r = await api("/api/presets", "POST", { action: "delete", name: p.name });
        if (r.ok) { state.presets = r.presets || []; loadPresetsIntoSettings(); }
      };
      box.appendChild(row);
    });
  }


  const SLASH_COMMANDS = [
    { cmd: "/compact", label: "压缩上下文", desc: "将早期对话压缩为摘要，保留最近 4 条消息" },
    { cmd: "/goal", label: "切换目标模式", desc: "开启/关闭目标模式（自动注入 goal 并最多续跑 16 轮）" },
    { cmd: "/todo", label: "查看待办", desc: "展开/收起输入框上方的待办面板" },
    { cmd: "/new", label: "新建会话", desc: "清空当前窗口并开始新会话（/clear 同效）" },
    { cmd: "/web", label: "切换联网搜索", desc: "开启或关闭 Firecrawl 联网工具" },
    { cmd: "/model", label: "选择模型/供应商", desc: "打开模型与供应商预设菜单" },
    { cmd: "/effort", label: "选择思考强度", desc: "打开思考强度选择菜单" },
    { cmd: "/perm", label: "切换权限模式", desc: "在工作区模式与无限制模式间切换" },
    { cmd: "/help", label: "查看帮助", desc: "显示快捷键与命令说明" },
  ];
  let slashActiveIdx = 0, slashMatches = [];

  function updateSlashMenu() {
    const val = $("promptInput").value;
    const menu = $("menuSlash");
    if (!val.startsWith("/") || val.includes(" ") || val.includes("\n")) {
      menu.classList.add("hidden");
      slashMatches = [];
      return;
    }
    slashMatches = SLASH_COMMANDS.filter(c => c.cmd.startsWith(val.trim().toLowerCase()));
    if (!slashMatches.length) { menu.classList.add("hidden"); return; }
    slashActiveIdx = Math.min(slashActiveIdx, slashMatches.length - 1);
    menu.innerHTML = slashMatches.map((c, i) => `<button class="menu-item ${i === slashActiveIdx ? "selected" : ""}" data-cmd="${c.cmd}"><span>${esc(c.cmd)} <b style="font-weight:500;margin-left:6px">${esc(c.label)}</b></span><span class="sub">${esc(c.desc)}</span></button>`).join("");
    menu.classList.remove("hidden");
    menu.querySelectorAll("[data-cmd]").forEach(b => b.onclick = (e) => { e.preventDefault(); applySlashCommand(b.dataset.cmd); });
  }

  function applySlashCommand(cmd) {
    $("menuSlash").classList.add("hidden");
    $("promptInput").value = "";
    autoResizeTextarea();
    if (cmd === "/compact") compactContext();
    else if (cmd === "/goal") $("btnGoalMode").click();
    else if (cmd === "/todo") { if ($("todoPanel").classList.contains("hidden")) toast("当前还没有待办事项"); else $("btnToggleTodoPanel").click(); }
    else if (cmd === "/new") newSession();
    else if (cmd === "/web") toggleWebTools();
    else if (cmd === "/model") openModelMenu($("menuModel")).then(() => $("menuModel").classList.remove("hidden"));
    else if (cmd === "/effort") { toggleMenu("menuEffort", openEffortMenu); }
    else if (cmd === "/perm") {
      setPermissionMode(state.permissionMode === "workspace" ? "unrestricted" : "workspace");
    } else if (cmd === "/help") {
      setChatMode(true);
      appendNotice("可用命令：/compact 压缩上下文 · /new 新会话 · /web 开关联网 · /model 切换模型 · /effort 思考强度 · /perm 权限模式 · 快捷键：Ctrl+N 新会话、Ctrl+, 设置、1/2/3 审批");
    }
  }

  function bindEvents() {

  $("messagesContainer").addEventListener("click", (e) => {
    const copyBtn = e.target.closest(".copy-msg-btn");
    if (copyBtn) {
      let txt = copyBtn.dataset.copyText;
      if (txt === undefined || txt === null) {
        const holder = copyBtn.closest(".msg-assistant");
        txt = holder ? Array.from(holder.querySelectorAll(".prose")).map(p => p.innerText).join("\n\n") : "";
      }
      navigator.clipboard.writeText(txt).then(() => {
        const orig = copyBtn.textContent;
        copyBtn.textContent = "已复制 ✓";
        setTimeout(() => { copyBtn.textContent = orig; }, 1400);
      });
      return;
    }
    const h = e.target.closest(".thinking-header");
    if (h && h.parentElement && h.parentElement.classList.contains("thinking-box")) {
      h.parentElement.classList.toggle("open");
    }
  });
    $("promptInput").addEventListener("input", () => { autoResizeTextarea(); slashActiveIdx = 0; updateSlashMenu(); });
    $("promptInput").addEventListener("keydown", (e) => {
      if (!$("menuSlash").classList.contains("hidden") && slashMatches.length) {
        if (e.key === "ArrowDown") { e.preventDefault(); slashActiveIdx = (slashActiveIdx + 1) % slashMatches.length; updateSlashMenu(); return; }
        if (e.key === "ArrowUp") { e.preventDefault(); slashActiveIdx = (slashActiveIdx - 1 + slashMatches.length) % slashMatches.length; updateSlashMenu(); return; }
        if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey && !e.isComposing)) { e.preventDefault(); applySlashCommand(slashMatches[slashActiveIdx].cmd); return; }
        if (e.key === "Escape") { e.preventDefault(); $("menuSlash").classList.add("hidden"); return; }
      }
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
    });
    $("btnSend").onclick = sendMessage;
    document.querySelectorAll(".suggestion-chip").forEach(ch => {
      ch.onclick = () => { $("promptInput").value = ch.dataset.prompt || ""; autoResizeTextarea(); $("promptInput").focus(); };
    });

    const showSidebar = () => { $("sidebar").classList.remove("collapsed"); $("btnShowSidebar").classList.add("hidden"); $("btnShowSidebar2").classList.add("hidden"); };
    $("btnCollapseSidebar").onclick = () => { $("sidebar").classList.add("collapsed"); $("btnShowSidebar").classList.remove("hidden"); $("btnShowSidebar2").classList.remove("hidden"); };
    $("btnShowSidebar").onclick = showSidebar;
    $("btnShowSidebar2").onclick = showSidebar;
    $("navNewChat").onclick = () => newSession();
    $("navChats").onclick = () => $("sessionSearch").focus();
    $("navWebSearch").onclick = toggleWebTools;
    $("navCode").onclick = () => toast("当前已是 Code Agent 模式");
    $("sessionSearch").addEventListener("input", renderSessionList);
    $("sessionTitleLabel").ondblclick = () => renameSessionPrompt(state.currentSessionId, $("sessionTitleLabel").textContent);

    $("btnOpenSettings").onclick = () => openSettings("llm");
    $("btnCloseSettings").onclick = () => $("settingsModal").classList.add("hidden");
    $("settingsModal").onclick = (e) => { if (e.target === $("settingsModal")) $("settingsModal").classList.add("hidden"); };
    document.querySelectorAll(".settings-tab").forEach(t => t.onclick = () => switchSettingsTab(t.dataset.stab));

    $("btnToggleTheme").onclick = async () => {
      const next = state.theme === "dark" ? "light" : "dark";
      state.theme = next; document.documentElement.setAttribute("data-theme", next);
      await api("/api/config", "POST", { theme: next, save_env: true });
    };


    $("btnGoalMode").onclick = async () => {
      const next = !state.goalMode;
      if (next) {
        const curG = (state.goalCache && state.goalCache.text) || "";
        const g = window.prompt("开启目标模式：请输入本次的 goal 目标（留空则由 AI 用 goal 工具创建）：", curG);
        if (g === null) return;
        const payload = { goal_mode: true, save_env: false };
        if (g.trim()) payload.goal_text = g.trim();
        const r = await api("/api/config", "POST", payload);
        if (r.ok) { applyGoalAndResumeState(r.state); toast("目标模式已开启（目标完成后自动停止，最多 16 轮）"); }
      } else {
        const r = await api("/api/config", "POST", { goal_mode: false, save_env: false });
        if (r.ok) { applyGoalAndResumeState(r.state); toast("已关闭目标自动续跑模式"); }
      }
    };
    $("btnResumeTask").onclick = async () => {
      const r = await api("/api/resume", "POST", {});
      if (r.ok) {
        $("btnResumeTask").classList.add("hidden");
        state.running = true;
        updateRunningUi({ running: true, current_step: 0, max_steps: state.maxSteps });
      }
    };
    $("btnToggleTodoPanel").onclick = (e) => {
      e.stopPropagation();
      todoCollapsed = !todoCollapsed;
      $("todoPanel").classList.toggle("collapsed", todoCollapsed);
      $("btnToggleTodoPanel").textContent = todoCollapsed ? "⌄" : "⌃";
    };
    $("todoHeader").onclick = () => { $("btnToggleTodoPanel").click(); };
    $("btnWebToggle").onclick = toggleWebTools;
    if ($("ctxPill")) $("ctxPill").onclick = compactContext;
    $("btnAttach").onclick = () => $("filePicker").click();
    $("filePicker").addEventListener("change", (e) => { handleFilesSelected(e.target.files); e.target.value = ""; });

    $("promptInput").addEventListener("paste", (e) => {
      const items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      const imgFiles = [];
      for (const it of items) { if (it.type && it.type.startsWith("image/")) { const f = it.getAsFile(); if (f) imgFiles.push(f); } }
      if (imgFiles.length) { e.preventDefault(); handleFilesSelected(imgFiles); }
    });
    const card = $("composerCard");
    card.addEventListener("dragover", (e) => { e.preventDefault(); card.classList.add("drag-over"); });
    card.addEventListener("dragleave", () => card.classList.remove("drag-over"));
    card.addEventListener("drop", (e) => {
      e.preventDefault(); card.classList.remove("drag-over");
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) handleFilesSelected(e.dataTransfer.files);
    });

    $("chipWorkspace").onclick = (e) => { e.stopPropagation(); toggleMenu("menuWorkspace", openWorkspaceMenu); };
    $("chipPermission").onclick = (e) => { e.stopPropagation(); toggleMenu("menuPermission", openPermissionMenu); };
    $("chipModel").onclick = (e) => { e.stopPropagation(); toggleMenu("menuModel", openModelMenu); };
    $("chipEffort").onclick = (e) => { e.stopPropagation(); toggleMenu("menuEffort", openEffortMenu); };
    document.addEventListener("click", (e) => { if (!e.target.closest(".dropdown-wrap")) closeAllMenus(); });

    $("btnOpenDiffPanel").onclick = () => openInspector("diff");
    $("btnOpenTerminalPanel").onclick = () => openInspector("terminal");
    $("btnCloseInspector").onclick = () => $("inspector").classList.add("hidden");
    document.querySelectorAll(".insp-tab").forEach(t => t.onclick = () => switchInspectorTab(t.dataset.tab));
    $("terminalForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const cmd = $("terminalInput").value.trim(); if (!cmd) return;
      $("terminalInput").value = ""; openInspector("terminal");
      state.terminalItems.push({ command: cmd, cwd: state.workspaceRoot, stdout: "执行中…", duration_ms: 0, exit_code: "…" });
      renderTerminalLog();
      const res = await api("/api/shell/manual", "POST", { command: cmd });
      if (res.ok) state.terminalItems[state.terminalItems.length - 1] = res.result; else state.terminalItems.pop();
      renderTerminalLog();
    });

    $("btnToggleKeyVisibility").onclick = () => { const inp = $("cfgApiKey"); inp.type = inp.type === "password" ? "text" : "password"; };
    $("btnTestConnection").onclick = async () => {
      const box = $("testResultBox"); box.className = "test-result"; box.textContent = "正在测试连接…";
      const res = await api("/api/test_connection", "POST", {
        provider: $("cfgProvider").value, base_url: $("cfgBaseUrl").value, api_key: $("cfgApiKey").value, model: $("cfgModel").value, effort: $("cfgEffort").value,
      });
      box.classList.add(res.ok ? "ok" : "fail"); box.textContent = res.message || (res.ok ? "成功" : "失败");
    };
    $("btnSaveLlmConfig").onclick = async () => {
      const res = await api("/api/config", "POST", {
        provider: $("cfgProvider").value, base_url: $("cfgBaseUrl").value, api_key: $("cfgApiKey").value, firecrawl_api_key: ($("cfgFirecrawlKey") ? $("cfgFirecrawlKey").value : ""), model: $("cfgModel").value, effort: $("cfgEffort").value, save_env: true,
      });
      if (res.ok) { applyState(res.state); $("cfgApiKey").value = ""; if ($("cfgFirecrawlKey")) $("cfgFirecrawlKey").value = ""; toast("接口与模型配置已保存并应用"); }
    };
    $("btnSavePermConfig").onclick = async () => {
      const res = await api("/api/config", "POST", {
        permission_mode: $("cfgPermissionMode").value, max_steps: Number($("cfgMaxSteps").value || 50),
        command_timeout: Number($("cfgCommandTimeout").value || 120), pwsh_path: $("cfgPwshPath").value, save_env: true,
      });
      if (res.ok) { applyState(res.state); toast("权限与执行参数已保存"); }
    };
    $("btnSavePreset").onclick = async () => {
      const name = $("presetNameInput").value.trim();
      if (!name) { toast("请输入预设名称", true); return; }
      const res = await api("/api/presets", "POST", {
        action: "save", name, provider: $("cfgProvider").value, base_url: $("cfgBaseUrl").value,
        api_key: $("cfgApiKey").value || null, model: $("cfgModel").value, effort: $("cfgEffort").value,
      });
      if (res.ok) { $("presetNameInput").value = ""; loadPresetsIntoSettings(); toast(`已保存预设「${name}」`); }
    };

    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey && (e.key === "n" || e.key === "N")) { e.preventDefault(); newSession(); return; }
      if (e.ctrlKey && e.key === ",") { e.preventDefault(); openSettings("llm"); return; }
      if (e.key === "Escape") { closeAllMenus(); $("settingsModal").classList.add("hidden"); return; }
      if (state.pendingApprovalId && !e.target.matches("input, textarea")) {
        if (e.key === "1") { e.preventDefault(); submitApproval(state.pendingApprovalId, "allow_once"); }
        else if (e.key === "2") { e.preventDefault(); submitApproval(state.pendingApprovalId, "allow_session"); }
        else if (e.key === "3") { e.preventDefault(); submitApproval(state.pendingApprovalId, "deny"); }
      }
    });
  }

  async function init() {
    setChatMode(false); bindEvents(); updateContextRing(0, 0);
    const res = await api("/api/state");
    if (res.ok) {
      applyState(res.state, res.next_seq);
      if (res.state.running) {
        await loadSession(res.state.session_id);
      } else {
        // Resume last non-empty session on open instead of always creating a fresh session
        const history = (res.state.sessions || []).filter(s => (s.title && s.title !== "New chat") || true);
        // Find most recently updated session that has UI items
        const candidates = (res.state.sessions || []).slice().sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
        let loadedOne = false;
        for (const c of candidates) {
          const check = await api("/api/session/ui?id=" + encodeURIComponent(c.session_id));
          if (check.ok && check.ui_items && check.ui_items.length > 0) {
            if (c.session_id !== res.state.session_id) {
              await loadSession(c.session_id);
            } else {
              renderHistoryItems(check.ui_items);
            }
            loadedOne = true;
            break;
          }
        }
        // Do NOT delete the empty initial session if it exists; keep it harmless (just don't show fresh ones in list)
        setTimeout(() => { if (loadedOne) $("chatScroll").scrollTop = $("chatScroll").scrollHeight; }, 50);
      }
    }
    startPolling();
  }
  init();
})();
