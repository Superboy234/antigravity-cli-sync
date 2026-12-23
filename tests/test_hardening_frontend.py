#!/usr/bin/env python3
"""Behavioural and static hardening tests for the shipped frontend (ui/*.js).

The JavaScript is exercised for real: every scenario loads the shipped source into a
fresh Node ``vm`` context backed by a tiny hand-written DOM stub (zero npm packages),
with manual timers and a deferred ``fetch`` / CDP binding so races are deterministic
instead of timing dependent. Tests that need Node are skipped when ``node`` is not on
PATH; the pure-Python static audits always run.

Scenario tests are declared as ``SCENARIOS = {name: javascript}`` on a
``NodeScenarioTestCase`` subclass; each entry becomes the test method ``test_<name>``.
The JavaScript is the body of ``async (h, assert) => { ... }`` and fails by throwing.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import settings_ui  # noqa: E402

NODE_BIN = shutil.which("node")
NODE_TIMEOUT_SEC = 300

UI_SCRIPTS = ("app.js", "settings_modal_injector.js", "preload_fallback.js")
UI_ASSETS = UI_SCRIPTS + ("index.html", "styles.css")

# --------------------------------------------------------------------------------------
# Node harness: DOM stub + manual timers + deferred fetch / CDP binding.
# argv: <ui dir> <input.json: {fixture, scenarios}> <results.json: {name: null | error}>
# --------------------------------------------------------------------------------------
HARNESS_JS = r"""
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const UI_DIR = process.argv[2];
const INPUT = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const RESULTS_PATH = process.argv[4];
const FIXTURE = INPUT.fixture;
const SCENARIO_TIMEOUT_MS = 20000;

const clone = (v) => JSON.parse(JSON.stringify(v));

// One macrotask turn drains every pending microtask, including promise chains
// created inside the vm context.
async function flush(turns = 3) {
  for (let i = 0; i < turns; i += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

// Manual timers: nothing fires unless the scenario fires it.
function makeTimers() {
  let seq = 0;
  const live = new Map();
  const add = (kind) => (fn, delay) => {
    seq += 1;
    live.set(seq, { kind, fn, delay: Number(delay) || 0 });
    return seq;
  };
  const drop = (id) => {
    live.delete(id);
  };
  return {
    live,
    setTimeout: add('timeout'),
    clearTimeout: drop,
    setInterval: add('interval'),
    clearInterval: drop,
    ids(pred = () => true) {
      return [...live.entries()].filter(([, t]) => pred(t)).map(([id]) => id);
    },
    count(pred = () => true) {
      return this.ids(pred).length;
    },
    fire(id) {
      const t = live.get(id);
      assert(t, `timer ${id} is not live`);
      if (t.kind === 'timeout') live.delete(id);
      return t.fn();
    },
    fireAll(pred = () => true) {
      const ids = this.ids(pred);
      for (const id of ids) {
        if (live.has(id)) this.fire(id);
      }
      return ids.length;
    },
  };
}

function makeEventTarget(obj) {
  const map = new Map();
  obj.addEventListener = (type, fn) => {
    if (!map.has(type)) map.set(type, []);
    map.get(type).push(fn);
  };
  obj.removeEventListener = (type, fn) => {
    const arr = map.get(type) || [];
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  };
  obj.listenerCount = (type) => (map.get(type) || []).length;
  obj.dispatch = (type, init = {}) => {
    const ev = Object.assign(
      { type, target: obj, preventDefault() {}, stopPropagation() {} },
      init
    );
    for (const fn of [...(map.get(type) || [])]) fn(ev);
    return ev;
  };
  return obj;
}

function makeStyle() {
  const props = new Map();
  return {
    _props: props,
    setProperty(k, v) {
      props.set(String(k), String(v));
    },
    getPropertyValue(k) {
      return props.has(String(k)) ? props.get(String(k)) : '';
    },
    removeProperty(k) {
      props.delete(String(k));
    },
  };
}

const camelToData = (k) => `data-${String(k).replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;

// Selector subset: comma lists, descendant combinators and compounds made of a tag,
// #id, .class, [attr], [attr="v"], [attr^="v"] and [attr*="v"]. Anything else throws.
function matchesCompound(el, compound) {
  const re = /([a-zA-Z][\w-]*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:([\^*]?=)"([^"]*)")?\]/y;
  let at = 0;
  while (at < compound.length) {
    re.lastIndex = at;
    const m = re.exec(compound);
    assert(m && (m[1] === undefined || at === 0), `selector not supported by the stub: ${compound}`);
    at = re.lastIndex;
    if (m[1] !== undefined && el.tagName !== m[1].toUpperCase()) return false;
    if (m[2] !== undefined && el.id !== m[2]) return false;
    if (m[3] !== undefined && !el.classList.contains(m[3])) return false;
    if (m[4] !== undefined) {
      const v = el.getAttribute(m[4]);
      if (v === null) return false;
      if (m[5] === '=' && v !== m[6]) return false;
      if (m[5] === '^=' && !v.startsWith(m[6])) return false;
      if (m[5] === '*=' && !v.includes(m[6])) return false;
    }
  }
  return true;
}

function matchesSelector(el, selector) {
  return String(selector)
    .split(',')
    .some((part) => {
      const chain = part.trim().split(/\s+(?![^[]*\])/);
      if (!matchesCompound(el, chain.pop())) return false;
      let up = el.parentElement;
      while (chain.length) {
        while (up && !matchesCompound(up, chain[chain.length - 1])) up = up.parentElement;
        if (!up) return false;
        chain.pop();
        up = up.parentElement;
      }
      return true;
    });
}

function makeElement(tag, id) {
  const attrs = new Map();
  let nodes = []; // child elements and text nodes, in order
  const isElement = (n) => Boolean(n && n.tagName);
  const detach = (n) => {
    if (n.parentElement) n.parentElement._drop(n);
  };
  const classes = () => el.className.split(/\s+/).filter(Boolean);
  const sibling = (step) => {
    const list = el.parentElement ? el.parentElement.children : [];
    return list[list.indexOf(el) + step] || null;
  };
  const el = makeEventTarget({
    tagName: String(tag || 'div').toUpperCase(),
    id: id || '',
    options: [],
    parentElement: null,
    isRoot: false,
    value: '',
    checked: false,
    disabled: false,
    className: '',
    scrollTop: 0,
    style: makeStyle(),
    dataset: new Proxy(
      {},
      {
        get: (_t, k) => (typeof k === 'string' && attrs.has(camelToData(k)) ? attrs.get(camelToData(k)) : undefined),
        set: (_t, k, v) => {
          attrs.set(camelToData(k), String(v));
          return true;
        },
        deleteProperty: (_t, k) => {
          attrs.delete(camelToData(k));
          return true;
        },
      }
    ),
    classList: {
      add: (...names) => {
        el.className = [...new Set([...classes(), ...names])].join(' ');
      },
      remove: (...names) => {
        el.className = classes().filter((n) => !names.includes(n)).join(' ');
      },
      contains: (n) => classes().includes(n),
      toggle(n, force) {
        const on = force === undefined ? !classes().includes(n) : Boolean(force);
        el.classList[on ? 'add' : 'remove'](n);
        return on;
      },
    },
    _drop(child) {
      nodes = nodes.filter((n) => n !== child);
      child.parentElement = null;
    },
    insertBefore(child, ref) {
      detach(child);
      const at = ref ? nodes.indexOf(ref) : nodes.length;
      assert(at >= 0, 'insertBefore: the reference node is not a child');
      nodes.splice(at, 0, child);
      child.parentElement = el;
      return child;
    },
    appendChild: (child) => el.insertBefore(child, null),
    remove: () => detach(el),
    setAttribute(k, v) {
      if (k === 'id') el.id = String(v);
      else if (k === 'class') el.className = String(v);
      else attrs.set(String(k), String(v));
    },
    getAttribute(k) {
      if (k === 'id') return el.id || null;
      if (k === 'class') return el.className || null;
      return attrs.has(String(k)) ? attrs.get(String(k)) : null;
    },
    removeAttribute(k) {
      attrs.delete(String(k));
    },
    hasAttribute: (k) => el.getAttribute(k) !== null,
    matches: (sel) => matchesSelector(el, sel),
    closest(sel) {
      let up = el;
      while (up && !matchesSelector(up, sel)) up = up.parentElement;
      return up;
    },
    querySelectorAll: (sel) => findAll(el, (n) => matchesSelector(n, sel)),
    querySelector: (sel) => el.querySelectorAll(sel)[0] || null,
    focus() {},
    select() {},
  });
  const derived = {
    children: () => nodes.filter(isElement),
    childElementCount: () => nodes.filter(isElement).length,
    firstElementChild: () => nodes.find(isElement) || null,
    previousElementSibling: () => sibling(-1),
    nextElementSibling: () => sibling(1),
    isConnected: () => el.isRoot || Boolean(el.parentElement && el.parentElement.isConnected),
  };
  for (const [name, get] of Object.entries(derived)) Object.defineProperty(el, name, { enumerable: true, get });
  // Like the DOM: assigning textContent replaces every child with one text node.
  Object.defineProperty(el, 'textContent', {
    enumerable: true,
    configurable: true,
    get: () => nodes.map((n) => n.textContent).join(''),
    set: (value) => {
      for (const n of [...nodes]) el._drop(n);
      const text = value === null || value === undefined ? '' : String(value);
      if (text) nodes.push({ nodeType: 3, textContent: text, parentElement: el });
    },
  });
  return el;
}

function findAll(root, pred, out = []) {
  for (const child of (root && root.children) || []) {
    if (pred(child)) out.push(child);
    findAll(child, pred, out);
  }
  return out;
}

// autoCreate: getElementById() invents an element per id (settings page, whose
// markup lives in index.html). Without it lookups miss, like a host page that
// has no settings dialog open (modal injector).
function makeDocument({ autoCreate }) {
  const byId = new Map();
  const lookups = { count: 0 };
  const root = makeElement('html');
  root.isRoot = true;
  const doc = makeEventTarget({
    documentElement: root,
    head: root.appendChild(makeElement('head')),
    body: root.appendChild(makeElement('body')),
    activeElement: null,
    visibilityState: 'visible',
    byId,
    lookups,
    getElementById(id) {
      lookups.count += 1;
      if (byId.has(id)) return byId.get(id);
      if (!autoCreate) return findAll(root, (n) => n.id === id)[0] || null;
      const el = makeElement('div', id);
      el.isRoot = true;
      byId.set(id, el);
      return el;
    },
    createElement(tag) {
      return makeElement(tag);
    },
    createElementNS(_ns, tag) {
      return makeElement(tag);
    },
    createTextNode(text) {
      return { nodeType: 3, textContent: String(text) };
    },
    querySelector(sel) {
      lookups.count += 1;
      return root.querySelector(sel);
    },
    querySelectorAll(sel) {
      lookups.count += 1;
      return root.querySelectorAll(sel);
    },
  });
  return doc;
}

function makeMutationObserverClass(registry) {
  return class FakeMutationObserver {
    constructor(callback) {
      this.callback = callback;
      this.targets = [];
      this.connected = false;
      registry.push(this);
    }
    observe(target, options) {
      this.targets.push({ target, options });
      this.connected = true;
    }
    disconnect() {
      this.connected = false;
      this.targets = [];
    }
    trigger(records = []) {
      return this.callback(records, this);
    }
  };
}

// Deferred fetch: every call stays pending until the scenario answers it.
function makeFetch() {
  const calls = [];
  const fn = (url, opts = {}) => {
    const d = deferred();
    const call = {
      url: String(url),
      path: String(url).split('?')[0],
      method: String((opts && opts.method) || 'GET').toUpperCase(),
      body: opts ? opts.body : undefined,
      signal: opts ? opts.signal : undefined,
      aborted: false,
      settled: false,
      respond(data, { ok = true, status = 200 } = {}) {
        call.settled = true;
        d.resolve({ ok, status, json: async () => data });
      },
      fail(err) {
        call.settled = true;
        d.reject(err);
      },
    };
    if (call.signal && typeof call.signal.addEventListener === 'function') {
      call.signal.addEventListener('abort', () => {
        call.aborted = true;
        const err = new Error('The operation was aborted.');
        err.name = 'AbortError';
        call.fail(err);
      });
    }
    calls.push(call);
    return d.promise;
  };
  fn.calls = calls;
  fn.by = (method, path) => calls.filter((c) => c.method === method && c.path === path);
  fn.pending = (method, path) => fn.by(method, path).filter((c) => !c.settled);
  return fn;
}

// Expose IIFE-private bindings to the scenario without touching the shipped file.
function exposeInternals(src, names, hook) {
  const idx = src.lastIndexOf('})();');
  assert(idx >= 0, 'IIFE terminator not found');
  const body = names
    .map((n) => `${JSON.stringify(n)}: (typeof ${n} !== 'undefined' ? ${n} : undefined)`)
    .join(', ');
  return `${src.slice(0, idx)};window.${hook} = { ${body} };\n${src.slice(idx)}`;
}

function readUi(name) {
  return fs.readFileSync(path.join(UI_DIR, name), 'utf8');
}

// `self` is the page's own `window` as its scripts see it. Node hands a context its
// global proxy whenever a global property holds the sandbox object, so identity
// checks against `window` must use this value and not `win`.
function loadPreload({ framed = true } = {}) {
  const doc = makeDocument({ autoCreate: false });
  const win = makeEventTarget({});
  Object.assign(win, {
    document: doc,
    parent: framed ? makeEventTarget({ name: 'host' }) : win,
    location: { search: '' },
    Headers,
    URLSearchParams,
    fetch: () => Promise.reject(new Error('network is disabled in tests')),
    console,
  });
  win.window = win;
  const context = vm.createContext(win);
  const self = vm.runInContext('window', context);
  vm.runInContext(readUi('preload_fallback.js'), context, { filename: 'preload_fallback.js' });
  return {
    win,
    self,
    doc,
    parent: framed ? win.parent : self,
    props: doc.documentElement.style._props,
    post(source, data) {
      win.dispatch('message', { source, data });
    },
  };
}

const APP_INTERNALS = [
  'appState',
  'loadState',
  'loadImported',
  'saveConfig',
  'resetConfig',
  'runAction',
  'runTwoStepPrune',
  'syncThemeFromHost',
  'showToast',
];

// Settings page (ui/app.js). With boot=true the two boot requests are answered
// from the fixture and the fetch log is cleared, so a scenario starts idle.
async function loadApp({ boot = true, abortController = true, mutationObserver = true } = {}) {
  const timers = makeTimers();
  const observers = [];
  const doc = makeDocument({ autoCreate: true });
  const fetchStub = makeFetch();
  const confirms = [];
  const win = makeEventTarget({});
  Object.assign(win, {
    document: doc,
    navigator: { language: 'en-US' },
    localStorage: { getItem: () => null, setItem: () => {} },
    fetch: fetchStub,
    Headers,
    URLSearchParams,
    getComputedStyle: () => ({ color: 'rgb(0, 0, 0)' }),
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    setInterval: timers.setInterval,
    clearInterval: timers.clearInterval,
    console,
    confirmAnswer: true,
    confirm(msg) {
      confirms.push(String(msg));
      return Boolean(win.confirmAnswer);
    },
  });
  if (abortController) win.AbortController = AbortController;
  if (mutationObserver) win.MutationObserver = makeMutationObserverClass(observers);
  win.window = win;
  doc.getElementById('hist-state').value = 'all';
  doc.getElementById('hist-project').value = 'all';
  vm.runInContext(exposeInternals(readUi('app.js'), APP_INTERNALS, '__appTest'), vm.createContext(win), {
    filename: 'app.js',
  });
  const env = {
    win,
    doc,
    timers,
    observers,
    fetch: fetchStub,
    confirms,
    api: win.__appTest,
    el: (id) => doc.getElementById(id),
    toast: () => doc.getElementById('toast').textContent,
    pending: (method, path) => fetchStub.pending(method, path),
    // Fresh `/api/state` payload / config with the given top-level overrides.
    state: (overrides = {}) => Object.assign(clone(FIXTURE.state), overrides),
    config: (overrides = {}) => Object.assign(clone(FIXTURE.state.config), overrides),
    pollIds: () => timers.ids((t) => t.kind === 'interval'),
    firePoll() {
      const ids = env.pollIds();
      assert.strictEqual(ids.length, 1, `expected exactly one poll interval, got ${ids.length}`);
      return timers.fire(ids[0]);
    },
  };
  if (boot) {
    await flush();
    const stateCalls = fetchStub.by('GET', '/api/state');
    assert.strictEqual(stateCalls.length, 1, 'boot must request /api/state once');
    stateCalls[0].respond(clone(FIXTURE.state));
    await flush();
    const importedCalls = fetchStub.by('GET', '/api/imported');
    assert.strictEqual(importedCalls.length, 1, 'boot must request /api/imported once');
    importedCalls[0].respond(clone(FIXTURE.imported));
    await flush();
    fetchStub.calls.length = 0;
  }
  return env;
}

const INJECTOR_INTERNALS = [
  'state',
  't',
  'showToast',
  'bridgeCall',
  'loadState',
  'loadImported',
  'saveConfig',
  'resetConfig',
  'runAction',
  'runTwoStepPrune',
  'refreshDisplayTimestamps',
  'setTabOpen',
  'renderPane',
  'tryMountInSettingsModal',
];

const PANE_ID = 'cli-sync-settings-pane';

// Native Settings modal integration (ui/settings_modal_injector.js) running in a
// host page that has no settings dialog open. `calls` records every CDP binding
// invocation; nothing is answered unless the scenario replies.
function loadInjector({ binding = true, bindingThrows = false } = {}) {
  const timers = makeTimers();
  const observers = [];
  const doc = makeDocument({ autoCreate: false });
  const calls = [];
  const confirms = [];
  const win = makeEventTarget({});
  Object.assign(win, {
    document: doc,
    navigator: { language: 'en-US' },
    localStorage: { getItem: () => null, setItem: () => {} },
    MutationObserver: makeMutationObserverClass(observers),
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    setInterval: timers.setInterval,
    clearInterval: timers.clearInterval,
    console,
    confirmAnswer: true,
    confirm(msg) {
      confirms.push(String(msg));
      return Boolean(win.confirmAnswer);
    },
  });
  if (binding) {
    win.__cliSyncBridgeCall = (raw) => {
      if (bindingThrows) throw new Error('binding is gone');
      calls.push(JSON.parse(raw));
    };
  }
  win.window = win;
  const context = vm.createContext(win);
  const source = exposeInternals(readUi('settings_modal_injector.js'), INJECTOR_INTERNALS, '__injTest');
  vm.runInContext(source, context, { filename: 'settings_modal_injector.js' });
  const env = {
    win,
    doc,
    timers,
    observers,
    calls,
    confirms,
    api: win.__injTest,
    by: (method) => calls.filter((c) => c.method === method),
    pending: (method) => calls.filter((c) => c.method === method && !c.replied),
    state: (overrides = {}) => Object.assign(clone(FIXTURE.state), overrides),
    config: (overrides = {}) => Object.assign(clone(FIXTURE.state.config), overrides),
    reply(call, data, { ok = true, status = 200 } = {}) {
      call.replied = true;
      win.__cliSyncBridgeReply({ id: call.id, ok, status, data });
    },
    intervalIds: (delay) => timers.ids((t) => t.kind === 'interval' && t.delay === delay),
    fireInterval(delay) {
      const ids = env.intervalIds(delay);
      assert.strictEqual(ids.length, 1, `expected exactly one ${delay} ms interval, got ${ids.length}`);
      return timers.fire(ids[0]);
    },
    firePoll: () => env.fireInterval(5000), // status poll of the open tab
    fireTimestampSync: () => env.fireInterval(15000), // sidebar timestamp map refresh
    // Open "our" settings tab as a click on the nav entry does, answer the requests it
    // issues (and the boot timestamp request) from the fixture, and start from idle.
    // With pane=true the tab's pane element exists, so renderPane() really renders.
    async openTab({ pane = false } = {}) {
      if (pane && !doc.getElementById(PANE_ID)) doc.body.appendChild(makeElement('div', PANE_ID));
      env.api.setTabOpen(true);
      await flush();
      for (const call of env.pending('get_display_timestamps')) {
        env.reply(call, { enabled: true, sort_to_bottom: false, map: {} });
      }
      env.reply(env.pending('get_state')[0], clone(FIXTURE.state));
      env.reply(env.pending('get_imported')[0], clone(FIXTURE.imported));
      await flush();
      calls.length = 0;
    },
    // Evaluate the script again in the same page, as the sidecar does after an upgrade.
    reinject() {
      vm.runInContext(source, context, { filename: 'settings_modal_injector.js' });
      return win.__injTest;
    },
    openSettings: (opts) => mountSettings(doc, opts),
    // Report DOM mutations to every connected observer, then let the short scan timers run dry.
    settle() {
      for (const o of observers.filter((x) => x.connected)) o.trigger();
      const short = (t) => t.kind === 'timeout' && t.delay <= 250;
      for (let round = 0; timers.count(short); round += 1) {
        assert(round < 10, 'the scan timers never come to rest');
        timers.fireAll(short);
      }
    },
    pane: () => doc.getElementById(PANE_ID),
    buttons: (label) => findAll(doc.getElementById(PANE_ID), (n) => n.tagName === 'BUTTON' && n.textContent === label),
  };
  return env;
}

// The App's native Settings dialog as 2.43 renders it. `renderNav()` / `removeNav()`
// do what React does when the Settings Search is cleared / used: the headers and
// groups are thrown away and built again, the scroll container and the "Provide
// Feedback" entry below the sections stay.
function mountSettings(doc, { h1 = 'Settings', search = true, feedback = true } = {}) {
  const node = (tag, className, parent, testid) => {
    const n = makeElement(tag);
    n.className = className || '';
    if (testid) n.setAttribute('data-testid', testid);
    if (parent) parent.appendChild(n);
    return n;
  };
  const navItem = (name, parent) => {
    const wrap = node('div', 'relative group/nav-item mx-2', parent);
    const btn = node('button', 'flex items-center', wrap, `settings-nav-item-${name}`);
    btn.textContent = name;
    return wrap;
  };
  const dialog = node('div', 'settings-modal-container', doc.body);
  dialog.setAttribute('role', 'dialog');
  const split = node('div', 'relative flex w-full h-full outline-none', dialog);
  const sidebar = node('div', 'h-full w-full flex flex-col bg-sidebar', node('div', 'flex', split), 'settings-sidebar');
  const rightPane = node('div', '', split);
  node('div', 'native-content', rightPane);
  const scroll = node('div', 'flex-1 flex flex-col gap-1 pb-3 overflow-y-auto', sidebar);
  let input = null;
  let results = null;
  if (search) {
    const box = node('div', 'flex flex-col gap-1', scroll);
    input = node('input', '', box, 'settings-search-input');
    input.setAttribute('data-settings-search', 'true');
    results = node('ul', '', box, 'settings-search-results');
  }
  const spacer = node('div', 'flex-1', scroll);
  if (feedback) navItem('Provide Feedback', scroll);
  node('button', 'mx-2', node('div', 'flex flex-col border-t', sidebar), 'settings-nav-item-Account');
  let rendered = [];
  const ui = {
    dialog,
    sidebar,
    scroll,
    rightPane,
    input,
    groups: [],
    // Type a query: the sections go away and `names` are offered as results.
    search(names) {
      ui.removeNav();
      results.textContent = '';
      return names.map((name) => {
        const li = node('li', '', results);
        li.setAttribute('role', 'option');
        li.textContent = name;
        return li;
      });
    },
    removeNav() {
      for (const n of rendered) n.remove();
      rendered = [];
      ui.groups = [];
    },
    renderNav() {
      ui.removeNav();
      const put = (className) => {
        const n = scroll.insertBefore(makeElement('div'), spacer);
        n.className = className;
        rendered.push(n);
        return n;
      };
      if (h1) node('h1', '', put('px-4 pb-1')).textContent = h1;
      for (const [title, screens] of [['General', ['Agent', 'Models']], ['Tools', ['Browser']]]) {
        node('h2', '', put('px-4 pb-0.5')).textContent = title;
        const group = put('flex flex-col gap-0.5');
        for (const name of screens) navItem(name, group);
        ui.groups.push(group);
      }
    },
  };
  ui.renderNav();
  return ui;
}

const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;

// Every scenario runs in this one process, each against freshly loaded scripts.
async function runAll() {
  const results = {};
  const stray = [];
  process.on('unhandledRejection', (err) => {
    stray.push(`unhandled rejection: ${err && err.stack ? err.stack : err}`);
  });
  const helpers = { clone, flush, deferred, fixture: FIXTURE, loadPreload, loadApp, loadInjector, findAll };
  for (const [name, body] of Object.entries(INPUT.scenarios)) {
    stray.length = 0;
    let error = null;
    let watchdog = null;
    try {
      const run = new AsyncFunction('h', 'assert', `${body}\n//# sourceURL=scenario_${name}.js`);
      await Promise.race([
        run(helpers, assert),
        new Promise((_resolve, reject) => {
          watchdog = setTimeout(
            () => reject(new Error(`scenario did not finish within ${SCENARIO_TIMEOUT_MS} ms`)),
            SCENARIO_TIMEOUT_MS
          );
        }),
      ]);
      await flush();
    } catch (err) {
      error = err && err.stack ? String(err.stack) : String(err);
    } finally {
      clearTimeout(watchdog);
    }
    if (!error && stray.length) error = stray.join('\n');
    results[name] = error;
  }
  fs.writeFileSync(RESULTS_PATH, JSON.stringify(results));
}

runAll().then(
  () => process.exit(0),
  (err) => {
    console.error(err && err.stack ? err.stack : err);
    process.exit(1);
  }
);
"""


def _build_fixture() -> Dict[str, Any]:
    """Real `/api/state` and `/api/imported` payloads from an empty synthetic data dir."""
    with tempfile.TemporaryDirectory(prefix="agy_fe_fixture_") as tmp:
        gemini_dir = Path(tmp) / ".gemini"
        (gemini_dir / "antigravity").mkdir(parents=True)
        store = settings_ui.SettingsStore(
            gemini_dir,
            gemini_dir / "antigravity",
            sync_script=SCRIPTS_DIR / "cli_to_app_sync.py",
            allow_cli_fallback=False,
            sidecar_wait_seconds=0.1,
        )
        state = store.get_state_payload(mode="standalone")
        imported = store.get_imported_list()
    state["config_path"] = "cli_sync_config.json"
    return {"state": state, "imported": imported}


_FIXTURE_CACHE: Optional[Dict[str, Any]] = None


def _fixture() -> Dict[str, Any]:
    global _FIXTURE_CACHE
    if _FIXTURE_CACHE is None:
        _FIXTURE_CACHE = _build_fixture()
    return _FIXTURE_CACHE


def _run_node_scenarios(scenarios: Dict[str, str]) -> Dict[str, Optional[str]]:
    """Run every scenario in one Node process; returns {name: None | failure text}."""
    assert NODE_BIN is not None
    with tempfile.TemporaryDirectory(prefix="agy_fe_node_") as tmp:
        harness = Path(tmp) / "harness.js"
        payload = Path(tmp) / "input.json"
        results = Path(tmp) / "results.json"
        harness.write_text(HARNESS_JS, encoding="utf-8")
        payload.write_text(json.dumps({"fixture": _fixture(), "scenarios": scenarios}), encoding="utf-8")
        proc = subprocess.run(
            [NODE_BIN, str(harness), str(UI_DIR), str(payload), str(results)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NODE_TIMEOUT_SEC,
            check=False,
        )
        if proc.returncode != 0 or not results.exists():
            raise AssertionError(f"node harness failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        return json.loads(results.read_text(encoding="utf-8"))


def _scenario_test(name: str) -> Callable[["NodeScenarioTestCase"], None]:
    def test(self: "NodeScenarioTestCase") -> None:
        outcome = (self._results or {}).get(name, "scenario did not run")
        if outcome is not None:
            self.fail(f"scenario {name!r} failed:\n{outcome}")

    test.__name__ = f"test_{name}"
    return test


class NodeScenarioTestCase(unittest.TestCase):
    """Runs JavaScript scenarios against the shipped ui/*.js inside the Node harness.

    Every SCENARIOS entry becomes a test method `test_<name>`. All scenarios of a class
    share one Node process (one spawn per class keeps the suite fast), but each loads
    the scripts into its own fresh vm context, so they cannot influence each other.
    """

    SCENARIOS: Dict[str, str] = {}
    HELPERS: str = ""  # JavaScript shared by the scenarios of a class
    _results: Optional[Dict[str, Optional[str]]] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls._results = None
        for name in cls.SCENARIOS:
            setattr(cls, f"test_{name}", _scenario_test(name))

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if NODE_BIN is None:
            raise unittest.SkipTest("node is not available on PATH")
        cls._results = _run_node_scenarios({k: cls.HELPERS + v for k, v in cls.SCENARIOS.items()})


class FrontendSyntaxAndStaticAuditTests(unittest.TestCase):
    def test_node_syntax_check_passes_for_every_ui_script(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node is not available on PATH")
        for name in UI_SCRIPTS:
            proc = subprocess.run(
                [NODE_BIN, "--check", str(UI_DIR / name)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=NODE_TIMEOUT_SEC,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {name}: {proc.stderr}")

    def test_ui_assets_have_no_bom_and_no_absolute_user_paths(self) -> None:
        leaked_path_patterns = (
            re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\s\"'<>]+", re.I),
            re.compile(r"/Users/[A-Za-z0-9._-]+/", re.I),
            re.compile(r"/home/[A-Za-z0-9._-]+/", re.I),
        )
        for name in UI_ASSETS:
            raw = (UI_DIR / name).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {name}")
            text = raw.decode("utf-8")
            for rx in leaked_path_patterns:
                self.assertEqual(rx.findall(text), [], f"Absolute user path leaked into {name}")

    def test_every_element_the_settings_page_looks_up_exists_in_the_markup(self) -> None:
        script = (UI_DIR / "app.js").read_text(encoding="utf-8")
        markup = (UI_DIR / "index.html").read_text(encoding="utf-8")
        used = set(re.findall(r"\$\('([\w-]+)'\)", script))
        self.assertGreater(len(used), 20)
        self.assertEqual(used - set(re.findall(r'\bid="([^"]+)"', markup)), set())

    def test_modal_injector_has_no_unsafe_dom_sinks_or_remote_urls(self) -> None:
        text = (UI_DIR / "settings_modal_injector.js").read_text(encoding="utf-8")
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
        ):
            self.assertNotIn(forbidden, text, f"Unsafe sink {forbidden} found in settings_modal_injector.js")
        urls = set(re.findall(r"https?://[^\s'\"`)]+", text))
        self.assertLessEqual(
            urls,
            {"http://www.w3.org/2000/svg"},
            "Only the SVG namespace URI may appear in the injected script",
        )


class HarnessSmokeTests(NodeScenarioTestCase):
    """The harness itself must load the shipped scripts faithfully."""

    SCENARIOS = {
        "settings_page_boots_and_arms_one_status_poll": r"""
            const app = await h.loadApp();
            assert.deepStrictEqual(
              h.clone(app.api.appState.serverConfig),
              h.fixture.state.config,
              'boot must adopt the server config'
            );
            assert.deepStrictEqual(h.clone(app.api.appState.draft), h.fixture.state.config);
            assert.strictEqual(app.pollIds().length, 1, 'exactly one status poll interval');
            assert.strictEqual(app.timers.live.get(app.pollIds()[0]).delay, 5000);
            assert.strictEqual(app.fetch.calls.length, 0, 'idle after boot');
        """,
        "modal_injector_boots_without_a_settings_dialog": r"""
            const inj = h.loadInjector();
            assert.strictEqual(typeof inj.win.__cliSyncModalCleanup, 'function');
            assert.strictEqual(typeof inj.win.__cliSyncBridgeReply, 'function');
            assert.strictEqual(inj.win.__cliSyncModalVersion, '__CLI_SYNC_BRIDGE_VERSION__');
            assert.deepStrictEqual(
              inj.calls.map((c) => c.method),
              ['get_display_timestamps'],
              'boot only asks for the sidebar timestamp map'
            );
            assert.strictEqual(inj.observers.filter((o) => o.connected).length, 1, 'root observer attached');
            inj.win.__cliSyncModalCleanup();
            assert.strictEqual(inj.win.__cliSyncModalCleanup, undefined);
        """,
    }


class PreloadThemeMessageTests(NodeScenarioTestCase):
    """ui/preload_fallback.js applies host theme variables from `message` events."""

    SCENARIOS = {
        "theme_message_from_a_foreign_or_missing_source_is_ignored": r"""
            const page = h.loadPreload({ framed: true });
            const msg = (vars) => ({ type: 'theme-change', payload: { cssVariables: vars } });

            page.post(null, msg({ '--background': '#000000' }));
            assert.strictEqual(page.props.size, 0, 'a message without a source must be ignored');

            const stranger = { name: 'another-frame' };
            page.post(stranger, msg({ '--background': '#000000' }));
            assert.strictEqual(page.props.size, 0, 'a message from a foreign window must be ignored');

            page.post(page.parent, msg({ '--background': '#111111' }));
            assert.strictEqual(page.props.get('--background'), '#111111', 'the embedding host is trusted');
        """,
        "top_level_page_still_accepts_messages_from_itself": r"""
            const page = h.loadPreload({ framed: false });
            assert.strictEqual(page.parent, page.self, 'a top-level window is its own parent');
            page.post(page.self, { type: 'theme-change', payload: { cssVariables: { '--foreground': '#eeeeee' } } });
            assert.strictEqual(page.props.get('--foreground'), '#eeeeee');

            page.post({ name: 'opener-or-popup' }, { type: 'theme-change', payload: { cssVariables: { '--foreground': '#000000' } } });
            assert.strictEqual(page.props.get('--foreground'), '#eeeeee', 'other windows stay untrusted');
        """,
        "theme_message_only_applies_well_formed_custom_properties": r"""
            const page = h.loadPreload({ framed: true });
            const vars = {
              '--ok': '#123456',
              '--also_ok-2': 'rgb(1, 2, 3)',
              'color': 'red',
              '--bad name': 'x',
              '--bad;name': 'x',
              '--': 'x',
              ['--' + 'n'.repeat(65)]: 'x',
              '--too-long-value': 'v'.repeat(257),
              '--not-a-string': 42,
              '--max-length-value': 'v'.repeat(256),
            };
            page.post(page.parent, { type: 'theme-change', payload: { cssVariables: vars } });
            assert.deepStrictEqual(
              [...page.props.keys()].sort(),
              ['--also_ok-2', '--max-length-value', '--ok'],
              'only --name tokens with short string values may reach the style attribute'
            );
        """,
        "theme_message_applies_a_bounded_number_of_variables": r"""
            const page = h.loadPreload({ framed: true });
            const vars = {};
            for (let i = 0; i < 400; i += 1) vars[`--v${i}`] = String(i);
            page.post(page.parent, { type: 'theme-change', payload: { cssVariables: vars } });
            assert.strictEqual(page.props.size, 256, 'at most 256 variables per message');
            assert.strictEqual(page.props.get('--v0'), '0');
            assert.strictEqual(page.props.has('--v399'), false);
        """,
        "malformed_theme_payloads_are_ignored_without_throwing": r"""
            const page = h.loadPreload({ framed: true });
            for (const data of [null, undefined, 'theme-change', 42, {}, { type: 'theme-change' },
                                { type: 'theme-change', payload: null },
                                { type: 'theme-change', payload: { cssVariables: null } },
                                { type: 'theme-change', payload: { cssVariables: 'nope' } }]) {
              page.post(page.parent, data);
            }
            assert.strictEqual(page.props.size, 0);
            assert.strictEqual(typeof page.win.sidecar.fetch, 'function', 'fallback bridge stays installed');
        """,
    }


class SettingsPageStaleResponseTests(NodeScenarioTestCase):
    """ui/app.js: a response that arrives late or out of order must never win."""

    SCENARIOS = {
        "status_polls_do_not_stack_on_a_pending_request": r"""
            const app = await h.loadApp();
            app.firePoll();
            await h.flush();
            assert.strictEqual(app.pending('GET', '/api/state').length, 1);
            app.firePoll();
            app.firePoll();
            await h.flush();
            assert.strictEqual(app.fetch.by('GET', '/api/state').length, 1, 'a poll must not stack on a pending request');

            app.pending('GET', '/api/state')[0].respond(app.state());
            await h.flush();
            app.firePoll();
            await h.flush();
            assert.strictEqual(app.fetch.by('GET', '/api/state').length, 2, 'polling resumes once the request settled');
            app.pending('GET', '/api/state')[0].respond(app.state());
            await h.flush();

            // A poll is skipped while an explicit refresh is in flight...
            app.api.loadState({ preserveDraft: true });
            app.firePoll();
            await h.flush();
            assert.strictEqual(app.pending('GET', '/api/state').length, 1, 'a poll must not stack on a refresh');
            // ...and a rejected request does not leave the guard stuck.
            app.pending('GET', '/api/state')[0].fail(new Error('offline'));
            await h.flush();
            app.firePoll();
            await h.flush();
            assert.strictEqual(app.pending('GET', '/api/state').length, 1, 'polling resumes after a network error');
        """,
        "older_state_response_cannot_overwrite_a_newer_one": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            const older = app.api.loadState({ preserveDraft: false });
            const newer = app.api.loadState({ preserveDraft: false });
            await h.flush();
            const [reqOlder, reqNewer] = app.pending('GET', '/api/state');
            reqNewer.respond(app.state({ config: app.config({ interval: 9 }) }));
            await h.flush();
            reqOlder.respond(app.state({ config: app.config({ interval: 1 }) }));
            await Promise.all([older, newer]);
            assert.strictEqual(st.serverConfig.interval, 9, 'the older response must not overwrite the newer one');
            assert.strictEqual(st.draft.interval, 9);
        """,
        "state_snapshot_requested_before_a_save_cannot_revert_it": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.draft.interval = 7; // the user edits the form
            app.firePoll(); // a status poll leaves just before the save
            await h.flush();
            const poll = app.pending('GET', '/api/state')[0];

            const saved = app.api.saveConfig();
            await h.flush();
            const put = app.pending('PUT', '/api/config')[0];
            assert.strictEqual(JSON.parse(put.body).interval, 7);
            put.respond({ ok: true, config: app.config({ interval: 7 }) });
            assert.strictEqual(await saved, true);

            poll.respond(app.state()); // snapshot from before the save (interval 3)
            await h.flush();
            assert.strictEqual(st.serverConfig.interval, 7, 'a pre-save snapshot must not roll the saved config back');
            assert.strictEqual(st.draft.interval, 7, 'a pre-save snapshot must not roll the form back');

            app.firePoll();
            await h.flush();
            assert.strictEqual(
              app.pending('GET', '/api/state').length,
              1,
              'the status poll must keep running after a response was discarded'
            );
            app.pending('GET', '/api/state')[0].respond(app.state({ config: app.config({ interval: 7 }) }));
            await h.flush();
            assert.strictEqual(st.serverConfig.interval, 7);
        """,
        "state_snapshot_requested_before_a_reset_cannot_revert_it": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            app.firePoll();
            await h.flush();
            const poll = app.pending('GET', '/api/state')[0];

            const done = app.api.resetConfig();
            await h.flush();
            assert.strictEqual(app.confirms.length, 1, 'reset asks for confirmation');
            app.pending('POST', '/api/config/reset')[0].respond({ ok: true, config: app.config({ interval: 11 }) });
            await done;

            poll.respond(app.state()); // snapshot from before the reset (interval 3)
            await h.flush();
            assert.strictEqual(st.serverConfig.interval, 11, 'a pre-reset snapshot must not roll the config back');
            assert.strictEqual(st.draft.interval, 11);

            app.firePoll();
            await h.flush();
            assert.strictEqual(app.pending('GET', '/api/state').length, 1, 'the status poll must keep running');
        """,
        "failed_background_poll_is_silent_but_a_refresh_reports": r"""
            const app = await h.loadApp();
            app.firePoll();
            await h.flush();
            app.pending('GET', '/api/state')[0].respond({ error: 'boom' }, { ok: false, status: 500 });
            await h.flush();
            assert.strictEqual(app.toast(), '', 'a failed background poll must not raise a toast');

            app.firePoll();
            await h.flush();
            app.pending('GET', '/api/state')[0].fail(new Error('offline'));
            await h.flush();
            assert.strictEqual(app.toast(), '', 'an unreachable server must not raise a toast every 5 s');

            const refresh = app.api.loadState({ preserveDraft: true });
            await h.flush();
            app.pending('GET', '/api/state')[0].respond({ error: 'boom' }, { ok: false, status: 500 });
            await refresh;
            assert.ok(app.toast().includes('boom'), 'an explicit refresh still reports the failure');
        """,
        "superseded_history_request_is_aborted_and_ignored": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            const row = (id) => ({ cli_uuid: id, app_uuid: `app-${id}`, title: id, state: 'visible', steps: 1 });
            app.el('hist-search').value = 'a';
            app.api.loadImported();
            app.el('hist-search').value = 'ab';
            app.api.loadImported();
            await h.flush();
            const [first, second] = app.fetch.by('GET', '/api/imported');
            assert.ok(first.url.includes('q=a&') && second.url.includes('q=ab&'), `${first.url} / ${second.url}`);
            assert.strictEqual(first.aborted, true, 'the superseded request must be aborted');
            assert.strictEqual(second.aborted, false);
            second.respond({ total: 5, filtered: 1, items: [row('new')] });
            await h.flush();
            assert.deepStrictEqual(st.importedItems.map((i) => i.cli_uuid), ['new']);
            assert.strictEqual(st.importedAbort, null, 'no controller is kept once the request settled');
            assert.strictEqual(app.toast(), '', 'an aborted request is not an error');
        """,
        "history_response_order_is_enforced_without_abort_support": r"""
            const app = await h.loadApp({ abortController: false });
            const st = app.api.appState;
            const row = (id) => ({ cli_uuid: id, app_uuid: `app-${id}`, title: id, state: 'visible', steps: 1 });
            app.api.loadImported();
            app.api.loadImported();
            await h.flush();
            const [first, second] = app.fetch.by('GET', '/api/imported');
            assert.strictEqual(first.signal, undefined, 'no signal without AbortController');
            second.respond({ total: 1, filtered: 1, items: [row('new')] });
            await h.flush();
            first.respond({ total: 1, filtered: 1, items: [row('old')] });
            await h.flush();
            assert.deepStrictEqual(
              st.importedItems.map((i) => i.cli_uuid),
              ['new'],
              'a late response to an older request must be dropped'
            );
        """,
        "selection_is_pruned_to_rows_that_still_exist": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            const row = (id) => ({ cli_uuid: id, app_uuid: `app-${id}`, title: id, state: 'visible', steps: 1 });
            const load = async (payload) => {
              const done = app.api.loadImported();
              await h.flush();
              app.pending('GET', '/api/imported')[0].respond(payload);
              await done;
            };
            const selected = () => [...st.selectedIds].sort();
            st.selectedIds.add('a');
            st.selectedIds.add('gone');

            // A filtered or truncated listing is no evidence that a selected row vanished.
            app.el('hist-search').value = 'x';
            await load({ total: 2, filtered: 1, items: [row('a')] });
            assert.deepStrictEqual(selected(), ['a', 'gone']);
            app.el('hist-search').value = '';
            app.el('hist-state').value = 'archived';
            await load({ total: 2, filtered: 1, items: [row('a')] });
            assert.deepStrictEqual(selected(), ['a', 'gone']);
            app.el('hist-state').value = 'all';
            await load({ total: 300, filtered: 300, items: [row('a'), row('b')] });
            assert.deepStrictEqual(selected(), ['a', 'gone']);

            // The complete unfiltered listing is.
            await load({ total: 2, filtered: 2, items: [row('a'), row('b')] });
            assert.deepStrictEqual(selected(), ['a'], 'ids that no longer exist must leave the selection');
        """,
    }


class SettingsPagePendingActionTests(NodeScenarioTestCase):
    """ui/app.js: a queued daemon action is reported once the status file shows its result."""

    SCENARIOS = {
        "finished_action_is_found_in_recent_actions": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.pendingRequestId = 'req-1';
            app.firePoll();
            await h.flush();
            const later = { request_id: 'req-2', action: 'sync_now', status: 'ok', message: 'later action' };
            app.pending('GET', '/api/state')[0].respond(app.state({
              status: { running: true, raw: {
                last_action: later,
                recent_actions: [null, later, { request_id: 'req-1', action: 'apply_existing', status: 'ok', message: 'applied 3' }],
              } },
            }));
            await h.flush();
            assert.strictEqual(st.pendingRequestId, null, 'a result that is no longer last_action must still be found');
            assert.ok(app.toast().includes('applied 3'), app.toast());
            assert.strictEqual(app.el('toast').classList.contains('toast-error'), false);
            assert.strictEqual(app.pending('GET', '/api/imported').length, 1, 'the history list is refreshed');
        """,
        "failed_action_in_recent_actions_is_reported_as_an_error": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.pendingRequestId = 'req-1';
            app.firePoll();
            await h.flush();
            app.pending('GET', '/api/state')[0].respond(app.state({
              status: { running: true, raw: {
                last_action: { request_id: 'req-2', action: 'sync_now', status: 'ok' },
                recent_actions: [{ request_id: 'req-1', action: 'prune_filtered', status: 'error', message: 'disk full' }],
              } },
            }));
            await h.flush();
            assert.strictEqual(st.pendingRequestId, null);
            assert.ok(app.toast().includes('disk full'), app.toast());
            assert.strictEqual(app.el('toast').classList.contains('toast-error'), true);
        """,
        "old_daemon_without_recent_actions_still_matches_last_action": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.pendingRequestId = 'req-1';
            app.firePoll();
            await h.flush();
            app.pending('GET', '/api/state')[0].respond(app.state({
              status: { running: true, raw: {
                last_action: { request_id: 'req-1', action: 'apply_existing', status: 'ok', message: 'applied 3' },
              } },
            }));
            await h.flush();
            assert.strictEqual(st.pendingRequestId, null);
            assert.ok(app.toast().includes('applied 3'), app.toast());
        """,
        "unfinished_action_stays_pending_whatever_recent_actions_holds": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.pendingRequestId = 'req-1';
            const shapes = [undefined, null, 'req-1', 42, {}, { request_id: 'req-1' }, [], [null, 'req-1', 7, { request_id: 'other' }]];
            for (const recent of shapes) {
              const raw = { last_action: { request_id: 'other', action: 'sync_now', status: 'ok' } };
              if (recent !== undefined) raw.recent_actions = recent;
              app.firePoll();
              await h.flush();
              app.pending('GET', '/api/state')[0].respond(app.state({ status: { running: true, raw } }));
              await h.flush();
              assert.strictEqual(st.pendingRequestId, 'req-1', `still pending for recent_actions=${JSON.stringify(recent)}`);
              assert.strictEqual(app.toast(), '');
            }
            assert.strictEqual(st.status.running, true, 'the status itself is still applied');
        """,
    }


class SettingsPageSerializationTests(NodeScenarioTestCase):
    """ui/app.js: save, reset and batch actions exclude each other."""

    SCENARIOS = {
        "double_save_sends_one_request": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.draft.interval = 7;
            const first = app.api.saveConfig();
            const second = app.api.saveConfig();
            await h.flush();
            assert.strictEqual(app.fetch.by('PUT', '/api/config').length, 1, 'a second save must not be sent while one is in flight');
            assert.strictEqual(await second, false);
            app.pending('PUT', '/api/config')[0].respond({ ok: true, config: app.config({ interval: 7 }) });
            assert.strictEqual(await first, true);
            assert.strictEqual(st.saving, false);

            st.draft.interval = 8;
            const third = app.api.saveConfig();
            await h.flush();
            assert.strictEqual(app.fetch.by('PUT', '/api/config').length, 2, 'the next save goes out again');
            app.pending('PUT', '/api/config')[0].fail(new Error('offline'));
            assert.strictEqual(await third, false);
            assert.strictEqual(st.saving, false, 'a failed save releases the lock');
            assert.strictEqual(app.el('btn-save').disabled, false);
        """,
        "save_and_reset_are_refused_while_an_action_runs": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            const running = app.api.runAction('sync_now', { force: true });
            await h.flush();
            assert.strictEqual(app.pending('POST', '/api/action').length, 1);
            assert.strictEqual(st.busyAction, true);

            st.draft.interval = 7;
            app.api.saveConfig();
            app.el('btn-save').dispatch('click', { allowDuringAction: true });
            app.api.resetConfig();
            await h.flush();
            assert.strictEqual(app.fetch.by('PUT', '/api/config').length, 0, 'no save while an action runs');
            assert.strictEqual(app.fetch.by('POST', '/api/config/reset').length, 0, 'no reset while an action runs');
            assert.strictEqual(app.confirms.length, 0, 'reset must not even ask while an action runs');

            app.pending('POST', '/api/action')[0].respond({ ok: true, result: { message: 'synced' } });
            await h.flush();
            app.pending('GET', '/api/state')[0].respond(app.state());
            await h.flush();
            app.pending('GET', '/api/imported')[0].respond(h.clone(h.fixture.imported));
            await running;
            assert.strictEqual(st.busyAction, false);
            assert.strictEqual(st.draft.interval, 7, 'the unsaved edit survives the action');
        """,
        "actions_are_refused_while_a_save_is_in_flight": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.draft.interval = 7;
            const saving = app.api.saveConfig();
            await h.flush();
            app.api.runAction('apply_existing');
            app.api.runTwoStepPrune(false);
            await h.flush();
            assert.strictEqual(app.fetch.by('PUT', '/api/config').length, 1, 'an action must not start a second save');
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 0, 'no action while a save is in flight');
            app.pending('PUT', '/api/config')[0].respond({ ok: true, config: app.config({ interval: 7 }) });
            assert.strictEqual(await saving, true);
            await h.flush();
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 0, 'the refused action is not replayed later');
            assert.strictEqual(st.busyAction, false);
        """,
        "two_step_prune_holds_the_lock_from_save_to_execute": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.draft.interval = 7;
            const prune = app.api.runTwoStepPrune(false);
            await h.flush();

            // 1. The dirty form is saved first, already under the action lock.
            assert.strictEqual(st.busyAction, true, 'the lock is taken before the implicit save');
            assert.strictEqual(app.pending('PUT', '/api/config').length, 1);
            app.api.runTwoStepPrune(false);
            app.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(app.fetch.by('PUT', '/api/config').length, 1, 'a second click must not start a second save');
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 0);
            app.pending('PUT', '/api/config')[0].respond({ ok: true, config: app.config({ interval: 7 }) });
            await h.flush();

            // 2. Preview.
            const preview = app.pending('POST', '/api/action')[0];
            assert.deepStrictEqual(JSON.parse(preview.body), { action: 'preview_prune', params: {} });
            assert.strictEqual(st.busyAction, true);
            preview.respond({
              ok: true,
              result: { stats: { would_prune: 2, would_keep: 5, protected: 1, total_alive: 7, reasons: { min_steps: 2 } } },
            });
            await h.flush();

            // 3. Confirmation, then the real prune, still under the same lock.
            assert.strictEqual(app.confirms.length, 1);
            assert.ok(app.confirms[0].includes('min_steps: 2'), app.confirms[0]);
            assert.strictEqual(st.busyAction, true, 'the lock is not dropped between preview and execution');
            const exec = app.pending('POST', '/api/action')[0];
            assert.strictEqual(JSON.parse(exec.body).action, 'prune_filtered');
            app.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 2, 'nothing else may start during the prune');
            exec.respond({ ok: true, result: { message: 'pruned 2' } });
            await h.flush();
            app.pending('GET', '/api/state')[0].respond(app.state({ config: app.config({ interval: 7 }) }));
            await h.flush();
            app.pending('GET', '/api/imported')[0].respond(h.clone(h.fixture.imported));
            await prune;
            assert.strictEqual(st.busyAction, false, 'the lock is released at the end');
            assert.ok(app.toast().includes('pruned 2'), app.toast());
        """,
        "prune_that_stops_early_releases_the_lock": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            const stats = (n) => ({ would_prune: n, would_keep: 3 - n, protected: 0, total_alive: 3 });

            // Nothing to prune.
            let run = app.api.runTwoStepPrune(true);
            await h.flush();
            const preview = app.pending('POST', '/api/action')[0];
            assert.deepStrictEqual(JSON.parse(preview.body), { action: 'preview_prune', params: { remove_all: true } });
            preview.respond({ ok: true, result: { stats: stats(0) } });
            await run;
            assert.strictEqual(app.confirms.length, 0);
            assert.strictEqual(st.busyAction, false);

            // Declined at the confirmation.
            app.win.confirmAnswer = false;
            run = app.api.runTwoStepPrune(true);
            await h.flush();
            app.pending('POST', '/api/action')[0].respond({ ok: true, result: { stats: stats(3) } });
            await run;
            assert.strictEqual(app.confirms.length, 1);
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 2, 'declining must not execute anything');
            assert.strictEqual(st.busyAction, false);

            // Preview refused by the server, then unreachable.
            run = app.api.runTwoStepPrune(true);
            await h.flush();
            app.pending('POST', '/api/action')[0].respond({ ok: false, error: 'nope' }, { ok: false, status: 500 });
            await run;
            assert.ok(app.toast().includes('nope'), app.toast());
            assert.strictEqual(st.busyAction, false);
            run = app.api.runTwoStepPrune(true);
            await h.flush();
            app.pending('POST', '/api/action')[0].fail(new Error('offline'));
            await run;
            assert.ok(app.toast().includes('offline'), app.toast());
            assert.strictEqual(st.busyAction, false);
        """,
        "apply_existing_saves_under_the_lock_and_stops_when_the_save_fails": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.draft.interval = 7;
            let run = app.api.runAction('apply_existing');
            await h.flush();
            assert.strictEqual(st.busyAction, true, 'the lock is taken before the implicit save');
            app.pending('PUT', '/api/config')[0].respond({ ok: false, error: 'read-only' }, { ok: false, status: 500 });
            await run;
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 0, 'a failed save must not be followed by the action');
            assert.strictEqual(st.busyAction, false);

            run = app.api.runAction('apply_existing');
            await h.flush();
            app.pending('PUT', '/api/config')[0].respond({ ok: true, config: app.config({ interval: 7 }) });
            await h.flush();
            const act = app.pending('POST', '/api/action')[0];
            assert.strictEqual(JSON.parse(act.body).action, 'apply_existing');
            act.respond({ ok: true, pending: true, request_id: 'req-9' });
            await h.flush();
            app.pending('GET', '/api/state')[0].respond(app.state({ config: app.config({ interval: 7 }) }));
            await h.flush();
            app.pending('GET', '/api/imported')[0].respond(h.clone(h.fixture.imported));
            await run;
            assert.strictEqual(st.pendingRequestId, 'req-9');
            assert.strictEqual(st.busyAction, false);
        """,
        "reset_is_serialized_with_saves_and_actions": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            st.draft.interval = 7;
            const saving = app.api.saveConfig();
            await h.flush();
            app.api.resetConfig();
            await h.flush();
            assert.strictEqual(app.confirms.length, 0, 'reset must not ask while a save is in flight');
            assert.strictEqual(app.fetch.by('POST', '/api/config/reset').length, 0);
            app.pending('PUT', '/api/config')[0].respond({ ok: true, config: app.config({ interval: 7 }) });
            await saving;

            const resetting = app.api.resetConfig();
            await h.flush();
            assert.strictEqual(app.el('btn-reset').disabled, true);
            app.api.resetConfig();
            st.draft.interval = 8;
            app.api.saveConfig();
            app.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(app.fetch.by('POST', '/api/config/reset').length, 1, 'one reset at a time');
            assert.strictEqual(app.fetch.by('PUT', '/api/config').length, 1, 'no save during a reset');
            assert.strictEqual(app.fetch.by('POST', '/api/action').length, 0, 'no action during a reset');
            app.pending('POST', '/api/config/reset')[0].respond({ ok: true, config: app.config() });
            await resetting;
            assert.strictEqual(app.el('btn-reset').disabled, false);
            assert.strictEqual(st.saving, false);
            assert.strictEqual(st.draft.interval, 3);
        """,
    }


class SettingsPageLifecycleTests(NodeScenarioTestCase):
    """ui/app.js: timers, observers and pending requests follow the page's lifecycle."""

    SCENARIOS = {
        "pagehide_stops_all_background_work": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            app.api.loadImported();
            await h.flush();
            const history = app.pending('GET', '/api/imported')[0];
            app.el('hist-search').dispatch('input');
            app.api.showToast('hello');
            assert.strictEqual(app.timers.count(), 3, 'poll interval, toast timer and search debounce are live');
            const themeObserver = app.observers[0];
            assert.strictEqual(themeObserver.connected, true);

            app.win.dispatch('pagehide', { persisted: true });
            await h.flush();
            assert.strictEqual(app.timers.count(), 0, 'no timer may outlive pagehide');
            assert.strictEqual(history.aborted, true, 'the pending history request is aborted');
            assert.strictEqual(themeObserver.connected, false, 'the theme observer is disconnected');
            assert.strictEqual(app.el('toast').classList.contains('hidden'), true, 'no toast is stranded without its timer');
            assert.strictEqual(st.pollTimer, null);
            assert.strictEqual(st.searchDebounce, null);
            assert.strictEqual(st.importedAbort, null);
            assert.strictEqual(st.themeObserver, null);

            app.win.dispatch('pagehide', { persisted: false }); // idempotent
            assert.strictEqual(app.timers.count(), 0);
        """,
        "back_forward_cache_restore_resumes_background_work": r"""
            const app = await h.loadApp();
            app.win.dispatch('pagehide', { persisted: true });
            assert.strictEqual(app.pollIds().length, 0);

            app.doc.documentElement.style.setProperty('--background', 'rgb(0, 0, 0)'); // host theme changed meanwhile
            app.win.dispatch('pageshow', { persisted: true });
            await h.flush();
            assert.strictEqual(app.pollIds().length, 1, 'the status poll is re-armed after a restore');
            assert.strictEqual(app.observers.filter((o) => o.connected).length, 1, 'the theme observer is re-attached');
            assert.strictEqual(app.doc.documentElement.dataset.theme, 'dark', 'the theme is re-read on restore');
            assert.strictEqual(app.pending('GET', '/api/state').length, 1, 'stale state is refreshed on restore');
            assert.strictEqual(app.pending('GET', '/api/imported').length, 1, 'stale history is refreshed on restore');
            app.pending('GET', '/api/state')[0].respond(app.state());
            app.pending('GET', '/api/imported')[0].respond(h.clone(h.fixture.imported));
            await h.flush();

            app.firePoll();
            await h.flush();
            assert.strictEqual(app.pending('GET', '/api/state').length, 1, 'the re-armed poll polls');

            app.win.dispatch('pageshow', { persisted: true }); // restore without a pagehide in between
            assert.strictEqual(app.pollIds().length, 1, 'never two poll intervals');
            assert.strictEqual(app.observers.filter((o) => o.connected).length, 1, 'never two theme observers');
        """,
        "first_pageshow_does_not_repeat_the_boot": r"""
            const app = await h.loadApp();
            app.win.dispatch('pageshow', { persisted: false });
            await h.flush();
            assert.strictEqual(app.pollIds().length, 1);
            assert.strictEqual(app.observers.filter((o) => o.connected).length, 1);
            assert.strictEqual(app.fetch.calls.length, 0, 'the initial pageshow must not repeat the boot requests');
        """,
        "search_keystrokes_share_one_tracked_debounce_timer": r"""
            const app = await h.loadApp();
            const st = app.api.appState;
            const search = app.el('hist-search');
            search.value = 'a';
            search.dispatch('input');
            search.value = 'ab';
            search.dispatch('input');
            const debounce = app.timers.ids((t) => t.kind === 'timeout' && t.delay === 180);
            assert.strictEqual(debounce.length, 1, 'keystrokes share one debounce timer');
            assert.strictEqual(st.searchDebounce, debounce[0], 'the timer is tracked so pagehide can cancel it');
            app.timers.fire(debounce[0]);
            await h.flush();
            assert.strictEqual(st.searchDebounce, null, 'the handle is cleared once the timer fired');
            const requests = app.fetch.by('GET', '/api/imported');
            assert.strictEqual(requests.length, 1);
            assert.ok(requests[0].url.includes('q=ab&'), requests[0].url);
        """,
        "page_works_without_mutation_observer": r"""
            const app = await h.loadApp({ mutationObserver: false });
            assert.strictEqual(app.api.appState.themeObserver, null);
            app.win.dispatch('pagehide', { persisted: true });
            app.win.dispatch('pageshow', { persisted: true });
            await h.flush();
            assert.strictEqual(app.pollIds().length, 1);
            assert.strictEqual(app.api.appState.themeObserver, null);
        """,
    }


class ModalInjectorStaleResponseTests(NodeScenarioTestCase):
    """ui/settings_modal_injector.js: a late or out-of-order bridge reply must never win."""

    SCENARIOS = {
        "status_polls_do_not_stack_on_a_pending_request": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            inj.firePoll();
            inj.firePoll();
            await h.flush();
            assert.strictEqual(inj.by('get_state').length, 1, 'a poll must not stack on a pending request');
            inj.reply(inj.pending('get_state')[0], inj.state());
            await h.flush();
            inj.firePoll();
            await h.flush();
            assert.strictEqual(inj.by('get_state').length, 2, 'polling resumes once the request settled');
            inj.reply(inj.pending('get_state')[0], inj.state());
            await h.flush();

            // A poll is skipped while an explicit refresh is in flight, and a bridge
            // timeout does not leave the guard stuck.
            inj.api.loadState(true);
            inj.firePoll();
            await h.flush();
            assert.strictEqual(inj.pending('get_state').length, 1, 'a poll must not stack on a refresh');
            inj.timers.fireAll((t) => t.kind === 'timeout' && t.delay === 20000);
            await h.flush();
            inj.firePoll();
            await h.flush();
            assert.strictEqual(inj.by('get_state').length, 4, 'polling resumes after a bridge timeout');
        """,
        "older_state_reply_cannot_overwrite_a_newer_one": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            inj.api.loadState(false);
            inj.api.loadState(false);
            await h.flush();
            const [older, newer] = inj.pending('get_state');
            inj.reply(newer, inj.state({ config: inj.config({ interval: 9 }) }));
            await h.flush();
            inj.reply(older, inj.state({ config: inj.config({ interval: 1 }) }));
            await h.flush();
            assert.strictEqual(st.serverConfig.interval, 9, 'the older reply must not overwrite the newer one');
            assert.strictEqual(st.draft.interval, 9);
        """,
        "state_snapshot_requested_before_a_save_cannot_revert_it": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            inj.firePoll();
            await h.flush();
            const poll = inj.pending('get_state')[0];

            const saved = inj.api.saveConfig();
            await h.flush();
            const save = inj.pending('save_config')[0];
            assert.strictEqual(save.payload.interval, 7);
            inj.reply(save, { ok: true, config: inj.config({ interval: 7 }) });
            assert.strictEqual(await saved, true);

            inj.reply(poll, inj.state()); // snapshot from before the save (interval 3)
            await h.flush();
            assert.strictEqual(st.serverConfig.interval, 7, 'a pre-save snapshot must not roll the saved config back');
            assert.strictEqual(st.draft.interval, 7, 'a pre-save snapshot must not roll the form back');

            inj.firePoll();
            await h.flush();
            assert.strictEqual(inj.pending('get_state').length, 1, 'the status poll must keep running after a discarded reply');
        """,
        "state_snapshot_requested_before_a_reset_cannot_revert_it": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            inj.firePoll();
            await h.flush();
            const poll = inj.pending('get_state')[0];

            const done = inj.api.resetConfig();
            await h.flush();
            assert.strictEqual(inj.confirms.length, 1);
            inj.reply(inj.pending('reset_config')[0], { ok: true, config: inj.config({ interval: 11 }) });
            await done;

            inj.reply(poll, inj.state()); // snapshot from before the reset (interval 3)
            await h.flush();
            assert.strictEqual(st.serverConfig.interval, 11, 'a pre-reset snapshot must not roll the config back');
            inj.firePoll();
            await h.flush();
            assert.strictEqual(inj.pending('get_state').length, 1, 'the status poll must keep running');
        """,
        "failed_poll_keeps_the_last_good_state_but_a_refresh_reports": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            inj.firePoll();
            await h.flush();
            inj.reply(inj.pending('get_state')[0], { error: 'boom' }, { ok: false, status: 500 });
            await h.flush();
            assert.strictEqual(st.configError, '', 'a failed background poll must not raise the error banner');
            assert.strictEqual(st.serverConfig.interval, 3);

            inj.api.loadState(true);
            await h.flush();
            inj.reply(inj.pending('get_state')[0], { error: 'boom' }, { ok: false, status: 500 });
            await h.flush();
            assert.strictEqual(st.configError, 'boom', 'an explicit refresh still reports the failure');
        """,
        "older_history_reply_is_dropped": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            const row = (id) => ({ cli_uuid: id, app_uuid: `app-${id}`, title: id, state: 'visible', steps: 1 });
            st.histQuery = 'a';
            inj.api.loadImported();
            st.histQuery = 'ab';
            inj.api.loadImported();
            await h.flush();
            const [first, second] = inj.pending('get_imported');
            assert.deepStrictEqual([first.payload.query, second.payload.query], ['a', 'ab']);
            inj.reply(second, { total: 5, filtered: 1, items: [row('new')] });
            await h.flush();
            inj.reply(first, { total: 5, filtered: 2, items: [row('old'), row('older')] });
            await h.flush();
            assert.deepStrictEqual(st.importedItems.map((i) => i.cli_uuid), ['new'], 'a late reply to an older query must be dropped');
            assert.strictEqual(st.importedFiltered, 1);
        """,
        "timestamp_polls_do_not_stack_and_older_maps_are_dropped": r"""
            const inj = h.loadInjector();
            const st = inj.api.state;
            assert.strictEqual(inj.pending('get_display_timestamps').length, 1, 'boot requests the map once');
            inj.fireTimestampSync();
            inj.fireTimestampSync();
            await h.flush();
            assert.strictEqual(inj.by('get_display_timestamps').length, 1, 'a poll must not stack on a pending request');
            inj.reply(inj.pending('get_display_timestamps')[0], { enabled: true, sort_to_bottom: false, map: { boot: 1 } });
            await h.flush();
            inj.fireTimestampSync();
            await h.flush();
            assert.strictEqual(inj.by('get_display_timestamps').length, 2, 'polling resumes once the request settled');
            inj.reply(inj.pending('get_display_timestamps')[0], { enabled: true, sort_to_bottom: false, map: { poll: 2 } });
            await h.flush();

            inj.api.refreshDisplayTimestamps();
            inj.api.refreshDisplayTimestamps();
            await h.flush();
            const [older, newer] = inj.pending('get_display_timestamps');
            inj.reply(newer, { enabled: true, sort_to_bottom: true, map: { newer: 3 } });
            await h.flush();
            inj.reply(older, { enabled: false, sort_to_bottom: false, map: { older: 4 } });
            await h.flush();
            assert.deepStrictEqual(h.clone(st.tsMap), { newer: 3 }, 'the older map must not overwrite the newer one');
            assert.strictEqual(st.tsEnabled, true);
            inj.fireTimestampSync();
            await h.flush();
            assert.strictEqual(inj.pending('get_display_timestamps').length, 1, 'the timestamp poll keeps running');
        """,
    }


class ModalInjectorEditingTests(NodeScenarioTestCase):
    """The 5 s poll rebuilds the pane; it must not take away the text being typed."""

    HELPERS = r"""
        const open = async () => {
          const inj = h.loadInjector();
          await inj.openTab({ pane: true });
          const input = h.findAll(inj.pane(), (n) => n.matches('input') && n.type !== 'checkbox')[0];
          assert.ok(input, 'a text field is shown');
          input.value = 'half typed';
          return { inj, input };
        };
        const answer = async (inj) => {
          const waiting = inj.pending('get_state');
          for (const call of waiting) inj.reply(call, inj.state());
          await h.flush();
          return waiting.length;
        };
    """

    SCENARIOS = {
        "poll_waits_while_a_field_is_edited_and_resumes_afterwards": r"""
            const { inj, input } = await open();
            inj.doc.activeElement = input;
            inj.firePoll();
            await h.flush();
            await answer(inj);
            assert.strictEqual(input.isConnected, true, 'the field is still there');
            assert.strictEqual(input.value, 'half typed');

            inj.doc.activeElement = inj.doc.body;
            inj.firePoll();
            await h.flush();
            assert.strictEqual(await answer(inj), 1, 'polling goes on after leaving the field');
            assert.strictEqual(input.isConnected, false, 'and the pane is refreshed');
        """,
        "answer_that_arrives_after_editing_began_is_dropped": r"""
            const { inj, input } = await open();
            inj.firePoll();
            await h.flush();
            inj.doc.activeElement = input;
            assert.strictEqual(await answer(inj), 1);
            assert.strictEqual(input.isConnected, true);
        """,
        "toast_and_replies_wait_until_the_field_is_left": r"""
            const { inj, input } = await open();
            const toasts = () => inj.pane().querySelectorAll('.cs-toast').map((n) => n.textContent);
            inj.doc.activeElement = input;
            inj.api.showToast('first');
            inj.api.showToast('second');
            assert.deepStrictEqual(toasts(), ['second'], 'the message is shown at once');
            inj.timers.fire(inj.timers.ids((t) => t.delay === 3200)[0]);
            assert.deepStrictEqual(toasts(), [], 'and goes away on time');
            inj.api.loadState(true);
            await h.flush();
            assert.strictEqual(await answer(inj), 1);
            assert.strictEqual(input.isConnected, true, 'the field is still there');
            assert.strictEqual(input.value, 'half typed');

            const check = () => inj.timers.fire(inj.timers.ids((t) => t.delay === 250)[0]);
            check();
            inj.doc.activeElement = inj.doc.body;
            check();
            assert.strictEqual(input.isConnected, true, 'a click in progress still finds its button');
            check();
            assert.strictEqual(input.isConnected, false, 'then the pane catches up');
            assert.strictEqual(inj.timers.count((t) => t.delay === 250), 0);
        """,
        "value_typed_during_a_reload_reaches_the_draft": r"""
            const inj = h.loadInjector();
            await inj.openTab({ pane: true });
            inj.api.state.tab = 'filters';
            inj.api.renderPane();
            const field = h.findAll(inj.pane(), (n) => n.type === 'number' && n.max === '10000').pop();
            inj.doc.activeElement = field;
            field.value = '1';
            inj.api.loadState(true);
            await h.flush();
            await answer(inj);
            field.value = '100';
            field.dispatch('change');
            assert.strictEqual(inj.api.state.draft.filters.max_imported_total, 100);
        """,
        "settings_page_keeps_a_half_typed_number": r"""
            const app = await h.loadApp();
            const ids = ['flt-max_imported_total', 'flt-min_steps', 'flt-max_age_days', 'cfg-interval',
              'cfg-sort_to_bottom_years', 'cfg-dedicated_project_id'];
            for (const id of ids) {
              const field = app.el(id);
              field.value = '77';
              app.doc.activeElement = field;
              app.firePoll();
              await h.flush();
              app.pending('GET', '/api/state')[0].respond(app.state());
              await h.flush();
              assert.strictEqual(field.value, '77', id);
              app.doc.activeElement = app.doc.body;
              app.firePoll();
              await h.flush();
              app.pending('GET', '/api/state')[0].respond(app.state());
              await h.flush();
              assert.notStrictEqual(field.value, '77', `${id} is refreshed after it was left`);
            }
        """,
    }


class ModalInjectorSerializationTests(NodeScenarioTestCase):
    """ui/settings_modal_injector.js: save, reset and batch actions exclude each other."""

    SCENARIOS = {
        "double_save_sends_one_request": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            const first = inj.api.saveConfig();
            const second = inj.api.saveConfig();
            await h.flush();
            assert.strictEqual(inj.by('save_config').length, 1, 'a second save must not be sent while one is in flight');
            assert.strictEqual(await second, false);
            inj.reply(inj.pending('save_config')[0], { ok: true, config: inj.config({ interval: 7 }) });
            assert.strictEqual(await first, true);
            assert.strictEqual(st.saving, false);

            st.draft.interval = 8;
            const third = inj.api.saveConfig();
            await h.flush();
            assert.strictEqual(inj.by('save_config').length, 2, 'the next save goes out again');
            inj.reply(inj.pending('save_config')[0], { ok: false, error: 'read-only' }, { ok: false, status: 500 });
            assert.strictEqual(await third, false);
            assert.strictEqual(st.saving, false, 'a failed save releases the lock');
        """,
        "action_waits_longer_than_a_direct_sync_may_take": r"""
            const inj = h.loadInjector();
            await inj.openTab({ pane: true });
            const before = new Set(inj.timers.live.keys());
            inj.api.runAction('sync_now', { force: true });
            await h.flush();
            const limits = [...inj.timers.live].filter(([id, t]) => !before.has(id) && t.kind === 'timeout');
            const longest = Math.max(...limits.map(([, t]) => t.delay));
            assert.ok(longest > 180000 + 2500, `gives up after ${longest} ms`);
        """,
        "save_and_reset_are_refused_while_an_action_runs": r"""
            const inj = h.loadInjector();
            await inj.openTab({ pane: true });
            const st = inj.api.state;
            st.draft.interval = 7;
            const running = inj.api.runAction('sync_now', { force: true });
            await h.flush();
            assert.strictEqual(inj.pending('dispatch_action').length, 1);
            assert.strictEqual(st.busyAction, true);

            const [save] = inj.buttons(inj.api.t('saveApply'));
            assert.ok(save, 'the save bar is rendered for a dirty draft');
            assert.strictEqual(save.disabled, true, 'the Save button is disabled while an action runs');
            save.dispatch('click'); // a click that slips through must still be refused
            inj.api.saveConfig();
            inj.api.resetConfig();
            await h.flush();
            assert.strictEqual(inj.by('save_config').length, 0, 'no save while an action runs');
            assert.strictEqual(inj.by('reset_config').length, 0, 'no reset while an action runs');
            assert.strictEqual(inj.confirms.length, 0, 'reset must not even ask while an action runs');

            inj.reply(inj.pending('dispatch_action')[0], { ok: true, result: { message: 'synced' } });
            await h.flush();
            inj.reply(inj.pending('get_state')[0], inj.state());
            await h.flush();
            inj.reply(inj.pending('get_imported')[0], h.clone(h.fixture.imported));
            await running;
            assert.strictEqual(st.busyAction, false);
            assert.strictEqual(st.draft.interval, 7, 'the unsaved edit survives the action');
            assert.strictEqual(inj.buttons(inj.api.t('saveApply'))[0].disabled, false, 'Save is enabled again afterwards');
        """,
        "actions_are_refused_while_a_save_is_in_flight": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            const saving = inj.api.saveConfig();
            await h.flush();
            inj.api.runAction('apply_existing');
            inj.api.runTwoStepPrune(false);
            await h.flush();
            assert.strictEqual(inj.by('save_config').length, 1, 'an action must not start a second save');
            assert.strictEqual(inj.by('dispatch_action').length, 0, 'no action while a save is in flight');
            inj.reply(inj.pending('save_config')[0], { ok: true, config: inj.config({ interval: 7 }) });
            assert.strictEqual(await saving, true);
            await h.flush();
            assert.strictEqual(inj.by('dispatch_action').length, 0, 'the refused action is not replayed later');
            assert.strictEqual(st.busyAction, false);
        """,
        "two_step_prune_holds_the_lock_from_save_to_execute": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            const prune = inj.api.runTwoStepPrune(false);
            await h.flush();

            // 1. The dirty form is saved first, already under the action lock.
            assert.strictEqual(st.busyAction, true, 'the lock is taken before the implicit save');
            assert.strictEqual(inj.pending('save_config').length, 1);
            inj.api.runTwoStepPrune(false);
            inj.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(inj.by('save_config').length, 1, 'a second click must not start a second save');
            assert.strictEqual(inj.by('dispatch_action').length, 0);
            inj.reply(inj.pending('save_config')[0], { ok: true, config: inj.config({ interval: 7 }) });
            await h.flush();

            // 2. Preview.
            const preview = inj.pending('dispatch_action')[0];
            assert.deepStrictEqual(preview.payload, { action: 'preview_prune', params: {} });
            assert.strictEqual(st.busyAction, true);
            inj.reply(preview, {
              ok: true,
              result: { stats: { would_prune: 2, would_keep: 5, protected: 1, total_alive: 7, reasons: { min_steps: 2 } } },
            });
            await h.flush();

            // 3. Confirmation, then the real prune, still under the same lock.
            assert.strictEqual(inj.confirms.length, 1);
            assert.ok(inj.confirms[0].includes('min_steps: 2'), inj.confirms[0]);
            assert.strictEqual(st.busyAction, true, 'the lock is not dropped between preview and execution');
            const exec = inj.pending('dispatch_action')[0];
            assert.strictEqual(exec.payload.action, 'prune_filtered');
            inj.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(inj.by('dispatch_action').length, 2, 'nothing else may start during the prune');
            inj.reply(exec, { ok: true, result: { message: 'pruned 2' } });
            await h.flush();
            assert.ok(st.toastMsg.includes('pruned 2'), st.toastMsg);

            // 4. The follow-up refresh.
            inj.reply(inj.pending('get_state')[0], inj.state({ config: inj.config({ interval: 7 }) }));
            await h.flush();
            inj.reply(inj.pending('get_imported')[0], h.clone(h.fixture.imported));
            await prune;
            assert.strictEqual(st.busyAction, false, 'the lock is released at the end');
        """,
        "prune_that_stops_early_releases_the_lock": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            const stats = (n) => ({ would_prune: n, would_keep: 3 - n, protected: 0, total_alive: 3 });

            // Nothing to prune.
            let run = inj.api.runTwoStepPrune(true);
            await h.flush();
            const preview = inj.pending('dispatch_action')[0];
            assert.deepStrictEqual(preview.payload, { action: 'preview_prune', params: { remove_all: true } });
            inj.reply(preview, { ok: true, result: { stats: stats(0) } });
            await run;
            assert.strictEqual(inj.confirms.length, 0);
            assert.strictEqual(st.busyAction, false);

            // Declined at the confirmation.
            inj.win.confirmAnswer = false;
            run = inj.api.runTwoStepPrune(true);
            await h.flush();
            inj.reply(inj.pending('dispatch_action')[0], { ok: true, result: { stats: stats(3) } });
            await run;
            assert.strictEqual(inj.confirms.length, 1);
            assert.strictEqual(inj.by('dispatch_action').length, 2, 'declining must not execute anything');
            assert.strictEqual(st.busyAction, false);

            // Preview refused.
            run = inj.api.runTwoStepPrune(true);
            await h.flush();
            inj.reply(inj.pending('dispatch_action')[0], { ok: false, error: 'nope' }, { ok: false, status: 500 });
            await run;
            assert.ok(st.toastMsg.includes('nope'), st.toastMsg);
            assert.strictEqual(st.busyAction, false);
            assert.strictEqual(inj.by('get_state').length, 0, 'nothing ran, so nothing is reloaded');
        """,
        "apply_existing_saves_under_the_lock_and_stops_when_the_save_fails": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            const run = inj.api.runAction('apply_existing');
            await h.flush();
            assert.strictEqual(st.busyAction, true, 'the lock is taken before the implicit save');
            inj.reply(inj.pending('save_config')[0], { ok: false, error: 'read-only' }, { ok: false, status: 500 });
            await h.flush();
            assert.strictEqual(inj.by('dispatch_action').length, 0, 'a failed save must not be followed by the action');
            assert.strictEqual(st.busyAction, false);
            inj.reply(inj.pending('get_state')[0], inj.state());
            await h.flush();
            inj.reply(inj.pending('get_imported')[0], h.clone(h.fixture.imported));
            await run;
            assert.strictEqual(st.draft.interval, 7, 'the unsaved edit is kept');
        """,
        "reset_is_serialized_with_saves_and_actions": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            const saving = inj.api.saveConfig();
            await h.flush();
            inj.api.resetConfig();
            await h.flush();
            assert.strictEqual(inj.confirms.length, 0, 'reset must not ask while a save is in flight');
            assert.strictEqual(inj.by('reset_config').length, 0);
            inj.reply(inj.pending('save_config')[0], { ok: true, config: inj.config({ interval: 7 }) });
            await saving;

            const resetting = inj.api.resetConfig();
            await h.flush();
            inj.api.resetConfig();
            st.draft.interval = 8;
            inj.api.saveConfig();
            inj.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(inj.by('reset_config').length, 1, 'one reset at a time');
            assert.strictEqual(inj.by('save_config').length, 1, 'no save during a reset');
            assert.strictEqual(inj.by('dispatch_action').length, 0, 'no action during a reset');
            inj.reply(inj.pending('reset_config')[0], { ok: true, config: inj.config() });
            await resetting;
            assert.strictEqual(st.saving, false);
            assert.strictEqual(st.draft.interval, 3);
        """,
        "save_button_is_usable_again_after_a_failed_save": r"""
            const inj = h.loadInjector();
            await inj.openTab({ pane: true });
            const st = inj.api.state;
            st.draft.interval = 7;
            inj.api.renderPane();
            const [save] = inj.buttons(inj.api.t('saveApply'));
            assert.strictEqual(save.disabled, false);
            save.dispatch('click');
            await h.flush();
            assert.strictEqual(inj.pending('save_config').length, 1, 'the Save button saves');
            inj.reply(inj.pending('save_config')[0], { ok: false, error: 'read-only' }, { ok: false, status: 500 });
            await h.flush();
            assert.ok(st.toastMsg.includes('read-only'), st.toastMsg);
            const [again] = inj.buttons(inj.api.t('saveApply'));
            assert.ok(again, 'the draft is still dirty, so the save bar is still there');
            assert.strictEqual(again.disabled, false, 'the Save button must not stay disabled after a failed save');
        """,
        "action_in_flight_at_disposal_schedules_nothing_afterwards": r"""
            const inj = h.loadInjector();
            await inj.openTab();
            const st = inj.api.state;
            st.draft.interval = 7;
            inj.api.runAction('sync_now');
            await h.flush();
            assert.strictEqual(inj.pending('dispatch_action').length, 1);
            const callsBefore = inj.calls.length;

            inj.win.__cliSyncModalCleanup();
            await h.flush();
            assert.strictEqual(inj.calls.length, callsBefore, 'no bridge call may follow the cleanup');
            assert.strictEqual(inj.timers.count(), 0, 'no timer may be created by replies that arrive after the cleanup');
            assert.strictEqual(st.busyAction, false);
        """,
    }


class ModalInjectorBridgeTests(NodeScenarioTestCase):
    """ui/settings_modal_injector.js: the CDP binding RPC stays bounded and stops at disposal."""

    SCENARIOS = {
        "pending_bridge_requests_are_bounded": r"""
            const inj = h.loadInjector();
            const st = inj.api.state;
            assert.strictEqual(st.pendingReqs.size, 1, 'the boot timestamp request is waiting');
            const replies = [];
            for (let i = 0; i < 80; i += 1) inj.api.bridgeCall('get_state', {}).then((r) => replies.push(r));
            await h.flush();
            assert.strictEqual(st.pendingReqs.size, 64, 'at most 64 requests may wait for a reply');
            assert.strictEqual(inj.by('get_state').length, 63, 'requests over the cap never reach the binding');
            assert.strictEqual(replies.length, 17, 'requests over the cap are answered at once');
            assert.ok(replies.every((r) => r.ok === false && r.status === 429), JSON.stringify(replies[0]));
            assert.strictEqual(
              inj.timers.count((t) => t.kind === 'timeout' && t.delay === 20000),
              63,
              'a refused request arms no timeout'
            );

            // A reply frees a slot, and so does a timeout.
            inj.reply(inj.pending('get_state')[0], inj.state());
            await h.flush();
            assert.strictEqual(st.pendingReqs.size, 63);
            inj.api.bridgeCall('get_state', {});
            assert.strictEqual(st.pendingReqs.size, 64);
            inj.timers.fire(inj.timers.ids((t) => t.kind === 'timeout' && t.delay === 20000)[0]);
            await h.flush();
            assert.strictEqual(st.pendingReqs.size, 63);
            assert.strictEqual(replies.filter((r) => r.status === 504).length, 1, 'a timeout answers its request');
        """,
        "bridge_calls_after_disposal_never_reach_the_binding": r"""
            const inj = h.loadInjector();
            const st = inj.api.state;
            inj.win.__cliSyncModalCleanup();
            await h.flush();
            const before = inj.calls.length;
            let reply = null;
            inj.api.bridgeCall('get_state', {}).then((r) => { reply = r; });
            await h.flush();
            assert.ok(reply, 'a call on a disposed instance must be answered at once');
            assert.deepStrictEqual({ ok: reply.ok, status: reply.status }, { ok: false, status: 499 });
            assert.strictEqual(inj.calls.length, before, 'a disposed instance must not talk to the bridge');
            assert.strictEqual(st.pendingReqs.size, 0);
            assert.strictEqual(inj.timers.count(), 0, 'and must not arm a timeout');
        """,
        "missing_or_failing_binding_is_reported_without_leaking": r"""
            const none = h.loadInjector({ binding: false });
            let reply = await none.api.bridgeCall('get_state', {});
            assert.deepStrictEqual({ ok: reply.ok, status: reply.status }, { ok: false, status: 503 });
            assert.strictEqual(none.api.state.pendingReqs.size, 0);

            const broken = h.loadInjector({ bindingThrows: true });
            reply = await broken.api.bridgeCall('get_state', {});
            assert.deepStrictEqual({ ok: reply.ok, status: reply.status }, { ok: false, status: 500 });
            assert.ok(String(reply.data.error).includes('binding is gone'), JSON.stringify(reply.data));
            assert.strictEqual(broken.api.state.pendingReqs.size, 0, 'a failed call frees its slot');
            assert.strictEqual(broken.timers.count((t) => t.kind === 'timeout'), 0, 'and its timeout');
        """,
    }


class ModalInjectorLifecycleTests(NodeScenarioTestCase):
    """ui/settings_modal_injector.js: observers, timers and listeners are bounded and released."""

    SCENARIOS = {
        "mutation_burst_causes_one_dom_scan": r"""
            const inj = h.loadInjector();
            const root = inj.observers.find((o) => o.connected);
            const before = inj.doc.lookups.count;
            for (let i = 0; i < 500; i += 1) root.trigger();
            assert.strictEqual(inj.doc.lookups.count, before, 'a mutation must not query the document synchronously');
            assert.strictEqual(inj.timers.count((t) => t.delay === 120), 1, 'a burst shares one timer');
            inj.timers.fireAll((t) => t.delay === 120);
            const scan = inj.doc.lookups.count - before;
            assert.ok(scan > 0 && scan < 5, `one scan per burst, got ${scan} lookups`);
            root.trigger();
            assert.strictEqual(inj.timers.count((t) => t.delay === 120), 1, 'the next mutation is noticed again');
        """,
        "dialog_is_mounted_from_a_mutation": r"""
            const inj = h.loadInjector();
            const ui = inj.openSettings();
            inj.settle();
            assert.ok(ui.sidebar.querySelector('#cli-sync-settings-nav-btn'), 'nav entry mounted');
            assert.strictEqual(inj.pane().parentElement, ui.rightPane);
        """,
        "settings_shortcuts_reuse_the_scan_timers": r"""
            const inj = h.loadInjector();
            const target = { closest: (sel) => (sel === '[data-testid="settings-button"]' ? {} : null) };
            for (let i = 0; i < 5; i += 1) {
              inj.doc.dispatch('click', { target });
              inj.win.dispatch('keydown', { ctrlKey: true, key: ',' });
            }
            assert.ok(inj.timers.count((t) => t.kind === 'timeout' && t.delay <= 250) <= 2, 'one scan and one follow-up scan');
        """,
        "cleanup_releases_everything": r"""
            const inj = h.loadInjector();
            const list = inj.doc.body.appendChild(inj.doc.createElement('div'));
            list.setAttribute('data-testid', 'conversation-list-sidebar');
            const ui = inj.openSettings();
            inj.settle();
            await inj.openTab();
            const st = inj.api.state;
            inj.api.showToast('x');
            inj.doc.dispatch('click', { target: { closest: () => ({}) } });
            for (const o of inj.observers.filter((x) => x.connected)) o.trigger();
            assert.ok(st.toastTimer && st.pollTimer && st.scanTimer, 'precondition: timers are armed');
            assert.strictEqual(inj.observers.filter((o) => o.connected).length, 2, 'precondition: both observers');

            inj.win.__cliSyncModalCleanup();
            await h.flush();
            assert.strictEqual(inj.timers.count(), 0, 'no timer survives');
            assert.strictEqual(inj.observers.filter((o) => o.connected).length, 0, 'no observer survives');
            assert.strictEqual(inj.doc.listenerCount('click') + inj.win.listenerCount('keydown'), 0);
            assert.strictEqual(ui.sidebar.listenerCount('click'), 0);
            assert.strictEqual(inj.doc.querySelectorAll('[id^="cli-sync"]').length, 0, 'no injected node survives');
            assert.strictEqual(ui.dialog.hasAttribute('data-cli-sync-settings-open'), false);
            assert.strictEqual(ui.rightPane.hasAttribute('data-cli-sync-right-pane'), false);
            assert.strictEqual(st.activeDlg, null, 'the disposed instance does not retain the dialog');
            assert.strictEqual(st.activeSidebar, null);
            assert.strictEqual(st.boundSidebarNav, null);
        """,
        "closing_the_dialog_releases_it_every_time": r"""
            const inj = h.loadInjector();
            for (let i = 0; i < 10; i += 1) {
              const ui = inj.openSettings();
              inj.settle();
              ui.sidebar.querySelector('#cli-sync-settings-nav-btn').dispatch('click');
              if (i % 2) {
                ui.removeNav(); // closed in the middle of a search
                inj.settle();
              }
              ui.dialog.remove();
              inj.settle();
              assert.strictEqual(ui.sidebar.listenerCount('click') + ui.sidebar.listenerCount('keydown'), 0);
              assert.strictEqual(inj.api.state.activeDlg, null);
              assert.strictEqual(inj.api.state.pollTimer, null, 'the status poll stops with the dialog');
            }
            assert.strictEqual(inj.timers.count((t) => t.kind === 'interval'), 2, 'only the sidebar intervals remain');
        """,
        "injecting_again_replaces_the_previous_instance": r"""
            const inj = h.loadInjector();
            const ui = inj.openSettings();
            inj.settle();
            for (let i = 0; i < 3; i += 1) inj.reinject();
            inj.settle();
            assert.strictEqual(inj.timers.count((t) => t.kind === 'interval'), 2, 'one pair of sidebar intervals');
            assert.strictEqual(inj.observers.filter((o) => o.connected).length, 1);
            assert.strictEqual(inj.doc.listenerCount('click'), 1);
            assert.strictEqual(inj.win.listenerCount('keydown'), 1);
            assert.strictEqual(ui.sidebar.listenerCount('click'), 1);
            assert.strictEqual(ui.sidebar.querySelectorAll('#cli-sync-settings-nav-wrap').length, 1);
        """,
    }


class ModalInjectorSettingsNavTests(NodeScenarioTestCase):
    """ui/settings_modal_injector.js inside the settings sidebar of App 2.43."""

    # The ids (or native names) of the first section's entries,
    # and stand-ins for the sibling plugins, which append to the group they find once.
    HELPERS = r"""
        const order = (ui) => ui.groups[0].children.map((n) => n.id || n.querySelector('button').getAttribute('data-testid').slice(18));
        const plugin = (inj, id, divider) => (ui) => {
          for (const x of divider ? [divider, id] : [id]) {
            const n = inj.doc.getElementById(x) || inj.doc.createElement('div');
            n.id = x;
            if (n.parentElement !== ui.groups[0]) ui.groups[0].appendChild(n);
          }
        };
        const DIV = 'cli-sync-settings-nav-divider';
        const NAV = 'cli-sync-settings-nav-wrap';
    """

    SCENARIOS = {
        "entry_is_added_to_the_first_section_with_or_without_h1": r"""
            for (const opts of [{}, { h1: null }, { h1: null, search: false }, { feedback: false }]) {
              const inj = h.loadInjector();
              const ui = inj.openSettings(opts);
              inj.settle();
              assert.deepStrictEqual(order(ui), ['Agent', 'Models', DIV, NAV], JSON.stringify(opts));
              assert.strictEqual(ui.sidebar.querySelectorAll(`#${NAV}`).length, 1);
              assert.strictEqual(inj.pane().parentElement, ui.rightPane);
            }
        """,
        "repeated_scans_do_not_touch_the_dom": r"""
            const inj = h.loadInjector();
            const ui = inj.openSettings();
            inj.settle();
            const first = [...ui.groups[0].children];
            let writes = 0;
            for (const n of [ui.groups[0], ui.rightPane]) {
              const real = n.insertBefore;
              n.insertBefore = (...a) => { writes += 1; return real(...a); };
            }
            for (let i = 0; i < 5; i += 1) inj.api.tryMountInSettingsModal();
            assert.strictEqual(writes, 0, 'a scan of a mounted dialog must not insert anything (it would trigger itself)');
            assert.deepStrictEqual(ui.groups[0].children, first);
        """,
        "searching_removes_the_entry_and_clearing_brings_it_back": r"""
            const inj = h.loadInjector();
            const ui = inj.openSettings();
            inj.settle();
            for (let i = 0; i < 3; i += 1) {
              ui.removeNav();
              inj.settle();
              assert.strictEqual(
                ui.sidebar.querySelectorAll('[id^="cli-sync"]').length,
                0,
                'while searching there is no section, so nothing may be injected (not into Provide Feedback either)'
              );
              ui.renderNav();
              inj.settle();
              assert.deepStrictEqual(order(ui), ['Agent', 'Models', DIV, NAV]);
            }
            assert.strictEqual(ui.sidebar.listenerCount('click'), 1, 'remounting must not stack listeners');
            const btn = ui.sidebar.querySelector('#cli-sync-settings-nav-btn');
            btn.dispatch('click');
            assert.strictEqual(inj.api.state.tabOpen, true, 'the new entry works');
        """,
        "open_tab_survives_a_search": r"""
            const inj = h.loadInjector();
            const ui = inj.openSettings();
            inj.settle();
            ui.sidebar.querySelector('#cli-sync-settings-nav-btn').dispatch('click');
            ui.removeNav();
            inj.settle();
            ui.renderNav();
            inj.settle();
            assert.strictEqual(inj.api.state.tabOpen, true);
            assert.strictEqual(ui.dialog.getAttribute('data-cli-sync-settings-open'), '1');
            assert.strictEqual(inj.pane().parentElement, ui.rightPane);
        """,
        "choosing_a_search_result_uncovers_the_native_page": r"""
            const setup = () => {
              const inj = h.loadInjector();
              const ui = inj.openSettings();
              inj.settle();
              ui.sidebar.querySelector('#cli-sync-settings-nav-btn').dispatch('click');
              assert.strictEqual(inj.api.state.tabOpen, true);
              return { inj, ui, open: () => inj.api.state.tabOpen };
            };
            const press = (t, key, extra) => t.ui.sidebar.dispatch('keydown', Object.assign({ target: t.ui.input, key }, extra));

            const mouse = setup();
            const [result] = mouse.ui.search(['Models']);
            mouse.ui.sidebar.dispatch('click', { target: result }); // results are <li role="option">, not buttons
            assert.strictEqual(mouse.open(), false, 'clicking a result must not leave our tab on top of it');
            assert.strictEqual(mouse.ui.dialog.hasAttribute('data-cli-sync-settings-open'), false);

            const keys = setup();
            press(keys, 'Enter');
            keys.ui.search([]);
            press(keys, 'Enter');
            assert.strictEqual(keys.open(), true, 'Enter without a result navigates nowhere');
            keys.ui.search(['Models']);
            press(keys, 'ArrowDown');
            press(keys, 'Enter', { isComposing: true });
            keys.ui.sidebar.dispatch('click', { target: keys.ui.input });
            assert.strictEqual(keys.open(), true, 'typing in the search box keeps our tab open');
            press(keys, 'Enter');
            assert.strictEqual(keys.open(), false, 'Enter opens the highlighted result');

            keys.inj.win.__cliSyncModalCleanup();
            assert.strictEqual(keys.ui.sidebar.listenerCount('click') + keys.ui.sidebar.listenerCount('keydown'), 0);
        """,
        "order_does_not_depend_on_which_plugin_mounts_first": r"""
            const seen = new Set();
            for (const oursFirst of [true, false]) {
              const inj = h.loadInjector();
              const other = plugin(inj, 'gp-settings-nav-wrap');
              const ui = inj.openSettings();
              const mount = () => {
                if (!oursFirst) other(ui);
                inj.settle();
                other(ui);
                inj.settle();
                seen.add(order(ui).join(' '));
              };
              mount();
              ui.removeNav();
              inj.settle();
              ui.renderNav();
              mount();
            }
            assert.deepStrictEqual([...seen], [`Agent Models ${DIV} ${NAV} gp-settings-nav-wrap`]);
        """,
        "shared_divider_is_used_whichever_plugin_mounts_first": r"""
            const seen = new Set();
            for (const oursFirst of [true, false]) {
              const inj = h.loadInjector();
              const other = plugin(inj, 'ag-theme-nav-wrap', 'ag-settings-nav-divider');
              const ui = inj.openSettings();
              if (!oursFirst) other(ui);
              inj.settle();
              other(ui);
              inj.settle();
              seen.add(order(ui).join(' '));
            }
            assert.deepStrictEqual([...seen], [`Agent Models ag-settings-nav-divider ${NAV} ag-theme-nav-wrap`]);
        """,
        "divider_returns_above_the_entry_when_the_shared_one_goes_away": r"""
            const inj = h.loadInjector();
            const other = plugin(inj, 'ag-theme-nav-wrap', 'ag-settings-nav-divider');
            const ui = inj.openSettings();
            other(ui);
            inj.settle();
            for (const id of ['ag-settings-nav-divider', 'ag-theme-nav-wrap']) inj.doc.getElementById(id).remove();
            inj.api.tryMountInSettingsModal();
            assert.deepStrictEqual(order(ui), ['Agent', 'Models', DIV, NAV]);
        """,
    }


class ModalInjectorSidebarRowTests(NodeScenarioTestCase):
    """ui/settings_modal_injector.js: restored relative times in the conversation list."""

    SCENARIOS = {
        "rows_without_a_time_are_left_alone": r"""
            const inj = h.loadInjector();
            const make = (tag, cls, parent, text) => {
              const n = parent.appendChild(inj.doc.createElement(tag));
              n.className = cls;
              if (text) n.textContent = text;
              return n;
            };
            const list = make('div', '', inj.doc.body);
            list.setAttribute('data-testid', 'conversation-list-sidebar');
            const row = (cid) => {
              const r = make('div', '', list);
              r.setAttribute('data-testid', 'conversation-row-sidebar');
              r.setAttribute('data-cascade-id', cid);
              make('div', 'truncate', r, `title ${cid}`);
              return r;
            };
            // App 2.43 renders no time element at all when it has no timestamp.
            const bare = row('no-time');
            const timed = make('span', 'min-w-4 text-right tabular-nums', row('timed'), '10y');
            const counted = make('span', 'tabular-nums', row('count-only'), '3 / 7');
            const nested = make('span', 'text-right tabular-nums', row('nested'));
            make('b', '', nested, '10y');
            const native = make('span', 'text-right tabular-nums', row('native'), '5m');

            const ago = Math.floor(Date.now() / 1000) - 2 * 3600 - 60;
            const map = { 'no-time': ago, timed: ago, 'count-only': ago, nested: ago, 'not-in-the-list': ago };
            inj.reply(inj.pending('get_display_timestamps')[0], { enabled: true, sort_to_bottom: true, map });
            await h.flush();
            inj.settle();
            assert.strictEqual(timed.textContent, '2h', 'rows after the bare one are still processed');
            assert.strictEqual(bare.children.length, 1, 'no time element is invented');
            assert.strictEqual(bare.textContent, 'title no-time');
            assert.strictEqual(counted.textContent, '3 / 7', 'another number is not mistaken for a time');
            assert.strictEqual(nested.children.length, 1, 'an element with children is not flattened');
            assert.strictEqual(native.textContent, '5m');

            // The time element may appear later, and disappear again.
            const late = make('span', 'text-right tabular-nums', bare, '10y');
            inj.settle();
            assert.strictEqual(late.textContent, '2h');
            timed.remove();
            inj.settle();
            inj.win.__cliSyncModalCleanup();
            assert.strictEqual(late.textContent, '10y', 'cleanup restores what the App had rendered');
        """,
    }


class SyncNoticeTests(NodeScenarioTestCase):
    """Import-limit and sync-error notices in the settings page and the injected tab."""

    HELPERS = r"""
        const hostile = '<img src=x onerror=alert(1)>';
        const absent = [
          {},
          { last_sync_stats: null, sync_error: null },
          { last_sync_stats: { created: 1 } },
          { last_sync_stats: { skipped_cap: 0, evicted: 0 }, sync_error: '' },
          { last_sync_stats: { skipped_cap: '4', evicted: -1 }, sync_error: { a: 1 } },
          { last_sync_stats: { skipped_cap: NaN, evicted: 1.5 }, sync_error: '   ' },
          { last_sync_stats: 'x', sync_error: 7 },
        ];
        const status = (raw) => ({ running: true, raw });
    """

    SCENARIOS = {
        "settings_page_shows_and_clears_the_notices": r"""
            const app = await h.loadApp();
            const load = async (raw) => {
              const done = app.api.loadState({ preserveDraft: true });
              await h.flush();
              app.pending('GET', '/api/state')[0].respond(app.state({ status: raw === null ? null : status(raw) }));
              await done;
            };
            const view = (id) => (app.el(id).classList.contains('hidden') ? null : app.el(id).textContent);
            await load({ last_sync_stats: { skipped_cap: 4, evicted: 0 }, sync_error: hostile });
            assert.strictEqual(view('limit-notice'), 'Import limit reached: 4 new conversation(s) waiting.');
            assert.ok(view('sync-error-alert').includes(hostile));
            assert.strictEqual(app.el('sync-error-alert').children.length, 0, 'plain text, never markup');

            app.el('btn-lang').dispatch('click');
            assert.strictEqual(view('limit-notice'), '已達導入上限：還有 4 筆新對話等待導入。');

            await load({ last_sync_stats: { skipped_cap: 1, evicted: 2 } });
            assert.strictEqual(view('limit-notice'), '已達導入上限：還有 1 筆新對話等待導入。 已移除 2 筆較舊的導入對話以符合上限。');
            assert.strictEqual(view('sync-error-alert'), null);
            for (const raw of [...absent, null]) {
              await load({ last_sync_stats: { skipped_cap: 4 }, sync_error: 'x' });
              await load(raw);
              assert.deepStrictEqual([view('limit-notice'), view('sync-error-alert')], [null, null], JSON.stringify(raw));
            }
        """,
        "unchanged_error_is_not_announced_again_by_every_poll": r"""
            const app = await h.loadApp();
            const box = app.el('sync-error-alert');
            const poll = async () => {
              app.firePoll();
              await h.flush();
              app.pending('GET', '/api/state')[0].respond(app.state({ status: status({ sync_error: 'disk full' }) }));
              await h.flush();
            };
            await poll();
            const text = Object.getOwnPropertyDescriptor(box, 'textContent');
            let writes = 0;
            Object.defineProperty(box, 'textContent', { get: text.get, set: (v) => { writes += 1; text.set(v); } });
            await poll();
            await poll();
            assert.strictEqual(writes, 0, 'role=alert must not be rewritten with the same text every 5 s');
        """,
        "injected_tab_shows_and_clears_the_notices": r"""
            const inj = h.loadInjector();
            await inj.openTab({ pane: true });
            const st = inj.api.state;
            const show = (raw) => {
              st.status = raw === null ? null : status(raw);
              inj.api.renderPane();
              return inj.pane().querySelectorAll('.cs-alert').map((n) => n.textContent);
            };
            const [error, limit] = show({ last_sync_stats: { skipped_cap: 4, evicted: 2 }, sync_error: hostile });
            assert.ok(error.includes(hostile));
            assert.strictEqual(inj.pane().querySelectorAll('img').length, 0);
            assert.strictEqual(
              limit,
              'Import limit reached: 4 new conversation(s) waiting. 2 older imported conversation(s) removed to stay within the limit.'
            );
            st.lang = 'zh';
            assert.deepStrictEqual(show({ last_sync_stats: { skipped_cap: 4 } }), ['已達導入上限：還有 4 筆新對話等待導入。']);
            for (const raw of [...absent, null]) assert.deepStrictEqual(show(raw), [], JSON.stringify(raw));
        """,
    }


if __name__ == "__main__":
    unittest.main()
