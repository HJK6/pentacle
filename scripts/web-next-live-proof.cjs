"use strict";
const fs = require("node:fs"), path = require("node:path"), crypto = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { chromium } = require("playwright");
const { REPAIR_APP: app, REPAIR_SHA: sha, REPAIR_PID: pid, REPAIR_NEXT_SHA256: bundle, REPAIR_ORIGIN: origin, REPAIR_PROOF_DIR: out } = process.env;
if (!app || !/^[a-f0-9]{40}$/.test(sha || "") || !/^\d+$/.test(pid || "") || !/^[a-f0-9]{64}$/.test(bundle || "") || !/^https:\/\//.test(origin || "") || !out) throw Error("Missing release-bound proof configuration");
const results = { started: (new Date()).toISOString(), sha, pid: Number(pid), bundle, steps: [], status: "running" };
fs.mkdirSync(out, { recursive: true });
const save = () => fs.writeFileSync(path.join(out, "proof.json"), JSON.stringify(results, null, 2) + "\n");
const step = (name) => {
  results.steps.push(name);
  save();
};
function bind() {
  const real = fs.realpathSync(app);
  if (!real.includes(sha)) throw Error("release path mismatch");
  const cmd = execFileSync("ps", ["-p", pid, "-o", "command="], { encoding: "utf8" });
  if (!cmd.includes(path.join(real, "server"))) throw Error("PID release mismatch");
  if (!execFileSync("lsof", ["-nP", "-iTCP:7797", "-sTCP:LISTEN", "-Fp"], { encoding: "utf8" }).split("\n").includes("p" + pid)) throw Error("listener mismatch");
  if (crypto.createHash("sha256").update(fs.readFileSync(path.join(real, "renderer/dist/web/next/bundle.js"))).digest("hex") !== bundle) throw Error("bundle mismatch");
}
(async () => {
  let browser;
  let currentPage;
  try {
    bind();
    step("release and listener bound");
    browser = await chromium.launch({ headless: true, ...process.env.CHROME_EXECUTABLE_PATH ? { executablePath: process.env.CHROME_EXECUTABLE_PATH } : { channel: "chrome" }, args: ["--no-sandbox"] });
    for (const width of [1440, 440]) {
      const page = currentPage = await browser.newPage({ viewport: { width, height: 900 } });
      let r = await page.goto(origin + "/legacy/", { waitUntil: "domcontentloaded" });
      if (r.status() !== 200) throw Error("legacy HTTP " + r.status());
      await page.waitForSelector("#sidebar-toggle", { timeout: 3e4 });
      if (!await page.locator("#btn-new").isVisible()) await page.locator("#sidebar-toggle").click();
      await page.locator("#btn-new").click();
      const machines = await page.locator("#new-session-location [data-loc]").evaluateAll((xs) => xs.map((x) => ({ id: x.dataset.loc, label: x.querySelector(".new-session-option-label").textContent.trim() })));
      await page.locator("#new-session-location [data-loc]").first().click();
      await page.waitForFunction(() => document.querySelectorAll("#spawn-provider option").length > 0 && !document.querySelector("#new-session-location").textContent.includes("Loading available spawn profiles"), null, { timeout: 3e4 });
      const catalog = (await page.evaluate(() => window.cc.chatSpawnCatalog())).catalog;
      const allowedModels = catalog.available_models || catalog.models || {};
      const expectedProviders = Object.keys(allowedModels).filter((k) => Array.isArray(catalog.profiles?.desktop_manual?.[k]) && Object.keys(allowedModels[k] || {}).length);
      await page.waitForFunction((expected) => JSON.stringify([...document.querySelectorAll("#spawn-provider option")].map((x) => x.value)) === JSON.stringify(expected), expectedProviders, { timeout: 1e4 });
      const providers = await page.locator("#spawn-provider option").evaluateAll((xs) => xs.map((x) => x.value));
      const oldChoices = {};
      results[`catalogComparison${width}`] = {};
      for (const provider of providers) {
        const started = Date.now();
        await page.locator("#spawn-provider").selectOption(provider);
        const initial = await page.locator("#spawn-model option").evaluateAll((xs) => xs.map((x) => x.value));
        const expected = Object.keys(allowedModels[provider] || {});
        await page.waitForFunction((expected2) => JSON.stringify([...document.querySelectorAll("#spawn-model option")].map((x) => x.value)) === JSON.stringify(expected2), expected, { timeout: 1e4 });
        oldChoices[provider] = await page.evaluate(() => ({ models: [...document.querySelectorAll("#spawn-model option")].map((x) => x.value), efforts: [...document.querySelectorAll("#spawn-effort option")].map((x) => x.value), accounts: [...document.querySelectorAll("#spawn-account option")].map((x) => x.value) }));
        results[`catalogComparison${width}`][provider] = { initial, settled: oldChoices[provider].models, settledMs: Date.now() - started };
        save();
      }
      await page.screenshot({ path: path.join(out, `current-choices-${width}.png`) });
      step("current choices " + width);
      r = await page.goto(origin + "/", { waitUntil: "domcontentloaded" });
      if (r.status() !== 200) throw Error("next HTTP " + r.status());
      await page.waitForSelector(".next-composer-input", { timeout: 6e4 });
      const served = await page.evaluate(async () => {
        const r2 = await fetch("/next/bundle.js", { cache: "no-store" });
        const bytes = await r2.arrayBuffer();
        return [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map((x) => x.toString(16).padStart(2, "0")).join("");
      });
      if (served !== bundle) throw Error("served bundle mismatch");
      await page.locator(".next-composer-input").first().click();
      const visual = await page.evaluate(() => {
        const i = document.querySelector(".pane .next-composer-input"), s = document.querySelector(".pane .thread");
        return { outline: getComputedStyle(i).outlineStyle, scrollbar: getComputedStyle(s).scrollbarWidth };
      });
      // Chrome draws the native ::-webkit-scrollbar thumbs (c801346a); scrollbar-width:thin applies only where that selector is unsupported.
      if (visual.outline !== "none" || visual.scrollbar !== "auto") throw Error("focus/scroll proof failed");
      await page.screenshot({ path: path.join(out, `next-focus-scroll-${width}.png`) });
      step("focus and scrollbar " + width);
      await page.evaluate(() => {
        window.__proofStatsClick = performance.now();
        window.__proofFirstMachine = null;
        const observer = new MutationObserver(() => {
          if (window.__proofFirstMachine === null && document.querySelector(".limits-view .hrow:not(.hd)")) {
            window.__proofFirstMachine = performance.now();
            observer.disconnect();
          }
        });
        observer.observe(document.documentElement, { childList: true, subtree: true });
        window.__proofStatsObserver = observer;
      });
      await page.locator('[aria-label="Limits and machines"]').click();
      await page.screenshot({ path: path.join(out, `next-stats-click-${width}.png`) });
      try {
        if (!await page.locator(".limits-view .limits-section h3").isVisible() || !await page.locator(".limits-view .machines-section h3").isVisible()) throw Error("stats structure missing");
        await page.waitForSelector(".limits-view .hrow:not(.hd)", { state: "attached", timeout: 1e4 });
        results[`firstMachineMs${width}`] = await page.evaluate(() => Math.round((window.__proofFirstMachine ?? performance.now()) - window.__proofStatsClick));
      } finally {
        await page.screenshot({ path: path.join(out, `next-stats-${width}.png`) });
        await page.evaluate(() => window.__proofStatsObserver?.disconnect());
        save();
      }
      step("stats " + width);
      await page.locator('.rail .chats-button').click();
      await page.locator('[aria-label="New chat"]').click();
      await page.waitForSelector('[data-set="provider"]', { timeout: 3e4 });
      const compare = await page.evaluate(async () => {
        const c = (await window.cc.chatSpawnCatalog()).catalog;
        const models = c.available_models || c.models || {}, profile = c.profiles?.desktop_manual || {};
        return { expected: Object.keys(models).filter((k) => Array.isArray(profile[k]) && Object.keys(models[k] || {}).length), actual: [...document.querySelectorAll('[data-set="provider"]')].map((x) => x.dataset.val), models };
      });
      if (JSON.stringify(compare.actual) !== JSON.stringify(compare.expected) || JSON.stringify(compare.actual) !== JSON.stringify(providers)) throw Error("provider choices mismatch");
      for (const provider of providers) {
        await page.locator(`[data-set="provider"][data-val="${provider}"]`).click();
        const actual = await page.locator('[data-set="model"]').evaluateAll((xs) => xs.map((x) => x.dataset.val));
        results[`catalogComparison${width}`][provider].next = actual;
        save();
        if (JSON.stringify(actual) !== JSON.stringify(oldChoices[provider].models)) throw Error("model choices mismatch: " + provider);
        if (actual.length) {
          await page.locator(`[data-set="model"][data-val="${actual[0]}"]`).click();
          const options = await page.evaluate(() => ({ efforts: [...document.querySelectorAll("[data-set=effort]")].map((x) => x.dataset.val), accounts: [...document.querySelectorAll("[data-set=account]")].map((x) => x.dataset.val), machines: [...document.querySelectorAll("[data-set=host]")].map((x) => ({ id: x.dataset.val, label: x.textContent.trim() })) }));
          if (JSON.stringify(options.efforts) !== JSON.stringify(oldChoices[provider].efforts) || JSON.stringify(options.accounts) !== JSON.stringify(oldChoices[provider].accounts) || JSON.stringify(options.machines) !== JSON.stringify(machines)) throw Error("effort/account/machine choices mismatch: " + provider);
        }
      }
      await page.screenshot({ path: path.join(out, `next-choices-${width}.png`) });
      step("available choices " + width);
      r = await page.goto(origin + "/legacy/", { waitUntil: "domcontentloaded" });
      if (r.status() !== 200) throw Error("legacy HTTP " + r.status());
      await page.waitForSelector("#sidebar-toggle", { timeout: 3e4 });
      await page.screenshot({ path: path.join(out, `current-root-${width}.png`) });
      step("current web " + width);
      await page.close();
      currentPage = null;
    }
    const page = currentPage = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"], { origin });
    await page.goto(origin + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector(".next-composer-input", { timeout: 6e4 });
    await page.locator('.rail .chats-button').click();
    await page.waitForSelector('.popover .next-chat-pick[data-stream-id]');
    const ids = await page.locator('.popover .next-chat-pick[data-stream-id]').evaluateAll(xs => xs.map(x => x.dataset.streamId));
    if (new Set(ids).size < 2) throw Error("head proof requires two distinct listed chats");
    await page.locator('.popover .next-chat-pick[data-stream-id]').nth(0).click();
    await page.locator('.rail .chats-button').click();
    await page.locator('.popover .next-chat-pick[data-stream-id]').nth(1).click();
    const cards = page.locator('.chat-card:not([hidden])');
    if (await cards.count() !== 2) throw Error("head proof could not open two chats");
    const head = cards.first();
    const geometry = await head.evaluate(el => {
      const title = el.querySelector('.next-chat-title').getBoundingClientRect();
      const model = el.querySelector('.next-chat-model').getBoundingClientRect();
      const copy = el.querySelector('.next-chat-copy').getBoundingClientRect();
      const mark = el.querySelector('.next-chat-machine');
      const probe = document.createElement('i'); probe.style.color = 'var(--dim)'; document.body.append(probe); const dim = getComputedStyle(probe).color; probe.remove();
      return { title: title.left, model: model.left, gap: copy.left-title.right,
        mark: !!mark && !mark.hidden && mark.getBoundingClientRect().width > 0 && getComputedStyle(mark).color === dim };
    });
    const markCount = await cards.locator('.next-chat-machine:visible').count();
    if (Math.abs(geometry.title-geometry.model) > .5 || geometry.gap < 0 || geometry.gap > 6 || !geometry.mark || markCount !== 2) throw Error("desktop head geometry or machine mark failed");
    await head.locator('.next-chat-copy').click();
    if (await page.evaluate(() => navigator.clipboard.readText()) !== ids[0]) throw Error("copy agent ID failed");
    const deleteBox = await head.locator('[aria-label="Delete"] svg').evaluate(svg => { const p=svg.querySelector('path'), b=p.getBBox(), w=Number(svg.getAttribute('stroke-width'))/2; return b.x-w>=0 && b.y-w>=0 && b.x+b.width+w<=24 && b.y+b.height+w<=24; });
    const deleteInside = await head.locator('[aria-label="Delete"]').evaluate(button => {const a=button.getBoundingClientRect(), b=button.querySelector('svg').getBoundingClientRect();return b.left>=a.left && b.top>=a.top && b.right<=a.right && b.bottom<=a.bottom;});
    if (!deleteBox || !deleteInside) throw Error("delete icon bounds failed");
    await page.locator('.rail .brand').click();
    const put = page.locator('.assistant-head button[aria-label^="Put "]');
    if (!await put.isVisible()) throw Error("Assistant overlay action missing");
    await put.click();
    await page.locator('.assistant-head [aria-label="Full screen"]').click();
    if (await page.locator('.chat-card:not([hidden])').count() !== 0) throw Error("Assistant full screen failed");
    await page.locator('.assistant-head [aria-label="Leave full screen"]').click();
    await page.locator('.rail .brand').click();
    const brand = await page.locator('.rail .brand').boundingBox(); const stage = await page.locator('.stage').boundingBox();
    await page.mouse.move(brand.x+brand.width/2, brand.y+brand.height/2); await page.mouse.down();
    await page.mouse.move(stage.x+stage.width*.75, stage.y+stage.height*.5, {steps:12}); await page.mouse.up();
    const carried = await page.locator('[data-pane="assistant"]:not([hidden])').boundingBox();
    const remaining = await page.locator('.chat-card:not([hidden])').first().boundingBox();
    if (!carried || !remaining || carried.x <= remaining.x) throw Error("Assistant carry failed");
    await page.screenshot({path:path.join(out,'next-head-desktop.png')}); step("head, copy, full screen and carry desktop");
    results.questionReadback = { servedBundleSha256: bundle };
    step("questions bundle readback");
    await page.setViewportSize({width:440,height:900});
    await page.locator('.rail .chats-button').click();
    await page.locator('.popover .next-chat-pick[data-stream-id]').first().click();
    const phoneHead = page.locator('.chat-card:not([hidden])').first();
    if (!await phoneHead.locator('.next-chat-copy').isVisible() || !await phoneHead.locator('.next-chat-machine').isVisible()) throw Error("phone head controls missing");
    const phoneEdges = await phoneHead.evaluate(el => Math.abs(el.querySelector('.next-chat-title').getBoundingClientRect().left-el.querySelector('.next-chat-model').getBoundingClientRect().left));
    if (phoneEdges > .5) throw Error("phone title alignment failed");
    if (await page.locator('.assistant-head [aria-label="Full screen"]:visible').count()) throw Error("phone full screen control visible");
    await page.screenshot({path:path.join(out,'next-head-phone.png')}); step("head phone");
    await page.evaluate(() => localStorage.setItem('pentacle.next.theme','light')); await page.reload();
    await page.waitForSelector('.next-composer-input', {timeout:6e4});
    if (await page.evaluate(() => getComputedStyle(document.body).backgroundColor) !== 'rgb(221, 225, 220)') throw Error("light background mismatch");
    step("light background"); await page.close(); currentPage = null;
    for (const size of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
      const historyPage = currentPage = await browser.newPage({ viewport: size });
      await historyPage.goto(origin + '/', { waitUntil: 'domcontentloaded' });
      await historyPage.waitForSelector('.next-composer-input', { timeout: 60000 });
      let proof = null;
      for (let index = 0; index < 3 && !proof; index++) {
        await historyPage.locator('.rail .chats-button').click();
        const picks = historyPage.locator('.popover .next-chat-pick[data-stream-id]');
        if (await picks.count() <= index) break;
        await picks.nth(index).click();
        const card = historyPage.locator('.chat-card:not([hidden])').first();
        await card.locator('.thread-inner[data-stream-id]').waitFor();
        await historyPage.waitForTimeout(1000);
        const thread = card.locator('.thread');
        const dimensions = await thread.evaluate(el => ({ client: el.clientHeight, height: el.scrollHeight }));
        if (dimensions.height - dimensions.client < 100) continue;
        await thread.evaluate(el => { el.scrollTop = el.scrollHeight - el.clientHeight - 120; });
        await historyPage.waitForTimeout(200);
        const before = await thread.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop);
        const arrow = card.locator('.next-scroll-bottom');
        if (before < 80 || !await arrow.isVisible()) throw Error('history arrow missing away from bottom');
        await arrow.click(); await historyPage.waitForTimeout(300);
        const after = await thread.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop);
        if (after > 2 || await arrow.isVisible()) throw Error('history arrow did not reach latest');
        await thread.evaluate(el => { el.scrollTop = 0; }); await historyPage.waitForTimeout(200);
        const earlier = await card.locator('.next-history-earlier').isVisible().catch(() => false);
        proof = { dimensions, before, after, arrowBefore: true, arrowAfter: false, earlierAtTop: earlier, attemptedChats: index + 1 };
      }
      results[`history${size.width}`] = proof || { incomplete: 'No listed ordinary chat with at least 100 pixels of scroll travel in the first three choices.' };
      save();
      if (!proof) throw Error(`history live proof incomplete at width ${size.width}`);
      step('history readback ' + size.width);
      await historyPage.close(); currentPage = null;
    }
    bind();
    results.status = "pass";
    results.finished = (new Date()).toISOString();
    save();
  } catch (e) {
    if (currentPage && !currentPage.isClosed()) {
      try { await currentPage.screenshot({ path: path.join(out, "failure.png") }); } catch (_) { /* Preserve the original failure. */ }
    }
    results.status = "fail";
    results.error = String(e.message || e);
    results.finished = (new Date()).toISOString();
    save();
    process.exitCode = 1;
  } finally {
    await browser?.close();
  }
})();
