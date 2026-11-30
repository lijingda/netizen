"use strict";

window.NetizenWorkItems = (() => {
  const node = (name) => document.querySelector(`#items-${name}`);
  const path = "/api/v1/work-items";
  const el = (tag, text, cls) => {
    const element = document.createElement(tag);
    if (text != null) element.textContent = String(text);
    if (cls) element.className = cls;
    return element;
  };
  function button(text, click, disabled = false) {
    const element = el("button", text, "action compact");
    element.type = "button";
    element.disabled = disabled;
    element.addEventListener("click", click);
    return element;
  }
  function errorNotice(message, retry) {
    const box = el("div", null, "list-error");
    box.setAttribute("role", "status");
    box.append(el("span", message), button("重试", retry));
    return box;
  }
  function urlQuery(raw) {
    const input = new URLSearchParams(raw), query = new URLSearchParams();
    if (input.get("view") === "list") query.set("view", "list");
    for (const value of [...new Set(input.getAll("status").filter(Boolean))].sort()) query.append("status", value);
    for (const key of ["keyword", "partOf"]) {
      const value = input.get(key)?.trim();
      if (value) query.set(key, value);
    }
    if (input.get("pageSize") === "50") query.set("pageSize", "50");
    return query;
  }

  let query = urlQuery(), settings = null, visit = 0, active = false, expired = false;
  let draftStatuses = [], columns = new Map(), list, detail, opener;
  const page = () => ({ items: [], total: null, next: null, history: [], busy: false, error: "" });
  const isList = () => query.get("view") === "list";
  const statuses = () => settings.statuses.filter(s => query.has("status") ? query.getAll("status").includes(s.value) : !s.ended);
  const label = (status) => settings.statuses.find(s => s.value === status)?.label || status;

  const editor = window.createConfigEditor({
    node, path: path + "/settings", lockRead: true,
    definition: () => ({ enabled: node("enabled").checked }),
    restore(snapshot) { node("enabled").checked = Boolean(snapshot?.enabled); },
    loaded: "", saved: "", savedStatus: "事项配置已保存。", failed: "请刷新核对当前配置后再保存。",
    accepted(value) {
      // A save returns an authoritative switch snapshot, even if a page read is in flight.
      if (editor.pending && active && !expired) {
        ++visit;
        presentSettings(value);
        if (value.enabled) startPages();
      }
    },
  });
  node("enabled").addEventListener("change", editor.changed);

  function presentSettings(value) {
    settings = value;
    node("form").hidden = false;
    node("state").textContent = value.enabled
      ? (value.toolsLoaded ? "已开启，agent 可以使用事项工具。" : "已开启，但 agent 工具未加载。重启实例后会再次尝试加载。")
      : (value.toolsLoaded ? "已关闭，新调用会被拒绝。重启实例后，agent 将不再看到这些工具。" : "已完全关闭，已有数据会保留。");
    node("maintenance").hidden = value.enabled === value.toolsLoaded;
    node("content").hidden = !value.enabled;
    if (value.enabled) renderFilters();
    else {
      window.NetizenList.error("items", "");
      resetPages();
    }
  }

  function renderFilters() {
    node("statuses").replaceChildren();
    for (const s of settings.statuses) {
      const input = el("input");
      input.type = "checkbox"; input.value = s.value; input.checked = draftStatuses.includes(s.value);
      input.addEventListener("change", () => {
        draftStatuses = [...node("statuses").querySelectorAll("input")].filter(i => i.checked).map(i => i.value);
      });
      const field = el("label"); field.append(input, el("span", s.label)); node("statuses").append(field);
    }
  }
  function restore(raw) {
    query = urlQuery(raw);
    draftStatuses = query.getAll("status");
    node("keyword").value = query.get("keyword") || "";
    node("part-of").value = query.get("partOf") || "";
    node("size").value = query.get("pageSize") || "20";
    resetPages();
  }
  function resetPages() {
    closeDetail();
    columns = new Map(); list = page();
    node("board").replaceChildren(); node("rows").replaceChildren();
    node("list-status").replaceChildren(); node("page").textContent = "";
  }
  function changeQuery(next) {
    if (!active || !settings?.enabled) return;
    ++visit;
    query = urlQuery(next);
    resetPages();
    syncPageUrl();
    startPages();
  }
  node("filter").addEventListener("submit", event => {
    event.preventDefault();
    const next = new URLSearchParams(query);
    next.delete("status");
    draftStatuses.forEach(s => next.append("status", s));
    next.set("keyword", node("keyword").value); next.set("partOf", node("part-of").value);
    next.set("pageSize", node("size").value);
    changeQuery(next);
  });
  for (const view of ["board", "list"]) node(view + "-view").addEventListener("click", () => {
    if (isList() === (view === "list")) return;
    const next = new URLSearchParams(query); next.set("view", view); changeQuery(next);
  });

  function suspend() {
    active = false; settings = null; ++visit;
    node("form").hidden = node("content").hidden = true;
    resetPages();
  }
  async function load({ entering = false } = {}) {
    if (expired) return false;
    if (!entering && editor.busy()) return false;
    if (!entering && editor.dirty()) {
      const before = visit;
      if (!(await confirmDiscardChanges(true)) || before !== visit) return false;
      editor.discard();
    }
    active = true;
    const id = ++visit;
    // Retain successful pages for a manual refresh, but hide them until the switch is known.
    settings = null;
    node("form").hidden = node("content").hidden = true;
    window.NetizenList.error("items", "");
    closeDetail();
    try {
      let value;
      if (entering && (editor.dirty() || editor.busy())) value = await api(path + "/settings");
      else {
        if (!(await editor.load())) return false;
        value = editor.snapshot;
      }
      if (id !== visit) return false;
      presentSettings(value);
      if (value.enabled) await startPages();
      return true;
    } catch (error) {
      if (id === visit) {
        resetPages();
        window.NetizenList.error("items", error.message, () => load());
      }
      return false;
    }
  }

  function itemButton(item) {
    const control = button(`${item.itemId} · ${item.title}`, () => openDetail(item.itemId, control));
    control.className = "item-title";
    control.dataset.itemId = item.itemId;
    return control;
  }
  function summary(item) {
    const parents = item.parents.map(p => `${p.itemId} ${p.title}`).join("、");
    return [parents + (item.parentCount > item.parents.length ? ` 等 ${item.parentCount} 项` : "") || "—",
      item.membersNotCancelled ? `${item.membersDone} / ${item.membersNotCancelled}` : "",
      String(item.dependenciesUnmet) + (item.dependenciesCancelled ? `（其中已取消 ${item.dependenciesCancelled}）` : ""),
      String(item.linkedSessionCount), sessionDateLabel(item.updatedAt)];
  }
  function renderColumn(s, column, collapsible, toggleColumn, more) {
    const { box, expanded, total } = column;
    const heading = el("h3");
    const name = s.label + (total == null ? "" : ` · ${total}`);
    if (collapsible) {
      const toggle = button(name, toggleColumn);
      toggle.setAttribute("aria-expanded", String(expanded)); heading.append(toggle);
    } else heading.textContent = name;
    box.replaceChildren(heading);
    if (!expanded) return;
    for (const item of column.items) {
      const card = el("article", null, "item-card"), title = el("h4");
      title.append(itemButton(item)); card.append(title);
      summary(item).forEach((value, i) => {
        if (value) card.append(el("div", `${["直接所属", "从属进度", "未满足依赖", "关联会话", "更新于"][i]}　${value}`));
      });
      box.append(card);
    }
    if (column.error) box.append(errorNotice(column.error, column.retry));
    else if (column.busy) box.append(el("p", "加载中…", "hint"));
    else if (total === 0) box.append(el("p", "没有事项", "hint"));
    if (column.next) box.append(button("加载更多", more, column.busy));
  }
  function showColumn(column) {
    const status = column.status;
    renderColumn(status, column, status.ended && !query.has("status"), () => {
      column.expanded = !column.expanded;
      if (column.expanded && column.total == null && !column.busy) readPage(column, [status.value]);
      else showColumn(column);
      column.box.querySelector("h3 button")?.focus();
    }, () => readPage(column, [status.value], column.next));
  }
  function renderList(list, pageSize) {
    const rows = node("rows"); rows.replaceChildren();
    for (const item of list.items) {
      const row = el("tr"), title = el("td");
      title.append(itemButton(item)); row.append(title, el("td", label(item.status)));
      for (const value of summary(item)) row.append(el("td", value, value ? "" : "item-empty-progress"));
      rows.append(row);
    }
    if (list.total === 0 && !list.error) window.NetizenList.empty(rows, 7, "没有匹配的事项");
    window.NetizenList.labelRows(rows);
    const status = node("list-status");
    status.replaceChildren();
    if (list.error) status.append(errorNotice(list.error, list.retry));
    else if (list.busy) status.append(el("span", "加载中…"));
    node("page").textContent = list.total == null ? "" :
      `第 ${list.history.length + 1} 页 · 共 ${list.total} 项 · 每页 ${pageSize} 项`;
    node("prev").disabled = list.busy || !list.history.length;
    node("next").disabled = list.busy || !list.next;
  }
  function listPage(cursor, history) {
    return readPage(list, statuses().map(s => s.value), cursor, history);
  }
  node("prev").addEventListener("click", () => {
    if (list.history.length) listPage(list.history.at(-1), list.history.slice(0, -1));
  });
  node("next").addEventListener("click", () => {
    if (list.next) listPage(list.next, [...list.history, list.cursor || null]);
  });

  async function readPage(target, selected, cursor = null, history = []) {
    if (!settings?.enabled || target.busy) return;
    const id = visit;
    const column = target !== list;
    const render = column ? () => showColumn(target) : () => renderList(target, query.get("pageSize") || 20);
    const params = new URLSearchParams(query);
    params.delete("view"); params.delete("status");
    selected.forEach(s => params.append("status", s));
    if (cursor) params.set("cursor", cursor);
    target.busy = true; target.error = ""; render();
    try {
      const data = await api(`${path}?${params}`);
      if (id !== visit) return;
      Object.assign(target, { items: column && cursor ? target.items.concat(data.items) : data.items,
        total: data.total, next: data.nextCursor, cursor, history });
    } catch (error) {
      if (id !== visit) return;
      if (error.code === "work_items_disabled") { suspend(); load({ entering: true }); return; }
      target.error = error.message;
      target.retry = () => readPage(target, selected, cursor, history);
    } finally {
      if (id === visit) { target.busy = false; render(); }
    }
  }

  async function startPages() {
    const valid = query.getAll("status").every(value => settings.statuses.some(s => s.value === value));
    window.NetizenList.error("items", valid ? "" : "状态筛选无效，请调整筛选条件。", () => load());
    if (!valid) { node("board").hidden = node("list").hidden = true; return; }
    const table = isList();
    node("list").hidden = !table; node("board").hidden = table;
    node("list-view").setAttribute("aria-pressed", String(table));
    node("board-view").setAttribute("aria-pressed", String(!table));
    if (table) { list.busy = false; return listPage(); }
    const visible = query.has("status") ? statuses() : settings.statuses;
    const reads = [];
    for (const s of visible) {
      let column = columns.get(s.value);
      if (!column) {
        column = { ...page(), status: s, box: el("section", null, "items-column"), expanded: query.has("status") || !s.ended };
        columns.set(s.value, column);
        node("board").append(column.box);
      }
      column.busy = false;
      if (column.expanded) reads.push(readPage(column, [s.value]));
      else showColumn(column);
    }
    await Promise.all(reads);
  }

  function closeDetail() {
    detail = null;
    if (node("detail").open) {
      node("detail").close();
      const controls = node("content").querySelectorAll(".item-title");
      const target = node("content").contains(opener) ? opener :
        [...controls].find(control => control.dataset.itemId === opener?.dataset.itemId);
      (target || node(isList() ? "list-view" : "board-view")).focus();
    }
    opener = null;
  }
  node("close").addEventListener("click", closeDetail);
  node("detail").addEventListener("close", () => { if (!node("detail").open) detail = null; });
  node("detail").addEventListener("cancel", e => { e.preventDefault(); closeDetail(); });
  function openDetail(itemId, control) {
    if (!settings?.enabled) return;
    if (!node("detail").open) { opener = control; node("detail").showModal(); }
    detail = { itemId, relations: [], sessions: [], pending: new Set(), errors: {} };
    node("detail-title").textContent = itemId;
    node("detail-info").replaceChildren(el("p", "加载中…"));
    node("relations").replaceChildren(); node("sessions").replaceChildren();
    node("close").focus();
    readDetail("item");
  }
  function renderRelations(view, box) {
    for (const type of settings.relationTypes) {
      for (const direction of type.directed ? ["forward", "reverse"] : ["undirected"]) {
        const edges = view.relations.filter(r => r.type === type.value && r.direction === direction);
        if (!edges.length) continue;
        box.append(el("h5", direction === "reverse" ? type.reverseLabel : type.forwardLabel));
        for (const r of edges) {
          const line = el("div", null, "item-relation");
          line.append(itemButton(r), el("span", label(r.status)));
          if (r.note) line.append(el("p", r.note));
          box.append(line);
        }
      }
    }
  }
  function renderSessions(view, box) {
    for (const session of view.sessions) {
      const loc = session.netizen;
      const row = el("article", null, "item-card");
      row.append(el("h5", session.summaryAvailable ? (session.displayName || "未命名会话") : "不可用"));
      const identity = session.id || loc.bindingId;
      row.append(el("div", `${loc.projectAlias} · ${identity}`));
      const location = el("span", [loc.chatId, loc.topicId].filter(Boolean).join(" / ") || "不可用");
      let url;
      try { url = new URL(loc.topicUrl); } catch { /* Keep the location as text. */ }
      if (url?.origin === "https://applink.feishu.cn" && !url.username && !url.password &&
          ["/client/chat/open", "/client/thread/open"].includes(url.pathname)) {
        const link = el("a", location.textContent); link.href = url.href; row.append(link);
      } else row.append(location);
      const runtime = session.runtimeStatus ? localizedLabel(runtimeLabels, session.runtimeStatus) : "不可用";
      const activity = session.lastActivity == null ? "不可用" : nativeSessionDateLabel(session.lastActivity);
      row.append(el("div", `运行状态　${runtime}`), el("div", `最近活动　${activity}`));
      const link = el("a", "在普通会话中查看");
      const params = new URLSearchParams({ identity: loc.bindingId, updatedRange: "all" });
      link.href = `/sessions/ordinary?${params}`; row.append(link); box.append(row);
    }
  }
  function renderDetailPage(view, part) {
    const box = node(part); box.replaceChildren();
    if (part === "relations") renderRelations(view, box); else renderSessions(view, box);
    if (view.errors[part]) box.append(errorNotice(view.errors[part], () => readDetail(part)));
    else if (!view[part].length) box.append(el("p", part === "relations" ? "没有直接关系" : "没有关联会话", "hint"));
    if (view[part + "Cursor"]) box.append(button("加载更多", () => readDetail(part), view.pending.has(part)));
  }
  async function readDetail(part) {
    const view = detail;
    if (!view || view.pending.has(part)) return;
    view.pending.add(part);
    const params = new URLSearchParams({ itemId: view.itemId });
    if (part !== "item") {
      params.set(part === "sessions" ? "sessionCursor" : "relationCursor", view[part + "Cursor"]);
      renderDetailPage(view, part);
    }
    try {
      const data = await api(`${path}/detail?${params}`);
      if (detail !== view) return;
      if (part === "item") {
        node("detail-title").textContent = `${data.item.itemId} · ${data.item.title}`;
        node("detail-info").replaceChildren(el("p", label(data.item.status)),
          el("p", data.item.description, "item-description"),
          el("div", `创建时间　${sessionDateLabel(data.item.createdAt)}`),
          el("div", `更新时间　${sessionDateLabel(data.item.updatedAt)}`));
      }
      for (const key of part === "item" ? ["relations", "sessions"] : [part]) {
        view[key].push(...data[key]);
        view[key + "Cursor"] = data[key === "relations" ? "nextRelationCursor" : "nextSessionCursor"];
        view.errors[key] = "";
      }
    } catch (error) {
      if (detail !== view) return;
      if (error.code === "work_items_disabled") { suspend(); load({ entering: true }); return; }
      if (part === "item") node("detail-info").replaceChildren(errorNotice(error.message, () => readDetail(part)));
      else view.errors[part] = error.message;
      if (part === "item") return;
    } finally {
      view.pending.delete(part);
    }
    if (detail === view) for (const key of part === "item" ? ["relations", "sessions"] : [part]) renderDetailPage(view, key);
  }

  window.addEventListener("pageshow", event => {
    if (event.persisted && !expired && state.tab === "items") {
      restore(window.location.search);
      load({ entering: true });
    }
  });
  restore();
  return { load, urlQuery, applied: () => query.toString(), restore,
    dirty: editor.dirty, busy: editor.busy, discard: editor.discard,
    leave() { suspend(); }, pageHide: suspend, expire() { expired = true; suspend(); editor.expire(); } };
})();
