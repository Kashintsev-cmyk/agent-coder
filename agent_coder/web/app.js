let csrf = "";
let activeTask = null;
let pollTimer = null;
let currentSessionId = null;
let totalCost = 0;
let totalTokens = 0;

const $ = (id) => document.getElementById(id);
const stream = () => $("stream");

// --- шаг 3: прогресс + стриминг ---
let currentAssistantBubble = null;
let toolCallCount = 0;
let taskStartedAt = 0;
let typingEl = null;
let typingTimer = null;
let taskInput = 0;
let taskOutput = 0;
let taskCost = 0;
let searchMatches = [];
let searchIndex = -1;

function plural(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  if (m10 === 1 && m100 !== 11) return one;
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
  return many;
}

function resetTaskUi() {
  currentAssistantBubble = null;
  toolCallCount = 0;
  taskStartedAt = 0;
  taskInput = 0;
  taskOutput = 0;
  taskCost = 0;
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
  const parts = ["agent-coder работает"];
  if (toolCallCount) {
    parts.push(`${toolCallCount} ${plural(toolCallCount, "инструмент", "инструмента", "инструментов")}`);
  }
  if (sec) parts.push(`${sec} с`);
  typingEl.textContent = parts.join(" · ") + "…";
}

function hideTyping() {
  if (typingTimer) { clearInterval(typingTimer); typingTimer = null; }
  if (typingEl) { typingEl.remove(); typingEl = null; }
}

function breakAssistantStream() {
  currentAssistantBubble = null;
}

function appendAssistantChunk(text) {
  if (
    currentAssistantBubble &&
    currentAssistantBubble.isConnected &&
    stream().lastElementChild === currentAssistantBubble
  ) {
    const body = currentAssistantBubble.querySelector(".message-body");
    if (body) body.textContent += text;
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
  const body = document.createElement("div"); body.className = "message-body"; body.textContent = text;
  const actions = document.createElement("div"); actions.className = "message-actions";
  const copy = document.createElement("button");
  copy.className = "message-copy"; copy.type = "button"; copy.textContent = "⧉";
  copy.title = "Копировать"; copy.setAttribute("aria-label", "Копировать сообщение");
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(body.textContent);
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
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function showError(message) { $("login-error").textContent = message; }

function appendToStream(el) {
  const s = stream();
  const nearBottom = s.scrollHeight - s.scrollTop - s.clientHeight < 120;
  s.append(el);
  if (nearBottom) {
    s.scrollTop = s.scrollHeight;
  }
}

function addMessage(role, text) {
  const box = document.createElement("article");
  box.className = `message ${role}`;
  const label = document.createElement("span"); label.className = "role"; label.textContent = role === "user" ? "Вы" : "agent-coder";
  const body = document.createElement("div"); body.className = "message-body"; body.textContent = text;
  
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
  const out = Number(usage.output_tokens) || 0;
  const cost = Number(usage.cost) || 0;
  totalTokens += inp + out;
  totalCost += cost;
  taskInput += inp;
  taskOutput += out;
  taskCost += cost;
  $("session-stats").textContent = `Токенов: ${totalTokens.toLocaleString()} · Стоимость: $${totalCost.toFixed(4)}`;
}

function appendTaskStats() {
  if (!taskInput && !taskOutput && !taskCost) return;
  const el = document.createElement("div");
  el.className = "event task-stats";
  const kind = document.createElement("span"); kind.className = "kind"; kind.textContent = "Метрики";
  const body = document.createElement("div");
  body.textContent =
    `вход: ${taskInput.toLocaleString()} · выход: ${taskOutput.toLocaleString()} · стоимость: $${taskCost.toFixed(4)}`;
  el.append(kind, body);
  breakAssistantStream();
  appendToStream(el);
}

// --- поиск по чату ---
function openSearch() {
  $("chat-search").classList.remove("hidden");
  const input = $("chat-search-input");
  input.focus();
  input.select();
}
function closeSearch() {
  $("chat-search").classList.add("hidden");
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

async function enterApp() {
  $("login").classList.add("hidden");
  $("workspace").classList.remove("hidden");
  $("logout").classList.remove("hidden");
  const [me, projects, sessions] = await Promise.all([api("/me"), api("/projects"), api("/sessions")]);
  csrf = me.csrf;
  $("project").replaceChildren(...projects.map((project) => new Option(project.name, project.path)));
  renderSessions(sessions);
  if (sessions.length) await loadSession(sessions[0].id);
}

function renderSessions(sessions) {
  const list = $("session-list"); list.replaceChildren();
  for (const session of sessions) {
    const button = document.createElement("button");
    button.className = "session-item" + (session.id === currentSessionId ? " active" : "");
    button.type = "button";
    button.textContent = session.title || session.preview || "Новая сессия";
    const detail = document.createElement("span");
    detail.textContent = `${session.project || "проект"} · ${session.mode} · ${session.model}`;
    button.append(detail);
    button.onclick = async () => {
      await loadSession(session.id);
      renderSessions(sessions);
    };
    list.append(button);
  }
}

async function refreshSessions() {
  renderSessions(await api("/sessions"));
}

async function loadSession(id) {
  if (!id) return;
  currentSessionId = id;
  const data = await api(`/sessions/${encodeURIComponent(id)}`);
  stream().replaceChildren();
  totalCost = 0; totalTokens = 0; $("session-stats").textContent = "";
  for (const message of data.messages || []) addMessage(message.role, message.content);
  if (data.diff) addEvent("Текущий diff", data.diff);
  $("current-session-title").textContent = data.title || "Рабочая сессия";
  stream().scrollTop = stream().scrollHeight;
}

async function startTask(event) {
  event.preventDefault();
  const prompt = $("prompt").value.trim();
  if (!prompt || !currentSessionId) return;
  addMessage("user", prompt);
  $("prompt").value = "";
  $("send").disabled = true;
  resetTaskUi();
  taskStartedAt = Date.now();
  showTyping();
  $("status").textContent = "Агент работает…";
  $("status").className = "status running";
  try {
    const result = await api(`/sessions/${encodeURIComponent(currentSessionId)}/tasks`, { method: "POST", body: JSON.stringify({ prompt }) });
    activeTask = { id: result.task_id, after: 0 };
    clearInterval(pollTimer);
    pollTimer = setInterval(pollEvents, 1200);
    await pollEvents();
  } catch (error) {
    hideTyping();
    addEvent("Ошибка", error.message);
    $("status").textContent = "Ошибка"; $("status").className = "status error"; $("send").disabled = false;
  }
}

async function answerApproval(taskId, requestId, approve) {
  await api(`/tasks/${encodeURIComponent(taskId)}/approval`, { method: "POST", body: JSON.stringify({ request_id: requestId, approve }) });
  addEvent(approve ? "Подтверждено" : "Отклонено", "Решение передано агенту.");
}

async function pollEvents() {
  if (!activeTask) return;
  try {
    const result = await api(`/tasks/${encodeURIComponent(activeTask.id)}/events?after=${activeTask.after}`);
    for (const item of result.events) {
      activeTask.after = Math.max(activeTask.after, item.id);
      if (item.type === "assistant") appendAssistantChunk(item.text);
      else if (item.type === "approval_required") {
        const card = document.createElement("div"); card.className = "event approval";
        const description = document.createElement("div"); description.textContent = `${item.tool}: ${JSON.stringify(item.arguments)}`;
        const yes = document.createElement("button"); yes.textContent = "Разрешить"; yes.onclick = () => answerApproval(activeTask.id, item.request_id, true);
        const no = document.createElement("button"); no.textContent = "Отклонить"; no.className = "deny"; no.onclick = () => answerApproval(activeTask.id, item.request_id, false);
        card.append(description, yes, no);
        breakAssistantStream();
        appendToStream(card);
      } else if (item.type === "complete") {
        if (item.summary) addEvent("Итог", item.summary);
        if (item.changed_paths?.length) addEvent("Изменённые файлы", item.changed_paths.join(", "));
        addEvent("Проверки", item.verification_required ? (item.verification_passed ? "Пройдены" : "Требуют внимания") : "Не требовались");
        appendTaskStats();
      } else if (item.type === "tool_call") {
        toolCallCount += 1;
        breakAssistantStream();
        addEvent("Инструмент", `${item.tool}: ${JSON.stringify(item.arguments)}`);
      }
      else if (item.type === "usage") updateStats(item);
      else if (item.type === "error") addEvent("Ошибка", item.text);
      else if (item.type === "tool_result") addEvent("Результат инструмента", `${item.tool}: ${item.result}`);
    }
    $("status").textContent = result.status === "running" ? "Агент работает…" : result.status === "waiting_approval" ? "Ожидает подтверждения" : result.status;
    if (!["running", "waiting_approval"].includes(result.status)) {
      hideTyping();
      clearInterval(pollTimer); activeTask = null; $("send").disabled = false; await refreshSessions();
    }
  } catch (error) { addEvent("Связь", error.message); }
}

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
  closeSidebarMobile();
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

$("new-session").addEventListener("click", async () => {
  try {
    const session = await api("/sessions", { method: "POST", body: JSON.stringify({ project: $("project").value }) });
    await refreshSessions();
    await loadSession(session.id);
  } catch (error) { addEvent("Ошибка", error.message); }
});

$("prompt-form").addEventListener("submit", startTask);
$("logout").addEventListener("click", async () => { try { await api("/logout", { method: "POST", body: "{}" }); } finally { location.reload(); } });

async function loginConfig() {
  const config = await api("/public-config");
  document.body.dataset.telegramBot = config.telegram_bot_username || "";
}
async function startLogin() {
  await loginConfig(); $("login").classList.remove("hidden"); showTelegramLogin();
}
(async () => {
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  try { const me = await api("/me"); csrf = me.csrf; await enterApp(); }
  catch { try { await startLogin(); } catch (error) { showError(error.message); } }
})();
