window.location = { pathname: "/sessions/ordinary", search: "", assign() {} };
const sessionStorage = { getItem() {}, setItem() {}, removeItem() {} };
window.addEventListener = () => {};
const requests = [];
let answer = () => ({ items: [], nextCursor: null });
let useSessionAnswers = false;
let failSessionReads = false;
const flush = () => new Promise((resolve) => setImmediate(resolve));
async function fetch(path) {
  // Full-page bootstrap also loads the profile, outside this feature's request log.
  if (path === "/api/v1/identity") return { ok: true, status: 200,
    json: async () => ({ openId: "fixture-admin", name: "管理员" }) };
  requests.push(path);
  try {
    if (path.startsWith("/api/v1/sessions?") && failSessionReads) throw new Error("catalog unavailable");
    const data = path.startsWith("/api/v1/sessions?") && !useSessionAnswers
      ? { items: [], nextCursor: null } : await answer(path);
    return { ok: true, status: 200, json: async () => data };
  } catch (error) {
    return { ok: false, status: 400, json: async () => ({ message: error.message }) };
  }
}
// SHIPPED_FILTER_CONTROLLERS
(async () => {
  await flush();
  const pageSize = document.querySelector("#session-page-size");
  assert.deepEqual(pageSize.querySelectorAll("option").map((option) => option.value), ["10", "20", "50", "100"]);
  assert.equal(pageSize.value, "20");
  assert(!document.querySelectorAll("input, select").some((node) => ["materialized", "nativeState"].includes(node.name)));
  requests.length = 0;
  const form = document.querySelector("#session-filter");
  const roots = new Map(form.querySelectorAll("[data-session-multi]")
    .map((root) => [root.dataset.sessionMulti, root]));
  const control = (name, className) => roots.get(name).querySelector(`.${className}`);
  const checkbox = (name, value) => roots.get(name).querySelectorAll("input")
    .find((input) => input.type === "checkbox" && input.value === value);
  const query = () => formQuery(form, "20");
  const inventory = document.querySelector("#session-inventory-state");
  const selectState = (value) => { inventory.value = value; inventory.dispatch("change"); };
  assert.deepEqual(inventory.querySelectorAll("option").map((option) => option.value), ["active", "archived", "lazy"]);
  const updatedRoot = form.querySelectorAll("[data-time-range]").find((root) => root.dataset.timeRangeField === "updated");
  assert(query().get("updatedFrom"));
  assert(!query().has("updatedBefore"), "rolling updates must include activity after the initial read");
  assert.match(updatedRoot.querySelector("[data-time-range-summary]").textContent, /最近 3 个月/);
  for (const [year, month, day, expected] of [[2026, 4, 31, [2026, 1, 28]], [2024, 4, 31, [2024, 1, 29]], [2026, 11, 31, [2026, 8, 30]]]) {
    const now = new Date(year, month, day, 12, 34, 56);
    const range = window.NetizenTimeRange.presetTimeRange("last-3-months", now);
    const start = new Date(range.from);
    assert.deepEqual([start.getFullYear(), start.getMonth(), start.getDate()], expected);
    assert.equal(start.getHours(), 12);
    assert.equal(new Date(range.before).getTime(), now.getTime());
  }
  assert.deepEqual(query().getAll("inventoryState"), ["active"]);
  assert.equal(query().get("pageSize"), "20");
  assert(!query().has("project"));
  assert(!query().has("scopeKind"));
  assert(!query().has("current"));
  assert.equal(form.querySelectorAll("input").filter((input) =>
    ["topicId", "identity"].includes(input.name)).length, 0);
  assert.equal(form.querySelectorAll("input").find((input) => input.name === "chatId").type, "hidden");

  // All option pages are fetched without native metadata/action-grant endpoints.
  answer = (path) => new URL(path, "https://admin").searchParams.has("cursor")
    ? { items: [{ alias: "disabled-last-page", enabled: false },
      { alias: "<img src=x onerror=alert(1)>", enabled: true }], nextCursor: null }
    : { items: [{ alias: "netizen", enabled: true }], nextCursor: "second" };
  await loadSessionProjectOptions();
  assert.equal(requests.length, 2);
  assert(requests.every((path) => path.startsWith("/api/v1/projects/options?pageSize=50")));
  assert(checkbox("project", "disabled-last-page"));
  assert.equal(control("project", "multi-filter-options").querySelectorAll("img").length, 0);

  // Browsers blur the focused control to null before a label click activates its checkbox.
  const clickOptionText = (name, input) => {
    const label = input.parentElement;
    label.dispatch("pointerdown");
    label.dispatch("mousedown");
    const previous = document.activeElement;
    document.activeElement = document.body;
    previous?.dispatch("focusout", { relatedTarget: null });
    // Hiding the dropdown during blur prevents the remaining label activation.
    if (control(name, "multi-filter-popover").hidden) return;
    label.dispatch("mouseup");
    label.dispatch("click");
    input.focus();
    input.click();
  };
  for (const [name, value] of [
    ["project", "netizen"], ["scopeKind", "topic"],
    ["current", "false"],
  ]) {
    const trigger = control(name, "multi-filter-trigger");
    trigger.click();
    const input = checkbox(name, value);
    for (let click = 0; click < 2; click += 1) {
      const before = input.checked;
      clickOptionText(name, input);
      assert.equal(input.checked, !before, `${name}: clicking option text must toggle once`);
      assert.equal(query().getAll(name).includes(value), !before);
      assert.equal(control(name, "multi-filter-popover").hidden, false);
      assert.equal(trigger.getAttribute("aria-expanded"), "true");
      assert.equal(document.activeElement, input);
    }
    trigger.click();
  }

  control("project", "multi-filter-trigger").click();
  const search = control("project", "multi-filter-search");
  assert.equal(document.activeElement, search);
  search.value = "LAST-PAGE";
  search.dispatch("input");
  assert.equal(checkbox("project", "netizen").parentElement.hidden, true);
  assert.equal(checkbox("project", "disabled-last-page").parentElement.hidden, false);
  checkbox("project", "disabled-last-page").click();
  search.value = "netizen";
  search.dispatch("input");
  checkbox("project", "netizen").click();
  assert.deepEqual(query().getAll("project"), ["disabled-last-page", "netizen"]);
  assert.match(control("project", "multi-filter-summary").textContent, /已停用/);
  search.value = "no such project";
  search.dispatch("input");
  assert.equal(control("project", "multi-filter-empty").hidden, false);
  assert.deepEqual(query().getAll("project"), ["disabled-last-page", "netizen"]);
  const escaped = search.dispatch("keydown", { key: "Escape" });
  assert(escaped.prevented);
  assert.equal(document.activeElement, control("project", "multi-filter-trigger"));
  assert.equal(control("project", "multi-filter-popover").hidden, true);
  assert.equal(control("project", "multi-filter-trigger").getAttribute("aria-expanded"), "false");

  // Selection is OR within each dimension and kept as separate repeated parameters.
  checkbox("scopeKind", "direct").click();
  checkbox("scopeKind", "topic").click();
  selectState("archived");
  checkbox("current", "false").click();
  assert.deepEqual(query().getAll("scopeKind"), ["direct", "topic"]);
  assert.deepEqual(query().getAll("inventoryState"), ["archived"]);
  assert.deepEqual(query().getAll("current"), ["false"]);
  selectState("active");
  assert.deepEqual(query().getAll("inventoryState"), ["active"]);
  control("project", "multi-filter-clear").click();
  assert(!query().has("project"));

  const scopeTrigger = control("scopeKind", "multi-filter-trigger");
  scopeTrigger.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(document.activeElement, checkbox("scopeKind", "direct"));
  checkbox("scopeKind", "direct").dispatch("keydown", { key: "ArrowDown" });
  assert.equal(document.activeElement, checkbox("scopeKind", "group"));
  control("current", "multi-filter-trigger").click();
  assert.equal(control("scopeKind", "multi-filter-popover").hidden, true);
  document.body.dispatch("pointerdown");
  assert.equal(control("current", "multi-filter-popover").hidden, true);
  scopeTrigger.click();
  document.querySelector("#session-filter-reset").focus();
  assert.equal(control("scopeKind", "multi-filter-popover").hidden, true);
  scopeTrigger.click();
  document.activeElement.dispatch("focusout", { relatedTarget: null });
  document.activeElement = document.body;
  assert.equal(control("scopeKind", "multi-filter-popover").hidden, false);
  document.querySelector("#session-filter-reset").focus();
  assert.equal(control("scopeKind", "multi-filter-popover").hidden, true);

  // Use the actual shared time controller, including its reset of applied UTC fields.
  const rangeRoot = form.querySelector("[data-time-range]");
  rangeRoot.querySelector("[data-time-range-trigger]").click();
  rangeRoot.querySelectorAll("[data-time-range-preset]")
    .find((button) => button.dataset.timeRangePreset === "today").click();
  rangeRoot.querySelector("[data-time-range-done]").click();
  assert(query().get("createdFrom"));
  assert(query().get("createdBefore"));
  assert.equal(query().get("createdRange"), "today");
  assert.match(rangeRoot.querySelector("[data-time-range-trigger]").title.split("\n").slice(0, 2).join("\n"), /^今天 · UTC[+-]\d{2}:\d{2}(?: → UTC[+-]\d{2}:\d{2})?\n.+ ~ .+$/);
  document.querySelector("#session-page-size").value = "100";
  await sessionLists.session.load({ ...firstSessionPage(), cursor: "later", previousCursors: [null], number: 2 });
  const displayedPage = sessionLists.session.snapshot().page;
  failSessionReads = true;
  await sessionLists.session.reset();
  failSessionReads = false;
  assert.match(document.querySelector("#sessions-error").textContent, /catalog unavailable/);
  assert.deepEqual(query().getAll("inventoryState"), ["active"]);
  assert.equal(query().get("pageSize"), "20");
  for (const key of ["project", "scopeKind", "current", "createdFrom", "createdBefore"]) {
    assert(!query().has(key), `${key} should be reset`);
  }
  assert.deepEqual(sessionLists.session.snapshot().page, displayedPage, "reset drafts do not replace a result before a successful load");
  assert.equal(rangeRoot.querySelector("[data-time-range-summary]").textContent, "全部时间");
  assert.match(updatedRoot.querySelector("[data-time-range-summary]").textContent, /最近 3 个月/);
  const updatedBounds = query().get("updatedFrom");
  rangeRoot.querySelector("[data-time-range-trigger]").click();
  rangeRoot.querySelectorAll("[data-time-range-preset]").find((button) => button.dataset.timeRangePreset === "today").click();
  rangeRoot.querySelector("[data-time-range-done]").click();
  assert(query().get("createdFrom"));
  assert.notEqual(query().get("createdFrom"), updatedBounds, "creation and update filters keep separate bounds");
  updatedRoot.querySelector("[data-time-range-quick-clear]").click();
  assert.equal(query().get("updatedRange"), "all");
  assert(!query().has("updatedFrom"));
  assert(query().get("createdFrom"), "clearing updates preserves creation filter");
  selectState("lazy");
  updateSessionDateFilters();
  assert(rangeRoot.disabled && updatedRoot.disabled);
  assert.equal(sessionLists.session.filterPage().query.includes("sortBy=createdAt"), true);
  for (const key of ["createdFrom", "createdBefore", "updatedFrom", "updatedBefore"]) assert(!query().has(key));
  selectState("active");
  updateSessionDateFilters();
  assert(!rangeRoot.disabled && !updatedRoot.disabled);
  await sessionLists.session.reset();

  // A deleted option stays removable, and options refresh never silently changes a selection.
  checkbox("project", "netizen").click();
  answer = () => ({ items: [], nextCursor: null });
  await loadSessionProjectOptions();
  assert.deepEqual(query().getAll("project"), ["netizen"]);
  assert.match(control("project", "multi-filter-summary").textContent, /已不可用/);
  const side = document.querySelector("#side-filter");
  assert.deepEqual(formQuery(side).getAll("state"), ["creating", "open"]);
  assert(!formQuery(side).has("inventoryState"));
  const sideChatId = side.querySelectorAll("input").find((input) => input.name === "chatId");
  assert.equal(sideChatId.type, "hidden");
  assert(!side.querySelectorAll("input").some((input) => ["parentBindingId", "topicId", "rootMessageId"].includes(input.name)));
  sideChatId.value = "oc_filter";
  assert.equal(formQuery(side).get("chatId"), "oc_filter", "ID help must not alter read-only filtering");

  // Pagination reuses the applied repeated values and absolute UTC bounds.
  // Checkbox/time changes remain drafts until explicit 筛选/reset/page-size submission.
  await sessionLists.session.reset();
  const sessionQueries = [];
  useSessionAnswers = true;
  let failNextPage = false;
  answer = (path) => {
    if (path.startsWith("/api/v1/projects/options?")) {
      return { items: [{ alias: "netizen", enabled: true }], nextCursor: null };
    }
    const params = new URL(path, "https://admin").searchParams;
    sessionQueries.push(params);
    if (failNextPage && params.has("cursor")) throw new Error("catalog unavailable");
    return { items: [], nextCursor: params.has("cursor") ? null : "page-two" };
  };
  const applyTimePreset = (preset) => {
    rangeRoot.querySelector("[data-time-range-trigger]").click();
    rangeRoot.querySelectorAll("[data-time-range-preset]")
      .find((button) => button.dataset.timeRangePreset === preset).click();
    rangeRoot.querySelector("[data-time-range-done]").click();
  };
  applyTimePreset("today");
  await loadSessions(firstSessionPage());
  const applied = sessionLists.session.snapshot().page.query;
  const apiApplied = new URLSearchParams(applied);
  for (const field of ["created", "updated"]) apiApplied.delete(`${field}Range`);
  const bounds = sessionQueries.at(-1).get("createdFrom");
  selectState("archived");
  checkbox("project", "netizen").click();
  checkbox("scopeKind", "topic").click();
  applyTimePreset("yesterday");
  assert.deepEqual(query().getAll("inventoryState"), ["archived"]);
  assert.notEqual(query().get("createdFrom"), bounds);
  await sessionLists.session.move("next");
  assert.equal(sessionQueries.at(-1).get("cursor"), "page-two");
  assert.deepEqual(sessionQueries.at(-1).getAll("inventoryState"), ["active"]);
  assert.equal(sessionQueries.at(-1).get("createdFrom"), bounds);
  assert(!sessionQueries.at(-1).has("project"));
  assert(!sessionQueries.at(-1).has("scopeKind"));
  assert.equal(sessionLists.session.snapshot().page.query, applied);
  await sessionLists.session.move("previous");
  assert(!sessionQueries.at(-1).has("cursor"));
  assert.equal(sessionQueries.at(-1).toString(), apiApplied.toString());
  await refresh("sessions");
  assert.equal(sessionQueries.at(-1).toString(), apiApplied.toString());
  failNextPage = true;
  await sessionLists.session.move("next");
  assert.equal(sessionLists.session.snapshot().page.cursor, null);
  assert.equal(sessionLists.session.snapshot().page.query, applied);
  assert.match(document.querySelector("#sessions-page").textContent, /^第 1 页/);
  failNextPage = false;
  await loadSessions(sessionLists.session.filterPage());
  assert.deepEqual(sessionQueries.at(-1).getAll("inventoryState"), ["archived"]);
  assert.deepEqual(sessionQueries.at(-1).getAll("project"), ["netizen"]);
  assert.deepEqual(sessionQueries.at(-1).getAll("scopeKind"), ["topic"]);
  assert.notEqual(sessionQueries.at(-1).get("createdFrom"), bounds);

  // Unknown native state keeps the row distinct from Lazy and does not hide runtime control.
  const unknown = {
    bindingId: "binding-unknown", shortId: "unknown", nativeThreadId: "native-unlisted",
    scopeKind: "direct", chatId: "oc-chat", chatMode: "p2p", chatLabelResolved: false,
    chatOpenUrl: "https://applink.feishu.cn/client/chat/open?openChatId=oc-chat",
    sessionType: "message", pointerState: "inactive", catalogState: "unknown",
    nativeTitle: "Read summary", nativePreview: "", projectAlias: "netizen",
    sessionSettings: { turn_settings: null, message_context_mode: "current-only",
      reaction_pulse_enabled: false, progress_card_enabled: false, process_enabled: true, completion_mention_enabled: true },
    runtime: { primaryStatus: "running", primaryStatusResolution: "local" },
    actions: Object.fromEntries(["stop", "archive"].map((kind) => [kind,
      fixtureAction(`sessions.${kind}`, { resource: "binding", targetId: "binding-unknown", scopeKey: "scope-unknown" })])),
  };
  let sessionResponse = { items: [unknown], nextCursor: null };
  answer = (path) => path.startsWith("/api/v1/projects/options?")
    ? { items: [], nextCursor: null } : sessionResponse;
  await loadSessions(sessionLists.session.filterPage());
  const rows = document.querySelector("#sessions-body");
  assert.match(rows.textContent, /Read summary.*状态未确认.*运行中/);
  assert.doesNotMatch(rows.textContent, /Lazy Session|Codex 会话缺失/);
  const actions = rows.querySelector(".actions");
  assert.deepEqual(actions.children.filter((child) => child.tagName === "button").map((button) => button.textContent), ["停止", "归档"]);
  const more = actions.querySelector(".row-menu-popover");
  assert(more.hidden, "secondary actions start collapsed");
  const createSchedule = rows.querySelectorAll("button").find((button) => button.textContent === "创建定时任务");
  assert(more.contains(createSchedule), "schedule entry remains available under more actions");
  const sessionAnswer = answer;
  answer = (path) => {
    if (path === "/api/v1/schedules?mode=list") return {
      actions: { create: fixtureAction("schedules.create", { actionToken: "create-once", csrfToken: "csrf", resource: "schedule-registry", targetId: "schedules" }) },
      default_timezone: "UTC",
    };
    if (path.startsWith("/api/v1/schedules?mode=options")) return {
      models: [], session_settings: defaultScheduleSessionSettings(), context_mode_available: false,
    };
    return sessionAnswer(path);
  };
  createSchedule.click();
  await flush();
  assert.deepEqual(scheduleEditor.targetSession, sessionLists.session.snapshot().items[0]);
  assert.equal(scheduleEditor.targetSession.bindingId, unknown.bindingId);
  assert.equal(scheduleEditor.returnFocus, createSchedule.menuTrigger);
  await closeScheduleEditor({ confirmed: true });
  answer = sessionAnswer;

  // Native seconds render in the browser's time zone and change with the list response.
  const previousTZ = process.env.TZ;
  process.env.TZ = "Asia/Shanghai";
  const updatedAt = Date.UTC(2030, 0, 2, 3, 4, 5) / 1000;
  const headers = document.querySelector("#sessions").querySelectorAll("th");
  const updatedColumn = headers.findIndex((header) => header.querySelector("button")?.dataset.sortBy === "updatedAt");
  assert(updatedColumn >= 0);
  const updateText = () => rows.querySelector("tr").querySelectorAll("td")[updatedColumn].textContent;
  for (const catalogState of ["active", "archived", "unknown"]) {
    sessionResponse = { items: [{ ...unknown, catalogState, updatedAt }], nextCursor: null };
    await loadSessions();
    assert.equal(updateText(), "2030/1/2 11:04:05");
  }
  sessionResponse.items[0] = { ...unknown, updatedAt: updatedAt + 60 };
  await refresh("sessions");
  assert.equal(updateText(), "2030/1/2 11:05:05");
  for (const updatedAt of [null, undefined, "invalid", -1, 1e15]) {
    sessionResponse.items[0] = { ...unknown, updatedAt };
    await loadSessions();
    assert.equal(updateText(), "—");
  }
  sessionResponse.items[0] = { ...unknown, catalogState: "lazy", nativeThreadId: null, updatedAt: null };
  await loadSessions();
  assert.equal(updateText(), "尚未开始");
  if (previousTZ === undefined) delete process.env.TZ;
  else process.env.TZ = previousTZ;

  // Location links use topic metadata even when the chat name could not be resolved.
  const topicOpenUrl = "https://applink.feishu.cn/client/thread/open?open_chat_id=oc-chat&open_thread_id=omt-topic&openchatid=oc-chat&openthreadid=omt-topic&thread_position=-1";
  for (const location of [
    unknown,
    { ...unknown, scopeKind: "topic", sessionType: "topic", topicId: "omt-topic",
      chatMode: "group", chatLabelResolved: true, chatLabel: "Engineering", topicOpenUrl },
    { ...unknown, scopeKind: "topic", sessionType: "topic", topicId: "omt-topic",
      chatMode: null, topicOpenUrl },
    { ...unknown, scopeKind: "topic", sessionType: "topic", topicOpenUrl: null },
  ]) {
    const row = document.createElement("tr");
    sessionLocationCell(row, location);
    const link = row.querySelector("a");
    assert.equal(link.href, location.topicOpenUrl || location.chatOpenUrl);
    assert.equal(link.title, location.topicOpenUrl ? "打开飞书话题" : "打开飞书会话");
    assert.equal(link.target, "_blank");
    assert.equal(link.rel, "noopener noreferrer");
    assert.equal(link.textContent, location.chatLabelResolved
      ? "Engineering" : locationFallback(location));
    if (location.topicId) {
      assert(!row.textContent.includes(location.topicId), "location cell omits the long topic identifier");
      sessionIdentityCell(row, location);
      assert(row.querySelector(".session-identities").querySelectorAll("input")
        .some((input) => input.readOnly && input.value === location.topicId), "full topic identity remains available for copying");
    }
  }

  // The shared group picker submits exact chat IDs and resets applied pagination on filtering.
  const answerSessions = answer;
  answer = (path) => path.startsWith("/api/v1/chats?")
    ? { items: [{ chatId: "oc_selected", name: "研发 & 测试群",
      avatarUrl: "https://example.feishucdn.com/sessions.jpg" }], nextCursor: null }
    : answerSessions(path);
  const pickerRoot = document.querySelector("#session-chat-picker");
  assert.equal(pickerRoot.querySelector(".chat-picker-summary").textContent, "全部");
  sessionChatPicker.focus();
  assert.equal(pickerRoot.querySelector(".chat-picker-trigger").getAttribute("aria-expanded"), "false");
  pickerRoot.querySelector(".chat-picker-trigger").click();
  await flush();
  assert.match(pickerRoot.textContent, /当前已加入且可访问/);
  assert.equal(pickerRoot.querySelector(".chat-picker-empty-option").getAttribute("aria-selected"), "true");
  pickerRoot.querySelector(".chat-picker-option").click();
  assert.equal(query().get("chatId"), "oc_selected");
  assert.equal(document.querySelector("#session-chat-filter").value, "oc_selected");
  assert.equal(pickerRoot.querySelector(".chat-picker-selected-avatar").querySelector("img").src,
    "https://example.feishucdn.com/sessions.jpg");
  await sessionLists.session.load({ cursor: "page-three", number: 3, previousCursors: [null, "page-two"], query: "pageSize=20" });
  form.dispatch("submit");
  await flush();
  assert.match(document.querySelector("#sessions-page").textContent, /^第 1 页/);
  assert.equal(sessionLists.session.snapshot().page.cursor, null);
  assert.deepEqual(sessionLists.session.snapshot().page.previousCursors, []);
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).get("chatId"), "oc_selected");
  const filterRequest = new URL(requests.filter((path) => path.startsWith("/api/v1/sessions?")).at(-1), "https://admin");
  assert.equal(filterRequest.searchParams.get("chatId"), "oc_selected");
  assert.equal(filterRequest.searchParams.has("cursor"), false);
  // Search is an uncommitted lookup: neither typing nor cancelling changes the filter.
  const searchInput = document.querySelector("#session-group-search");
  document.querySelector("#session-group").click();
  const requestsBeforeSearch = requests.filter((path) => path.startsWith("/api/v1/sessions?")).length;
  searchInput.value = "另一个群";
  searchInput.dispatch("input");
  assert.equal(document.querySelector("#session-chat-filter").value, "oc_selected");
  const cancelSearch = searchInput.dispatch("keydown", { key: "Escape" });
  assert(cancelSearch.prevented);
  assert.equal(pickerRoot.querySelector(".chat-picker-summary").textContent, "研发 & 测试群");
  assert.equal(requests.filter((path) => path.startsWith("/api/v1/sessions?")).length, requestsBeforeSearch);
  form.dispatch("submit");
  await flush();
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).get("chatId"), "oc_selected");
  document.querySelector("#session-group").click();
  pickerRoot.querySelector(".chat-picker-empty-option").click();
  assert.equal(document.querySelector("#session-chat-filter").value, "");
  assert.equal(pickerRoot.querySelector(".chat-picker-summary").textContent, "全部");
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).get("chatId"), "oc_selected",
    "choosing all changes the draft only until the filter form is submitted");
  form.dispatch("submit");
  await flush();
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).has("chatId"), false);
  await fetchChatPage({ query: "研发 & 测试", cursor: "later+page" });
  const chatQuery = new URL(requests.at(-1), "https://admin").searchParams;
  assert.equal(chatQuery.get("query"), "研发 & 测试");
  assert.equal(chatQuery.get("cursor"), "later+page");
  sessionChatPicker.setSelection({ chatId: "oc_selected", name: "研发群" });
  document.querySelector("#session-chat-filter").value = "oc_selected";
  await sessionLists.session.reset();
  assert.equal(document.querySelector("#session-chat-filter").value, "");
  assert.equal(searchInput.value, "");
  assert.equal(sessionChatPicker.getSelection(), null);
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).has("chatId"), false);
  {
  // Chips represent the displayed query; edits to other fields remain drafts.
  await selectSessionTab("ordinary"); await sessionLists.session.reset();
  const chips = document.querySelector("#session-filter-chips");
  const more = document.querySelector("#session-more-filters");
  const advanced = document.querySelector("#session-advanced-filters");
  assert.equal(chips.children.length, 0, "default conditions need no removable chip");
  assert.equal(advanced.hidden, true);
  more.click(); assert.equal(advanced.hidden, false);
  assert.equal(more.getAttribute("aria-expanded"), "true");
  sessionMultiFilters.get("project").setValues(["netizen"]);
  sessionMultiFilters.get("scopeKind").setValues(["group"]);
  sessionMultiFilters.get("current").setValues(["true"]);
  window.NetizenTimeRange.controllerFor(rangeRoot).setBounds("2026-10-01T00:00:00Z", "2026-10-03T00:00:00Z");
  window.NetizenTimeRange.controllerFor(updatedRoot).reset("all");
  assert.equal(more.textContent, "更多筛选（0）", "drafts never affect the applied count");
  form.dispatch("submit"); await flush();
  assert.equal(more.textContent, "更多筛选（4）");
  assert.equal(chips.children.length, 5);
  assert(!rangeRoot.querySelector("[data-time-range-summary]").textContent.includes("\n"));
  assert.match(rangeRoot.querySelector("[data-time-range-trigger]").title, /UTC/);
  const applied = new URLSearchParams(sessionLists.session.snapshot().page.query);
  const search = document.querySelector("#session-search");
  search.value = "尚未提交的搜索";
  sessionMultiFilters.get("project").setValues(["draft-project"]);
  const chip = (key) => [...chips.children].find((button) => button.dataset.filterKey === key);
  chip("scopeKind").click(); await flush();
  let after = new URLSearchParams(sessionLists.session.snapshot().page.query);
  assert(!after.has("scopeKind"));
  assert.deepEqual(after.getAll("project"), ["netizen"]);
  assert(!after.has("searchTerm"));
  assert.deepEqual(sessionMultiFilters.get("scopeKind").values(), []);
  assert.deepEqual(sessionMultiFilters.get("project").values(), ["draft-project"]);
  assert.equal(search.value, "尚未提交的搜索");
  assert.equal(more.textContent, "更多筛选（3）");
  assert.match(document.querySelector("#sessions-page").textContent, /^第 1 页/);
  assert.equal(after.get("createdFrom"), applied.get("createdFrom"));
  const size = document.querySelector("#session-page-size");
  size.value = "50"; size.dispatch("change"); await flush();
  after = new URLSearchParams(sessionLists.session.snapshot().page.query);
  assert.equal(after.get("pageSize"), "50");
  assert.deepEqual(after.getAll("project"), ["netizen"]);
  assert(!after.has("searchTerm"));
  assert.equal(search.value, "尚未提交的搜索");
  assert.equal(after.get("sortBy"), applied.get("sortBy"));
  chip("updated").click(); await flush();
  after = new URLSearchParams(sessionLists.session.snapshot().page.query);
  assert.equal(after.get("updatedRange"), "last-3-months");
  assert.equal(more.textContent, "更多筛选（2）");
  assert.equal(updatedRoot.querySelector("[data-time-range-summary]").textContent, "最近 3 个月");
  chip("created").click(); await flush();
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).has("createdFrom"), false);
  assert.equal(rangeRoot.querySelector("[data-time-range-summary]").textContent, "全部时间");
  chip("project").click(); await flush();
  assert.deepEqual(sessionMultiFilters.get("project").values(), []);
  assert.equal(search.value, "尚未提交的搜索");
  more.click(); assert.equal(advanced.hidden, true);
  const beforeFailure = structuredClone(sessionLists.session.snapshot().page);
  const chipText = chips.textContent;
  failSessionReads = true;
  chip("current").click(); await flush();
  assert.deepEqual(sessionLists.session.snapshot().page, beforeFailure, "failed chip read keeps the displayed query and cursor");
  assert.equal(chips.textContent, chipText);
  assert.equal(search.value, "尚未提交的搜索");
  assert.deepEqual(sessionMultiFilters.get("current").values(), []);
  assert.equal(document.querySelector("#sessions-error").hidden, false);
  failSessionReads = false;
  chip("current").click(); await flush();
  assert.equal(new URLSearchParams(sessionLists.session.snapshot().page.query).has("current"), false);
  assert.equal(chips.children.length, 0);
  }
  // Both directories commit pages independently from their Project option reads.
  const deferred = () => {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return { promise, resolve, reject };
  };
  for (const kind of ["session", "side"]) {
    answer = () => ({ items: [], nextCursor: null });
    await selectSessionTab(kind === "side" ? "temporary" : "ordinary");
    await flush();
    const list = sessionLists[kind];
    const filters = kind === "side" ? sideMultiFilters : sessionMultiFilters;
    const project = filters.get("project");
    const root = document.querySelector(`#${kind}-filter`).querySelector(`[data-${kind}-multi]`);
    const hint = document.querySelector(`#${kind}-project-options-error`);
    const listError = document.querySelector(kind === "side" ? "#sides-error" : "#sessions-error");
    const choices = () => root.querySelectorAll("input").filter((input) => input.type === "checkbox").map((input) => input.value);
    const url = () => window.location.pathname + window.location.search;
    const pageQueries = [];
    let pending = deferred();
    answer = (path) => {
      if (path.startsWith("/api/v1/projects/options?")) return pending.promise;
      pageQueries.push(new URL(path, "https://admin").searchParams);
      return { items: [], nextCursor: null };
    };
    project.setValues(["missing-applied"]);
    let result;
    const reading = list.load(list.filterPage()).then((value) => { result = value; });
    await flush();
    assert.equal(result, "applied", `${kind}: slow options must not delay page commit`);
    await reading;
    assert.deepEqual(pageQueries.at(-1).getAll("project"), ["missing-applied"]);
    assert.match(root.querySelector(".multi-filter-summary").textContent, /missing-applied/);
    const snapshot = list.snapshot(), appliedUrl = url();
    project.setValues(["missing-draft"]);
    pending.resolve({ items: [{ alias: "fresh", enabled: true }], nextCursor: null });
    await flush();
    assert.deepEqual(project.values(), ["missing-draft"], `${kind}: late options preserve draft edits`);
    assert.match(root.querySelector(".multi-filter-summary").textContent, /missing-draft（已不可用）/);
    assert.deepEqual(list.snapshot(), snapshot);
    assert.equal(url(), appliedUrl);
    assert.equal(hint.hidden, true);

    // Failure is local, keeps the last successful options, and cannot alter freshness/URL.
    pending = deferred();
    assert.equal(await list.load(list.filterPage()), "applied");
    assert.deepEqual(pageQueries.at(-1).getAll("project"), ["missing-draft"]);
    const beforeFailure = list.snapshot(), beforeFailureUrl = url(), previousChoices = choices();
    pending.reject(new Error("options unavailable"));
    await flush();
    assert.equal(hint.hidden, false);
    assert.match(hint.textContent, /Project.*失败/);
    assert.equal(listError.hidden, true);
    assert.deepEqual(choices(), previousChoices);
    assert.deepEqual(list.snapshot(), beforeFailure);
    assert.equal(url(), beforeFailureUrl);

    // Superseded success/failure can neither overwrite options nor change the hint.
    for (const oldFails of [false, true]) {
      const old = pending = deferred();
      assert.equal(await list.load(), "applied");
      pending = deferred();
      assert.equal(await list.load(), "applied");
      pending.resolve({ items: [{ alias: "newest", enabled: true }], nextCursor: null });
      await flush();
      assert.equal(hint.hidden, true, `${kind}: next successful refresh clears the hint`);
      const latest = list.snapshot(), latestUrl = url();
      const requestCount = requests.length;
      if (oldFails) old.reject(new Error("stale option failure"));
      else old.resolve({ items: [{ alias: "stale", enabled: true }], nextCursor: "stale-next-page" });
      await flush();
      assert(choices().includes("newest"));
      assert(!choices().includes("stale"));
      assert.equal(requests.length, requestCount, `${kind}: superseded options stop pagination`);
      assert.equal(hint.hidden, true);
      assert.equal(listError.hidden, true);
      assert.deepEqual(list.snapshot(), latest);
      assert.equal(url(), latestUrl);
      assert.deepEqual(project.values(), ["missing-draft"]);
    }
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
