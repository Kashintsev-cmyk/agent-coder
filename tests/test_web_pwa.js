const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

function readWeb(name) {
  return fs.readFileSync(path.join(__dirname, "../agent_coder/web", name), "utf8");
}

test("service worker keeps other caches and never substitutes HTML for a missing asset", async () => {
  const handlers = {};
  const deleted = [];
  let installedCache;
  const cache = {
    addAll: async () => {},
    match: async (name) => name === "/" ? "cached shell" : undefined,
  };
  const origin = "https://example.test";
  vm.runInNewContext(readWeb("sw.js"), {
    self: { location: { origin }, addEventListener: (name, handler) => { handlers[name] = handler; } },
    caches: {
      keys: async () => ["another-app", "agent-coder-shell-obsolete", installedCache],
      delete: async (name) => deleted.push(name),
      open: async (name) => {
        installedCache = name;
        return cache;
      },
    },
    fetch: async () => { throw new Error("Offline"); },
    URL,
    Response,
  });
  let installation;
  handlers.install({ waitUntil: (promise) => { installation = promise; } });
  await installation;
  assert.match(installedCache, /^agent-coder-shell-v[0-9]+$/);

  let activation;
  handlers.activate({ waitUntil: (promise) => { activation = promise; } });
  await activation;
  assert.deepEqual(deleted, ["agent-coder-shell-obsolete"]);

  function request(url, mode = "same-origin") {
    let result;
    handlers.fetch({
      request: { url: new URL(url, origin).href, mode, method: "GET" },
      respondWith: (response) => { result = response; },
    });
    return result;
  }

  assert.equal(await request("/", "navigate"), "cached shell");
  assert.equal((await request("/app.js")).type, "error");
  assert.equal(request("/api/me"), undefined);
  assert.equal(request("https://elsewhere.test/app.js"), undefined);
});

const app = readWeb("app.js");
const start = app.indexOf("async function startTask(");
const end = app.indexOf("async function answerApproval(", start);

function setupTask(api) {
  const elements = new Map([
    ["prompt", { value: "Проверь код", maxLength: 12000 }],
    ["send", { disabled: false }],
    ["status", {}],
    ["codex-cancel", { classList: { remove() {} } }],
  ]);
  let removed = false;
  let reloaded = null;
  const context = vm.createContext({
    $: (name) => elements.get(name),
    api,
    currentSessionId: "test",
    currentExecutor: "agent",
    activeTask: null,
    loadingSession: false,
    readingImage: false,
    readingFile: false,
    codexSettingsBusy: false,
    promptImage: null,
    promptFile: { name: "notes.md", content: "Детали" },
    taskStartedAt: 0,
    pollTimer: null,
    addMessage: () => ({ remove: () => { removed = true; } }),
    loadSession: async (sid) => { reloaded = sid; },
    addEvent() {},
    resetTaskUi() {},
    showTyping() {},
    hideTyping() {},
    resizePrompt() {},
    setPromptFile: (value) => { context.promptFile = value; },
    setInterval() {},
    clearInterval() {},
    async pollEvents() {},
  });
  vm.runInContext(app.slice(start, end), context);
  return {
    context,
    send: () => context.startTask({ preventDefault() {} }),
    draft: () => elements.get("prompt").value,
    removed: () => removed,
    reloaded: () => reloaded,
  };
}

test("failed admission preserves the draft and attachment", async () => {
  const task = setupTask(async () => { throw Object.assign(new Error("Bad request"), { status: 400 }); });
  await task.send();
  assert.equal(task.draft(), "Проверь код");
  assert.equal(task.context.promptFile.name, "notes.md");
  assert.equal(task.removed(), true);
  assert.equal(task.reloaded(), null);
});

test("lost response checks the session without restarting the task", async () => {
  let requests = 0;
  const task = setupTask(async () => {
    requests++;
    throw new Error("Offline");
  });
  await task.send();
  assert.equal(requests, 1);
  assert.equal(task.reloaded(), "test");
  assert.equal(task.draft(), "Проверь код");
});

test("accepted task clears the submitted draft and attachment", async () => {
  const task = setupTask(async (_url, options) => {
    assert.equal(JSON.parse(options.body).prompt, "Проверь код\n\nФайл: notes.md\nДетали");
    return { task_id: "accepted" };
  });
  await task.send();
  assert.equal(task.draft(), "");
  assert.equal(task.context.promptFile, null);
  assert.equal(task.context.activeTask.id, "accepted");
});

test("Codex sidebar menu exports public history through the session details API", async () => {
  function element() {
    return {
      children: [], dataset: {},
      append(...children) { this.children.push(...children); },
      replaceChildren() { this.children.length = 0; },
      setAttribute() {},
    };
  }
  const list = element();
  let download;
  let markdown;
  const sessionId = "cx:demo";
  const context = vm.createContext({
    currentSessionId: sessionId,
    $: (id) => id === "session-list" ? list : { value: "" },
    document: {
      createElement: (tag) => tag === "a"
        ? { click() { download = this.download; } }
        : element(),
    },
    api: async (url) => {
      assert.equal(url, "/sessions/cx%3Ademo");
      return {
        session: { title: "Тест" },
        messages: [
          { role: "user", content: "Вопрос" },
          { role: "assistant", content: "Ответ" },
          { role: "tool", content: "Служебное событие" },
        ],
      };
    },
    Blob,
    URL: { createObjectURL(blob) { markdown = blob.text(); return "blob:test"; } },
    window: { setTimeout() {} },
  });
  vm.runInContext(app.slice(app.indexOf("let lastSessions"), app.indexOf('$("session-list").addEventListener')), context);
  context.renderSessions([{ id: sessionId, executor: "codex" }, { id: "agent", executor: "agent" }]);
  const [codex, agent] = list.children;
  assert.equal(codex.children[1].textContent, "⋯");
  assert.deepEqual(codex.children[2].children.map((item) => item.dataset.action), ["download"]);
  assert.deepEqual(agent.children[2].children.map((item) => item.dataset.action), ["fork", "rename", "download", "delete"]);
  const row = { querySelector: () => ({ firstChild: { textContent: "Тест" } }) };
  await context.handleSessionAction("download", sessionId, row);
  assert.equal(download, "agent-coder-codex-demo.md");
  assert.equal(await markdown, "# Тест\n\n## Вы\n\nВопрос\n\n## Codex\n\nОтвет\n");
});

test("keyboard resize and viewport panning keep the PWA within the visible area", () => {
  const handlers = {};
  const properties = new Map();
  const viewport = {
    scale: 1, height: 800, offsetTop: 0,
    addEventListener(name, handler) { handlers[name] = handler; },
  };
  const chat = { scrollHeight: 600, scrollTop: 200, clientHeight: 400 };
  let resizes = 0;
  vm.runInNewContext(app.slice(app.indexOf("const standaloneTouch"), app.indexOf("function resizePrompt()")), {
    window: { visualViewport: viewport, matchMedia: () => ({ matches: false }) },
    document: { documentElement: { style: { setProperty: (name, value) => properties.set(name, value) } } },
    stream: () => chat,
    resizePrompt: () => { resizes++; },
    updateScrollToBottom() {},
  });

  viewport.height = 480;
  handlers.resize();
  viewport.offsetTop = 170;
  handlers.scroll();
  assert.equal(properties.get("--visible-height"), "480px");
  assert.equal(properties.get("--visible-top"), "170px");
  assert.equal(resizes, 2);

  viewport.offsetTop = 0;
  viewport.height = 800;
  handlers.resize();
  assert.equal(properties.get("--visible-height"), "800px");
  assert.equal(properties.get("--visible-top"), "0px");
});

test("standalone touch layout leaves viewport sizing to CSS", () => {
  vm.runInNewContext(app.slice(app.indexOf("const standaloneTouch"), app.indexOf("function resizePrompt()")), {
    window: {
      matchMedia: () => ({ matches: true }),
      get visualViewport() { assert.fail("standalone layout must use CSS viewport sizing"); },
    },
  });
});
