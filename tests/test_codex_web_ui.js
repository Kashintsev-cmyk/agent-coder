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
