"use strict";

window.NetizenSessionAccess = (() => {
  const node = (id) => document.querySelector(`#session-access-${id}`);
  const groups = ["discovery", "readSend"];
  const chats = new Map(groups.map((group) => [group, window.createConfigChatList(
    (name) => node(`${group}-${name}`), {
      id: `session-access-${group}-group`,
      changed: () => editor.changed(), blocked: () => editor.expired || editor.pending,
    },
  )]));
  const listed = (group) => ["only", "exclude"].includes(node(`${group}-mode`).value);
  const closePickers = () => { for (const chat of chats.values()) chat.close(); };
  const editor = window.createConfigEditor({
    node, path: "/api/v1/session-tool-access", savePath: "/api/v1/session-tool-access/save",
    definition: () => ({
      enabled: node("enabled").checked,
      ...Object.fromEntries(groups.map((group) => [group, {
        mode: node(`${group}-mode`).value, chatIds: listed(group) ? chats.get(group).ids() : [],
      }])),
    }),
    initialize() { for (const chat of chats.values()) chat.initialize(); },
    restore(snapshot) {
      node("enabled").checked = Boolean(snapshot?.enabled);
      for (const group of groups) {
        if (snapshot) {
          node(`${group}-mode`).value = snapshot[group].mode;
          chats.get(group).restore(snapshot[group].chatIds);
        }
      }
      closePickers();
    },
    accepted({enabled, active}) {
      node("restart").hidden = enabled === active;
      node("state").textContent = enabled
        ? "已保存为开启，重启实例后 agent 才能使用会话工具。"
        : "已保存为关闭，重启实例后生效；在此之前 agent 仍可使用会话工具。";
    },
    render() {
      for (const group of groups) {
        const disabled = editor.blocked || !editor.snapshot || !listed(group);
        node(`${group}-targets`).hidden = !listed(group);
        node(`${group}-chats`).disabled = disabled;
        chats.get(group).render(disabled);
      }
    },
    loaded: "",
    saved: "跨会话工具权限已保存。",
    savedStatus: "跨会话工具权限已保存。",
    failed: "请刷新核对当前权限后再保存；本次修改未自动重试。",
  });
  node("enabled").addEventListener("change", editor.changed);
  for (const group of groups) {
    for (const field of ["mode", "chats"]) {
      node(`${group}-${field}`).addEventListener(field === "mode" ? "change" : "input", editor.changed);
    }
  }
  return { load: editor.load, dirty: editor.dirty, discard: editor.discard,
    busy: editor.busy, expire: editor.expire, closePickers };
})();
