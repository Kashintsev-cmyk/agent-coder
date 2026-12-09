let csrf = "";
let activeTask = null;
let pollTimer = null;
const $ = (id) => document.getElementById(id);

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
function addMessage(role, text) {
  const box = document.createElement("article");
  box.className = `message ${role}`;
  const label = document.createElement("span"); label.className = "role"; label.textContent = role === "user" ? "Вы" : "agent-coder";
  const body = document.createElement("div"); body.textContent = text;
  box.append(label, body); $("messages").append(box); $("messages").scrollTop = $("messages").scrollHeight;
}
function addEvent(type, text) {
  const item = document.createElement("div"); item.className = "event";
  const kind = document.createElement("span"); kind.className = "kind"; kind.textContent = type;
  const body = document.createElement("div"); body.textContent = text;
  item.append(kind, body); $("events").prepend(item);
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
  $("login").classList.add("hidden"); $("workspace").classList.remove("hidden"); $("logout").classList.remove("hidden");
      const [me, projects, sessions] = await Promise.all([api("/me"), api("/projects"), api("/sessions")]);
  csrf = me.csrf;
  $("project").replaceChildren(...projects.map((project) => new Option(project.name, project.path)));
  renderSessions(sessions);
  if (sessions.length) { $("session").value = sessions[0].id; await loadSession(sessions[0].id); }
}
function renderSessions(sessions) {
  const select = $("session"); select.replaceChildren(...sessions.map((s) => new Option(s.title || s.preview || s.id, s.id)));
  const list = $("session-list"); list.replaceChildren();
  for (const session of sessions) {
    const button = document.createElement("button"); button.className = "session-item"; button.type = "button";
    button.textContent = session.title || session.preview || "Новая сессия";
    const detail = document.createElement("span"); detail.textContent = `${session.project || "проект"} · ${session.mode} · ${session.model}`;
    button.append(detail); button.onclick = async () => { select.value = session.id; await loadSession(session.id); };
    list.append(button);
  }
}
async function refreshSessions() { renderSessions(await api("/sessions")); }
async function loadSession(id) {
  if (!id) return;
  const data = await api(`/sessions/${encodeURIComponent(id)}`);
  $("messages").replaceChildren(); $("events").replaceChildren();
  for (const message of data.messages) addMessage(message.role, message.content);
  if (data.diff) addEvent("Текущий diff", data.diff);
}
async function startTask(event) {
  event.preventDefault();
  const prompt = $("prompt").value.trim(); const sessionId = $("session").value;
  if (!prompt || !sessionId) return;
  addMessage("user", prompt); $("prompt").value = ""; $("send").disabled = true;
  $("status").textContent = "Агент работает…"; $("status").className = "status running";
  try {
    const result = await api(`/sessions/${encodeURIComponent(sessionId)}/tasks`, { method: "POST", body: JSON.stringify({ prompt }) });
    activeTask = { id: result.task_id, after: 0 };
    clearInterval(pollTimer); pollTimer = setInterval(pollEvents, 1200); await pollEvents();
  } catch (error) { addEvent("Ошибка", error.message); $("status").textContent = "Ошибка"; $("status").className = "status error"; $("send").disabled = false; }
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
      if (item.type === "assistant") addMessage("assistant", item.text);
      else if (item.type === "approval_required") {
        const card = document.createElement("div"); card.className = "event approval";
        const description = document.createElement("div"); description.textContent = `${item.tool}: ${JSON.stringify(item.arguments)}`;
        const yes = document.createElement("button"); yes.textContent = "Разрешить"; yes.onclick = () => answerApproval(activeTask.id, item.request_id, true);
        const no = document.createElement("button"); no.textContent = "Отклонить"; no.className = "deny"; no.onclick = () => answerApproval(activeTask.id, item.request_id, false);
        card.append(description, yes, no); $("events").prepend(card);
      } else if (item.type === "complete") {
        if (item.summary) addEvent("Итог", item.summary);
        if (item.changed_paths?.length) addEvent("Изменённые файлы", item.changed_paths.join(", "));
        addEvent("Проверки", item.verification_required ? (item.verification_passed ? "Пройдены" : "Требуют внимания") : "Не требовались");
      } else if (item.type === "tool_call") addEvent("Инструмент", `${item.tool}: ${JSON.stringify(item.arguments)}`);
      else if (item.type === "usage") addEvent("Использование", `${item.input_tokens} входных / ${item.output_tokens} выходных токенов; стоимость ${item.cost}`);
      else if (item.type === "error") addEvent("Ошибка", item.text);
      else if (item.type === "tool_result") addEvent("Результат инструмента", `${item.tool}: ${item.result}`);
    }
    $("status").textContent = result.status === "running" ? "Агент работает…" : result.status === "waiting_approval" ? "Ожидает подтверждения" : result.status;
    if (!["running", "waiting_approval"].includes(result.status)) {
      clearInterval(pollTimer); activeTask = null; $("send").disabled = false; await refreshSessions();
    }
  } catch (error) { addEvent("Связь", error.message); }
}

$("new-session").addEventListener("click", async () => {
  try {
    const session = await api("/sessions", { method: "POST", body: JSON.stringify({ project: $("project").value }) });
    await refreshSessions(); $("session").value = session.id; await loadSession(session.id);
  } catch (error) { addEvent("Ошибка", error.message); }
});
$("session").addEventListener("change", (event) => loadSession(event.target.value));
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
