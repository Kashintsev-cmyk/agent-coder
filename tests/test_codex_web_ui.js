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
    $("model-select").value = "another-model";
    updateCodexControls("high");
    $("model-select").value === "model-a" &&
    $("reasoning-select").value === "high" &&
    $("model-select").disabled &&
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
