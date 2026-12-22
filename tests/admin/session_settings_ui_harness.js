window.location = { pathname: "/sessions/ordinary", search: "", assign() {} };
const sessionStorage = { getItem() {}, setItem() {}, removeItem() {} };
// SHIPPED_BACKEND_MISSING_ITEMS
if (process.argv[2] === "stored_model_without_speed") {
  document.body.dataset.backendName = "Antigravity";
  document.body.dataset.missingItems = "speed catch-up";
}
let statusError = false;
document.querySelector("#status").classList.toggle = (_name, value) => { statusError = value; };
Object.defineProperty(document.querySelector("#sessions-body"), "rows", {
  get() { return this.querySelectorAll("tr"); },
});
window.prompt = () => { throw new Error("Configuration must use the drawer"); };
let discardConfirmed = true;
const discardPrompts = [];
confirmResponder = (message) => { discardPrompts.push(message); return discardConfirmed; };
const windowListeners = new Map();
window.addEventListener = (name, callback) => windowListeners.set(name, callback);
const baseSettings = {
  turn_settings: { model_id: "model-one", effort_id: "high", service_tier_id: "priority" },
  reaction_pulse_enabled: true, progress_card_enabled: false, process_enabled: true, completion_mention_enabled: true,
  message_context_mode: "catch-up",
  progress_card_settings: { show_commentary: true, show_operations: true, show_plan: true,
    commentary_limit: 4, operation_limit: 8, commentary_max_chars: 160, operation_max_chars: 120,
    organization: "content" },
};
const globalProgress = { ...baseSettings.progress_card_settings, commentary_limit: 7,
  operation_limit: 15, organization: "time" };
const catalog = [
  { id: "model-one", display_name: "<b>Model one</b>", default_effort_id: "medium",
    default_service_tier_id: "default", is_default: true,
    efforts: [{ id: "medium" }, { id: "high" }],
    service_tiers: [{ id: "default", name: "Standard" }, { id: "priority", name: "Fast" }] },
  { id: "model-two", display_name: "Model two", default_effort_id: "low",
    default_service_tier_id: "priority",
    efforts: [{ id: "low" }, { id: "high" }],
    service_tiers: [{ id: "default", name: "Standard" }, { id: "priority", name: "Fast" }] },
];
let models = structuredClone(catalog);
let catalogError = null;
let optionsFailure = false;
let globalFailure = false;
let listFailure = false;
let postFailure = false;
let optionsGate = null;
let postGate = null;
let generation = 0;
const gets = [];
const posts = [];
const grant = (id) => fixtureAction("sessions.configure", {
  csrfToken: id + "-csrf-" + generation, actionToken: id + "-once-" + generation,
  resource: "binding", targetId: id, scopeKey: "cli_test:group:oc_group",
});
const fixtureSession = (id, settings = baseSettings, extra = {}) => ({
  bindingId: id, shortId: id.slice(-8), projectAlias: "netizen",
  scopeKey: "cli_test:group:oc_group", scopeKind: "group", chatMode: "group",
  sessionType: "message", chatId: "oc_group", topicId: null,
  chatOpenUrl: "https://applink.feishu.cn/client/chat/open?openChatId=oc_group",
  nativeThreadId: "native-" + id, nativeTitle: "<b>Exact Session</b>",
  pointerState: "current", catalogState: "active", updatedAt: 1900000000,
  runtime: { primaryStatus: "idle", primaryStatusResolution: "resolved" },
  sessionSettings: structuredClone(settings), ...extra,
});
let serverSessions = [fixtureSession("binding-exact")];
function paused(gate, result) {
  return new Promise((resolve, reject) => {
    gate.resolve = () => resolve(result);
    gate.reject = (message) => reject(new Error(message));
  });
}
async function fixtureResponse(path, options = {}) {
  if (options.method === "POST") {
    assert.equal(path, "/api/v1/sessions/configure");
    assert.equal(options.headers["Content-Type"], "application/json");
    const body = JSON.parse(options.body);
    posts.push({ path, body });
    if (body.sessionSettings.turn_settings?.effort_id === "") throw new Error("模型、思考强度和速度 ID 必须是非空字符串。");
    if (postGate) return paused(postGate, { message: "已保存 exact 会话配置" });
    if (postFailure) throw new Error("配置已变化");
    serverSessions.find((session) => session.bindingId === body.target.targetId).sessionSettings =
      structuredClone(body.sessionSettings);
    return { message: "已保存 exact 会话配置" };
  }
  gets.push(path);
  if (path.startsWith("/api/v1/projects/options?")) return { items: [{ alias: "netizen", enabled: true }], nextCursor: null };
  if (path === "/api/v1/progress-card/settings") {
    if (globalFailure) throw new Error("全局配置读取失败");
    return { settings: structuredClone(globalProgress) };
  }
  if (path === "/api/v1/sessions/options") {
    if (optionsFailure) throw new Error("目录读取失败");
    const result = { models: catalogError ? [] : structuredClone(models), model_catalog_error: catalogError };
    return optionsGate ? paused(optionsGate, result) : result;
  }
  assert(path.startsWith("/api/v1/sessions?"), "Unexpected endpoint: " + path);
  if (listFailure) throw new Error("Sessions 暂时不可用");
  generation += 1;
  return { items: serverSessions.map((session) => ({
    ...structuredClone(session), actions: { configure: grant(session.bindingId) },
  })), nextCursor: "page-three" };
}
async function fetch(path, options = {}) {
  // Full-page bootstrap also loads the profile, outside this feature's request log.
  if (path === "/api/v1/identity") return { ok: true, status: 200,
    json: async () => ({ openId: "fixture-admin", name: "管理员" }) };
  try {
    const data = await fixtureResponse(path, options);
    return { ok: true, status: 200, json: async () => data };
  } catch (error) {
    return { ok: false, status: error.status || 400, json: async () => ({ message: error.message }) };
  }
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
// SHIPPED_SESSION_SETTINGS_CONTROLLER
const field = sessionSettingsInput;
function configureButton(id = "binding-exact") {
  return rowByIdentity("#sessions-body", "bindingId", id).querySelectorAll("button")
    .find((button) => button.textContent === "配置");
}
async function openFromList(id = "binding-exact") {
  const button = configureButton(id);
  button.focus();
  button.click();
  await flush();
  return button;
}
function change(name, value) {
  if (name === "progress") field(name).value = value ? "card" : "message";
  else if (["reactions", "process", "completion-mention"].includes(name) || name.startsWith("progress-show-")) field(name).checked = value;
  else field(name).value = value;
  field(name).dispatch("change");
}
async function submit() {
  const event = field("editor").dispatch("submit");
  assert(event.prevented);
  await flush();
}
function assertPageRetained(page) {
  assert.deepEqual(sessionLists.session.snapshot().page, page);
  const query = new URL(gets.filter((path) => path.startsWith("/api/v1/sessions?")).at(-1), "http://admin").searchParams;
  assert.equal(query.get("cursor"), page.cursor);
  assert.deepEqual(query.getAll("inventoryState"), ["active"]);
  assert.equal(query.get("project"), "netizen");
}
const cases = {
  async session_tool_help() {
    // Python states the expected line counts for each declared capability set.
    const shown = (id) => [...document.querySelectorAll(`#session-access-${id}-tools li`)].filter((node) => !node.hidden).length;
    assert.deepEqual({
      switch: shown("help"), discovery: shown("discovery"), readSend: shown("readSend"),
      itemNote: !document.querySelector("#session-access-item-range-note").hidden,
    }, expectedSessionToolHelp);
  },
  async stored_model_without_speed() {
    serverSessions[0].sessionSettings.turn_settings = null;
    await loadSessions();
    assert.match(document.querySelector("#sessions-body").textContent, /继承 Antigravity/);
    await openFromList();
    assert(!field("model").closest("label").hidden);
    assert(field("tier").closest("label").hidden);
    change("model", "model-two");
    change("effort", "high");
    await saveSessionSettings({preventDefault() {}});
    assert.deepEqual(posts[0].body.sessionSettings.turn_settings,
      {model_id: "model-two", effort_id: "high", service_tier_id: "default"});
    const row = document.querySelector("#sessions-body").textContent;
    assert.match(row, /model-two.*推理 high/);
    assert(!row.includes("速度"));
    models.push({ id: "plain", display_name: "Plain", default_effort_id: "原生默认",
      efforts: [{ id: "原生默认" }], service_tiers: [] });
    await openFromList();
    change("model", "plain");
    assert.equal(field("effort").value, "原生默认");
    assert.equal(field("effort").querySelectorAll("option")[0].textContent, "默认");
    await submit();
    assert.equal(posts.at(-1).body.sessionSettings.turn_settings.effort_id, "原生默认");
    assert.match(document.querySelector("#sessions-body").textContent, /plain.*推理 默认/);
    catalogError = "模型目录暂时不可用";
    await openFromList();
    assert.match(field("effort").querySelectorAll("option")[0].textContent, /^默认（保留/);
  },
  async localized_presentation() {
    const runtimeCell = document.createElement("td");
    for (const status of knownRuntimeStates) {
      updateRuntimeCell(runtimeCell, { primaryStatus: status, primaryStatusResolution: "local" });
      const label = runtimeCell.querySelector(".runtime-primary").textContent;
      assert.match(label, /[\u4e00-\u9fff]/, `missing Chinese label for ${status}`);
      assert.notEqual(label, status);
      updateRuntimeCell(runtimeCell, { primaryStatus: status, primaryStatusResolution: "deferred" });
      assert(runtimeCell.textContent.includes(label), "uncertainty retains the localized status");
      assert.match(runtimeCell.textContent, /待确认/);
    }
    for (const status of knownSubscriptionStates) {
      updateRuntimeCell(runtimeCell, { primaryStatus: "idle", primaryStatusResolution: "resolved", subscriptionState: status });
      const label = runtimeCell.querySelector(".runtime-subscription").textContent.replace(/^订阅：/, "");
      assert.match(label, /[\u4e00-\u9fff]/, `missing Chinese subscription label for ${status}`);
      assert.notEqual(label, status);
    }
    updateRuntimeCell(runtimeCell, { primaryStatus: "future-status", primaryStatusResolution: "local", subscriptionState: "future-subscription" });
    assert.equal(runtimeCell.querySelector(".runtime-primary").textContent, "future-status");
    assert(runtimeCell.textContent.includes("future-subscription"));
    updateRuntimeCell(runtimeCell, { primaryStatusResolution: "archived", subscriptionState: "subscribed" });
    assert.equal(runtimeCell.querySelector(".runtime-primary").textContent, "—");
    assert.equal(runtimeCell.querySelector(".runtime-subscription"), null);
    assert.equal(catalogStateLabel("active"), document.querySelector("#session-inventory-state").querySelectorAll("option").find((option) => option.value === "active").textContent);
    assert.equal(catalogStateLabel("lazy"), document.querySelector("#session-inventory-state").querySelectorAll("option").find((option) => option.value === "lazy").textContent);
    assert.equal(catalogStateLabel("future-catalog"), "future-catalog");

    const namedModels = structuredClone(catalog);
    namedModels[0].efforts.find((item) => item.id === "high").display_name = "高强度";
    const snapshot = structuredClone(baseSettings);
    const summary = sessionConfigurationSummary(baseSettings, namedModels);
    assert.match(summary, /补齐未读上下文.*model-one.*推理 高强度.*速度 Fast/);
    assert.match(sessionConfigurationSummary(baseSettings, []), /推理 high.*速度 priority/);
    assert.match(sessionConfigurationSummary({ ...baseSettings, turn_settings: null }), /继承 Codex/);
    assert.match(sessionConfigurationSummary({ ...baseSettings, message_context_mode: "future-context" }), /future-context/);
    assert(scheduleSessionSummary(baseSettings, namedModels).startsWith(summary));
    assert.deepEqual(baseSettings, snapshot, "display never rewrites saved settings");
    models = namedModels;
    await loadSessions();
    await openFromList();
    assert.match(field("effort").textContent, /高强度/);
    field("cancel").click(); await flush();
    await loadSessions();
    assert(document.querySelector("#sessions-body").textContent.includes(sessionConfigurationSummary(baseSettings, [])), "opening the catalog must not change list labels");
    const row = document.createElement("tr");
    defaultSettingsCell(row, baseSettings, null);
    assert(row.textContent.includes(sessionConfigurationSummary(baseSettings, [])), "defaults always show stable IDs");
    assert.equal(posts.length, 0);
  },
  async entry_and_complete_save() {
    await loadSessions();
    assert.match(document.querySelector("#sessions-body").textContent,
      /补齐未读上下文.*model-one.*推理 high.*速度 priority/);
    const page = structuredClone(sessionLists.session.snapshot().page);
    const session = sessionLists.session.snapshot().items[0];
    const action = structuredClone(session.actions.configure);
    await openFromList();
    assert(field("drawer").open);
    assert.equal(field("drawer").getAttribute("aria-labelledby"), "session-settings-title");
    assert.equal(field("drawer").getAttribute("aria-describedby"), "session-settings-identity");
    assert.equal(field("editor").hidden, false);
    assert.equal(document.activeElement, field("model"));
    assert.match(field("identity").textContent, /<b>Exact Session<\/b>/);
    assert.equal(field("identity").querySelector("b"), null);
    assert.equal(field("model").querySelector("b"), null);
    assert.deepEqual(sessionSettingsEditor.settings, baseSettings);
    assert.equal(field("model").value, "model-one");
    assert.equal(field("effort").value, "high");
    assert.equal(field("tier").value, "priority");
    assert.equal(field("reactions").checked, true);
    assert.equal(field("progress").value, "message");
    assert.equal(field("completion-mention").checked, true);
    assert.equal(field("context").value, "catch-up");
    assert.deepEqual(gets.filter((path) => path === "/api/v1/sessions/options"), ["/api/v1/sessions/options"]);
    assert.equal(field("process").checked, true);
    change("process", false);
    assert.equal(field("process").checked, false, "rendering shows the saved choice");
    assert(sessionSettingsHasChanges());
    assert(field("progress-settings").hidden);
    assert(field("progress-source").hidden);
    assert(field("progress-reset").hidden);
    change("process", true);
    assert(!sessionSettingsHasChanges());
    assert(!field("progress-settings").hidden);
    change("process", false);
    change("model", "model-two");
    assert.deepEqual(sessionSettingsEditor.settings.turn_settings,
      { model_id: "model-two", effort_id: "low", service_tier_id: "priority" });
    change("effort", "high");
    change("tier", "default");
    change("reactions", false);
    change("progress", true);
    change("completion-mention", false);
    change("context", "current-only");
    assert.deepEqual(session.sessionSettings, baseSettings);
    await submit();
    assert.equal(posts.length, 1);
    assert.deepEqual(posts[0].body, actionPayload(action, { sessionSettings: {
      turn_settings: { model_id: "model-two", effort_id: "high", service_tier_id: "default" },
      reaction_pulse_enabled: false, progress_card_enabled: true, process_enabled: false, completion_mention_enabled: false,
      message_context_mode: "current-only", progress_card_settings: baseSettings.progress_card_settings,
    } }));
    assert.equal(field("drawer").open, false);
    assert.equal(field("editor").hidden, true);
    assert.equal(sessionSettingsEditor, null);
    assert.equal(document.activeElement, configureButton());
    assert.match(statusNode.textContent, /已保存/);
    assert.equal(statusError, false);
    assert.match(document.querySelector("#sessions-body").textContent,
      /当前消息.*model-two.*推理 high.*速度 default/);
    assertPageRetained(page);
  },
  async progress_card_configuration() {
    serverSessions[0].sessionSettings.progress_card_enabled = true;
    await loadSessions();
    await openFromList();
    assert.equal(field("progress-settings").hidden, false);
    assert.equal(field("progress-organization").value, "content");
    assert.equal(hasUnsavedEditors(), false);
    change("progress-organization", "time");
    assert.equal(hasUnsavedEditors(), true);
    change("progress-organization", "content");
    assert.equal(hasUnsavedEditors(), false);
    change("progress-organization", "time");
    for (const [name, maximum] of [["commentary-limit", 8], ["operation-limit", 16],
      ["commentary-max-chars", 320], ["operation-max-chars", 240]]) {
      const node = field(`progress-${name}`);
      assert.equal(node.getAttribute("min"), "1");
      assert.equal(node.getAttribute("max"), String(maximum));
      assert.equal(node.getAttribute("step"), "1");
      for (const invalid of ["", "0", "1.5", String(maximum + 1)]) {
        change(`progress-${name}`, invalid);
        assert.equal(field("save").disabled, true);
        change("process", false);
        assert.equal(field("progress-error").hidden, false);
        assert.equal(field("progress-settings").hidden, false, "an invalid detail stays editable");
        assert.equal(field("save").disabled, true);
        change("process", true);
        await submit();
        assert.equal(posts.length, 0, "invalid capacity never consumes the save action");
      }
      change(`progress-${name}`, String(maximum));
      assert.equal(field("save").disabled, false);
      assert.equal(field("progress-error").hidden, true);
    }
    for (const [name, capacity] of [["commentary", "commentary"], ["operations", "operation"], ["plan", null]]) {
      change(`progress-show-${name}`, false);
      if (capacity) assert.equal(field(`progress-${capacity}-capacity`).hidden, true);
    }
    const configured = structuredClone(sessionSettingsEditor.settings.progress_card_settings);
    assert.equal(sessionSettingsEditor.settings.progress_card_enabled, true);
    change("progress", false);
    assert.equal(field("progress-settings").hidden, false);
    assert.equal(field("progress-commentary-limit").disabled, true);
    change("progress", true);
    assert.equal(field("progress-settings").hidden, false);
    assert.deepEqual(sessionSettingsEditor.settings.progress_card_settings, configured);
    change("progress-show-commentary", true);
    assert.equal(field("progress-commentary-capacity").hidden, false);
    assert.equal(field("progress-commentary-limit").value, 8);
    assert.equal(field("progress-commentary-limit").disabled, false);
    await submit();
    assert.deepEqual(posts[0].body.sessionSettings.progress_card_settings, { ...configured, show_commentary: true });
    await openFromList();
    change("model", "model-two");
    await submit();
    assert.deepEqual(posts[1].body.sessionSettings.progress_card_settings, posts[0].body.sessionSettings.progress_card_settings);
  },
  async global_progress_fallback() {
    serverSessions[0].sessionSettings.progress_card_settings = null;
    await loadSessions();
    await openFromList();
    assert.equal(sessionSettingsEditor.settings.progress_card_settings, null);
    assert.equal(field("progress-organization").value, "time");
    assert.equal(field("progress-commentary-limit").value, 7);
    assert.equal(field("progress-source").hidden, false);
    assert.equal(hasUnsavedEditors(), false);
    change("progress", true);
    change("model", "model-two");
    await submit();
    assert.equal(posts[0].body.sessionSettings.progress_card_settings, null);
    await openFromList();
    change("progress-organization", "content");
    change("progress-organization", "time");
    assert.equal(hasUnsavedEditors(), true, "an explicit value differs from an unset value, even when equal to global");
    assert.deepEqual(sessionSettingsEditor.settings.progress_card_settings, globalProgress);
    await submit();
    assert.deepEqual(posts[1].body.sessionSettings.progress_card_settings, globalProgress);
    globalProgress.commentary_limit = 3;
    await openFromList();
    assert.equal(field("progress-commentary-limit").value, 7, "saved explicit settings do not follow global changes");
    assert.equal(field("progress-source").textContent.includes("单独配置"), true);
  },
  async restore_global_progress() {
    serverSessions[0].sessionSettings.progress_card_enabled = true;
    await loadSessions();
    assert.match(document.querySelector("#sessions-body").textContent, /展示细项：单独配置/);
    await openFromList();
    const original = structuredClone(sessionSettingsEditor.settings);
    assert.equal(field("progress-reset").hidden, false);
    field("progress-reset").click();
    await flush();
    assert.equal(field("progress-reset").hidden, true);
    assert.equal(field("progress-source").hidden, false);
    assert.equal(field("progress-commentary-limit").value, 7);
    assert.equal(sessionSettingsEditor.settings.progress_card_settings, null);
    assert.equal(sessionSettingsHasChanges(), true);
    assert.deepEqual(serverSessions[0].sessionSettings, original);
    discardConfirmed = false;
    await closeSessionSettingsEditor();
    assert.equal(field("drawer").open, true);
    discardConfirmed = true;
    await closeSessionSettingsEditor();
    assert.deepEqual(serverSessions[0].sessionSettings, original, "discard preserves explicit server values");
    await openFromList();
    assert.equal(field("progress-reset").hidden, false);
    field("progress-reset").click(); await flush();
    change("model", "model-two");
    await submit();
    assert.equal(posts.at(-1).body.sessionSettings.progress_card_settings, null);
    assert.match(document.querySelector("#sessions-body").textContent, /展示细项：跟随全局/);
    await openFromList();
    assert.equal(field("progress-reset").hidden, true);
    assert.equal(sessionSettingsHasChanges(), false);
  },
  async unavailable_global_preview() {
    globalFailure = true;
    await loadSessions();
    await openFromList();
    assert(!gets.includes("/api/v1/progress-card/settings"), "explicit settings are independent of global availability");
    change("model", "model-two");
    await submit();
    assert.deepEqual(posts[0].body.sessionSettings.progress_card_settings, baseSettings.progress_card_settings);
    serverSessions[0].sessionSettings.progress_card_settings = null;
    serverSessions[0].sessionSettings.progress_card_enabled = true;
    await loadSessions();
    await openFromList();
    assert.equal(field("progress-commentary-limit").value, "", "an unavailable global value is not replaced by factory defaults");
    assert.equal(field("progress-commentary-limit").disabled, true);
    assert.equal(field("progress-error").hidden, false);
    change("process", false);
    assert.equal(field("progress-error").hidden, true);
    assert.equal(sessionSettingsEditor.models.length, catalog.length, "independent model options remain usable");
    change("model", "model-one");
    await submit();
    assert.equal(posts[1].body.sessionSettings.progress_card_settings, null);
  },
  async global_preview_without_models() {
    optionsFailure = true;
    serverSessions[0].sessionSettings.progress_card_settings = null;
    serverSessions[0].sessionSettings.progress_card_enabled = true;
    await loadSessions();
    await openFromList();
    assert.equal(field("progress-commentary-limit").value, 7);
    assert.equal(field("progress-commentary-limit").disabled, false);
    change("progress-show-plan", false);
    await submit();
    assert.deepEqual(posts[0].body.sessionSettings.progress_card_settings, { ...globalProgress, show_plan: false });
  },
  async inheritance_and_explicit_defaults() {
    serverSessions[0].sessionSettings.turn_settings = null;
    serverSessions[0].sessionSettings.message_context_mode = "current-only";
    await loadSessions();
    assert.match(document.querySelector("#sessions-body").textContent, /当前消息.*继承 Codex/);
    await openFromList();
    assert.equal(field("model").value, "");
    assert(field("effort").disabled);
    assert(field("tier").disabled);
    assert.equal(sessionSettingsEditor.settings.turn_settings, null);
    await submit();
    assert.equal(posts[0].body.sessionSettings.turn_settings, null);
    await openFromList();
    change("model", "model-one");
    assert.equal(field("effort").value, "medium");
    assert.equal(field("tier").value, "default");
    await submit();
    assert.deepEqual(posts[1].body.sessionSettings.turn_settings,
      { model_id: "model-one", effort_id: "medium", service_tier_id: "default" });
    await openFromList();
    change("model", "");
    assert.equal(sessionSettingsEditor.settings.turn_settings, null);
    assert(field("effort").disabled);
    assert(field("tier").disabled);
    await submit();
    assert.equal(posts[2].body.sessionSettings.turn_settings, null);
  },
  async missing_default_effort() {
    models[1].default_effort_id = null;
    await loadSessions();
    await openFromList();
    change("model", "model-two");
    assert.equal(field("effort").value, "");
    assert.deepEqual(field("effort").querySelectorAll("option").map((item) => [item.value, item.textContent]),
      [["", "请选择"], ["low", "low"], ["high", "high"]]);
    await submit();
    assert.equal(posts[0].body.sessionSettings.turn_settings.effort_id, "");
    assert(field("drawer").open);
    assert.match(field("note").textContent, /思考强度.*非空/);
    assert.equal(field("model").value, "model-two");
    assert.equal(field("effort").value, "");
  },
  async context_and_private_chat() {
    serverSessions[0].sessionSettings.message_context_mode = "current-only";
    await loadSessions();
    await openFromList();
    assert.equal(field("context-field").hidden, false);
    assert(field("context").querySelectorAll("option").find((option) => option.value === "catch-up").disabled);
    assert.match(field("context-note").textContent, /飞书 \/config/);
    change("context", "catch-up");
    assert.equal(sessionSettingsEditor.settings.message_context_mode, "current-only");
    assert.equal(field("context").value, "current-only");
    field("cancel").click(); await flush();
    serverSessions[0].sessionSettings.message_context_mode = "catch-up";
    await loadSessions();
    await openFromList();
    assert.equal(field("context").querySelectorAll("option").find((option) => option.value === "catch-up").disabled, false);
    change("context", "current-only");
    change("context", "catch-up");
    await submit();
    assert.equal(posts.at(-1).body.sessionSettings.message_context_mode, "catch-up");
    await openFromList();
    change("context", "current-only");
    await submit();
    assert.equal(posts.at(-1).body.sessionSettings.message_context_mode, "current-only");
    for (const extra of [{ scopeKind: "direct", chatMode: null }, { scopeKind: "group", chatMode: "p2p" }]) {
      serverSessions = [fixtureSession("binding-exact", { ...baseSettings, message_context_mode: "current-only" }, extra)];
      await loadSessions();
      await openFromList();
      assert(field("context-field").hidden);
      assert(field("context-note").hidden);
      assert(field("context").disabled);
      change("context", "catch-up");
      await submit();
      assert.equal(posts.at(-1).body.sessionSettings.message_context_mode, "current-only");
    }
  },
  async unavailable_catalog() {
    const retired = { model_id: "retired-model", effort_id: "retired-effort", service_tier_id: "retired-tier" };
    serverSessions[0].sessionSettings.turn_settings = retired;
    catalogError = "模型目录暂时不可用";
    await loadSessions();
    await openFromList();
    assert.equal(field("model").value, retired.model_id);
    assert.equal(field("effort").value, retired.effort_id);
    assert.equal(field("tier").value, retired.service_tier_id);
    assert(field("effort").disabled);
    assert.equal(field("save").disabled, false);
    assert.match(field("note").textContent, /模型目录暂时不可用/);
    change("progress", true);
    await submit();
    assert.deepEqual(posts.at(-1).body.sessionSettings.turn_settings, retired);
    assert.equal(posts.at(-1).body.sessionSettings.progress_card_enabled, true);
    await openFromList();
    change("model", "");
    await submit();
    assert.equal(posts.at(-1).body.sessionSettings.turn_settings, null);
    serverSessions[0].sessionSettings.turn_settings = retired;
    catalogError = null;
    optionsFailure = true;
    await loadSessions();
    await openFromList();
    assert.deepEqual(sessionSettingsEditor.settings.turn_settings, retired);
    assert.match(field("note").textContent, /目录读取失败/);
    assert.equal(field("save").disabled, false);
    change("reactions", false);
    await submit();
    assert.deepEqual(posts.at(-1).body.sessionSettings.turn_settings, retired);
    assert.equal(posts.at(-1).body.sessionSettings.reaction_pulse_enabled, false);
    optionsFailure = false;
    await openFromList();
    assert.equal(field("model").value, retired.model_id);
    change("model", "model-two");
    await submit();
    assert.deepEqual(posts.at(-1).body.sessionSettings.turn_settings,
      { model_id: "model-two", effort_id: "low", service_tier_id: "priority" });
  },
  async duplicate_save_and_failure() {
    await loadSessions();
    const page = structuredClone(sessionLists.session.snapshot().page);
    const button = await openFromList();
    change("progress", true);
    const draft = structuredClone(sessionSettingsEditor.settings);
    const action = structuredClone(sessionSettingsEditor.action);
    const beforeSave = sessionLists.session.snapshot();
    const gate = {};
    postGate = gate;
    await submit();
    assert.equal(posts.length, 1);
    assert.deepEqual(posts[0].body, actionPayload(action, { sessionSettings: draft }));
    assert(field("fields").disabled);
    assert(field("close").disabled);
    assert(field("cancel").disabled);
    assert(field("save").disabled);
    const escaped = field("drawer").dispatch("cancel", { key: "Escape" });
    assert(escaped.prevented);
    field("close").click();
    field("cancel").click(); await flush();
    assert(field("drawer").open);
    change("progress", false);
    assert.deepEqual(sessionSettingsEditor.settings, draft);
    await submit();
    assert.equal(posts.length, 1);
    gate.reject("保存结果未确认");
    postGate = null;
    await flush();
    assert(field("drawer").open);
    assert.deepEqual(sessionSettingsEditor.settings, draft);
    assert.equal(field("progress").value, "card");
    assert.equal(field("fields").disabled, false);
    assert.equal(sessionSettingsEditor.action, null);
    assert.equal(sessionLists.session.snapshot().items[0].actions.configure, null);
    assert.notEqual(sessionLists.session.snapshot(), beforeSave, "grant consumption refreshes the cached snapshot");
    assert.deepEqual(beforeSave.items[0].actions.configure, action, "older frozen snapshots retain the original grant");
    assert(field("save").disabled);
    assert(button.disabled);
    assert.match(field("note").textContent, /保存结果未确认.*重新打开/);
    assert.match(statusNode.textContent, /保存结果未确认/);
    assert.equal(statusError, true);
    await submit();
    assert.equal(posts.length, 1);
    field("cancel").click(); await flush();
    assert.equal(document.activeElement, document.querySelector("#sessions [data-refresh]"));
    button.click();
    assert.equal(sessionSettingsEditor, null);
    assertPageRetained(page);
    await loadSessions();
    await openFromList();
    assert.notEqual(sessionSettingsEditor.action.actionToken, action.actionToken);
    postFailure = true;
    await submit();
    assert.match(field("note").textContent, /配置已变化/);
    assert(field("save").disabled);
  },
  async cancel_and_stale_options() {
    serverSessions.push(fixtureSession("binding-second", {
      ...baseSettings, turn_settings: { model_id: "model-two", effort_id: "high", service_tier_id: "default" },
    }));
    await loadSessions();
    const original = structuredClone(sessionLists.session.snapshot().items[0].actions.configure);
    const oldGate = {};
    optionsGate = oldGate;
    const button = await openFromList();
    assert(field("fields").disabled);
    assert(field("save").disabled);
    assert.equal(document.activeElement, field("close"));
    await submit();
    assert.equal(posts.length, 0);
    const cancel = field("drawer").dispatch("cancel", { key: "Escape" });
    assert(cancel.prevented);
    assert.equal(field("drawer").open, false);
    assert.equal(document.activeElement, button);
    assert.deepEqual(sessionLists.session.snapshot().items[0].actions.configure, original);
    optionsGate = null;
    models = [catalog[1]];
    await openFromList("binding-second");
    const currentEditor = sessionSettingsEditor;
    const draft = structuredClone(currentEditor.settings);
    assert.equal(field("model").value, "model-two");
    oldGate.resolve();
    await flush();
    assert.equal(sessionSettingsEditor, currentEditor);
    assert.deepEqual(currentEditor.settings, draft);
    assert.deepEqual(currentEditor.models, [catalog[1]]);
    assert.equal(field("model").value, "model-two");
    assert.equal(document.activeElement, field("model"));
    field("close").click();
    assert.equal(field("drawer").open, false);
    assert.equal(document.activeElement, configureButton("binding-second"));
    await openFromList();
    change("reactions", false);
    field("cancel").click(); await flush();
    await openFromList();
    assert.equal(field("reactions").checked, baseSettings.reaction_pulse_enabled);
    assert.equal(posts.length, 0);
    field("cancel").click(); await flush();
    const closedGate = {};
    optionsGate = closedGate;
    await openFromList();
    field("cancel").click(); await flush();
    closedGate.reject("过期目录失败");
    await flush();
    assert.equal(sessionSettingsEditor, null);
    assert.equal(field("editor").hidden, true);
    assert.equal(document.activeElement, configureButton());
  },
  async saved_refresh_failure() {
    await loadSessions();
    const page = structuredClone(sessionLists.session.snapshot().page);
    const button = await openFromList();
    change("completion-mention", false);
    listFailure = true;
    await submit();
    assert.equal(posts.length, 1);
    assert.equal(posts[0].body.sessionSettings.completion_mention_enabled, false);
    assert.equal(field("drawer").open, false);
    assert.equal(sessionSettingsEditor, null);
    assert.match(statusNode.textContent, /已保存.*刷新失败/);
    assert.equal(statusError, true);
    assert(button.disabled);
    assertPageRetained(page);
    await submit();
    assert.equal(posts.length, 1);
    listFailure = false;
    assert(await refresh("sessions"));
    assertPageRetained(page);
    await openFromList();
    assert.equal(field("completion-mention").checked, false);
    assert.equal(discardPrompts.length, 0, "successful save never asks to discard edits");
  },
  async discard_confirmation() {
    await loadSessions();
    await openFromList();
    assert.equal(hasUnsavedEditors(), false, "initial model hydration is not an edit");
    const unload = () => {
      const event = { prevented: false, preventDefault() { this.prevented = true; } };
      windowListeners.get("beforeunload")(event);
      return event;
    };
    assert.equal(unload().prevented, false);
    field("close").click();
    assert.equal(discardPrompts.length, 0);
    await openFromList();
    change("progress", true);
    assert.equal(hasUnsavedEditors(), true);
    assert.equal(unload().prevented, true);
    assert.equal(unload().returnValue, "");
    discardConfirmed = false;
    for (const cancel of [() => field("close").click(), () => field("cancel").click(),
      () => field("drawer").dispatch("cancel")]) {
      cancel(); await flush();
      assert.equal(field("drawer").open, true);
      assert.equal(field("progress").value, "card");
    }
    assert.equal(await confirmDiscardEditors(), false);
    assert(sessionSettingsEditor.action, "declining discard does not consume the action");
    change("progress", false);
    assert.equal(hasUnsavedEditors(), false, "restoring the initial value clears dirty state");
    const beforeCleanClose = discardPrompts.length;
    assert.equal(await confirmDiscardEditors(), true);
    assert.equal(discardPrompts.length, beforeCleanClose);
    assert.equal(field("drawer").open, false);
    await openFromList();
    change("reactions", false);
    discardConfirmed = true;
    field("drawer").dispatch("cancel"); await flush();
    assert.equal(field("drawer").open, false);
    assert.equal(hasUnsavedEditors(), false);
    assert.equal(posts.length, 0);
    assert(discardPrompts.every((message) => message.includes("未保存")));
  },
};
(async () => {
  await flush();
  await sessionLists.session.load({
    cursor: "page-two", previousCursors: [null], number: 2,
    query: "project=netizen&scopeKind=group&inventoryState=active&pageSize=20",
  });
  const name = process.argv[2];
  assert.equal(typeof cases[name], "function", "Unknown case: " + name);
  await cases[name]();
})().catch((error) => { console.error(error); process.exitCode = 1; });
