const baseItems = "/api/v1/work-items";
const definitions = [["todo","待开始"], ["in_progress","进行中"], ["needs_user","待用户处理"],
  ["done","已完成"], ["cancelled","已取消"]].map(([value, label], i) => ({ value, label, order: i, ended: i > 2 }));
const settingsFixture = { enabled: scenario !== "settings", active: scenario !== "settings", toolsLoaded: false, editable: true,
  statuses: definitions, dependencyFilters: [{value:"met", label:"满足（测试）"}, {value:"unmet", label:"未满足（测试）"}],
  relationTypes: [{value:"depends_on", directed:true, forwardLabel:"依赖", reverseLabel:"被依赖"},
    {value:"part_of", directed:true, forwardLabel:"属于", reverseLabel:"包含"},
    {value:"related_to", directed:false, forwardLabel:"相关", reverseLabel:"相关"}],
  actions: { save: fixtureAction("work-items.settings", { resource:"work-item-settings", targetId:"instance" }) } };
const itemRequests = [];
let settingsGate, listResponse, detailResponse, suggestionResponse;
const marker = "<img onerror=...>";
const row = (status, title = marker, itemId = "T-1") => ({ itemId, title, status, labels:[marker],
  parents:[{itemId:"T-4",title:"Parent"}], parentCount:5, membersNotCancelled:3, membersDone:2,
  dependenciesUnmet:3, dependenciesCancelled:1, linkedSessionCount:6, updatedAt:"2026-05-10T04:56:00Z" });
const pageData = (status, title, nextCursor = null) => ({items:[row(status, title)], total:27, nextCursor});
const itemFetch = fetch;
fetch = async (path, options = {}) => {
  const { pathname, searchParams: q } = new URL(path, "https://admin");
  if (!pathname.startsWith(baseItems)) return itemFetch(path, options);
  itemRequests.push({pathname, q, method: options.method || "GET"});
  let data;
  if (pathname === baseItems + "/settings") {
    if (options.method === "POST") settingsFixture.enabled = JSON.parse(options.body).enabled;
    data = settingsGate ? await settingsGate() : structuredClone(settingsFixture);
  } else if (pathname === baseItems) {
    if (q.getAll("label").includes("")) throw Error("标签不能为空");
    data = listResponse ? await listResponse(q) : pageData(q.get("status"), marker, q.has("cursor") ? null : "more");
  } else if (pathname === baseItems + "/labels") {
    data = suggestionResponse ? await suggestionResponse(q) : {labels:[], nextCursor:null};
  } else if (pathname === baseItems + "/detail") data = await detailResponse(q);
  else throw Error("Unexpected API");
  if (data.code === "work_items_disabled") return { ok:false, status:409, json:async () => data };
  return { ok: true, status: 200, json: async () => data };
};
const reads = () => itemRequests.filter(r => r.pathname === baseItems);
const field = k => document.querySelector("#items-" + k);
const buttons = (box, name) => box.querySelectorAll("button").filter(b => b.textContent === name);
const click = async (control) => { assert(control); control.click(); await flush(); };
const viewClick = async name => click(field(name + "-view"));
const apply = async () => { field("filter").dispatch("submit"); await flush(); };
const chooseDependencies = value => { field("dependencies").value = value; field("dependencies").dispatch("change"); };
const activeStatuses = ["todo", "in_progress", "needs_user"];
const refreshItems = async () => { await refresh("items"); await flush(); };
const firstTitle = box => box.querySelector(".item-title");
const checked = status => field("statuses").querySelectorAll("input").find(i => i.value === status);
const urlLabels = () => new URL(href(), "https://admin").searchParams.getAll("label");
const selected = () => field("label-selected").querySelectorAll("button");
const labelKey = key => field("label-input").dispatch("keydown", {key});
const typed = async text => { field("label-input").value = text; field("label-input").dispatch("input"); await flush(); };
// SHIPPED_ADMIN_PAGE
(async () => {
  await flush();
  assert.equal(state.tab, "items");
  if (scenario === "settings") {
    const messages = [
      [false,false,false,"已关闭，已有数据会保留。"],
      [true,false,false,"已保存为开启，重启实例后生效。"],
      [false,true,false,"已保存为关闭，重启实例后生效。"],
      [false,true,true,"已保存为关闭，重启实例后生效；在此之前 agent 仍可使用事项工具。"],
      [true,true,false,"已开启，但 agent 工具未加载。重启实例后会再次尝试加载。"],
      [true,true,true,"已开启，agent 可以使用事项工具。"],
    ];
    assert.equal(reads().length, 0);
    for (const [enabled,active,toolsLoaded,message] of messages) {
      Object.assign(settingsFixture, {enabled,active,toolsLoaded});
      const before = reads().length;
      await refreshItems();
      assert.equal(field("enabled").checked, enabled);
      assert.equal(field("state").textContent, message);
      assert.equal(field("maintenance").hidden, !(enabled !== active || (active && !toolsLoaded)));
      assert.equal(field("content").hidden, !active);
      assert.equal(reads().length - before, active ? 3 : 0);
    }
    field("enabled").click(); assert.equal(window.NetizenWorkItems.dirty(), true);
    confirmResponder = () => false;
    await refreshItems();
    assert.equal(field("save").disabled, false);
    await selectTab("projects"); await selectTab("items");
    assert.equal(field("enabled").checked, false);
    assert.equal(window.NetizenWorkItems.dirty(), true);
    const beforeSave = reads().length;
    field("form").dispatch("submit"); await flush();
    assert.equal(settingsFixture.enabled, false);
    assert.equal(field("content").hidden, false);
    assert.equal(field("maintenance").hidden, false);
    assert.equal(reads().length, beforeSave);
    await apply();
    assert.equal(reads().length, beforeSave + 3);
    assert.equal(reads().some(r => r.method !== "GET"), false);
    assert.equal(itemRequests.filter(r => r.method === "POST").length, 1);
    Object.assign(settingsFixture, {active:false, toolsLoaded:false});
    await refreshItems();
    assert.equal(field("content").hidden, true);
    const inactiveReads = reads().length;
    field("enabled").click();
    field("form").dispatch("submit"); await flush();
    assert.equal(settingsFixture.enabled, true);
    assert.equal(field("content").hidden, true);
    assert.equal(field("maintenance").hidden, false);
    assert.equal(reads().length, inactiveReads);
    settingsFixture.active = true;
    await refreshItems();
    const before = reads().length;
    settingsGate = () => { throw Error("settings unavailable"); };
    await refreshItems();
    assert.equal(field("form").hidden, true);
    assert.equal(field("content").hidden, true);
    assert.match(field("error").textContent, /settings unavailable/);
    assert.equal(reads().length, before);
    settingsGate = null;
    await click(field("error").querySelector("button"));
    assert.equal(field("content").hidden, false);
  } else if (scenario === "board") {
    assert(reads().every(r => r.q.getAll("label").join() === "exhibit,editor"));
    assert.equal(field("board").querySelector(".item-labels").querySelector(".badge").textContent, marker);
    assert.deepEqual(reads().map(r => r.q.getAll("status")), activeStatuses.map(s => [s]));
    assert(reads().every(r => !r.q.has("dependencies")));
    assert.deepEqual(field("dependencies").querySelectorAll("option").slice(1).map(o => [o.value, o.textContent]),
      settingsFixture.dependencyFilters.map(f => [f.value, f.label]));
    chooseDependencies("unmet"); await apply();
    assert(reads().slice(-3).every(r => r.q.get("dependencies") === "unmet"));
    const cols = field("board").children;
    assert.equal(cols.length, 5);
    for (const col of cols.slice(0,3)) {
      assert.match(col.textContent, /27/); assert.match(col.textContent, /等 5 项/);
      assert.match(col.textContent, /2 \/ 3/); assert.match(col.textContent, /已取消 1/);
      assert.match(col.textContent, /T-4 Parent/);
    }
    await click(cols[3].querySelector("button"));
    assert.deepEqual(reads().at(-1).q.getAll("status"), ["done"]);
    assert.equal(reads().at(-1).q.get("dependencies"), "unmet");
    const gate = deferred();
    listResponse = () => gate.promise;
    const more = buttons(cols[0], "加载更多")[0];
    const count = reads().length;
    more.click(); more.click(); await flush();
    assert.equal(reads().length, count + 1); assert.equal(reads().at(-1).q.get("cursor"), "more");
    assert.deepEqual(reads().at(-1).q.getAll("label"), ["exhibit", "editor"]);
    assert.equal(reads().at(-1).q.get("dependencies"), "unmet");
    gate.resolve(pageData("todo", "next")); await flush();
    assert.equal(cols[0].querySelectorAll(".item-title").length, 2);
    listResponse = q => {
      if (q.get("status") === "todo") throw Error("column unavailable");
      return pageData(q.get("status"), "new " + q.get("status"));
    };
    await refreshItems();
    assert.match(cols[0].textContent, /next/); assert.match(cols[0].textContent, /column unavailable/);
    assert.match(cols[1].textContent, /new in_progress/);
    assert.deepEqual(reads().slice(-4).map(r=>r.q.getAll("status")), [...activeStatuses,"done"].map(s => [s]));
    const beforeRetry = reads().length; listResponse = q => pageData(q.get("status"), "recovered");
    await click(buttons(cols[0], "重试")[0]);
    assert.match(cols[0].textContent, /recovered/); assert.equal(reads().length, beforeRetry + 1);
    await click(cols[3].querySelector("button"));
    const beforeRefresh = reads().length;
    listResponse = q => ({ ...pageData(q.get("status"), "latest cards"), total: 1 });
    await refreshItems();
    assert.deepEqual(reads().slice(beforeRefresh).map(r => r.q.get("status")), activeStatuses);
    await click(cols[3].querySelector("button"));
    assert.equal(reads().length, beforeRefresh + 4);
    assert.equal(reads().at(-1).q.get("status"), "done");
    assert.equal(reads().at(-1).q.has("cursor"), false);
    assert.equal(cols[3].querySelector("button").textContent, "已完成 · 1");
    assert.match(cols[3].textContent, /latest cards/);
    checked("todo").click(); checked("cancelled").click();
    listResponse = q => {
      if (q.get("status") === "cancelled") throw Error("first read failed");
      return pageData("todo", "new filter");
    };
    await apply();
    assert.equal(field("board").children.length, 2);
    const [loaded, failed] = field("board").children;
    assert.match(loaded.textContent, /new filter/);
    assert.match(failed.textContent, /first read failed/);
    assert.doesNotMatch(failed.textContent, /没有事项| · 0/);
    assert.doesNotMatch(field("board").textContent, /recovered/);
    assert.deepEqual(reads().at(-1).q.getAll("status"), ["cancelled"]);
    const old = deferred();
    listResponse = () => old.promise;
    chooseDependencies("met"); await apply();
    listResponse = q => pageData(q.get("status"), "current cards");
    chooseDependencies("unmet"); await apply();
    old.resolve(pageData("todo","outdated cards")); await flush();
    assert.match(field("board").textContent, /current cards/);
    assert.doesNotMatch(field("board").textContent, /outdated cards/);
  } else if (scenario === "navigation") {
    assert.deepEqual(urlLabels(), ["exhibit", "editor"]);
    assert.deepEqual(reads().at(-1).q.getAll("label"), urlLabels());
    assert.equal(field("rows").querySelector(".item-labels").querySelector(".badge").textContent, marker);
    await typed("draft label"); labelKey("Enter");
    assert.equal(field("list").hidden, false);
    assert.deepEqual(reads().at(-1).q.getAll("status"), ["done"]);
    for (const [k,v] of [["keyword","guide"],["partOf","T-3"],["dependencies","met"],["pageSize","50"]]) assert.equal(reads().at(-1).q.get(k),v);
    assert.equal(field("dependencies").value, "met");
    assert(!href().includes("cursor")); assert(!href().includes("actionToken"));
    field("keyword").value = "unsaved";
    checked("needs_user").click(); chooseDependencies("unmet");
    await viewClick("board");
    assert.deepEqual(reads().at(-1).q.getAll("label"), ["exhibit", "editor"]);
    assert.equal(selected().length, 3);
    assert.deepEqual(reads().at(-1).q.getAll("status"), ["done"]);
    assert.equal(field("keyword").value, "unsaved"); assert(checked("needs_user").checked);
    assert.equal(field("dependencies").value, "unmet"); assert.equal(reads().at(-1).q.get("dependencies"), "met");
    await apply();
    assert(href().includes("keyword=unsaved"));
    assert.deepEqual(urlLabels(), ["exhibit", "editor", "draft label"]);
    assert(href().includes("dependencies=unmet"));
    assert.equal(field("board").children.length, 2);
    window.history.go(-1); await flush();
    assert.deepEqual(urlLabels(), ["exhibit", "editor"]); assert.equal(selected().length, 2);
    assert.equal(field("keyword").value, "guide"); assert.equal(field("board").children.length, 1);
    assert.equal(field("dependencies").value, "met"); assert.equal(reads().at(-1).q.get("dependencies"), "met");
    window.history.go(-1); await flush();
    assert.equal(field("list").hidden, false); assert(!reads().at(-1).q.has("cursor"));
    window.history.go(1); await flush();
    assert.deepEqual(reads().at(-1).q.getAll("label"), ["exhibit", "editor"]);
    assert.equal(field("board").hidden, false); assert.equal(field("dependencies").value, "met");
    await viewClick("list");
    listResponse = () => pageData("done","on second","third");
    await click(field("next"));
    for (const callback of windowEvents.get("pagehide") || []) callback({});
    const beforeRestore = itemRequests.length;
    for (const callback of windowEvents.get("pageshow") || []) callback({persisted:true});
    await flush();
    assert.deepEqual(itemRequests.slice(beforeRestore).map(r=>r.pathname), [baseItems + "/settings", baseItems]);
    assert.deepEqual(reads().at(-1).q.getAll("label"), ["exhibit", "editor"]);
    assert(!reads().at(-1).q.has("cursor"));
    assert.equal(reads().at(-1).q.get("dependencies"), "met");
    listResponse = q => pageData("done", q.has("cursor") ? "on second" : "first", q.has("cursor") ? "third" : "more");
    await refreshItems(); await click(field("next")); const pageTwo = field("page").textContent;
    assert.deepEqual(reads().at(-1).q.getAll("label"), ["exhibit", "editor"]);
    assert.equal(reads().at(-1).q.get("dependencies"), "met");
    listResponse = () => { throw Error("page failed"); };
    await click(field("next")); assert.equal(reads().at(-1).q.get("cursor"), "third");
    assert.match(field("rows").textContent,/on second/); assert.equal(field("page").textContent,pageTwo);
    listResponse = () => pageData("done","third page");
    await click(buttons(field("list-status"),"重试")[0]); assert.equal(reads().at(-1).q.get("cursor"),"third");
    await click(field("prev")); assert.equal(reads().at(-1).q.get("cursor"),"more");
    checked("done").click(); chooseDependencies(""); await apply();
    assert.deepEqual(reads().at(-1).q.getAll("status"), activeStatuses);
    assert(!href().includes("dependencies")); assert(!reads().at(-1).q.has("dependencies"));
    assert(!href().includes("cursor"));
    listResponse = () => { throw Error("first page failed"); };
    field("keyword").value = " different "; await apply();
    assert.equal(new URL(href(), "https://admin").searchParams.get("keyword"), " different ");
    assert.equal(field("rows").textContent, "");
    assert.equal(field("page").textContent, "");
    assert(field("prev").disabled && field("next").disabled);
    assert.match(field("list-status").textContent, /first page failed/);
    listResponse = () => pageData("todo","first page recovered");
    await click(buttons(field("list-status"),"重试")[0]);
    assert(!reads().at(-1).q.has("cursor")); assert.equal(reads().at(-1).q.get("keyword")," different ");
    assert.match(field("rows").textContent, /first page recovered/);
  } else if (scenario === "invalid-label") {
    assert.deepEqual(reads().at(-1).q.getAll("label"), ["exhibit", ""]);
    assert.match(field("list-status").textContent, /标签不能为空/);
    assert.equal(field("rows").children.length, 0);
    await click(selected()[1]); await apply();
    assert.deepEqual(urlLabels(), ["exhibit"]); assert(firstTitle(field("rows")));
  } else if (scenario === "labels") {
    const catalog = label => ({labels:[{label, itemCount:7}], nextCursor:null});
    const old = deferred();
    suggestionResponse = q => q.get("keyword") === "older" ? old.promise : catalog("on an unloaded item");
    const count = reads().length;
    await typed("older"); await typed("unloaded");
    assert.equal(itemRequests.at(-1).q.get("keyword"), "unloaded");
    old.resolve(catalog("obsolete suggestion")); await flush();
    assert.doesNotMatch(field("label-suggestions").textContent, /obsolete/);
    const olderFailure = deferred();
    suggestionResponse = q => q.get("keyword") === "failed" ? olderFailure.promise : catalog("on an unloaded item");
    await typed("failed"); await typed("unloaded");
    olderFailure.reject(Error("obsolete failure")); await flush();
    assert.equal(field("label-error").textContent, "");
    await click(buttons(field("label-suggestions"), "on an unloaded item (7)")[0]);
    await typed("中文");
    field("label-input").dispatch("keydown", {key:"Enter", isComposing:true});
    assert.equal(field("label-input").value, "中文"); assert.equal(selected().length, 1);
    await typed("");
    field("label-input").dispatch("keydown", {key:"Backspace", isComposing:true});
    assert.equal(selected().length, 1);
    await typed(marker); labelKey("Enter");
    await typed("discard"); await click(field("label-add")); labelKey("Backspace");
    assert.equal(selected().length, 2);
    assert(selected()[1].getAttribute("aria-label").includes(marker));
    assert.equal(selected()[1].querySelector("img"), null);
    assert.equal(reads().length, count);
    await typed("第三个标签"); await apply();
    assert.deepEqual(urlLabels(), ["on an unloaded item", marker, "第三个标签"]);
    assert.equal(field("label-input").value, "");
    assert(reads().slice(-3).every(r => r.q.getAll("label").join() === urlLabels().join()));
    await viewClick("list"); await click(field("next"));
    const page = field("page").textContent, items = field("rows").textContent, n = reads().length;
    suggestionResponse = () => { throw Error("suggestion query failed"); };
    await typed("keep typed text");
    assert.match(field("label-error").textContent, /suggestion query failed/);
    assert.equal(field("label-input").value, "keep typed text");
    assert.equal(selected().length, 3); assert.equal(reads().length, n);
    assert.equal(field("page").textContent, page); assert.equal(field("rows").textContent, items);
    const late = deferred(); suggestionResponse = () => late.promise;
    await typed("leave"); await selectTab("projects");
    late.resolve(catalog("left page")); await flush();
    assert.equal(field("label-suggestions").textContent, "");
    assert.equal(field("rows").children.length, 0);
  } else if (scenario === "invalid" || scenario === "repeated") {
    assert.equal(reads().length, 0);
    assert(field("error").textContent.trim()); assert(field("list").hidden && field("board").hidden);
    chooseDependencies(""); await apply();
    assert(!href().includes("dependencies")); assert(!field("board").hidden);
    assert(reads().length > 0 && reads().every(r => !r.q.has("dependencies")));
  } else if (scenario === "stale") {
    await viewClick("list");
    let gate = deferred(); listResponse = () => gate.promise;
    refresh("items"); await flush();
    listResponse = () => pageData("todo", "later success");
    await refreshItems();
    gate.resolve(pageData("todo","stale refresh")); await flush();
    assert.match(field("rows").textContent, /later success/); assert.doesNotMatch(field("rows").textContent,/stale refresh/);
    gate = deferred(); listResponse = () => gate.promise;
    field("keyword").value = "old"; await apply();
    listResponse = () => pageData("todo","fresh query");
    field("keyword").value = "new"; await apply();
    gate.resolve(pageData("todo","stale query")); await flush();
    assert.match(field("rows").textContent,/fresh query/);
    for (const failure of ["ordinary", "work_items_disabled"]) {
      const old = deferred();
      listResponse = () => old.promise;
      field("keyword").value = "old-" + failure; await apply();
      assert.match(field("list-status").textContent, /加载中/);
      listResponse = () => ({...pageData("todo", "current rows", "current cursor"), total:41});
      field("keyword").value = "new-" + failure; await apply();
      const requests = itemRequests.length;
      const currentPage = () => ({
        rows:field("rows").textContent, page:field("page").textContent, status:field("list-status").textContent,
        prev:field("prev").disabled, next:field("next").disabled, hidden:field("content").hidden, url:href(),
      });
      const current = currentPage();
      assert.match(current.rows, /current rows/); assert.match(current.page, /共 41 项/);
      assert.equal(current.status, ""); assert(current.prev && !current.next && !current.hidden);
      if (failure === "ordinary") old.reject(Error("late read failed"));
      else old.resolve({code:failure, message:"本实例已关闭事项。"});
      await flush();
      assert.deepEqual(currentPage(), current, failure);
      assert.equal(itemRequests.length, requests, "a late " + failure + " must not reload the current query");
    }
    gate = deferred(); listResponse = () => gate.promise;
    refresh("items"); await flush(); await selectTab("projects");
    gate.resolve(pageData("todo","stale visit")); await flush();
    assert.doesNotMatch(field("rows").textContent,/stale visit/);
    gate = deferred();
    selectTab("items"); await flush();
    chooseDependencies("met"); await apply();
    expireAdminSession();
    gate.resolve(pageData("todo","expired")); await flush();
    assert.equal(field("content").hidden,true); assert.equal(field("rows").children.length,0);
    assert.equal(new URL(document.querySelector("#auth-expired a").href, "https://admin").searchParams.get("next"), href());
    assert(href().includes("dependencies=met"));
    assert.deepEqual(urlLabels(), ["exhibit", "editor"]);
  } else if (scenario === "detail") {
    const rendered = "<p>server preview</p>", sinkCalls = [];
    const sink = window.NetizenContentPreview.renderMarkdown;
    window.NetizenContentPreview.renderMarkdown = (target, html) => { sinkCalls.push(html); sink(target, html); };
    let description = "line one\n" + marker, descriptionHtml = null;
    const loc = { bindingId:"binding-A", projectAlias:"sample", chatId:"oc_a", materialized:true, topicUrl:"https://applink.feishu.cn/client/chat/open?openChatId=oc_a" };
    const createdAt = "2026-04-01T10:00:00Z", updatedAt = "2026-05-02T11:30:00Z";
    const payload = id => ({ item:{ itemId:id, title:marker, description, descriptionHtml, status:"todo", createdAt, updatedAt, labels:[marker] },
      relations:[{itemId:"T-7",title:"other",note:marker,status:"todo",type:"depends_on",direction:"reverse"}],
      nextRelationCursor:"edges", sessions:[
        {id:"thread", netizen:loc, summaryAvailable:true, displayName:null, lastActivity:null, runtimeStatus:"compacting"},
        {id:"thread-B", netizen:{...loc,bindingId:"binding-B", topicUrl:"https://applink.feishu.cn/client/thread/open?threadId=x"}, summaryAvailable:false, displayName:null, lastActivity:null, runtimeStatus:"idle"},
      ],
      nextSessionCursor:"linked" });
    const rejectedLocations = [
      "javascript:void(0)", "https://example.invalid/client/chat/open",
      "https://applink.feishu.cn.example.invalid/client/chat/open",
      "https://fixture@applink.feishu.cn/client/chat/open", "https://:fixture@applink.feishu.cn/client/chat/open",
      "https://applink.feishu.cn/client/other/open",
    ];
    const gate = deferred(); let failEdges = true;
    detailResponse = q => {
      assert.equal(q.get("section"), q.has("relationCursor") ? "relations" : q.has("sessionCursor") ? "sessions" : null);
      if (q.get("itemId") === "T-7") return gate.promise;
      if (q.has("relationCursor") && failEdges) throw Error("edges unavailable");
      const data = payload(q.get("itemId"));
      if (q.has("sessionCursor")) {
        data.sessions = rejectedLocations.map((topicUrl, i) => ({
          netizen:{...loc, bindingId:"binding-" + i, chatId:"oc_example" + i, topicUrl},
          displayName:"second session " + i, summaryAvailable:true, lastActivity:23, runtimeStatus:null,
        }));
        data.nextSessionCursor = null;
      }
      if (q.has("relationCursor")) {
        data.relations = settingsFixture.relationTypes.flatMap(type =>
          (type.directed ? ["forward", "reverse"] : ["undirected"]).flatMap(direction =>
            [...definitions.map(s => s.value), "new-status"].map(status => ({
              itemId:"T-7", title:"other", type:type.value, status, direction, note:marker,
            }))));
        data.nextRelationCursor = null;
      }
      return data;
    };
    const original = firstTitle(field("board"));
    assert.equal(original.textContent, "T-1 · " + marker); assert.equal(original.querySelector("img"),null);
    await click(original); assert.equal(field("detail").open,true);
    assert.equal(field("description").textContent, description); assert.deepEqual(sinkCalls, []);
    assert.equal(field("description").querySelector("img"), null);
    assert.equal(field("detail-number").textContent, "T-1"); assert.equal(field("detail-title").textContent, marker);
    assert.equal(field("detail-meta").querySelector(".badge").textContent, "待开始");
    assert.equal(field("detail-labels").querySelector(".badge").textContent, marker);
    for (const [label, value] of [["创建时间", createdAt], ["更新时间", updatedAt]]) {
      assert(field("detail-meta").querySelectorAll("span").some(div =>
        div.textContent.includes(label) && div.textContent.includes(sessionDateLabel(value))));
    }
    assert.deepEqual(field("sessions").querySelectorAll("h5").map(h => h.textContent), ["未命名会话", "不可用"]);
    assert.match(field("sessions").textContent,/压缩上下文中/);
    for (const [i, session] of payload("T-1").sessions.entries()) {
      const card = field("sessions").querySelectorAll("article")[i];
      assert(card.querySelector(".badge").textContent);
      assert(card.querySelectorAll("a").some(a => a.href === session.netizen.topicUrl && a.textContent.includes("飞书")));
      assert(card.textContent.includes(session.netizen.chatId));
    }
    assert.match(field("relations").textContent,/被依赖/); assert(field("relations").textContent.includes(marker));
    await click(buttons(field("relations"),"加载更多")[0]);
    assert.match(field("relations").textContent,/edges unavailable/); assert.match(field("sessions").textContent,/thread/);
    await click(buttons(field("sessions"),"加载更多")[0]); assert.match(field("sessions").textContent,/second session/);
    const added = field("sessions").querySelectorAll("article").slice(2);
    assert.equal(added.length, rejectedLocations.length);
    added.forEach((card, i) => {
      assert.deepEqual(card.querySelectorAll("a").map(a => a.href), ["/sessions/ordinary?identity=binding-" + i + "&updatedRange=all"], rejectedLocations[i]);
      assert(card.querySelectorAll("span").some(s => s.textContent === "飞书　oc_example" + i), rejectedLocations[i]);
    });
    assert(field("sessions").querySelectorAll("a").some(a => a.href.startsWith("/sessions/ordinary?identity=binding-A")));
    failEdges = false; await click(buttons(field("relations"),"重试")[0]);
    const groups = field("relations").querySelectorAll(".item-relation-group");
    assert.deepEqual(groups.map(g => g.querySelector("h5").textContent), ["依赖","被依赖","属于","包含","相关"]);
    for (const group of groups) for (const line of group.querySelectorAll(".item-relation")) {
      const badge = line.querySelector(".badge");
      const mark = line.querySelector(".item-prerequisite");
      if (badge.textContent === "new-status") assert.equal(badge.className, "badge");
      if (group === groups[0] && badge.textContent !== "已完成") {
        assert(mark?.textContent); assert.equal(mark.textContent.includes("取消"), badge.textContent === "已取消");
      } else assert.equal(mark, null);
    }
    assert.deepEqual(sinkCalls, []);
    await click(firstTitle(field("relations"))); assert.equal(field("detail-number").textContent, "T-7");
    await click(field("close")); assert.equal(document.activeElement, original);
    descriptionHtml = rendered;
    await click(original); gate.resolve(payload("T-7")); await flush();
    assert(document.querySelector(".item-session-ids").textContent.includes(nativeIdLabel + "　thread"));
    assert.equal(field("detail-title").textContent, marker); assert.equal(field("detail-number").textContent, "T-1");
    assert.deepEqual(sinkCalls, [rendered]);
    assert.equal(field("description").querySelector(".markdown-preview").innerHTML, rendered);
    await click(field("close")); assert.equal(document.activeElement, original);
    description = ""; descriptionHtml = "";
    await click(original);
    assert(field("description").textContent.trim()); assert.deepEqual(sinkCalls, [rendered]);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
