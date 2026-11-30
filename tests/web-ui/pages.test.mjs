import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';
import test from 'node:test';

const root = new URL('../../static/', import.meta.url);
const pages = ['index', 'approvals', 'sessions', 'checkpoints', 'subagents', 'tasks', 'tools', 'audit', 'context', 'settings'];

test('each HTML document owns one stylesheet and works as a static navigation target', async () => {
  for (const [dir, ext] of [['html', 'html'], ['css', 'css']]) {
    assert.deepEqual((await readdir(new URL(`${dir}/`, root))).filter((name) => name.endsWith(`.${ext}`)).sort(),
      [...pages, 'sidebar'].map((page) => `${page}.${ext}`).sort());
  }
  for (const page of pages) {
    const html = await readFile(new URL(`html/${page}.html`, root), 'utf8');
    const css = await readFile(new URL(`css/${page}.css`, root), 'utf8');
    assert.match(html, /<main\b[^>]*>[\s\S]*<h1\b[^>]*>[^<]+<\/h1>[\s\S]*<section\b/);
    assert.doesNotMatch(html, /<style\b|\s(?:style|on[\w-]+)\s*=|javascript\s*:/i);
    assert.ok(css.startsWith('@import "sidebar.css";'));
    assert.doesNotMatch(css.slice('@import "sidebar.css";'.length), /@import\b|url\s*\(/i);
    assert.doesNotMatch(css, /\.(?:sidebar|brand|logo|nav-label|new-link|nav-icon|history-nav|task-nav)\b|\bnav\s*(?:\{|a\b)/);
    const stylesheets = [...html.matchAll(/<link\b[^>]*\brel="stylesheet"[^>]*>/gi)].map(([tag]) => tag);
    assert.deepEqual(stylesheets, [`<link rel="stylesheet" href="../css/${page}.css">`]);
    assert.equal((html.match(/<script\b/gi) ?? []).length, 1);
    assert.match(html, /<script type="module" src="\.\.\/js\/app\.js"><\/script>/);
    assert.match(html, /<div id="sidebar-slot"><\/div>\s*<main\b/);
    assert.doesNotMatch(html, /class="sidebar\b|id="session-history"/);
    assert.match(html, /Web 模式/);
  }
});

test('one inert sidebar fragment owns the navigation markup and link targets', async () => {
  const html = await readFile(new URL('html/sidebar.html', root), 'utf8');
  const css = await readFile(new URL('css/sidebar.css', root), 'utf8');
  assert.match(html, /^<aside class="sidebar">[\s\S]*<\/aside>\s*$/);
  assert.doesNotMatch(html, /<!doctype\b|<(?:html|head|body|main|style|script|link)\b|\s(?:style|on[\w-]+|aria-current)\s*=|javascript\s*:/i);
  assert.match(html, /class="brand"[^>]*>.*<\/div>\s*<a class="button primary new-link" href="index.html\?mode=web#new-session">.*<\/a>[\s\S]*<h2[^>]*>工作区<\/h2>\s*<nav\b[^>]*id="session-history"><\/nav>[\s\S]*<nav class="task-nav"/);
  const nav = html.match(/<nav class="task-nav"[^>]*>([\s\S]+?)<\/nav>/)[1];
  assert.deepEqual([...nav.matchAll(/<a href="([^"]+)"/g)].map(([, href]) => href),
    pages.filter((name) => !['index', 'settings', 'checkpoints', 'context'].includes(name)).map((name) => `${name}.html`));
  assert.equal((html.match(/href="settings\.html"/g) ?? []).length, 1);
  assert.match(html, /<\/nav>\s*<a class="sidebar-foot" href="settings\.html"[^>]*>.*<\/a>\s*<\/aside>/);
  assert.doesNotMatch(css, /@import\b|url\s*\(/i);
});

test('session homepage exposes the current operation projection and scoped links', async () => {
  const html = await readFile(new URL('html/index.html', root), 'utf8');
  const js = await readFile(new URL('js/views.js', root), 'utf8');
  assert.match(html, /id="operation-search"/);
  assert.match(html, /id="operation-stream"/);
  assert.match(js, /s\.operations/);
  assert.match(js, /approvals\.html/);
  assert.match(js, /tasks\.html/);
  assert.match(js, /searchParams\.set\('session', operation\.session_id\)/);
  assert.match(js, /searchParams\.set\('operation', operation\.id\)/);
});

test('approval queue exposes all unified terminal states', async () => {
  const html = await readFile(new URL('html/approvals.html', root), 'utf8');
  const js = await readFile(new URL('js/views.js', root), 'utf8');
  assert.match(html, /<option value="expired">已过期<\/option>/);
  assert.match(html, /<option value="cancelled">已取消<\/option>/);
  assert.match(js, /expired: '已过期'/);
  assert.match(js, /cancelled: '已取消'/);
});

test('tool directories sort default and filtered results by name stably', async () => {
  const webApp = await readFile(new URL('js/web-app.js', root), 'utf8');
  const views = await readFile(new URL('js/views.js', root), 'utf8');
  assert.match(webApp, /const sortedTools = sortToolsByName\(tools\);/);
  assert.match(webApp, /sortedTools\.filter\(/);
  assert.match(views, /const sortedTools = ui\.tools\.map\(\(tool, index\) =>/);
  assert.match(views, /sortedTools\.filter\(/);
  assert.match(webApp, /a\.index - b\.index/);
  assert.match(views, /a\.index - b\.index/);
});

test('stage acceptance entry resolves a browser and runs both suites', async () => {
  const script = await readFile(new URL('../../scripts/run-tests.ps1', import.meta.url), 'utf8');
  assert.match(script, /TOY_HARNESS_BROWSER/);
  assert.match(script, /Google\\Chrome\\Application\\chrome\.exe/);
  assert.match(script, /Microsoft\\Edge\\Application\\msedge\.exe/);
  assert.match(script, /uv sync --locked/);
  assert.match(script, /node --test tests\/web-ui tests\/test_chat_modules\.mjs tests\/test_operation_model\.mjs/);
  assert.match(script, /uv run --no-sync pytest -q -ra/);
  const browser = await readFile(new URL('./browser.test.mjs', import.meta.url), 'utf8');
  assert.match(browser, /function resolveBrowser\(\)/);
  assert.match(browser, /process\.env\.TOY_HARNESS_BROWSER = executable/);
  assert.match(browser, /function pythonLauncher\(\)/);
});
