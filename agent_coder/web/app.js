let csrf = "";
let currentExecutor = "agent";
let currentWrite = false;
let polling = false;
let loadVersion = 0;
let loadingSession = false;
let activeTask = null;
let pollTimer = null;
let currentSessionId = null;
const jpegPrefix = "data:image/jpeg;base64,";
const maxPhotoUrlLength = jpegPrefix.length + 4 * Math.ceil(1024 * 1024 / 3);
let promptImage = null;
let promptFile = null;
let fileSelection = 0;
let readingFile = false;
let imageSelection = 0;
let readingImage = false;
let totalCost = 0;
let totalTokens = 0;
let availableModels = [];
let codexSession = null;
let codexCatalog = null;
let codexSettingsBusy = false;
let codexSyncBusy = false;
let codexHistoryRevision = null;

const $ = (id) => document.getElementById(id);
const stream = () => $("stream");

// --- шаг 3: прогресс + стриминг ---
let currentAssistantBubble = null;
let taskPhase = "";
let taskStartedAt = 0;
let typingEl = null;
let typingTimer = null;
let searchMatches = [];
let searchIndex = -1;

function resetTaskUi() {
  currentAssistantBubble = null;
  taskPhase = "";
  taskStartedAt = 0;
  hideTyping();
}

function showTyping() {
  if (typingEl) return;
  typingEl = document.createElement("div");
  typingEl.className = "typing";
  typingEl.setAttribute("aria-live", "polite");
  stream().append(typingEl);
  updateTyping();
  typingTimer = setInterval(updateTyping, 1000);
}

function updateTyping() {
  if (!typingEl) return;
  const sec = Math.floor((Date.now() - taskStartedAt) / 1000);
  const parts = [taskPhase || "Работаю"];
  if (sec) parts.push(`${sec} с`);
  typingEl.textContent = parts.join(" · ") + "…";
}

function hideTyping() {
  if (typingTimer) { clearInterval(typingTimer); typingTimer = null; }
  if (typingEl) { typingEl.remove(); typingEl = null; }
}

function breakAssistantStream() {
  const body = currentAssistantBubble?.querySelector(".message-body");
  if (body) highlightCode(body);
  currentAssistantBubble = null;
}

function appendAssistantChunk(text) {
  if (
    currentAssistantBubble &&
    currentAssistantBubble.isConnected &&
    (typingEl?.previousElementSibling ?? stream().lastElementChild) === currentAssistantBubble
  ) {
    const body = currentAssistantBubble.querySelector(".message-body");
    if (body) setMessageBody(body, "assistant", (rawText.get(body) ?? body.textContent) + text, false);
  } else {
    currentAssistantBubble = makeAssistantBubble(text);
    appendToStream(currentAssistantBubble);
  }
  const s = stream();
  if (s.scrollHeight - s.scrollTop - s.clientHeight < 200) s.scrollTop = s.scrollHeight;
}

function makeAssistantBubble(text) {
  const box = document.createElement("article");
  box.className = "message assistant";
  const label = document.createElement("span"); label.className = "role"; label.textContent = "agent-coder";
  const body = document.createElement("div"); body.className = "message-body"; setMessageBody(body, "assistant", text, false);
  const actions = document.createElement("div"); actions.className = "message-actions";
  const copy = document.createElement("button");
  copy.className = "message-copy"; copy.type = "button"; copy.textContent = "⧉";
  copy.title = "Копировать"; copy.setAttribute("aria-label", "Копировать сообщение");
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(rawText.get(body) ?? body.textContent);
      copy.textContent = "✓";
      setTimeout(() => { copy.textContent = "⧉"; }, 1500);
    } catch { copy.textContent = "✗"; }
  };
  actions.append(copy);
  box.append(label, body, actions);
  return box;
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body) headers.set("Content-Type", "application/json");
  if (options.method && options.method !== "GET") headers.set("X-CSRF-Token", csrf);
  const response = await fetch(`/api${path}`, { ...options, headers, credentials: "same-origin" });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

// --- Markdown для ответов (порт из chat_bot, только DOM, без innerHTML) ---
const rawText = new WeakMap();
const INLINE_MARKDOWN =
  /`([^`\n]+)`|\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)|\*\*(?!\s)(.+?)(?<!\s)\*\*|(?<![*\w])\*(?!\s|\*)([^*\n]+?)(?<!\s)\*(?![*\w])/g;
const MD_HEADING = /^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$/;
const MD_BULLET = /^\s{0,3}[-*+]\s+(.*)$/;
const MD_ORDERED = /^\s{0,3}(\d{1,9})[.)]\s+(.*)$/;
const MD_QUOTE = /^\s{0,3}>\s?(.*)$/;
const MD_TABLE_SEPARATOR = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function appendInlineMarkdown(container, text) {
  let lastIndex = 0;
  for (const match of text.matchAll(INLINE_MARKDOWN)) {
    if (match.index > lastIndex) container.append(document.createTextNode(text.slice(lastIndex, match.index)));
    if (match[1] !== undefined) {
      const code = document.createElement("code"); code.textContent = match[1]; container.append(code);
    } else if (match[2] !== undefined) {
      const link = document.createElement("a");
      link.href = match[3]; link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = match[2];
      container.append(link);
    } else if (match[4] !== undefined) {
      const strong = document.createElement("strong"); appendInlineMarkdown(strong, match[4]); container.append(strong);
    } else if (match[5] !== undefined) {
      const em = document.createElement("em"); appendInlineMarkdown(em, match[5]); container.append(em);
    }
    lastIndex = match.index + match[0].length;
  }
  if (lastIndex < text.length) container.append(document.createTextNode(text.slice(lastIndex)));
}

function splitTableRow(line) {
  let row = line.trim();
  if (row.startsWith("|")) row = row.slice(1);
  if (row.endsWith("|")) row = row.slice(0, -1);
  return row.split("|").map((cell) => cell.trim());
}

function tableAlignment(cell) {
  const starts = cell.startsWith(":"), ends = cell.endsWith(":");
  if (starts && ends) return "center";
  if (ends) return "right";
  return starts ? "left" : "";
}

function renderMarkdownTable(container, header, alignments, rows) {
  const wrap = document.createElement("div"); wrap.className = "md-table-wrap";
  const table = document.createElement("table"); table.className = "md-table";
  const headRow = table.createTHead().insertRow();
  header.forEach((text, index) => {
    const th = document.createElement("th"); th.scope = "col";
    if (alignments[index]) th.style.textAlign = alignments[index];
    appendInlineMarkdown(th, text); headRow.append(th);
  });
  const body = table.createTBody();
  for (const cells of rows) {
    const tr = body.insertRow();
    header.forEach((_, index) => {
      const td = tr.insertCell();
      if (alignments[index]) td.style.textAlign = alignments[index];
      appendInlineMarkdown(td, cells[index] ?? "");
    });
  }
  wrap.append(table); container.append(wrap);
}

function renderMarkdownText(container, text) {
  const lines = text.split("\n");
  let paragraph = null, list = null, quote = null;
  const closeBlocks = () => { paragraph = null; list = null; quote = null; };
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    const nextLine = lines[index + 1];
    if (line.includes("|") && nextLine !== undefined && nextLine.includes("|") && MD_TABLE_SEPARATOR.test(nextLine)) {
      closeBlocks();
      const header = splitTableRow(line);
      const alignments = splitTableRow(nextLine).map(tableAlignment);
      const rows = [];
      index += 2;
      while (index < lines.length && lines[index].trim() !== "" && lines[index].includes("|")) {
        rows.push(splitTableRow(lines[index])); index += 1;
      }
      index -= 1;
      renderMarkdownTable(container, header, alignments, rows);
      continue;
    }
    const heading = line.match(MD_HEADING);
    const bullet = line.match(MD_BULLET);
    const ordered = line.match(MD_ORDERED);
    const quoteLine = line.match(MD_QUOTE);
    if (heading) {
      closeBlocks();
      const title = document.createElement("div"); title.className = "md-heading";
      appendInlineMarkdown(title, heading[1]); container.append(title);
    } else if (bullet || ordered) {
      paragraph = null; quote = null;
      const tag = bullet ? "UL" : "OL";
      if (!list || list.tagName !== tag) {
        list = document.createElement(tag.toLowerCase()); list.className = "md-list";
        if (ordered) list.start = Number(ordered[1]);
        container.append(list);
      }
      const item = document.createElement("li");
      appendInlineMarkdown(item, bullet ? bullet[1] : ordered[2]); list.append(item);
    } else if (quoteLine) {
      paragraph = null; list = null;
      if (!quote) { quote = document.createElement("blockquote"); quote.className = "md-quote"; container.append(quote); }
      else quote.append(document.createElement("br"));
      appendInlineMarkdown(quote, quoteLine[1]);
    } else if (line.trim() === "") {
      closeBlocks();
    } else {
      list = null; quote = null;
      if (!paragraph) { paragraph = document.createElement("p"); paragraph.className = "md-p"; container.append(paragraph); }
      else paragraph.append(document.createElement("br"));
      appendInlineMarkdown(paragraph, line);
    }
  }
}

async function copyWithFeedback(button, text, idle, done = "✓", fail = "✗") {
  try { await navigator.clipboard.writeText(text); button.textContent = done; }
  catch { button.textContent = fail; }
  setTimeout(() => { button.textContent = idle; }, 1500);
}

const prismAliases = new Map([
  ["py", "python"], ["sh", "bash"], ["shell", "bash"], ["js", "javascript"],
  ["yml", "yaml"], ["webmanifest", "json"], ["html", "markup"],
  ["xml", "markup"], ["svg", "markup"], ["patch", "diff"],
]);

function highlightCode(container) {
  const prism = window.Prism;
  if (!prism) return;
  for (const code of container.querySelectorAll("code[data-language]")) {
    const language = code.dataset.language;
    if (!Object.hasOwn(prism.languages, language) ||
        typeof prism.languages[language] !== "object" || code.textContent.length > 20000) continue;
    code.classList.add(`language-${language}`);
    prism.highlightElement(code);
  }
}

function renderAssistantText(container, text) {
  const codeFence = /```([^\n`]*)\r?\n([\s\S]*?)```/g;
  let lastIndex = 0;
  let match;
  while ((match = codeFence.exec(text)) !== null) {
    if (match.index > lastIndex) renderMarkdownText(container, text.slice(lastIndex, match.index));
    const panel = document.createElement("section"); panel.className = "code-panel";
    const toolbar = document.createElement("div"); toolbar.className = "code-toolbar";
    const language = document.createElement("span"); language.textContent = match[1].trim() || "код";
    const codeText = match[2];
    const copy = document.createElement("button");
    copy.type = "button"; copy.className = "copy-code"; copy.textContent = "Копировать";
    copy.addEventListener("click", () => copyWithFeedback(copy, codeText, "Копировать", "Скопировано", "Ошибка"));
    const pre = document.createElement("pre");
    const code = document.createElement("code"); code.textContent = codeText;
    const languageId = match[1].trim().toLowerCase().split(/\s+/, 1)[0];
    if (/^[a-z][a-z0-9-]*$/.test(languageId)) {
      code.dataset.language = prismAliases.get(languageId) || languageId;
    }
    pre.append(code); toolbar.append(language, copy); panel.append(toolbar, pre); container.append(panel);
    lastIndex = codeFence.lastIndex;
  }
  if (lastIndex < text.length) renderMarkdownText(container, text.slice(lastIndex));
}

function setMessageBody(body, role, text, highlight = true) {
  rawText.set(body, text);
  if (role === "assistant") {
    body.replaceChildren();
    renderAssistantText(body, text);
    if (highlight) highlightCode(body);
  }
  else body.textContent = text;
}

function showError(message) { $("login-error").textContent = message; }

function appendToStream(el) {
  const s = stream();
  const nearBottom = s.scrollHeight - s.scrollTop - s.clientHeight < 120;
  s.insertBefore(el, typingEl?.parentElement === s ? typingEl : null);
  if (nearBottom) {
    s.scrollTop = s.scrollHeight;
  }
}

function addMessage(role, text, requestId = null) {
  if (!text || !String(text).trim()) return;
  const box = document.createElement("article");
  box.className = `message ${role}`;
  if (typeof requestId === "string" && requestId) {
    box.dataset.requestId = requestId;
    box.dataset.messageRole = role;
  }
  const label = document.createElement("span"); label.className = "role"; label.textContent = role === "user" ? "Вы" : "agent-coder";
  const body = document.createElement("div"); body.className = "message-body"; setMessageBody(body, role, text);

  const actions = document.createElement("div"); actions.className = "message-actions";
  const copy = document.createElement("button"); 
  copy.className = "message-copy"; copy.type = "button"; copy.textContent = "⧉"; copy.title = "Копировать";
  copy.setAttribute("aria-label", "Копировать сообщение");
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = "✓"; copy.title = "Скопировано";
      copy.setAttribute("aria-label", "Сообщение скопировано");
      setTimeout(() => { copy.textContent = "⧉"; copy.title = "Копировать"; copy.setAttribute("aria-label", "Копировать сообщение"); }, 1500);
    } catch {
      copy.textContent = "✗"; copy.title = "Не удалось скопировать";
    }
  };
  actions.append(copy);
  box.append(label, body, actions);
  appendToStream(box);
  return box;
}

function addEvent(type, text) {
  const item = document.createElement("div"); item.className = "event";
  const kind = document.createElement("span"); kind.className = "kind"; kind.textContent = type;
  const body = document.createElement("div"); body.textContent = text;
  item.append(kind, body);
  appendToStream(item);
}

function updateStats(usage) {
  const inp = Number(usage.input_tokens) || 0;
  const cache = Number(usage.cache_read_tokens) || 0;
  const out = Number(usage.output_tokens) || 0;
  const cost = Number(usage.cost) || 0;
  const context = Number(usage.context_tokens) || inp;
  totalTokens += inp + out;
  totalCost += cost;
  const incStat = (id, val) => {
    const el = $(id);
    if (!el) return;
    const cur = Number(el.textContent.replace(/[^0-9.]/g, "")) || 0;
    el.textContent = (cur + val).toLocaleString();
  };
  incStat("stat-in", inp);
  incStat("stat-cache", cache);
  incStat("stat-out", out);
  const costEl = $("stat-cost");
  if (costEl) {
    const cur = Number(costEl.textContent.replace(/[^0-9.]/g, "")) || 0;
    costEl.textContent = `${(cur + cost).toFixed(2)} ₽`;
  }
  const ctxEl = $("stat-ctx");
  if (ctxEl) {
    const limit = Number(usage.context_limit) || 0;
    ctxEl.textContent = `${context.toLocaleString()} / ${limit.toLocaleString()}`;
  }
}

// --- поиск по чату ---
function openSearch() {
  $("chat-search").classList.remove("hidden");
  document.querySelector(".topbar").classList.add("search-open");
  const input = $("chat-search-input");
  input.focus();
  input.select();
}
function closeSearch() {
  $("chat-search").classList.add("hidden");
  document.querySelector(".topbar").classList.remove("search-open");
  clearSearchHighlights();
  searchMatches = [];
  searchIndex = -1;
  updateSearchCounter();
}
function clearSearchHighlights() {
  stream().querySelectorAll("mark.chat-search-hit").forEach((m) => {
    const parent = m.parentNode;
    parent.replaceChild(document.createTextNode(m.textContent || ""), m);
    parent.normalize();
  });
}
function applyChatSearch() {
  clearSearchHighlights();
  searchMatches = [];
  const q = $("chat-search-input").value.trim();
  if (!q) { searchIndex = -1; updateSearchCounter(); return; }
  const needle = q.toLowerCase();
  const walker = document.createTreeWalker(
    stream(),
    NodeFilter.SHOW_TEXT,
    { acceptNode: (n) => {
      if (!n.nodeValue || !n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
      const p = n.parentElement;
      if (!p) return NodeFilter.FILTER_REJECT;
      if (p.closest(".role, .message-actions, .kind, .scroll-to-bottom, .typing, .chat-search")) {
        return NodeFilter.FILTER_REJECT;
      }
      return NodeFilter.FILTER_ACCEPT;
    } }
  );
  const nodes = [];
  let node;
  while ((node = walker.nextNode())) nodes.push(node);
  for (const textNode of nodes) {
    const text = textNode.nodeValue;
    const lower = text.toLowerCase();
    let idx = 0;
    let lastEnd = 0;
    const frag = document.createDocumentFragment();
    let found = false;
    while ((idx = lower.indexOf(needle, lastEnd)) !== -1) {
      frag.append(document.createTextNode(text.slice(lastEnd, idx)));
      const mark = document.createElement("mark");
      mark.className = "chat-search-hit";
      mark.textContent = text.slice(idx, idx + q.length);
      frag.append(mark);
      searchMatches.push(mark);
      lastEnd = idx + q.length;
      found = true;
    }
    if (found) {
      frag.append(document.createTextNode(text.slice(lastEnd)));
      textNode.parentNode.replaceChild(frag, textNode);
    }
  }
  if (searchMatches.length) {
    searchIndex = 0;
    highlightCurrentMatch();
  } else {
    searchIndex = -1;
    updateSearchCounter();
  }
}
function highlightCurrentMatch() {
  searchMatches.forEach((m, i) => m.classList.toggle("current", i === searchIndex));
  if (searchIndex >= 0 && searchMatches[searchIndex]) {
    const behavior = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
    searchMatches[searchIndex].scrollIntoView({ block: "center", behavior });
  }
  updateSearchCounter();
}
function moveChatSearch(delta) {
  if (!searchMatches.length) return;
  searchIndex = (searchIndex + delta + searchMatches.length) % searchMatches.length;
  highlightCurrentMatch();
}
function updateSearchCounter() {
  const el = $("chat-search-count");
  if (!el) return;
  if (!searchMatches.length) {
    el.textContent = $("chat-search-input").value.trim() ? "0/0" : "";
    return;
  }
  el.textContent = `${searchIndex + 1}/${searchMatches.length}`;
}

function showTelegramLogin() {
  const container = $("telegram-login"); container.replaceChildren();
  const script = document.createElement("script");
  script.src = "https://telegram.org/js/telegram-widget.js?22";
  script.async = true;
  script.dataset.telegramLogin = document.body.dataset.telegramBot || "";
  script.dataset.size = "large";
  script.dataset.userpic = "false";
  script.dataset.requestAccess = "write";
  script.setAttribute("data-onauth", "onTelegramAuth(user)");
  container.append(script);
  if (!script.dataset.telegramLogin) showError("Не настроено имя Telegram-бота для входа.");
}

async function onTelegramAuth(user) {
  try {
    const data = await api("/auth/telegram", { method: "POST", body: JSON.stringify(user) });
    csrf = data.csrf;
    await enterApp();
  } catch (error) { showError(error.message); }
}
window.onTelegramAuth = onTelegramAuth;

$("key-login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = $("access-key");
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  showError("");
  try {
    const data = await api("/auth/key", {
      method: "POST",
      body: JSON.stringify({key: field.value}),
    });
    csrf = data.csrf;
    field.value = "";
    await enterApp();
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = false;
  }
});

async function loadModels() {
  try {
    const models = await api("/models", { cache: "no-store" });
    if (Array.isArray(models)) availableModels = models;
  } catch (e) { console.warn("models load failed", e); }
}

function renderModelOptions(selected) {
  const select = $("model-select");
  const models = availableModels.filter(model => (model.executor || "agent") === currentExecutor);
  const options = models.map(model => new Option(model.name || model.id, model.id));
  if (currentExecutor === "agent") options.unshift(new Option("Авто", ""));
  select.replaceChildren(...options);
  if (options.some(option => option.value === selected)) select.value = selected;
}

function updateReasoningOptions(modelId, selected = "") {
  const sel = $("reasoning-select");
  if (!sel) return;
  const model = availableModels.find((item) => item.id === modelId);
  const levels = model?.reasoning_levels || [];
  if (!levels.length) {
    sel.replaceChildren(new Option("Недоступно для модели", ""));
    sel.disabled = true;
    return;
  }
  sel.disabled = false;
  const labels = {
    none: "Без рассуждений",
    low: "Низкие",
    medium: "Средние",
    high: "Высокие",
    xhigh: "Очень высокие",
    max: "Максимальные",
    minimal: "Минимальные",
  };
  sel.replaceChildren(
    new Option(`Профиль: ${labels[model.reasoning_default] || model.reasoning_default}`, ""),
    ...levels.map((level) => new Option(labels[level] || level, level)),
  );
  sel.value = levels.includes(selected) ? selected : "";
}

function updateModelSettings(modelId, session = {}) {
  updateReasoningOptions(modelId, session.reasoning_override);
  const model = availableModels.find((item) => item.id === modelId);
  for (const [id, levels, fallback, selected, label] of [
    ["verbosity-select", model?.verbosity_levels, model?.verbosity_default, session.verbosity_override, "Подробность"],
    ["tier-select", model?.service_tiers, model?.service_tier_default, session.service_tier_override, "Тариф"],
  ]) {
    const sel = $(id);
    sel.replaceChildren(
      new Option(`Профиль: ${fallback || "не задано"}`, ""),
      ...(levels || []).map((value) => new Option(value, value)),
    );
    sel.disabled = !levels?.length;
    sel.value = levels?.includes(selected) ? selected : "";
  }
}

function updateWebSearchButton(enabled) {
  const btn = $("web-search-toggle");
  if (!btn) return;
  btn.setAttribute("aria-pressed", String(Boolean(enabled)));
  btn.classList.toggle("active", Boolean(enabled));
  btn.textContent = enabled ? "Вкл" : "Выкл";
  btn.title = enabled ? "Поиск в интернете включён" : "Поиск в интернете выключен";
  renderSettingPills();
}

function toggleWebSearch() {
  const btn = $("web-search-toggle");
  const active = btn.getAttribute("aria-pressed") === "true";
  const next = !active;
  btn.setAttribute("aria-pressed", String(next));
  updateWebSearchButton(next);
}

async function enterApp() {
  $("login").classList.add("hidden");
  $("workspace").classList.remove("hidden");
  $("logout").classList.remove("hidden");
  const [me, projects, sessions, options] = await Promise.all([
    api("/me"), api("/projects"), api("/sessions"), api("/project-options"), loadModels(),
  ]);
  csrf = me.csrf;
  $("project-options").replaceChildren();
  const labels = {kind: "Тип", purpose: "Назначение", stage: "Стадия", database: "База", deploy: "Развёртывание", python: "Python"};
  for (const [key, choices] of Object.entries(options)) {
    const label = document.createElement("label");
    const select = document.createElement("select");
    select.name = key;
    for (const choice of choices) select.add(new Option(choice, choice));
    label.append(labels[key], select);
    $("project-options").append(label);
  }
  $("project").replaceChildren(...projects.map((project) => new Option(project.name, project.path)));
  renderSessions(sessions);
  if (sessions.length) {
    const selected = sessions.find(item => item.active_task_id) || sessions[0];
    await loadSession(selected.id);
  }
}

let lastSessions = [];
function renderSessions(sessions) {
  lastSessions = sessions;
  const list = $("session-list");
  list.replaceChildren();
  const project = $("project").value;
  const visible = project
    ? sessions.filter((item) => !item.workspace || item.workspace === project)
    : sessions;
  if (!visible.length) {
    const empty = document.createElement("p");
    empty.className = "session-empty";
    empty.textContent = "В этом проекте сессий пока нет.";
    list.append(empty);
  }
  for (const session of visible) {
    const row = document.createElement("div");
    row.className = `session-row${session.id === currentSessionId ? " active" : ""}`;
    row.dataset.sessionId = session.id;

    const button = document.createElement("button");
    button.className = "session-item";
    button.type = "button";
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", String(session.id === currentSessionId));
    button.textContent = session.title || session.preview || "Новая сессия";

    const detail = document.createElement("span");
    detail.textContent = session.executor === "codex"
      ? `${session.project} · Codex · ${session.write ? "RW" : "RO"} · ${session.model || "CLI"}`
      : `${session.project || "проект"} · ${session.model}`;
    button.append(detail);

    const more = document.createElement("button");
    more.className = "session-more";
    more.type = "button";
    more.textContent = "⋯";
    more.title = "Действия с сессией";
    more.setAttribute("aria-label", `Действия: ${session.title || session.preview || "сессия"}`);
    more.setAttribute("aria-expanded", "false");

    const menu = document.createElement("div");
    menu.className = "session-menu hidden";
    menu.setAttribute("role", "menu");
    for (const [action, label] of [
      ["fork", "Продолжить в новой сессии"],
      ["rename", "Переименовать"],
      ["download", "Скачать Markdown"],
      ["delete", "Удалить"],
    ]) {
      if (session.executor === "codex" && action !== "download") continue;
      const item = document.createElement("button");
      item.className = `session-menu-action${action === "delete" ? " danger" : ""}`;
      item.type = "button";
      item.dataset.action = action;
      item.setAttribute("role", "menuitem");
      item.textContent = label;
      menu.append(item);
    }

    row.append(button, more, menu);
    list.append(row);
  }
}

async function handleSessionAction(action, sessionId, row) {
  if (action === "fork") {
    if (activeTask || $("send").disabled) {
      throw new Error("Дождись завершения текущего запуска.");
    }
    const created = await api(`/sessions/${encodeURIComponent(sessionId)}/fork`, {
      method: "POST",
    });
    await loadSession(created.id);
    await refreshSessions();
    closeSidebarMobile();
    return;
  }

  const title = row.querySelector(".session-item").firstChild.textContent.trim();

  if (action === "rename") {
    const name = window.prompt("Новое имя сессии:", title);
    if (name === null || !name.trim()) return;
    await api(`/sessions/${encodeURIComponent(sessionId)}/rename`, {
      method: "POST",
      body: JSON.stringify({ name: name.trim() }),
    });
    await refreshSessions();
    if (sessionId === currentSessionId) {
      const detail = await api(`/sessions/${encodeURIComponent(sessionId)}`);
      $("current-session-title").textContent =
        detail.session?.title || detail.session?.project || "Рабочая сессия";
    }
    return;
  }

  if (action === "delete") {
    if (!window.confirm(`Удалить сессию «${title}»? Это действие нельзя отменить.`)) return;
    await api(`/sessions/${encodeURIComponent(sessionId)}/delete`, {
      method: "POST",
      body: "{}",
    });
    const deletedCurrent = sessionId === currentSessionId;
    if (deletedCurrent) {
      setPromptImage(null);
      setPromptFile(null);
      currentSessionId = null;
    }
    const sessions = await api("/sessions");
    renderSessions(sessions);
    if (deletedCurrent && sessions.length) {
      await loadSession(sessions[0].id);
      renderSessions(sessions);
    }
    return;
  }

  if (action === "download") {
    const path = `/sessions/${encodeURIComponent(sessionId)}`;
    let blob;
    if (sessionId.startsWith("cx:")) {
      const { session, messages, history_error: historyError } = await api(path);
      if (historyError || !Array.isArray(messages)) {
        throw new Error("История Codex недоступна.");
      }
      const lines = [`# ${session?.title || title}`, ""];
      for (const { role, content } of messages) {
        if (!["user", "assistant"].includes(role) || typeof content !== "string" ||
            !content.trim()) continue;
        lines.push(`## ${role === "user" ? "Вы" : "Codex"}`, "", content, "");
      }
      blob = new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" });
    } else {
      const response = await fetch(`/api${path}/export`, { credentials: "same-origin" });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.error || `Не удалось скачать сессию (HTTP ${response.status})`);
      }
      blob = await response.blob();
    }
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `agent-coder-${sessionId.replace(/^cx:/, "codex-")}.md`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

$("session-list").addEventListener("click", async (event) => {
  const row = event.target.closest(".session-row");
  if (!row) return;

  const more = event.target.closest(".session-more");
  if (more) {
    const menu = row.querySelector(".session-menu");
    const opening = menu.classList.contains("hidden");
    document.querySelectorAll(".session-menu").forEach((item) => item.classList.add("hidden"));
    document.querySelectorAll(".session-more").forEach((item) => item.setAttribute("aria-expanded", "false"));
    menu.classList.toggle("hidden", !opening);
    more.setAttribute("aria-expanded", String(opening));
    return;
  }

  const action = event.target.closest(".session-menu-action");
  if (action) {
    row.querySelector(".session-menu").classList.add("hidden");
    row.querySelector(".session-more").setAttribute("aria-expanded", "false");
    try {
      await handleSessionAction(action.dataset.action, row.dataset.sessionId, row);
    } catch (error) {
      addEvent("Ошибка", error.message);
    }
    return;
  }

  if (event.target.closest(".session-item")) {
    try {
      await loadSession(row.dataset.sessionId);
      renderSessions(await api("/sessions"));
      closeSidebarMobile();
    } catch (error) {
      addEvent("Ошибка", error.message);
    }
  }
});

document.addEventListener("click", (event) => {
  if (event.target.closest(".session-row")) return;
  document.querySelectorAll(".session-menu").forEach((menu) => menu.classList.add("hidden"));
  document.querySelectorAll(".session-more").forEach((button) => {
    button.setAttribute("aria-expanded", "false");
  });
});

async function refreshSessions() {
  renderSessions(await api("/sessions"));
}

function codexSettingsAvailable() {
  return currentExecutor === "codex" && codexSession &&
    !activeTask && !loadingSession && !$("send").disabled;
}

function codexSnapshotValid(session) {
  const settings = session?.effective_model_settings;
  return Number.isInteger(session?.revision) &&
    session.revision >= 0 &&
    Boolean(settings) &&
    (settings.model === null || typeof settings.model === "string") &&
    (settings.effort === null || typeof settings.effort === "string");
}

function updateCodexControls(selected = null) {
  const action = $("codex-model-action").value;
  const model = $("codex-model-select");
  const effort = $("reasoning-select");
  const base = codexSession?.model === "CLI" ? "" : codexSession?.model || "";
  const ready = Boolean(codexCatalog) &&
    codexSnapshotValid(codexSession) &&
    !codexSettingsBusy && codexSettingsAvailable();

  if (action === "once") model.value = base;
  const choice = codexCatalog?.choices.find(item => item.model === model.value);
  const levels = choice?.efforts || [];
  effort.replaceChildren(
    new Option("Авто", ""),
    ...levels.map(level => new Option(level, level)),
  );
  const value = selected ?? choice?.default_effort ?? "";
  effort.value = levels.includes(value) ? value : "";
  model.disabled = !ready || action !== "set";
  effort.disabled = !ready || !levels.length ||
    !["set", "once"].includes(action);
  $("codex-model-action").disabled = !ready;
  $("codex-model-save").disabled = !ready ||
    (action === "set" && !choice) ||
    (action === "once" && (!choice || !codexSession?.reasoning_effort));
}

async function loadCodexControls() {
  if (!codexSettingsAvailable() || codexSettingsBusy) return;
  const sid = currentSessionId;
  const version = loadVersion;
  codexSettingsBusy = true;
  codexCatalog = null;
  updateCodexControls();
  $("codex-model-status").textContent = "Загрузка каталога…";

  try {
    const sessions = await api("/sessions");
    if (sid !== currentSessionId || version !== loadVersion) return;

    const latest = sessions.find(item =>
      item.id === sid && item.executor === "codex"
    );
    if (!latest || !codexSnapshotValid(latest)) {
      throw new Error("Настройки недоступны. Откройте сессию заново.");
    }

    applyCodexSessionMetadata(latest);

    const catalog = await api("/codex/models");
    if (sid !== currentSessionId || version !== loadVersion) return;
    if (catalog.profile !== codexSession.profile) {
      throw new Error("Профиль изменился. Откройте сессию заново.");
    }
    codexCatalog = catalog;
    const model = $("codex-model-select");
    model.replaceChildren(
      new Option("Авто (CLI)", ""),
      ...catalog.choices.map(item => new Option(item.model, item.model)),
    );
    model.value = codexSession.model === "CLI" ? "" : codexSession.model;
    $("codex-model-action").value = codexSession.next_model_settings
      ? "once" : codexSession.model_inherited
        ? "inherit" : codexSession.effective_model_settings.model ? "set" : "auto";
    $("codex-model-status").textContent = catalog.live
      ? "" : "Резервный каталог: уровни effort могут быть недоступны.";
  } catch (error) {
    if (sid === currentSessionId && version === loadVersion) {
      codexCatalog = null;
      $("codex-model-status").textContent = error.message;
    }
  } finally {
    codexSettingsBusy = false;
    if (sid === currentSessionId && version === loadVersion) {
      updateCodexControls(
        codexSession.next_model_settings?.effort ??
        codexSession.reasoning_effort ?? ""
      );
    }
  }
}

async function saveCodexControls() {
  if (!codexSettingsAvailable() || codexSettingsBusy || !codexCatalog ||
      $("codex-model-save").disabled) return;
  const sid = currentSessionId;
  const version = loadVersion;
  codexSettingsBusy = true;
  $("codex-model-save").disabled = true;
  $("codex-model-select").disabled = true;
  $("reasoning-select").disabled = true;
  $("codex-model-action").disabled = true;
  try {
    await api("/codex/settings", {
      method: "POST",
      body: JSON.stringify({
        session_id: sid,
        profile: codexSession.profile,
        expected_revision: codexSession.revision,
        expected_settings: codexSession.effective_model_settings,
        action: $("codex-model-action").value,
        model: $("codex-model-select").value || null,
        effort: $("reasoning-select").value || null,
      }),
    });
    if (sid === currentSessionId && version === loadVersion) {
      await loadSession(sid);
    }
    await refreshSessions();
  } catch (error) {
    if (sid === currentSessionId && version === loadVersion) {
      if (error.status === 409) {
        codexCatalog = null;
        $("codex-model-status").textContent =
          "Настройки изменились или исполнитель занят. Закройте и снова откройте параметры.";
      } else {
        $("codex-model-status").textContent = error.message;
      }
    }
  } finally {
    codexSettingsBusy = false;
    if (sid === currentSessionId && version === loadVersion) {
      updateCodexControls($("reasoning-select").value);
    }
  }
}

function codexSyncAllowed() {
  return Boolean(
    currentExecutor === "codex" &&
    currentSessionId &&
    codexSession &&
    !document.hidden &&
    !activeTask &&
    !loadingSession &&
    !codexSettingsBusy &&
    !$("send").disabled &&
    $("settings-panel").classList.contains("hidden")
  );
}

function applyCodexSessionMetadata(session) {
  codexSession = session;
  codexCatalog = null;
  currentWrite = Boolean(session.write);

  $("current-session-scope").textContent =
    `${session.workspace || ""} · Codex · ${currentWrite ? "Workspace-write" : "Read-only"} · ${session.network ? "сеть разрешена" : "без сети"} · ${session.profile || "default"} · ${codexModelLabel(session)}`;

  $("codex-model-select").replaceChildren(
    new Option(
      session.model === "CLI" ? "Авто (CLI)" : session.model,
      session.model === "CLI" ? "" : session.model
    )
  );
  $("reasoning-select").replaceChildren(
    new Option(session.reasoning_effort || "Авто",
      session.reasoning_effort || "")
  );

  $("model-select").replaceChildren(
    new Option(
      session.model === "CLI" ? "Авто (CLI)" : session.model,
      session.model === "CLI" ? "" : session.model
    )
  );
  $("model-select").disabled = true;
  $("codex-model-select").disabled = true;
  $("reasoning-select").disabled = true;
  $("codex-model-save").disabled = true;
  $("codex-access").disabled = !currentWrite && !session.can_write;
  $("codex-access").textContent = currentWrite
    ? "Переключить на Read-only" : "Разрешить запись";

  renderSettingPills();
}

function mergeCodexHistory(messages) {
  const existing = new Set();

  for (const node of stream().querySelectorAll(
    ".message[data-request-id][data-message-role]"
  )) {
    existing.add(JSON.stringify([
      node.dataset.requestId,
      node.dataset.messageRole,
    ]));
  }

  for (const message of messages) {
    if (typeof message.request_id !== "string" ||
        !message.request_id ||
        !["user", "assistant"].includes(message.role) ||
        typeof message.content !== "string") continue;

    const key = JSON.stringify([
      message.request_id,
      message.role,
    ]);

    if (existing.has(key)) continue;

    addMessage(
      message.role,
      message.content,
      message.request_id
    );

    existing.add(key);
  }
}

async function syncCodexHistory(session, sid, version) {
  const revision = session.history_revision;

  if (typeof revision !== "string" || !revision ||
      revision === codexHistoryRevision) return;

  const data = await api(
    `/sessions/${encodeURIComponent(sid)}`
  );

  if (sid !== currentSessionId || version !== loadVersion ||
      !codexSyncAllowed()) return;

  if (data.active_task?.id) {
    await loadSession(sid);
    return;
  }

  if (data.history_error ||
      data.session?.id !== sid ||
      typeof data.session.history_revision !== "string" ||
      !data.session.history_revision ||
      !Array.isArray(data.messages)) return;

  mergeCodexHistory(data.messages);
  codexHistoryRevision = data.session.history_revision;
  applyCodexSessionMetadata(data.session);
}

async function syncCodexMetadata() {
  if (!codexSyncAllowed() || codexSyncBusy) return;

  const sid = currentSessionId;
  const version = loadVersion;
  codexSyncBusy = true;

  try {
    const sessions = await api("/sessions");
    if (sid !== currentSessionId || version !== loadVersion ||
        !codexSyncAllowed()) return;

    const session = sessions.find(item =>
      item.id === sid && item.executor === "codex"
    );
    if (!session) return;

    if (session.active_task_id) {
      renderSessions(sessions);
      await loadSession(sid);
      return;
    }

    applyCodexSessionMetadata(session);
    renderSessions(sessions);
    await syncCodexHistory(session, sid, version);
  } catch (error) {
    console.warn("Codex metadata sync failed", error);
  } finally {
    codexSyncBusy = false;
  }
}

function codexModelLabel(session) {
  const parts = [
    session.model === "CLI" || !session.model
      ? "Авто (CLI)" : session.model,
    `effort: ${session.reasoning_effort || "авто"}`,
  ];
  if (typeof session.model_inherited === "boolean") {
    parts.push(session.model_inherited ? "из профиля" : "настройки сессии");
  }
  if (session.next_model_settings?.effort) {
    parts.push(`следующая: ${session.next_model_settings.effort}`);
  }
  return parts.join(" · ");
}

function showJournalHistory(tasks, activeId) {
  const finished = (tasks || []).filter(task => task.id !== activeId);
  if (!finished.length) return;
  const block = document.createElement("details");
  block.className = "event task-details";
  const label = document.createElement("summary");
  label.textContent = "История задач";
  block.append(label);
  const labels = {complete: "Завершена", stopped: "Остановлена", error: "Ошибка",
    cancelled: "Отменена", interrupted: "Прервана", running: "В работе",
    waiting_approval: "Ожидает подтверждения"};
  for (const task of finished) {
    const item = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = `${labels[task.status] || task.status}: ${(task.prompt || "Задача").slice(0, 120)}`;
    const body = document.createElement("div");
    body.style.whiteSpace = "pre-wrap";
    body.style.overflowWrap = "anywhere";
    item.append(summary, body);
    item.addEventListener("toggle", async () => {
      if (!item.open || item.dataset.loaded) return;
      item.dataset.loaded = "1";
      body.textContent = "Загрузка…";
      try {
        let after = 0;
        const lines = [];
        // Fetch ordered pages, without reviving historical approval buttons.
        for (;;) {
          const row = await api(`/tasks/${encodeURIComponent(task.id)}/events?after=${after}`);
          for (const event of row.events || []) {
            after = Math.max(after, event.id);
            if (["assistant", "reasoning", "error", "tool_detail"].includes(event.type) && event.text) {
              lines.push(event.type === "reasoning" ? "💭 " + event.text : event.text);
            }
            if (event.type === "complete" && event.summary) lines.push(event.summary);
          }
          if (!row.events?.length || after >= row.sequence) break;
        }
        body.textContent = lines.join("\n\n") || "Нет публичных событий";
      } catch (error) {
        delete item.dataset.loaded;
        body.textContent = error.message;
      }
    });
    block.append(item);
  }
  appendToStream(block);
}

async function loadSession(id) {
  if (!id || activeTask || $("send").disabled) return;
  const version = ++loadVersion;
  loadingSession = true;
  let data;
  try {
    data = await api(`/sessions/${encodeURIComponent(id)}`);
  } finally {
    if (version === loadVersion) loadingSession = false;
  }
  if (version !== loadVersion) return;
  if (currentSessionId !== id) {
    setPromptImage(null);
    setPromptFile(null);
  }
  currentSessionId = id;
  stream().replaceChildren();
  totalCost = 0; totalTokens = 0;
  const statIn = $("stat-in"); if (statIn) statIn.textContent = "0";
  const statOut = $("stat-out"); if (statOut) statOut.textContent = "0";
  const statCache = $("stat-cache"); if (statCache) statCache.textContent = "0";
  const statCost = $("stat-cost"); if (statCost) statCost.textContent = "0.00 ₽";
  const statCtx = $("stat-ctx"); if (statCtx) statCtx.textContent = "0 / 0";
  for (const message of data.messages || []) {
    addMessage(message.role, message.content, message.request_id);
  }
  showJournalHistory(data.tasks, data.active_task?.id);
  const session = data.session || {};
  currentExecutor = session.executor || "agent";
  currentWrite = Boolean(session.write);
  codexSession = currentExecutor === "codex" ? session : null;
  codexHistoryRevision = codexSession && !data.history_error
    ? session.history_revision ?? null : null;
  codexCatalog = null;
  $("codex-model-controls").classList.toggle("hidden", !codexSession);
  $("codex-model-save").disabled = true;
  $("codex-model-status").textContent = "";
  $("model-select").disabled = Boolean(codexSession);
  $("executor-select").value = currentExecutor;
  if (session.workspace) $("project").value = session.workspace;
  $("current-session-scope").textContent =
    `${session.workspace || ""} · ${currentExecutor === "codex"
      ? `Codex · ${currentWrite ? "Workspace-write" : "Read-only"} · ${session.network ? "сеть разрешена" : "без сети"} · ${session.profile || "default"} · ${codexModelLabel(session)}`
      : ({ollama: "Ollama / Qwen", gigachat: "GigaChat"}[currentExecutor] || "Agent Coder")}`;
  $("codex-access").classList.toggle("hidden", currentExecutor !== "codex");
  $("codex-access").disabled = currentWrite ? false : !session.can_write;
  $("codex-access").textContent = currentWrite ? "Переключить на Read-only" : "Разрешить запись";
  for (const name of ["web-search-toggle", "verbosity-select",
    "tier-select", "session-stats-bar", "session-actions"]) {
    $(name).classList.toggle("hidden", currentExecutor === "codex");
  }
  for (const name of ["model-select", "web-search-toggle", "verbosity-select", "tier-select"]) {
    $(name).closest(".setting-row")?.classList.toggle("hidden", Boolean(codexSession));
  }
  for (const name of ["model-select", "reasoning-select", "settings-toggle"]) {
    $(name).classList.remove("hidden");
  }
  closePopovers();
  syncExecutorSwitch();
  const usage = session.total_usage || {};
  $("stat-in").textContent = Number(usage.input_tokens || 0).toLocaleString();
  $("stat-cache").textContent = Number(usage.cache_read_tokens || 0).toLocaleString();
  $("stat-out").textContent = Number(usage.output_tokens || 0).toLocaleString();
  $("stat-cost").textContent = `${Number(usage.cost || 0).toFixed(2)} ₽`;
  $("stat-ctx").textContent = `${Number(session.context_tokens || 0).toLocaleString()} / ${Number(session.context_limit || 0).toLocaleString()}`;
  if (data.diff) addEvent("Текущий diff", data.diff);
  if (data.history_error) addEvent("История", "Локальная история недоступна.");
  $("current-session-title").textContent =
    session.title || session.project || "Рабочая сессия";
  const modelSelect = $("model-select");
  if (modelSelect && codexSession) {
    modelSelect.replaceChildren(
      new Option(session.model === "CLI" ? "Авто (CLI)" : session.model,
        session.model === "CLI" ? "" : session.model),
    );
    $("reasoning-select").replaceChildren(
      new Option(session.reasoning_effort || "Авто", session.reasoning_effort || ""),
    );
    $("reasoning-select").disabled = true;
  } else if (modelSelect && session.model) {
    renderModelOptions(session.model_manual ? session.model : "");
    modelSelect.dataset.sessionModel = session.model;
  }
  if (currentExecutor !== "codex") updateModelSettings(modelSelect?.value || session.model || "", session);
  updateWebSearchButton(Boolean(session.web_search));
  renderSettingPills();
  stream().scrollTop = stream().scrollHeight;
  if (data.active_task?.id) {
    resetTaskUi();
    const requestId = data.active_task.request_id ?? null;
    if (data.active_task.prompt) {
      addMessage("user", data.active_task.prompt, requestId);
    }
    activeTask = {
      id: data.active_task.id,
      after: 0,
      requestId,
    };
    codexHistoryRevision = null;
    $("send").disabled = true;
    $("codex-cancel").classList.toggle("hidden", data.active_task.origin === "telegram");
    $("status").className = "status running";
    $("status").textContent = "В работе…";
    showTyping();
    clearInterval(pollTimer);
    pollTimer = setInterval(pollEvents, 1200);
    await pollEvents();
  }
}

async function startTask(event) {
  event.preventDefault();
  if (!currentSessionId || activeTask || loadingSession || readingImage ||
      readingFile || codexSettingsBusy || $("send").disabled) return;
  const sid = currentSessionId;
  const input = $("prompt");
  const draft = input.value;
  const file = promptFile;
  const prompt = [draft.trim(), file && `Файл: ${file.name}\n${file.content}`]
    .filter(Boolean).join("\n\n");
  if (!prompt) return;
  if (prompt.length > input.maxLength) {
    addEvent("Запрос", `Общий лимит запроса — ${input.maxLength} символов.`);
    return;
  }
  const image = promptImage;
  const promptNode = addMessage("user", image ? `${prompt}\n\n[Изображение]` : prompt);
  $("send").disabled = true;
  resetTaskUi();
  taskStartedAt = Date.now();
  showTyping();
  $("status").textContent = "В работе…";
  $("status").className = "status running";
  const model = $("model-select")?.value ?? "";
  const webSearch = $("web-search-toggle")?.getAttribute("aria-pressed") === "true";
  const settings = {};
  for (const [id, key] of [["reasoning-select", "reasoning_effort"], ["verbosity-select", "verbosity"], ["tier-select", "service_tier"]]) {
    const select = $(id);
    if (select && !select.disabled) settings[key] = select.value;
  }
  try {
    const result = await api(`/sessions/${encodeURIComponent(sid)}/tasks`, {
      method: "POST",
      body: JSON.stringify({
        prompt,
        ...(image ? { image } : {}),
        ...(currentExecutor === "codex" ? {} : { model, web_search: webSearch, ...settings }),
      }),
    });
    if (!result.task_id) throw new Error("Сервер не вернул идентификатор задачи.");
    if (draft === input.value) {
      input.value = "";
      resizePrompt();
    }
    if (file && file === promptFile) setPromptFile(null);
    if (image && image === promptImage) setPromptImage(null);
    activeTask = { id: result.task_id, after: 0 };
    if (currentExecutor === "codex") {
      activeTask.requestId = result.task_id;
      if (promptNode) {
        promptNode.dataset.requestId = result.task_id;
        promptNode.dataset.messageRole = "user";
      }
    }
    $("codex-cancel").classList.remove("hidden");
    clearInterval(pollTimer);
    pollTimer = setInterval(pollEvents, 1200);
    await pollEvents();
  } catch (error) {
    promptNode?.remove();
    hideTyping();
    $("send").disabled = false;
    if (!error.status || error.status >= 500 || error.status === 409) {
      try {
        await loadSession(sid);
        if (activeTask) return;
      } catch {
        // Черновик остаётся в поле до восстановления связи.
      }
      addEvent("Связь", "Проверьте историю задачи перед повторной отправкой.");
    }
    addEvent("Ошибка", error.message);
    $("status").textContent = "Ошибка";
    $("status").className = "status error";
  }
}

async function answerApproval(taskId, requestId, approve) {
  await api(`/tasks/${encodeURIComponent(taskId)}/approval`, { method: "POST", body: JSON.stringify({ request_id: requestId, approve }) });
  addEvent(approve ? "Подтверждено" : "Отклонено", "Решение передано агенту.");
}

function showCodexSnapshot(task, text) {
  if (task.snapshotText === text) return;
  task.snapshotText = text;
  if (task.snapshotNode) task.snapshotNode.remove();
  task.snapshotNode = null;
  if (!text) return;
  // Reuse the same renderer as persisted assistant messages. Never use innerHTML
  // with the RPC response. Track exactly the nodes appended by addMessage.
  hideTyping();
  breakAssistantStream();
  const previous = stream().lastElementChild;
  addMessage("assistant", text, task.requestId);
  const nodes = [];
  let node = previous ? previous.nextElementSibling : stream().firstElementChild;
  while (node) {
    nodes.push(node);
    node = node.nextElementSibling;
  }
  task.snapshotNode = { remove: () => nodes.forEach(item => item.remove()) };
  stream().scrollTop = stream().scrollHeight;
}

function showTaskDetails(task) {
  if (!task.details?.length) return;
  const box = document.createElement("details");
  box.className = "event task-details";
  const label = document.createElement("summary");
  label.textContent = "Детали · последние действия";
  const list = document.createElement("ul");
  for (const text of task.details) {
    const line = document.createElement("li");
    line.textContent = text;
    list.append(line);
  }
  box.append(label, list);
  appendToStream(box);
}

async function pollEvents() {
  if (!activeTask || polling) return;
  const task = activeTask;
  const sid = currentSessionId;
  const version = loadVersion;
  let eventsReceived = false;
  polling = true;
  try {
    const result = await api(`/tasks/${encodeURIComponent(task.id)}/events?after=${task.after}`);
    if (activeTask !== task || sid !== currentSessionId ||
        version !== loadVersion) return;

    if (!Array.isArray(result.events) ||
        typeof result.status !== "string") {
      throw new Error("Некорректный ответ сервера");
    }

    eventsReceived = true;

    if (task.connectionLost) {
      task.connectionLost = false;
      addEvent("Связь", "Соединение восстановлено.");
    }
    for (const item of result.events) {
      activeTask.after = Math.max(activeTask.after, item.id);
      if (item.type === "status") { addEvent("Статус", item.text); continue; }
      if (item.type === "assistant") {
        taskPhase = "";
        if (currentExecutor === "codex") breakAssistantStream();
        appendAssistantChunk(item.text);
        if (currentExecutor === "codex") breakAssistantStream();
      } else if (item.type === "reasoning") {
        if (typeof item.text === "string" && item.text.trim()) {
          breakAssistantStream();
          const box = document.createElement("details");
          box.className = "event task-details";
          const label = document.createElement("summary");
          label.textContent = "💭 Рассуждения модели";
          const body = document.createElement("div");
          body.textContent = item.text;
          body.style.whiteSpace = "pre-wrap";
          body.style.overflowWrap = "anywhere";
          box.append(label, body);
          appendToStream(box);
        }
      } else if (item.type === "approval_required") {
        if (Array.isArray(result.pending_approvals) &&
            !result.pending_approvals.includes(item.request_id)) continue;
        const taskId = activeTask.id;
        const card = document.createElement("div"); card.className = "event approval";
        const args = item.tool === "run_command" && typeof item.arguments?.command === "string"
          ? item.arguments.command : JSON.stringify(item.arguments);
        const description = document.createElement("div");
        description.textContent = `${item.workspace ? `Рабочая папка: ${item.workspace}\n` : ""}${item.tool}: ${args}`;
        const yes = document.createElement("button"); yes.textContent = "Разрешить"; yes.onclick = () => answerApproval(taskId, item.request_id, true);
        const no = document.createElement("button"); no.textContent = "Отклонить"; no.className = "deny"; no.onclick = () => answerApproval(taskId, item.request_id, false);
        card.append(description, yes, no);
        breakAssistantStream();
        appendToStream(card);
      } else if (item.type === "complete") {
        if (item.summary) addEvent("Итог", item.summary);
      } else if (item.type === "tool_phase") {
        breakAssistantStream();
        taskPhase = item.text;
      } else if (item.type === "tool_detail") {
        const details = activeTask.details ??= [];
        details.push(item.text);
        if (details.length > 30) details.shift();
        taskPhase = "";
      } else if (item.type === "usage") updateStats(item);
      else if (item.type === "error") addEvent("Ошибка", item.text);
    }
    if (currentExecutor === "codex" && typeof result.output === "string") showCodexSnapshot(activeTask, result.output);
    $("status").className = ["queued", "running"].includes(result.status) ? "status running" : "status";
    $("status").textContent = result.status === "running" ? "В работе…"
      : result.status === "waiting_approval" ? "Ожидает подтверждения"
      : ["complete", "completed"].includes(result.status) ? "Завершено"
      : result.status === "cancelled" ? "Отменено" : `Завершено: ${result.status}`;
    if (result.status === "waiting_approval") taskPhase = "Ожидаю подтверждения";
    else if (taskPhase === "Ожидаю подтверждения") taskPhase = "";
    updateTyping();
    if (!["queued", "running", "waiting_approval"].includes(result.status) &&
        (!Number.isInteger(result.sequence) || task.after >= result.sequence)) {
      breakAssistantStream();
      hideTyping();
      showTaskDetails(activeTask);
      clearInterval(pollTimer); activeTask = null; $("send").disabled = false;
      $("codex-cancel").classList.add("hidden");
      if (currentExecutor === "codex" && codexSyncAllowed()) {
        await syncCodexMetadata();
      } else {
        await refreshSessions();
      }
      const projects = await api("/projects");
      const selected = $("project").value;
      $("project").replaceChildren(...projects.map(p => new Option(p.name, p.path)));
      $("project").value = selected;
    }
  } catch (error) {
    if (sid !== currentSessionId || version !== loadVersion) return;

    if (activeTask !== task) {
      console.warn("Task follow-up failed", error);
      return;
    }

    if (currentExecutor === "codex" &&
        !eventsReceived && error.status === 404) {
      hideTyping();
      clearInterval(pollTimer);
      pollTimer = null;
      activeTask = null;
      codexHistoryRevision = null;
      $("send").disabled = false;
      $("codex-cancel").classList.add("hidden");
      $("status").textContent = "Состояние задачи неизвестно";
      $("status").className = "status";
      addEvent("Связь",
        "Задача недоступна. Проверяю сохранённую историю.");

      await syncCodexMetadata();
    } else if (!task.connectionLost) {
      task.connectionLost = true;
      $("status").className = "status reconnecting";
      $("status").textContent = "Нет связи";
      addEvent("Связь",
        "Не удалось получить события. Повторяю подключение.");
    }
  } finally {
    polling = false;
  }
}

function resumeConnection() {
  if (document.hidden) return;
  if (activeTask) {
    void pollEvents();
  } else {
    void syncCodexMetadata();
  }
}

window.addEventListener("online", resumeConnection);

setInterval(syncCodexMetadata, 15000);

document.addEventListener("visibilitychange", resumeConnection);

window.addEventListener("focus", resumeConnection);

const scrollBtn = $("scroll-to-bottom");
const streamEl = $("stream");
function updateScrollToBottom() {
  const distance = streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight;
  scrollBtn.classList.toggle("hidden", distance <= 120);
}
streamEl.addEventListener("scroll", updateScrollToBottom);
scrollBtn.addEventListener("click", () => {
  const behavior = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
  streamEl.scrollTo({ top: streamEl.scrollHeight, behavior });
});

// --- шаг 4: поиск по чату (Ctrl/Cmd+F) ---
$("chat-search-toggle").addEventListener("click", openSearch);
$("chat-search-close").addEventListener("click", closeSearch);
$("chat-search-input").addEventListener("input", applyChatSearch);
$("chat-search-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    moveChatSearch(event.shiftKey ? -1 : 1);
  } else if (event.key === "Escape") {
    event.preventDefault();
    closeSearch();
  }
});
$("chat-search-prev").addEventListener("click", () => moveChatSearch(-1));
$("chat-search-next").addEventListener("click", () => moveChatSearch(1));
document.addEventListener("keydown", (event) => {
  const isFind = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f";
  if (!isFind) return;
  if ($("workspace").classList.contains("hidden")) return;
  event.preventDefault();
  openSearch();
});

// --- drawer-сайдбар ---
const sidebarIsMobile = () => window.matchMedia("(max-width: 760px)").matches;
function closeSidebarMobile() {
  if (!sidebarIsMobile()) return;
  $("sessions-sidebar").classList.remove("open");
  $("sidebar-overlay").classList.add("hidden");
}
$("sidebar-toggle").addEventListener("click", () => {
  const sb = $("sessions-sidebar");
  if (sidebarIsMobile()) {
    if (sb.classList.toggle("open")) $("sidebar-overlay").classList.remove("hidden");
    else $("sidebar-overlay").classList.add("hidden");
  } else {
    sb.classList.toggle("collapsed");
    try {
      localStorage.setItem("sidebar-collapsed", sb.classList.contains("collapsed") ? "1" : "0");
    } catch {}
  }
});
$("sidebar-overlay").addEventListener("click", closeSidebarMobile);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeSidebarMobile();
});
try {
  if (!sidebarIsMobile() && localStorage.getItem("sidebar-collapsed") === "1") {
    $("sessions-sidebar").classList.add("collapsed");
  }
} catch {}

$("create-project").addEventListener("submit", async (event) => {
  event.preventDefault();
  const {name, ...profile} = Object.fromEntries(new FormData(event.currentTarget));
  try {
    const report = await api("/projects", { method: "POST", body: JSON.stringify({name, profile}) });
    $("project").add(new Option(name, report.path, true, true));
    $("project-result").textContent = "Создан. Для установки см. README.";
  } catch (error) { $("project-result").textContent = error.message; }
});

$("new-session").addEventListener("click", async () => {
  if (activeTask || loadingSession || $("send").disabled) return;
  try {
    const session = await api("/sessions", { method: "POST", body: JSON.stringify({
      project: $("project").value, executor: $("executor-select").value,
    }) });
    await refreshSessions();
    await loadSession(session.id);
  } catch (error) { addEvent("Ошибка", error.message); }
});

$("codex-model-select").addEventListener("change", () => {
  updateCodexControls();
});

$("model-select").addEventListener("change", (event) => {
  if (currentExecutor === "codex") return;
  updateModelSettings(event.target.value || event.target.dataset.sessionModel || "");
});

$("settings-toggle").addEventListener("click", () => {
  if (currentExecutor === "codex" &&
      $("settings-panel").classList.contains("hidden")) {
    loadCodexControls();
  }
});

$("codex-model-action").addEventListener("change", () => {
  updateCodexControls(codexSession?.reasoning_effort || "");
});

$("codex-model-save").addEventListener("click", saveCodexControls);
$("web-search-toggle").addEventListener("click", () => {
  const enabled = $("web-search-toggle").getAttribute("aria-pressed") !== "true";
  updateWebSearchButton(enabled);
});
function setPromptImage(url) {
  imageSelection++;
  readingImage = false;
  promptImage = url;
  const thumbnail = $("prompt-image-thumbnail");
  if (url) thumbnail.src = url;
  else thumbnail.removeAttribute("src");
  $("prompt-image-preview").classList.toggle("hidden", !url);
}

$("prompt-image-remove").addEventListener("click", () => setPromptImage(null));
async function attachPromptImage(file) {
  const selection = ++imageSelection;
  readingImage = true;
  const source = URL.createObjectURL(file);
  try {
    const photo = new Image();
    photo.src = source;
    await photo.decode();
    const scale = Math.min(1, 1600 / Math.max(photo.naturalWidth, photo.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(photo.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(photo.naturalHeight * scale));
    const context = canvas.getContext("2d", { alpha: false });
    context.fillStyle = "#fff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(photo, 0, 0, canvas.width, canvas.height);
    let url = canvas.toDataURL("image/jpeg", 0.88);
    if (url.length > maxPhotoUrlLength) url = canvas.toDataURL("image/jpeg", 0.65);
    if (!url.startsWith(jpegPrefix) || url.length > maxPhotoUrlLength) {
      throw new Error("Слишком большое изображение.");
    }
    if (selection === imageSelection) setPromptImage(url);
  } catch {
    if (selection === imageSelection) addEvent("Фото", "Не удалось прикрепить это изображение.");
  } finally {
    URL.revokeObjectURL(source);
    if (selection === imageSelection) readingImage = false;
  }
}

function setPromptFile(file) {
  fileSelection++;
  readingFile = false;
  promptFile = file;
  $("prompt-file-name").textContent = file?.name || "";
  $("prompt-file-preview").classList.toggle("hidden", !file);
}

$("prompt-file-remove").addEventListener("click", () => setPromptFile(null));
async function attachPromptText(file) {
  const selection = ++fileSelection;
  readingFile = true;
  try {
    if (!/\.(md|txt|markdown)$/i.test(file.name) || file.size > 48 * 1024) {
      throw new Error("Только MD/TXT до 48 КиБ.");
    }
    const content = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
    if (selection === fileSelection) setPromptFile({name: file.name, content});
  } catch (error) {
    if (selection === fileSelection) addEvent("Файл", error.message);
  } finally {
    if (selection === fileSelection) readingFile = false;
  }
}

$("prompt-attachment-open").addEventListener("click", () => $("prompt-attachment").click());
$("prompt-attachment").addEventListener("change", async (event) => {
  const input = event.target;
  const file = input.files[0];
  input.value = "";
  if (!file) return;
  if (file.type.startsWith("image/")) {
    await attachPromptImage(file);
  } else {
    await attachPromptText(file);
  }
});

$("codex-access").addEventListener("click", async () => {
  if (activeTask || loadingSession || codexSettingsBusy ||
      currentExecutor !== "codex" || $("send").disabled) return;
  const sid = currentSessionId;
  try {
    await api("/codex/access", {
      method: "POST", body: JSON.stringify({session_id: sid, enabled: !currentWrite}),
    });
    if (currentSessionId === sid) await loadSession(sid);
    await refreshSessions();
  } catch (error) { addEvent("Ошибка", error.message); }
});

$("project-operation-run").addEventListener("click", async () => {
  if (!currentSessionId || activeTask || loadingSession || $("send").disabled) return;
  const sid = currentSessionId;
  const kind = $("project-operation").value;
  let args = [];
  if (kind === "stage") {
    const value = window.prompt("Имена отдельных файлов, через запятую:");
    if (value === null) return;
    args = value.split(",").map(s => s.trim()).filter(Boolean);
  } else if (kind === "commit") {
    const value = window.prompt("Сообщение коммита:");
    if (value === null) return;
    args = [value.trim()];
  } else if (kind === "worktree") {
    const name = window.prompt("Имя нового каталога:");
    if (name === null) return;
    const branch = window.prompt("Имя новой ветки:");
    if (branch === null) return;
    args = [name.trim(), branch.trim()];
  }
  $("send").disabled = true;
  try {
    const data = await api("/project-ops/preview", {
      method: "POST", body: JSON.stringify({session_id: sid, kind, args}),
    });
    if (!data.token) { addEvent(kind, data.preview); return; }
    if (!window.confirm(data.preview)) return;
    const result = await api("/project-ops/confirm", {
      method: "POST", body: JSON.stringify({token: data.token}),
    });
    activeTask = { id: result.task_id, after: 0 };
    resetTaskUi();
    $("status").textContent = "В работе…";
    clearInterval(pollTimer);
    pollTimer = setInterval(pollEvents, 1200);
    await pollEvents();
  } catch (error) { addEvent("Ошибка", error.message); }
  finally { if (!activeTask) $("send").disabled = false; }
});

$("codex-cancel").addEventListener("click", async () => {
  if (!activeTask) return;
  try {
    await api(`/tasks/${encodeURIComponent(activeTask.id)}/cancel`, {method: "POST", body: "{}"});
  } catch (error) { addEvent("Ошибка", error.message); }
});

$("prompt-form").addEventListener("submit", startTask);
$("logout").addEventListener("click", async () => { try { await api("/logout", { method: "POST", body: "{}" }); } finally { location.reload(); } });

// --- Каркас chat_bot: поповеры, пилюли параметров, исполнитель ----------
const POPOVERS = [["settings-toggle", "settings-panel"], ["git-toggle", "git-panel"],
  ["session-actions", "session-actions-menu"]];
function closePopovers(except = "") {
  for (const [button, panel] of POPOVERS) {
    if (panel === except) continue;
    $(panel).classList.add("hidden");
    $(button).setAttribute("aria-expanded", "false");
  }
}
for (const [button, panel] of POPOVERS) {
  $(button).addEventListener("click", (event) => {
    event.stopPropagation();
    const opening = $(panel).classList.contains("hidden");
    closePopovers(panel);
    $(panel).classList.toggle("hidden", !opening);
    $(button).setAttribute("aria-expanded", String(opening));
    if (opening && panel === "settings-panel" && currentExecutor !== "codex") {
      const version = loadVersion;
      void loadModels().then(() => {
        if (version !== loadVersion || $(panel).classList.contains("hidden")) return;
        renderModelOptions($("model-select").value);
        renderSettingPills();
      });
    }
  });
  $(panel).addEventListener("click", (event) => event.stopPropagation());
}
document.addEventListener("click", () => closePopovers());
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closePopovers(); });

function optionLabel(select) {
  return select.options[select.selectedIndex]?.textContent || select.value;
}
function makePill(text, title, onClick) {
  const pill = document.createElement("button");
  pill.type = "button"; pill.className = "setting-pill";
  pill.textContent = text; pill.title = title;
  pill.addEventListener("click", onClick);
  return pill;
}
function renderSettingPills() {
  const box = $("setting-pills");
  if (!box) return;
  box.replaceChildren();
  const model = optionLabel($("model-select"));
  const summary = currentExecutor === "codex"
    ? `${currentWrite ? "Запись" : "Чтение"} · ${model}`
    : model;
  $("composer-summary").textContent = summary;
  $("composer-summary").title = summary;
  if (currentExecutor === "codex") return;
  if ($("web-search-toggle").getAttribute("aria-pressed") === "true") {
    box.append(makePill("Поиск ×", "Выключить поиск", () => updateWebSearchButton(false)));
  }
  for (const [id, label] of [["reasoning-select", "Рассуждение"], ["verbosity-select", "Подробность"], ["tier-select", "Тариф"]]) {
    const select = $(id);
    if (select.disabled || !select.value) continue;
    box.append(makePill(`${label}: ${optionLabel(select)} ×`,
      "Вернуть значение профиля", () => { select.value = ""; renderSettingPills(); }));
  }
}
for (const id of ["reasoning-select", "verbosity-select", "tier-select", "model-select"]) {
  $(id).addEventListener("change", () => renderSettingPills());
}

function syncExecutorSwitch() {
  const value = $("executor-select").value;
  document.querySelectorAll(".segment[data-executor]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.executor === value));
  });
}
document.querySelectorAll(".segment[data-executor]").forEach((button) => {
  button.addEventListener("click", () => {
    $("executor-select").value = button.dataset.executor;
    syncExecutorSwitch();
  });
});

$("project").addEventListener("change", () => renderSessions(lastSessions));
$("topbar-new-session").addEventListener("click", () => $("new-session").click());

$("session-actions-menu").addEventListener("click", async (event) => {
  const action = event.target.closest(".session-menu-action");
  if (!action || !currentSessionId) return;
  closePopovers();
  const row = document.querySelector(`.session-row[data-session-id="${CSS.escape(currentSessionId)}"]`);
  if (!row) { addEvent("Ошибка", "Сессия не найдена в списке текущего проекта."); return; }
  try { await handleSessionAction(action.dataset.action, currentSessionId, row); }
  catch (error) { addEvent("Ошибка", error.message); }
});

$("session-stats-bar").addEventListener("click", () => {
  const bar = $("session-stats-bar");
  const expanded = bar.getAttribute("aria-expanded") !== "true";
  bar.setAttribute("aria-expanded", String(expanded));
  bar.classList.toggle("expanded", expanded);
});

const viewport = window.visualViewport;
if (viewport) {
  const style = document.documentElement.style;
  const updateChatOffset = () => {
    if (viewport.scale !== 1) return;
    style.setProperty("--visible-top", `${viewport.offsetTop}px`);
  };
  const updateChatHeight = () => {
    if (viewport.scale !== 1) return;
    const chat = stream();
    const atBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 24;
    updateChatOffset();
    style.setProperty("--visible-height", `${viewport.height}px`);
    style.setProperty("--prompt-max-height", `${viewport.height * 0.28}px`);
    resizePrompt();
    if (atBottom) chat.scrollTop = chat.scrollHeight;
    updateScrollToBottom();
  };
  viewport.addEventListener("resize", updateChatHeight);
  viewport.addEventListener("scroll", updateChatOffset);
  updateChatHeight();
}

function resizePrompt() {
  const area = $("prompt");
  const style = getComputedStyle(area);
  const min = parseFloat(style.minHeight) || 54;
  const max = parseFloat(style.maxHeight) || 240;
  area.style.height = "0px";
  const height = area.scrollHeight;
  area.style.height = `${Math.max(min, Math.min(height, max))}px`;
  area.style.overflowY = height > max ? "auto" : "hidden";
}

$("prompt").addEventListener("input", resizePrompt);
$("prompt").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing ||
      window.matchMedia("(pointer: coarse)").matches) return;
  event.preventDefault();
  $("prompt-form").requestSubmit();
});

async function loginConfig() {
  const config = await api("/public-config");
  document.body.dataset.telegramBot = config.telegram_bot_username || "";
}
async function startLogin() {
  $("login").classList.remove("hidden");
  try {
    await loginConfig();
    if (document.body.dataset.telegramBot) showTelegramLogin();
  } catch (error) {
    console.warn("Telegram login unavailable", error);
  }
}
(async () => {
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  try { const me = await api("/me"); csrf = me.csrf; await enterApp(); }
  catch { try { await startLogin(); } catch (error) { showError(error.message); } }
})();
