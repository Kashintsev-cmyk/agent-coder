const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const { test } = require("node:test");

const source = fs.readFileSync(
  path.join(__dirname, "../agent_coder/web/app.js"),
  "utf8"
);

const start = source.indexOf("function codexSettingsAvailable()");
const end = source.indexOf("async function loadSession(", start);
assert.ok(start >= 0 && end > start);

function setup() {
  const elements = new Map();
  const context = vm.createContext({
    console,
    currentExecutor: "codex",
    currentSessionId: "cx:test",
    codexSession: {
      model: "model-a",
      reasoning_effort: "low",
      profile: "default",
      model_inherited: true,
      revision: 7,
      effective_model_settings: {
        model: "model-a",
        effort: "low",
      },
    },
    codexCatalog: {
      choices: [{
        model: "model-a",
        efforts: ["low", "high"],
        default_effort: "low",
      }],
    },
    codexSettingsBusy: false,
    codexSyncBusy: false,
    codexHistoryRevision: null,
    currentWrite: false,
    activeTask: null,
    loadingSession: false,
    loadVersion: 1,
    document: { hidden: false },
    Option: function(text, value) {
      this.textContent = text;
      this.value = value;
    },
    $: id => {
      if (!elements.has(id)) {
        elements.set(id, {
          value: "",
          disabled: false,
          textContent: "",
          classList: { contains: () => true },
          replaceChildren(...options) {
            this.options = options;
            this.value = options[0]?.value || "";
          },
        });
      }
      return elements.get(id);
    },
    renderSettingPills() {},
    renderSessions() {},
  });

  vm.runInContext(source.slice(start, end), context);
  return context;
}

const cases = [
  ["Valid settings snapshot", `
    codexSnapshotValid(codexSession)
  `],
  ["Missing revision blocks saving", `
    delete codexSession.revision;
    updateCodexControls();
    $("codex-model-save").disabled
  `],
  ["Invalid revision rejected", `
    codexSession.revision = -1;
    !codexSnapshotValid(codexSession)
  `],
  ["Missing settings snapshot blocks saving", `
    delete codexSession.effective_model_settings;
    updateCodexControls();
    $("codex-model-save").disabled
  `],
  ["Explicit automatic settings snapshot accepted", `
    codexSession.effective_model_settings = {
      model: null, effort: null
    };
    codexSnapshotValid(codexSession)
  `],
  ["Inherited model label", `
    codexModelLabel(codexSession).includes("из профиля")
  `],
  ["One-time effort label", `
    codexModelLabel({
      ...codexSession,
      next_model_settings: {effort: "high"}
    }).includes("следующая: high")
  `],
  ["Automatic model label", `
    codexModelLabel({model: "CLI"}).includes("Авто (CLI)")
  `],
  ["Idle synchronization allowed", `
    codexSyncAllowed() === true
  `],
  ["Hidden tab blocks synchronization", `
    document.hidden = true;
    !codexSyncAllowed()
  `],
  ["Active task blocks synchronization", `
    activeTask = {id: "task"};
    !codexSyncAllowed()
  `],
  ["Settings save blocks synchronization", `
    codexSettingsBusy = true;
    !codexSyncAllowed()
  `],
  ["Open settings panel blocks synchronization", `
    $("settings-panel").classList.contains = () => false;
    !codexSyncAllowed()
  `],
  ["Other executor blocks synchronization", `
    currentExecutor = "agent";
    !codexSyncAllowed()
  `],
  ["One-time effort preserves current model", `
    $("codex-model-action").value = "once";
    $("codex-model-select").value = "another-model";
    updateCodexControls("high");
    $("codex-model-select").value === "model-a" &&
    $("reasoning-select").value === "high" &&
    $("codex-model-select").disabled &&
    !$("codex-model-save").disabled
  `],
  ["Active task blocks saving settings", `
    activeTask = {id: "task"};
    updateCodexControls("high");
    $("codex-model-save").disabled
  `],
  ["Metadata update removes consumed override", `
    codexSession.next_model_settings = {effort: "high"};
    applyCodexSessionMetadata({
      ...codexSession,
      next_model_settings: null,
      reasoning_effort: "low"
    });
    !$("current-session-scope").textContent.includes("следующая:") &&
    $("reasoning-select").value === "low"
  `],
];

for (const [name, code] of cases) {
  test(name, () => {
    assert.ok(vm.runInContext(code, setup()));
  });
}


test("Conflict blocks repeated save", async () => {
  const ctx = setup();
  const requests = [];

  ctx.api = async (url, options) => {
    requests.push({url, options});
    const error = new Error("Stale model settings");
    error.status = 409;
    throw error;
  };

  await vm.runInContext(`
    $("codex-model-action").value = "set";
    $("codex-model-select").value = "model-a";
    updateCodexControls("high");
    saveCodexControls();
  `, ctx);

  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/codex/settings");

  const payload = JSON.parse(requests[0].options.body);

  assert.equal(payload.expected_revision, 7);
  assert.deepEqual(payload.expected_settings, {
    model: "model-a",
    effort: "low",
  });
  assert.equal(payload.effort, "high");

  assert.equal(ctx.codexCatalog, null);
  assert.equal(ctx.codexSettingsBusy, false);
  assert.equal(ctx.$("codex-model-save").disabled, true);

  assert.match(
    ctx.$("codex-model-status").textContent,
    /Закройте и снова откройте/
  );

  await vm.runInContext("saveCodexControls()", ctx);
  assert.equal(requests.length, 1);
});

test("Opening settings refreshes the snapshot", async () => {
  const ctx = setup();
  const requests = [];
  const catalog = ctx.codexCatalog;

  ctx.api = async url => {
    requests.push(url);

    if (url === "/sessions") {
      return [{
        ...ctx.codexSession,
        id: "cx:test",
        executor: "codex",
        revision: 8,
        reasoning_effort: "high",
        effective_model_settings: {
          model: "model-a",
          effort: "high",
        },
      }];
    }

    if (url === "/codex/models") {
      return {...catalog, profile: "default", live: true};
    }

    throw new Error("Unexpected API request");
  };

  await vm.runInContext("loadCodexControls()", ctx);

  assert.deepEqual(requests, ["/sessions", "/codex/models"]);
  assert.equal(ctx.codexSession.revision, 8);
  assert.equal(ctx.codexSession.effective_model_settings.effort, "high");
  assert.equal(ctx.$("reasoning-select").value, "high");
  assert.equal(ctx.codexSettingsBusy, false);
  assert.equal(ctx.$("codex-model-save").disabled, false);
});

test("Missing session blocks editing without catalog request", async () => {
  const ctx = setup();
  const requests = [];

  ctx.api = async url => {
    requests.push(url);
    return [];
  };

  await vm.runInContext("loadCodexControls()", ctx);

  assert.deepEqual(requests, ["/sessions"]);
  assert.equal(ctx.codexCatalog, null);
  assert.equal(ctx.codexSettingsBusy, false);
  assert.equal(ctx.$("codex-model-save").disabled, true);
});

test("Late metadata response cannot overwrite another session", async () => {
  const ctx = setup();
  let resolve;

  ctx.api = () => new Promise(done => {
    resolve = done;
  });

  const pending = vm.runInContext("loadCodexControls()", ctx);

  ctx.currentSessionId = "cx:other";
  ctx.loadVersion += 1;

  const other = {
    ...ctx.codexSession,
    revision: 99,
  };

  ctx.codexSession = other;

  resolve([{
    id: "cx:test",
    executor: "codex",
    revision: 8,
    effective_model_settings: {
      model: "model-a",
      effort: "high",
    },
  }]);

  await pending;

  assert.equal(ctx.codexSession, other);
  assert.equal(ctx.codexSession.revision, 99);
  assert.equal(ctx.codexSettingsBusy, false);
});


test("Active Telegram task triggers recovery", async () => {
  const ctx = setup();
  const loaded = [];

  ctx.api = async () => [{
    ...ctx.codexSession,
    id: "cx:test",
    executor: "codex",
    active_task_id: "cx:runtime:task-a",
  }];

  ctx.loadSession = async id => loaded.push(id);

  await vm.runInContext("syncCodexMetadata()", ctx);

  assert.deepEqual(loaded, ["cx:test"]);
  assert.equal(ctx.codexSyncBusy, false);
});

test("Active Web Job triggers recovery", async () => {
  const ctx = setup();
  const loaded = [];

  ctx.api = async () => [{
    ...ctx.codexSession,
    id: "cx:test",
    executor: "codex",
    active_task_id: "cx:web-job",
  }];

  ctx.loadSession = async id => loaded.push(id);

  await vm.runInContext("syncCodexMetadata()", ctx);

  assert.deepEqual(loaded, ["cx:test"]);
});

test("Idle session updates metadata without reload", async () => {
  const ctx = setup();
  const loaded = [];

  ctx.api = async () => [{
    ...ctx.codexSession,
    id: "cx:test",
    executor: "codex",
    active_task_id: null,
    revision: 8,
  }];

  ctx.loadSession = async id => loaded.push(id);

  await vm.runInContext("syncCodexMetadata()", ctx);

  assert.deepEqual(loaded, []);
  assert.equal(ctx.codexSession.revision, 8);
});

test("Late active task response cannot reload another session", async () => {
  const ctx = setup();
  const loaded = [];
  let resolve;

  ctx.api = () => new Promise(done => {
    resolve = done;
  });

  ctx.loadSession = async id => loaded.push(id);

  const pending = vm.runInContext("syncCodexMetadata()", ctx);

  ctx.currentSessionId = "cx:other";
  ctx.loadVersion += 1;

  resolve([{
    id: "cx:test",
    executor: "codex",
    active_task_id: "cx:runtime:task-a",
  }]);

  await pending;

  assert.deepEqual(loaded, []);
  assert.equal(ctx.currentSessionId, "cx:other");
  assert.equal(ctx.codexSyncBusy, false);
});

test("Concurrent metadata synchronization is blocked", async () => {
  const ctx = setup();
  let requests = 0;
  let resolve;

  ctx.api = () => {
    requests += 1;
    return new Promise(done => {
      resolve = done;
    });
  };

  const pending = vm.runInContext("syncCodexMetadata()", ctx);

  await vm.runInContext("syncCodexMetadata()", ctx);

  assert.equal(requests, 1);

  resolve([]);
  await pending;

  assert.equal(ctx.codexSyncBusy, false);
});

test("Metadata synchronization retries after network failure", async () => {
  const ctx = setup();
  const loaded = [];
  let requests = 0;

  ctx.console = {warn() {}};

  ctx.api = async () => {
    requests += 1;

    if (requests === 1) {
      throw new Error("Network unavailable");
    }

    return [{
      ...ctx.codexSession,
      id: "cx:test",
      executor: "codex",
      active_task_id: "cx:runtime:task-a",
    }];
  };

  ctx.loadSession = async id => loaded.push(id);

  await vm.runInContext("syncCodexMetadata()", ctx);

  assert.equal(ctx.codexSyncBusy, false);
  assert.deepEqual(loaded, []);

  await vm.runInContext("syncCodexMetadata()", ctx);

  assert.equal(requests, 2);
  assert.deepEqual(loaded, ["cx:test"]);
  assert.equal(ctx.codexSyncBusy, false);
});


function setupHistory() {
  const ctx = setup();
  const nodes = [];
  const requests = [];

  ctx.codexHistoryRevision = "rev-1";

  ctx.stream = () => ({
    querySelectorAll: () => nodes.filter(node =>
      node.dataset?.requestId && node.dataset?.messageRole
    ),
  });

  ctx.addMessage = (role, content, requestId) => {
    const node = {
      dataset: {
        requestId,
        messageRole: role,
      },
      content,
    };
    nodes.push(node);
    return node;
  };

  ctx.api = async url => {
    requests.push(url);
    return {
      session: {
        ...ctx.codexSession,
        id: "cx:test",
        executor: "codex",
        history_revision: "rev-2",
      },
      messages: [
        {request_id: "r1", role: "user", content: "Prompt"},
        {request_id: "r1", role: "assistant", content: "Answer"},
      ],
    };
  };

  const sync = revision => {
    ctx.targetRevision = revision;
    return vm.runInContext(
      'syncCodexHistory({history_revision: targetRevision}, "cx:test", 1)',
      ctx
    );
  };

  return {ctx, nodes, requests, sync};
}

test("Unchanged history revision skips detail request", async () => {
  const {requests, sync} = setupHistory();

  await sync("rev-1");

  assert.equal(requests.length, 0);
});

test("Missing history revision skips detail request", async () => {
  const {requests, sync} = setupHistory();

  await sync(null);

  assert.equal(requests.length, 0);
});

test("Changed history revision loads messages", async () => {
  const {ctx, nodes, requests, sync} = setupHistory();

  await sync("rev-2");

  assert.deepEqual(requests, ["/sessions/cx%3Atest"]);
  assert.equal(nodes.length, 2);
  assert.equal(ctx.codexHistoryRevision, "rev-2");
});

test("Repeated history synchronization avoids duplicates", async () => {
  const {ctx, nodes, sync} = setupHistory();

  await sync("rev-2");
  ctx.codexHistoryRevision = null;
  await sync("rev-2");

  assert.equal(nodes.length, 2);
});

test("Identical text with distinct request IDs is preserved", () => {
  const {ctx, nodes} = setupHistory();

  vm.runInContext(`
    mergeCodexHistory([
      {request_id: "r1", role: "user", content: "Same"},
      {request_id: "r2", role: "user", content: "Same"},
    ])
  `, ctx);

  assert.equal(nodes.length, 2);
  assert.equal(nodes[0].dataset.requestId, "r1");
  assert.equal(nodes[1].dataset.requestId, "r2");
});

test("History merge preserves existing reasoning nodes", async () => {
  const {nodes, sync} = setupHistory();

  const reasoning = {type: "reasoning", content: "Summary"};
  nodes.push(reasoning);

  await sync("rev-2");

  assert.equal(nodes[0], reasoning);
  assert.equal(nodes.length, 3);
});

test("History merge preserves existing full assistant answer", async () => {
  const {ctx, nodes, sync} = setupHistory();

  ctx.addMessage("user", "Prompt", "r1");
  const answer = ctx.addMessage(
    "assistant", "Full streamed answer", "r1"
  );

  await sync("rev-2");

  assert.equal(nodes.length, 2);
  assert.equal(nodes[1], answer);
  assert.equal(answer.content, "Full streamed answer");
});

test("History error preserves messages and loaded revision", async () => {
  const {ctx, nodes, sync} = setupHistory();

  ctx.addMessage("user", "Existing", "r0");

  ctx.api = async () => ({
    history_error: true,
    session: {id: "cx:test", history_revision: null},
    messages: [],
  });

  await sync("rev-2");

  assert.equal(nodes.length, 1);
  assert.equal(ctx.codexHistoryRevision, "rev-1");
});

test("Late history response cannot change another session", async () => {
  const {ctx, nodes, sync} = setupHistory();

  let resolve;
  ctx.api = () => new Promise(done => {
    resolve = done;
  });

  const pending = sync("rev-2");

  ctx.currentSessionId = "cx:other";
  ctx.loadVersion += 1;

  resolve({
    session: {
      id: "cx:test",
      history_revision: "rev-2",
    },
    messages: [
      {request_id: "r1", role: "user", content: "Old"},
    ],
  });

  await pending;

  assert.equal(nodes.length, 0);
  assert.equal(ctx.codexHistoryRevision, "rev-1");
});

test("History synchronization retries after network failure", async () => {
  const {ctx, nodes, sync} = setupHistory();
  const originalApi = ctx.api;

  ctx.api = async () => {
    throw new Error("Network unavailable");
  };

  await assert.rejects(sync("rev-2"), /Network unavailable/);

  assert.equal(ctx.codexHistoryRevision, "rev-1");
  assert.equal(nodes.length, 0);

  ctx.api = originalApi;

  await sync("rev-2");

  assert.equal(nodes.length, 2);
  assert.equal(ctx.codexHistoryRevision, "rev-2");
});

test("History response cannot merge during an active task", async () => {
  const {ctx, nodes, sync} = setupHistory();

  let resolve;
  ctx.api = () => new Promise(done => {
    resolve = done;
  });

  const pending = sync("rev-2");
  ctx.activeTask = {id: "new-task"};

  resolve({
    session: {
      id: "cx:test",
      history_revision: "rev-2",
    },
    messages: [
      {request_id: "r1", role: "user", content: "Old"},
    ],
  });

  await pending;

  assert.equal(nodes.length, 0);
  assert.equal(ctx.codexHistoryRevision, "rev-1");
});

test("History merge ignores malformed messages", () => {
  const {ctx, nodes} = setupHistory();

  vm.runInContext(`
    mergeCodexHistory([
      {role: "user", content: "Missing ID"},
      {request_id: "r1", role: "invalid", content: "Bad role"},
      {request_id: "r2", role: "user", content: 123},
      {request_id: "r3", role: "user", content: "Valid"},
    ])
  `, ctx);

  assert.equal(nodes.length, 1);
  assert.equal(nodes[0].dataset.requestId, "r3");
});


function setupPolling() {
  const ctx = setup();
  const notices = [];
  const cleared = [];
  const requests = [];

  Object.assign(ctx, {
    activeTask: {id: "cx:task-a", after: 0},
    polling: false,
    pollTimer: 123,
    taskPhase: "",
    codexHistoryRevision: "rev-1",
    addEvent: (type, text) => notices.push({type, text}),
    clearInterval: id => cleared.push(id),
    hideTyping() {},
    updateTyping() {},
    showTaskDetails() {},
    showCodexSnapshot() {},
    syncCodexMetadata: async () => {},
    console: {warn() {}},
  });

  ctx.$("send").disabled = true;
  ctx.$("codex-cancel").classList.add = () => {};

  ctx.api = async url => {
    requests.push(url);
    return {status: "running", events: []};
  };

  const begin = source.indexOf("async function pollEvents()");
  const finish = source.indexOf(
    'window.addEventListener("online", resumeConnection);',
    begin
  );

  assert.ok(begin >= 0 && finish > begin);
  vm.runInContext(source.slice(begin, finish), ctx);

  const poll = () => vm.runInContext("pollEvents()", ctx);

  return {ctx, notices, cleared, requests, poll};
}

test("Network failure preserves active task", async () => {
  const {ctx, notices, poll} = setupPolling();
  const task = ctx.activeTask;

  ctx.api = async () => {
    throw new Error("Offline");
  };

  await poll();

  assert.equal(ctx.activeTask, task);
  assert.equal(ctx.$("send").disabled, true);
  assert.equal(task.connectionLost, true);
  assert.equal(ctx.$("status").className, "status reconnecting");
  assert.equal(ctx.$("status").textContent, "Нет связи");
  assert.equal(notices.length, 1);
  assert.equal(ctx.polling, false);
});

test("Repeated connection failures do not flood chat", async () => {
  const {ctx, notices, poll} = setupPolling();

  ctx.api = async () => {
    throw new Error("Offline");
  };

  await poll();
  await poll();
  await poll();

  assert.equal(notices.length, 1);
});

test("Successful polling restores connection state", async () => {
  const {ctx, notices, poll} = setupPolling();

  ctx.activeTask.connectionLost = true;

  await poll();

  assert.equal(ctx.activeTask.connectionLost, false);
  assert.equal(ctx.$("status").className, "status running");
  assert.equal(notices.length, 1);
  assert.match(notices[0].text, /восстановлено/);
});

test("HTTP 404 releases unavailable Codex task", async () => {
  const {ctx, notices, cleared, poll} = setupPolling();
  let synced = 0;

  ctx.syncCodexMetadata = async () => { synced++; };

  ctx.api = async () => {
    throw Object.assign(new Error("Not found"), {status: 404});
  };

  await poll();

  assert.equal(ctx.activeTask, null);
  assert.equal(ctx.pollTimer, null);
  assert.equal(ctx.$("send").disabled, false);
  assert.equal(ctx.codexHistoryRevision, null);
  assert.equal(synced, 1);
  assert.deepEqual(cleared, [123]);
  assert.equal(notices.length, 1);
});

test("HTTP 503 preserves task for retry", async () => {
  const {ctx, cleared, poll} = setupPolling();
  const task = ctx.activeTask;

  ctx.api = async () => {
    throw Object.assign(new Error("Unavailable"), {status: 503});
  };

  await poll();

  assert.equal(ctx.activeTask, task);
  assert.equal(ctx.$("send").disabled, true);
  assert.equal(cleared.length, 0);
});

test("Malformed polling response preserves task", async () => {
  const {ctx, notices, poll} = setupPolling();
  const task = ctx.activeTask;

  ctx.api = async () => ({});

  await poll();

  assert.equal(ctx.activeTask, task);
  assert.equal(notices.length, 1);
});

test("Late polling response cannot affect another task", async () => {
  const {ctx, notices, poll} = setupPolling();
  let resolve;

  ctx.api = () => new Promise(done => { resolve = done; });

  const pending = poll();

  const replacement = {id: "cx:task-b", after: 0};
  ctx.activeTask = replacement;

  resolve({status: "completed", events: []});
  await pending;

  assert.equal(ctx.activeTask, replacement);
  assert.equal(notices.length, 0);
  assert.equal(ctx.polling, false);
});

test("Resume connection polls active task", () => {
  const {ctx} = setupPolling();
  let called = 0;

  ctx.pollEvents = async () => { called++; };

  vm.runInContext("resumeConnection()", ctx);

  assert.equal(called, 1);
});

test("Resume connection synchronizes idle session", () => {
  const {ctx} = setupPolling();
  let called = 0;

  ctx.activeTask = null;
  ctx.syncCodexMetadata = async () => { called++; };

  vm.runInContext("resumeConnection()", ctx);

  assert.equal(called, 1);
});

test("Hidden PWA does not trigger resume polling", () => {
  const {ctx} = setupPolling();
  let called = 0;

  ctx.document.hidden = true;
  ctx.pollEvents = async () => { called++; };

  vm.runInContext("resumeConnection()", ctx);

  assert.equal(called, 0);
});
