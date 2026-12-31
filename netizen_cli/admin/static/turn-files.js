"use strict";

window.NetizenTurnFiles = (() => {
  const node = (name) => document.querySelector(`#turn-files-${name}`);
  let draft = null;
  const editor = window.createConfigEditor({
    node, path: "/api/v1/turn-files/settings", lockRead: true,
    definition: () => ({ settings: { enabled: draft } }),
    restore: (snapshot) => { draft = snapshot ? snapshot.settings.enabled : null; },
    render() { node("enabled").checked = Boolean(draft); },
    loaded: "保存后对本实例的所有会话生效。",
    saved: "本轮文件配置已保存，对之后的结果生效。",
    savedStatus: "本轮文件配置已保存。",
    failed: "请刷新核对当前配置后再保存；本次修改未自动重试。",
  });
  node("enabled").addEventListener("change", () => {
    if (editor.blocked || !editor.editable) return;
    draft = node("enabled").checked;
    editor.changed();
  });
  return { load: editor.load, dirty: editor.dirty, discard: editor.discard,
    busy: editor.busy, expire: editor.expire };
})();
