// Driven by test_browser_smoke.py, which owns the deadline, process group and profile.
"use strict";

const { spawn } = require("node:child_process");
const assert = require("node:assert/strict");
const { readFileSync, writeFileSync } = require("node:fs");
const { setTimeout: poll } = require("node:timers/promises");

const config = JSON.parse(readFileSync(0, "utf8"));
const result = { browserPath: config.browser, browserVersion: config.browserVersion, visits: [], interactions: [] };
const launchTimeout = 30000;
const stepTimeout = 8000;
const deadline = performance.now() + 115000; // Leave time for the Python supervisor's cleanup.
let step = "launch Chrome";

// Prefer the result of the page's initial API read over the static HTML shell.
const landmarks = {
  "/login": "#login-start:enabled",
  "/": "#projects-body [data-project-alias]",
  "/projects": "#projects-body [data-project-alias]",
  "/sessions/ordinary": "#sessions-ordinary #sessions-body [data-binding-id]",
  "/sessions/temporary": "#sessions-temporary #sides-body td",
  "/items": "#items-board .item-title",
  "/schedules": "#schedules-body .schedule-target .chat-link",
  "/defaults": "#defaults-refreshed-at",
  "/maintenance": "#updates-refreshed-at",
  "/system": "#admin-users li",
  "/admins": "#admin-users li",
  "/attachments": "#attachments-refreshed-at",
  "/worktrees": "#worktrees-refreshed-at",
  "/group-access": "#group-access-refreshed-at",
  "/session-tools": "#session-tools-refreshed-at",
  "/progress-card": "#progress-card-refreshed-at",
  "/turn-files": "#turn-files-refreshed-at",
  "/question-notifications": "#question-notifications-refreshed-at",
};

// Chrome reads NUL-terminated CDP messages from fd 3 and writes replies and
// events to fd 4. A flattened session routes page commands over the same pipe.
function devtoolsPipe(browser, onEvent) {
  const [, , , input, output] = browser.stdio;
  const pending = new Map();
  let sequence = 0;
  let partial = "";
  let failure;

  function disconnect(error) {
    failure ??= error;
    for (const reply of pending.values()) {
      clearTimeout(reply.timeout);
      reply.reject(failure);
    }
    pending.clear();
  }
  browser.once("error", disconnect);
  browser.once("exit", () => disconnect(new Error("Chrome exited")));
  input.on("error", disconnect);
  output.on("error", disconnect);
  output.once("end", () => disconnect(new Error("Chrome closed the DevTools pipe")));
  output.setEncoding("utf8").on("data", chunk => {
    const messages = (partial + chunk).split("\0");
    partial = messages.pop();
    for (const message of messages) {
      let packet;
      try {
        packet = JSON.parse(message);
      } catch (error) {
        disconnect(new Error("Invalid DevTools pipe response: " + error.message));
        return;
      }
      const { id, result, error, method, params, sessionId } = packet;
      if (!id) {
        onEvent(method, params, sessionId);
        continue;
      }
      const reply = pending.get(id);
      if (reply) {
        pending.delete(id);
        clearTimeout(reply.timeout);
        if (error) reply.reject(new Error(reply.method + ": " + error.message));
        else reply.resolve(result);
      }
    }
  });

  return function call(method, params, sessionId, end = Math.min(deadline, performance.now() + stepTimeout)) {
    return new Promise((resolve, reject) => {
      if (failure) throw failure;
      const id = ++sequence;
      const remaining = end - performance.now();
      if (remaining <= 0) throw new Error(method + " timed out");
      const timeout = setTimeout(() => {
        pending.delete(id);
        reject(new Error(method + " timed out"));
      }, remaining);
      pending.set(id, { method, timeout, resolve, reject });
      input.write(JSON.stringify({ id, method, params, sessionId }) + "\0");
    });
  };
}

async function run() {
  const errors = [];
  const inflight = new Map();
  const documents = new Map();
  let lastActivity = 0;
  function onEvent(method, p) {
    if (method === "Network.requestWillBeSent") {
      const url = new URL(p.request.url);
      if (url.origin === config.origin) {
        inflight.set(p.requestId, url.pathname);
        lastActivity = performance.now();
      } else if (["http:", "https:"].includes(url.protocol)) {
        errors.push("Unexpected external request " + url.origin + url.pathname);
      }
    } else if (method === "Network.responseReceived" && inflight.has(p.requestId)) {
      if (p.type === "Document") documents.set(p.loaderId, p.response);
      if (p.response.status >= 400) errors.push(`HTTP ${p.response.status} ${inflight.get(p.requestId)}`);
    } else if (method === "Network.loadingFinished" || method === "Network.loadingFailed") {
      const path = inflight.get(p.requestId);
      if (path && method === "Network.loadingFailed") errors.push(`${p.errorText || "Request failed"} ${path}`);
      if (inflight.delete(p.requestId)) lastActivity = performance.now();
    } else if (method === "Runtime.exceptionThrown") {
      errors.push(p.exceptionDetails.exception?.description || p.exceptionDetails.text);
    } else if (method === "Runtime.consoleAPICalled" && p.type === "error") {
      errors.push("console.error " + p.args.map(a => a.value ?? a.description).join(" "));
    } else if (method === "Log.entryAdded" && (p.entry.level === "error" || /content security policy/i.test(p.entry.text))) {
      errors.push(p.entry.text);
    } else if (method === "Runtime.bindingCalled" && p.name === "reportSmokeCsp") {
      errors.push("securitypolicyviolation " + p.payload);
    }
  }
  function checkErrors() {
    if (errors.length) throw new Error(errors.slice(0, 5).join("\n"));
  }
  async function until(label, condition) {
    const end = Math.min(performance.now() + stepTimeout, deadline);
    do {
      checkErrors();
      if (await condition()) return;
      await poll(40);
    } while (performance.now() < end);
    throw new Error("Timed out waiting for " + label + "; in flight: " + [...inflight.values()].join(", "));
  }

  const browser = spawn(config.browser, [
    "--headless=new", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
    "--disable-background-networking", "--disable-sync", "--disable-gpu", "--disable-component-update",
    "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    "--remote-debugging-pipe",
    "--user-data-dir=" + config.profile, "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe", "pipe", "pipe"] });
  let stderrTail = "";
  browser.stderr.setEncoding("utf8").on("data", chunk => { stderrTail = (stderrTail + chunk).slice(-3000); });
  const closed = new Promise(resolve => browser.once("close", resolve));
  let sessionId;
  const call = devtoolsPipe(browser, (method, params, session) => {
    if (sessionId && session === sessionId) onEvent(method, params);
  });
  const page = (method, params) => call(method, params, sessionId);
  let launchError;
  try {
    const launchEnd = performance.now() + launchTimeout;
    const launch = (method, params) => call(method, params, sessionId, launchEnd);
    let target;
    while (!target) {
      const { targetInfos } = await launch("Target.getTargets");
      target = targetInfos.find(info => info.type === "page");
      if (!target) await poll(40);
    }
    ({ sessionId } = await launch("Target.attachToTarget", { targetId: target.targetId, flatten: true }));
    for (const domain of ["Page", "Runtime", "Network", "Log"]) await launch(domain + ".enable");
    await launch("Runtime.addBinding", { name: "reportSmokeCsp" });
    await launch("Page.addScriptToEvaluateOnNewDocument", {
      source: "document.addEventListener('securitypolicyviolation', e => reportSmokeCsp(e.effectiveDirective + ' ' + e.blockedURI))",
    });

    async function evaluate(expression) {
      const reply = await page("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
      if (reply.exceptionDetails) throw new Error(reply.exceptionDetails.exception?.description || reply.exceptionDetails.text);
      return reply.result.value;
    }
    const element = selector => `document.querySelector(${JSON.stringify(selector)})`;
    const visible = selector => `${element(selector)}?.checkVisibility()`;
    const clickTarget = (selector, label) => label
      ? `[...document.querySelectorAll(${JSON.stringify(selector)})].find(el => el.textContent === ${JSON.stringify(label)})`
      : element(selector);
    async function click(selector, label) {
      await until("clickable " + (label || selector), () => evaluate(
        `(() => { const el = ${clickTarget(selector, label)}; if (!el?.checkVisibility() || el.disabled) return false; el.click(); return true; })()`));
    }
    async function clickInViewport(selector, label) {
      let point;
      await until("hittable " + (label || selector), async () => {
        point = await evaluate(`(async () => {
          const button = ${clickTarget(selector, label)};
          if (!button?.checkVisibility() || button.disabled) return null;
          button.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
          // Scroll events run before animation frames. A pending focus-restoration scroll closes row menus.
          await new Promise(requestAnimationFrame);
          const rect = button.getBoundingClientRect();
          const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
          return button.contains(document.elementFromPoint(x, y)) ? { x, y } : null;
        })()`);
        return point;
      });
      for (const type of ["mousePressed", "mouseReleased"]) {
        await page("Input.dispatchMouseEvent", { type, ...point, button: "left", clickCount: 1 });
      }
    }
    async function settled(phoneWidth) {
      const start = performance.now();
      await until("network quiet", () => !inflight.size && performance.now() - Math.max(start, lastActivity) >= 160);
      if (phoneWidth) {
        const [width, viewport] = await evaluate("[document.documentElement.scrollWidth, innerWidth]");
        // Mobile Chrome can expand innerWidth to include overflowing content.
        if (width > Math.min(phoneWidth, viewport) + 1) {
          throw new Error(`Horizontal overflow: scrollWidth=${width}, innerWidth=${viewport}, phone=${phoneWidth}`);
        }
      }
      checkErrors();
    }
    async function checkRename() {
      await clickInViewport(`[data-binding-id="${config.materializedId}"] [aria-haspopup="menu"]`);
      await click('[role="menu"]:not([hidden]) [role="menuitem"]', "重命名");
      const input = element("#session-rename-name");
      const save = element("#session-rename-save");
      const enter = async text => {
        await evaluate(input + ".select()");
        await page("Input.insertText", { text });
        return evaluate(`[${input}.value, ${save}.disabled]`);
      };
      const title = "🦊".repeat(61);
      assert.equal(await evaluate(input + ".maxLength"), 120);
      assert.deepEqual(await enter(title), ["🦊".repeat(60), false]);
      assert.deepEqual(await enter("\ufeff"), ["\ufeff", true]);
      await evaluate('document.querySelector("#session-rename-editor").requestSubmit()');
      await enter("🦊".repeat(30));
      await click("#session-rename-save");
      await until("confirmed rename", () => evaluate('!document.querySelector("#session-rename-dialog").open'));
      await settled(null);
      result.interactions.push(step + " · rename input and authenticated save");
    }
    for (const [viewport, width, height, mobile] of [["desktop", 1280, 800, false], ["phone", 390, 844, true]]) {
      const phoneWidth = mobile ? width : null;
      await page("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile });
      await page("Emulation.setTouchEmulationEnabled", { enabled: mobile });
      await page("Network.clearBrowserCookies");
      for (const path of ["/login", ...config.paths]) {
        step = `${viewport} ${path}`;
        if (!landmarks[path]) throw new Error("Missing ready landmark");
        const url = config.origin + path;
        const nav = await page("Page.navigate", { url });
        if (nav.errorText) throw new Error(nav.errorText);
        await until("document response", () => documents.has(nav.loaderId));
        const response = documents.get(nav.loaderId);
        documents.delete(nav.loaderId);
        if (response.url !== url || response.status !== 200) throw new Error(`Document returned ${response.status} at ${response.url}`);
        await until(landmarks[path], () => evaluate(`document.readyState === "complete" && ${visible(landmarks[path])}`));
        await settled(phoneWidth);
        result.visits.push(step);
        if (path === "/projects") {
          const alias = config.deleteLimited ? "empty" : "test";
          await click(`[data-project-alias="${alias}"] .project-delete-trigger`);
          await until("verified deletion scope", () => evaluate(visible("#project-delete-confirm:enabled")));
          const summary = await evaluate(element("#project-delete-dialog") + ".innerText");
          if (config.deleteLimited) {
            assert.match(summary, /0 个未开始的 Codex 会话登记/);
            assert.doesNotMatch(summary, /undefined/);
          } else {
            assert.match(summary, /Codex 会话、派生子会话、Codex App\/CLI 历史和本地会话登记将永久删除，无法恢复。/);
            assert.match(summary, /未开始 0，已创建 2/);
          }
          await click("#project-delete-cancel");
          await settled(phoneWidth);
          result.interactions.push(step + " · deletion preview");
        }
        if (path === "/items") {
          const capture = async name => {
            await settled(phoneWidth);
            if (config.screenshots) {
              const options = { format: "png" };
              if (mobile && (name.startsWith("board") || name === "list")) {
                const { cssContentSize } = await page("Page.getLayoutMetrics");
                options.clip = { ...cssContentSize, scale:1 };
                options.captureBeyondViewport = true;
              }
              const shot = await page("Page.captureScreenshot", options);
              writeFileSync(require("node:path").join(config.screenshots, `items-${viewport}-${name}.png`), Buffer.from(shot.data, "base64"));
            }
          };
          const columns = () => evaluate('[...document.querySelectorAll("#items-board .items-column")].map(e => e.getBoundingClientRect().toJSON())');
          const collapsed = await columns();
          assert.equal(collapsed.length, 5);
          if (mobile) assert(collapsed.every((r, i) => !i || r.top >= collapsed[i - 1].bottom));
          else {
            assert(collapsed.slice(0, 3).every(r => Math.abs(r.width - collapsed[0].width) < 1));
            assert(collapsed.slice(3).every(r => r.width < collapsed[0].width));
          }
          for (let i = 0; i < 2; i++) await click('#items-board button[aria-expanded="false"]');
          await until("five populated columns", () => evaluate('document.querySelectorAll("#items-board .items-column .item-title").length === 5'));
          const expanded = await columns();
          assert(expanded.every(r => Math.abs(r.width - expanded[0].width) < 1));
          if (mobile) assert(expanded.every((r, i) => !i || r.top >= expanded[i - 1].bottom));
          else assert(await evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"));
          await capture("board-expanded");
          const enterLabel = async value => evaluate(`(() => {
            const input = document.querySelector("#items-label-input");
            input.focus(); input.value = ${JSON.stringify(value)};
            input.dispatchEvent(new Event("input", {bubbles:true})); })()`);
          await enterLabel("秋季");
          await until("server label suggestion", () => evaluate(visible("#items-label-suggestions button")));
          await click("#items-label-suggestions button", "项目:秋季展览 (5)");
          await enterLabel("优先:高");
          if (mobile) {
            await evaluate(element("#items-keyword") + ".focus()");
            await page("Input.dispatchKeyEvent", {type:"rawKeyDown", key:"Enter", code:"Enter", windowsVirtualKeyCode:13});
            await page("Input.dispatchKeyEvent", {type:"char", text:"\r", key:"Enter", windowsVirtualKeyCode:13});
            await page("Input.dispatchKeyEvent", {type:"keyUp", key:"Enter", code:"Enter", windowsVirtualKeyCode:13});
          } else await click('#items-filter button[type="submit"]');
          await settled(phoneWidth);
          assert.deepEqual(await evaluate('new URL(location.href).searchParams.getAll("label")'), ["项目:秋季展览", "优先:高"]);
          const labelsFit = selector => evaluate(`[...document.querySelectorAll(${JSON.stringify(selector)})]
            .every(el => el.scrollWidth <= el.clientWidth + 1)`);
          const filter = async (value, keyword = "") => {
            await evaluate(`(() => { const select = document.querySelector("#items-dependencies");
              document.querySelector("#items-keyword").value = ${JSON.stringify(keyword)};
              select.value = ${JSON.stringify(value)}; select.dispatchEvent(new Event("change", {bubbles:true}));
              select.form.requestSubmit(); })()`);
            await settled(phoneWidth);
            assert.equal(await evaluate('new URL(location.href).searchParams.get("dependencies")'), value);
            assert.equal(await evaluate('new URL(location.href).searchParams.get("keyword") || ""'), keyword);
          };
          await filter("unmet", "东厅 审阅");
          assert.equal(await evaluate('document.querySelectorAll("#items-board .item-title").length'), 1);
          assert.deepEqual(await evaluate('new URL(location.href).searchParams.getAll("label")'), ["项目:秋季展览", "优先:高"]);
          assert.equal(await evaluate('document.querySelectorAll("#items-board .item-labels .badge").length'), 3);
          assert(await labelsFit("#items-board .item-labels, #items-board .item-labels .badge"));
          await capture("board");
          await click("#items-list-view");
          await until("filtered work item list", () => evaluate(visible("#items-rows .item-title")));
          if (mobile) {
            assert.equal(await evaluate("getComputedStyle(" + element("#items-rows tr") + ").display"), "grid");
            await evaluate(element("#items-list-view") + '.scrollIntoView({block:"start"})');
          }
          await filter("met");
          assert.equal(await evaluate('document.querySelectorAll("#items-rows .item-title").length'), 2);
          await filter("unmet", "东厅 审阅");
          assert.equal(await evaluate('document.querySelectorAll("#items-rows .item-title").length'), 1);
          await capture("list");
          assert.equal(await evaluate('document.querySelectorAll("#items-rows .item-labels .badge").length'), 3);
          assert(await labelsFit("#items-rows .item-labels, #items-rows .item-labels .badge"));
          await click("#items-rows .item-title");
          await until("linked ordinary session", () => evaluate(visible("#items-sessions a")));
          for (const selector of ["ul", "pre", "table"]) assert(await evaluate(visible("#items-description " + selector)));
          assert.equal(await evaluate('document.querySelectorAll("#items-relations .item-prerequisite").length'), 2);
          assert.equal(await evaluate('document.querySelectorAll("#items-sessions article").length'), 2);
          const drawerFits = () => evaluate('[...document.querySelectorAll("#items-detail, #items-detail .drawer-head, #items-detail .drawer-body, #items-description")].every(el => el.scrollWidth <= el.clientWidth + 1)');
          assert(await drawerFits());
          assert.equal(await evaluate('document.querySelectorAll("#items-detail-labels .badge").length'), 3);
          assert(await labelsFit("#items-detail-labels, #items-detail-labels .badge"));
          await capture("detail");
          for (const section of ["relations", "sessions"]) {
            await evaluate(element("#items-" + section) + '.parentElement.scrollIntoView({block:"start"})');
            await capture("detail-" + section);
          }
          await evaluate(element("#items-detail-title") + '.textContent = "W".repeat(120)');
          assert(await drawerFits());
          assert(await evaluate(element("#items-close") + ".getBoundingClientRect().right <= innerWidth"));
          await click("#items-close");
          await click("#items-enabled");
          await click("#items-save");
          // The switch applies at restart: content stays and a restart link appears.
          await until("work items saved off", () => evaluate("!" + element("#items-enabled") + ".checked && !"
            + element("#items-maintenance") + ".hidden && !" + element("#items-content") + ".hidden"));
          assert(await evaluate(visible("#items-rows .item-title")));
          await capture("off");
          await click("#items-enabled");
          await click("#items-save");
          await until("work items saved on", () => evaluate(element("#items-enabled") + ".checked && "
            + element("#items-maintenance") + ".hidden && " + visible("#items-rows .item-title")));
          result.interactions.push(step + " · board, list, detail, switch");
        }
        if (path === "/maintenance") {
          await click(".service-restart summary");
          await click(".diagnostics-environment summary");
          const restart = await evaluate(element(".service-restart") + ".innerText");
          const directories = await evaluate(element(".diagnostics-environment") + ".innerText");
          assert.match(restart, /暂停 Goal，并结束临时 Side 会话/);
          assert.match(restart, /重启本实例的 Netizen 与 Codex 运行环境/);
          assert.match(directories, /Codex 目录/);
          result.interactions.push(step + " · restart and directories");
        }
        if (path === "/sessions/ordinary") {
          await until("session identity details", () => evaluate('document.querySelector("#sessions-body .session-identities") !== null'));
          const visibility = await evaluate(`(() => {
            const unrelated = document.createElement("div");
            unrelated.className = "section-head";
            unrelated.hidden = true;
            document.body.append(unrelated);
            const displays = [getComputedStyle(unrelated).display, getComputedStyle(document.querySelector("#session-rename-generate")).display];
            unrelated.remove();
            return displays;
          })()`);
          assert.equal(visibility[0], "flex");
          if (config.manualOnly) assert.equal(visibility[1], "none");
          else assert.notEqual(visibility[1], "none");
          result.interactions.push(step + " · provider fields and computed visibility");
          const identities = await evaluate('[...document.querySelectorAll("#sessions-body .session-identities")].map(el => el.textContent)');
          for (const identity of identities) {
            assert.match(identity, /完整 Codex 会话 ID/);
          }
          await click("#sessions-body button", "配置");
          await until("session configuration loaded", () => evaluate(visible("#session-settings-save:enabled")));
          const settings = await evaluate(element("#session-settings-drawer") + ".innerText");
          assert.match(settings, /选择继承 Codex 时，沿用 Codex 的原生配置/);
          await click("#session-settings-cancel");
          result.interactions.push(step + " · session configuration");
          if (!mobile && config.manualOnly) await checkRename();
        }
        if (path === "/login") {
          const cookie = await page("Network.setCookie", { ...config.cookie, url: config.origin, httpOnly: true });
          if (!cookie.success) throw new Error("Could not install fixture session cookie");
        } else if (path === "/projects" && !config.deleteLimited) {
          step += " · Project Markdown preview";
          await click("#projects-body button", "查看文件");
          await click('#file-browser-entries button[data-path="readme.md"]');
          await click("#file-browser-preview");
          await until("decoded Markdown image", () => evaluate(
            `${visible("#file-browser-markdown img")} && ${element("#file-browser-markdown img")}.naturalWidth === 1`));
          await settled(phoneWidth);
          await click("#file-browser-close");
          await until("closed file browser", () => evaluate('!document.querySelector("#file-browser-drawer").open'));
          await settled(phoneWidth);
          result.interactions.push(step);
        } else if (path === "/sessions/ordinary") {
          step += " · conversation";
          await clickInViewport('#sessions-body [aria-haspopup="menu"]');
          await clickInViewport('[role="menu"]:not([hidden]) [role="menuitem"]', "查看对话记录");
          await until("rendered Markdown and decoded answer blob", () => evaluate(
            `${element(".conversation-answer h1")}?.textContent === "Smoke answer" &&
             ${element('.conversation-answer img[src^="blob:"]')}?.naturalWidth === 1`));
          await settled(phoneWidth);
          result.interactions.push(step);
          step += " · open source link";
          await click('.conversation-answer [data-answer-file-name="hello.py"]');
          await until("source file in editor", () => evaluate(
            `${visible("#file-browser-editor")} && ${element("#file-browser-editor .ace_text-layer")}?.textContent.includes("hello smoke")`));
          await settled(phoneWidth);
          result.interactions.push(step);
        }
      }
    }
    checkErrors();
  } catch (error) {
    if (step !== "launch Chrome") throw error;
    launchError = error;
  } finally {
    if (sessionId && !launchError) {
      try { await call("Browser.close", {}, undefined, performance.now() + 1000); } catch { /* Pipe may close first. */ }
    }
    browser.stdio[3].end();
    // Wait for close (including stderr EOF), even after a handshake failure.
    // A wrapper's descendants can hold the inherited descriptors open after exit.
    const kill = setTimeout(() => browser.kill("SIGKILL"), 1000);
    const drain = setTimeout(() => {
      for (const stream of browser.stdio.slice(2)) stream.destroy();
    }, 2500);
    await closed;
    clearTimeout(kill);
    clearTimeout(drain);
  }
  if (launchError) {
    throw new Error(`${launchError.message} (handshake budget ${launchTimeout / 1000} s, exit code=${browser.exitCode}, signal=${browser.signalCode})\nChrome stderr (tail): ${stderrTail || "<empty>"}`);
  }
}

run().catch(error => {
  result.error = step + ": " + error.message;
  process.exitCode = 1;
}).finally(() => console.log(JSON.stringify(result)));
