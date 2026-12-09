(async () => {
  await flush();
  const refreshButton = document.querySelectorAll("[data-refresh]").find((button) => button.dataset.refresh === "sessions");
  const freshness = document.querySelector("#sessions-refreshed-at");
  for (const [view, kind, endpoint, dataKey] of [
    ["ordinary", "session", "/api/v1/sessions", "sessions"],
    ["temporary", "side", "/api/v1/side-topics", "sides"],
  ]) {
    ordinary.actions = { stop: ordinaryGrant("stop", "ordinary-stop") };
    let row = structuredClone(kind === "side" ? side : ordinary);
    const answer = async () => ({ items: [structuredClone(row)], nextCursor: null });
    if (kind === "side") sideAnswer = answer;
    else ordinaryAnswer = answer;
    await selectSessionTab(view);
    state.tab = "sessions";
    const body = document.querySelector(`#${dataKey}-body`);
    const firstText = body.textContent;
    const firstTimestamp = freshness.textContent;
    const beforeIdle = requests.length;
    row.runtime = kind === "side" ? { ...row.runtime, turnState: "idle" }
      : { ...row.runtime, primaryStatus: "running" };
    await advanceTime(60000);
    assert.equal(requests.length, beforeIdle, "idle Session lists must not make any background request");
    assert.equal(body.textContent, firstText, "new server facts remain undisplayed until an explicit read");
    assert.equal(freshness.textContent, firstTimestamp);

    refreshButton.click(); await flush();
    assert.equal(requests.filter((request) => request.path === endpoint).length >= 2, true);
    assert.notEqual(body.textContent, firstText);
    assert.notEqual(freshness.textContent, firstTimestamp);
    if (kind === "session") {
      const applied = requests.findLast((request) => request.path === endpoint).query;
      assert(applied.get("updatedFrom"));
      assert(!applied.has("updatedBefore"), "refresh must include updates made after the first page load");
    }
    assert.equal(sessionLists[kind].snapshot().refreshedAt, Date.now());
    assert(!requests.some((request) => request.path === "/api/v1/runtime-snapshots"));

    // Actions retain their exact grants and refresh even if the server rejects
    // one because facts changed since the last explicit list read.
    for (const failure of [false, true]) {
      actionFailure = failure;
      actionMessage = `服务端确认 ${kind} <b>已停止</b>`;
      const readsBefore = requests.filter((request) => request.path === endpoint).length;
      const stop = body.querySelectorAll("button").find((button) => button.textContent === "停止");
      assert(stop);
      row.runtime = kind === "side" ? { ...row.runtime, turnState: failure ? "idle" : "running" }
        : { ...row.runtime, primaryStatus: failure ? "idle" : "running" };
      await advanceTime(1000);
      if (failure) {
        // The shared mutation handler refreshes and rethrows to its caller.
        await stop.listeners.get("click")[0]();
        assert.match(statusNode.textContent, /会话状态已变化/);
      } else stop.click();
      await flush();
      const action = requests.findLast((request) => request.path.endsWith("/stop"));
      assert.equal(action.options.method, "POST");
      assert.equal(JSON.parse(action.options.body).actionToken, kind === "side" ? "stop" : "ordinary-stop");
      assert.deepEqual(JSON.parse(action.options.body), fixtureActionPayload(row.actions.stop));
      if (!failure) {
        assert.equal(statusNode.textContent, actionMessage, "the mutation displays the server's result message");
        assert.equal(statusNode.querySelector("b"), null);
      }
      assert.equal(requests.filter((request) => request.path === endpoint).length, readsBefore + 1);
      assert.equal(sessionLists[kind].snapshot().items[0].runtime[kind === "side" ? "turnState" : "primaryStatus"], failure ? "idle" : "running");
      assert.equal(sessionLists[kind].snapshot().refreshedAt, Date.now());
    }
    actionFailure = false;
    actionMessage = "操作完成";

    // Mutation success belongs to the POST; a superseding read owns its error.
    for (const newerFails of [false, true]) {
      const stale = deferred();
      const newest = deferred();
      const setAnswer = (callback) => { if (kind === "side") sideAnswer = callback; else ordinaryAnswer = callback; };
      setAnswer(() => stale.promise);
      const mutation = mutate(`${endpoint}/stop`, row.actions.stop);
      await flush();
      setAnswer(() => newest.promise);
      const replacement = refresh("sessions");
      await flush();
      // A late failure of the replaced read is also supersession, not failure.
      if (newerFails) stale.reject(new Error("obsolete read failed"));
      else stale.resolve({ items: [structuredClone(row)], nextCursor: null });
      await mutation;
      assert.equal(statusNode.textContent, "操作完成");
      assert(!statusNode.className.split(" ").includes("error"));
      if (newerFails) newest.reject(new Error("newest read failed"));
      else newest.resolve({ items: [structuredClone(row)], nextCursor: null });
      assert.equal(await replacement, !newerFails, "refresh retains its boolean contract");
      assert.equal(statusNode.textContent, "操作完成");
      const readError = document.querySelector(kind === "side" ? "#sides-error" : "#sessions-error");
      if (newerFails) assert.match(readError.textContent, /newest read failed/);
      else assert.equal(readError.hidden, true);
    }
    const actualFailure = async () => { throw new Error("actual read failed"); };
    if (kind === "side") sideAnswer = actualFailure;
    else ordinaryAnswer = actualFailure;
    await mutate(`${endpoint}/stop`, row.actions.stop);
    assert.match(statusNode.textContent, /操作完成.*列表刷新失败/);
    assert.equal(await refresh("sessions"), false);
    if (kind === "side") sideAnswer = answer;
    else ordinaryAnswer = answer;
    await refresh("sessions");

    // Failed reads retain both the visible facts and their freshness, and do
    // not schedule retry requests. A later manual refresh recovers immediately.
    const visible = body.textContent;
    const timestamp = freshness.textContent;
    const readFailure = kind === "session" ? "Codex 会话目录读取失败，请稍后刷新。" : "list read unavailable";
    const rejected = async () => { throw new Error(readFailure); };
    if (kind === "side") sideAnswer = rejected;
    else ordinaryAnswer = rejected;
    await advanceTime(1000);
    refreshButton.click(); await flush();
    assert.equal(body.textContent, visible);
    assert.equal(freshness.textContent, timestamp);
    assert.equal(document.querySelector(kind === "side" ? "#sides-error" : "#sessions-error").textContent, readFailure + " 当前仍显示上次成功读取的结果。重试");
    const afterFailure = requests.length;
    await advanceTime(60000);
    assert.equal(requests.length, afterFailure);
    if (kind === "side") sideAnswer = answer;
    else ordinaryAnswer = answer;
    refreshButton.click(); await flush();
    assert.notEqual(freshness.textContent, timestamp);
    assert.equal(document.querySelector(kind === "side" ? "#sides-error" : "#sessions-error").hidden, true);
  }

  // One-shot list reads still render unavailable/archived/local runtime facts
  // faithfully; removing polling must never turn missing knowledge into idle.
  await selectSessionTab("ordinary");
  for (const [pointerState, pointerLabel] of [["current", "当前"], ["inactive", "非当前"]]) {
    ordinaryAnswer = async () => ({ items: [{ ...ordinary, pointerState, catalogState: "active",
      nativeState: "archived", nativeTitle: "<script>untrusted title</script>",
      runtime: { primaryStatus: "idle", primaryStatusResolution: "local", subscriptionState: "subscribed",
        turn: { state: "running" }, goal: { status: "active" } } }], nextCursor: null });
    await refresh("sessions");
    const body = document.querySelector("#sessions-body");
    assert(body.querySelectorAll(".badge").some((node) => node.textContent === pointerLabel));
    assert(body.querySelectorAll(".badge").some((node) => node.textContent === "未归档"), "catalogState owns inventory presentation");
    assert(!body.querySelectorAll(".badge").some((node) => node.textContent === "已归档"), "legacy nativeState is ignored");
    assert.equal(body.querySelector(".runtime-primary").textContent, "空闲", "legacy turn/goal objects cannot override primaryStatus");
    assert(body.querySelector(".runtime-subscription").textContent.includes("已订阅"));
    assert(body.textContent.includes("<script>untrusted title</script>"));
    assert.equal(body.querySelector("script"), null, "untrusted row text stays inert");
  }
  for (const [catalogState, resolution, primaryStatus, label] of [
    ["active", "unavailable", null, "状态暂不可用"],
    ["active", "deferred", null, "状态待确认"],
    ["active", "unavailable", "running", "运行中（待确认）"],
    ["archived", "archived", null, "—"],
    ["archived", "local", "lifecycle-unknown", "生命周期结果未知"],
    ["unknown", "local", "running", "运行中"],
  ]) {
    ordinaryAnswer = async () => ({ items: [{ ...ordinary, catalogState,
      runtime: { ...ordinary.runtime, primaryStatus, primaryStatusResolution: resolution } }], nextCursor: null });
    await refresh("sessions");
    const runtime = document.querySelector("#sessions-body").querySelector(".runtime-state");
    assert.equal(runtime.textContent, label);
    if (resolution === "archived") assert.equal(runtime.querySelector(".runtime-primary").title, "已归档，不查询运行态");
  }

  await selectSessionTab("temporary");
  for (const [sessionState, runtime, stateLabel, label] of [
    ["creating", null, "创建中", "创建中"],
    ["closing", { ...side.runtime, state: "closing" }, "结束中", "结束中"],
    ["failed", null, "失败", "—"],
    ["closed", null, "已结束", "—"],
    ["unavailable", null, "状态待确认", "状态待确认"],
  ]) {
    sideAnswer = async () => ({ items: [{ ...side, sessionState, runtime }], nextCursor: null });
    await refresh("sessions");
    const body = document.querySelector("#sides-body");
    assert.equal(body.querySelector(".side-session-state").querySelector(".badge").textContent, stateLabel);
    assert.equal(body.querySelector(".runtime-state").textContent, label);
  }
  await selectSessionTab("ordinary");
  document.body.dataset.missingItems = "directory-sort";
  document.body.dataset.nativePageSize = "active";
  await refresh("sessions");
  const nativeQuery = requests.findLast((request) => request.path === "/api/v1/sessions").query;
  for (const field of ["sortBy", "sortDirection", "pageSize"]) assert.equal(nativeQuery.has(field), false);
  assert.equal(document.querySelector("#session-page-size").parentElement.hidden, true);
})().catch((error) => { console.error(error); process.exitCode = 1; });
