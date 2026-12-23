#!/usr/bin/env python3
"""Behavioural and static hardening tests for the shipped frontend (ui/*.js).

The JavaScript is exercised for real: every scenario loads the shipped source into a
fresh Node ``vm`` context backed by a tiny hand-written DOM stub (zero npm packages),
with manual timers and a deferred ``fetch`` / CDP binding so races are deterministic
instead of timing dependent. Tests that need Node are skipped when ``node`` is not on
PATH; the pure-Python static audits always run.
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
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import settings_ui  # noqa: E402

NODE_BIN = shutil.which("node")
NODE_TIMEOUT_SEC = 120

UI_SCRIPTS = ("app.js", "settings_modal_injector.js", "preload_fallback.js")
UI_ASSETS = UI_SCRIPTS + ("index.html", "styles.css")

# --------------------------------------------------------------------------------------
# Node harness: DOM stub + manual timers + deferred fetch / CDP binding.
# A scenario is the body of `async (h) => { ... }` and fails by throwing.
# --------------------------------------------------------------------------------------
HARNESS_JS = r"""
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const UI_DIR = process.argv[2];
const FIXTURE = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

process.on('unhandledRejection', (err) => {
  console.error('unhandledRejection:', err && err.stack ? err.stack : err);
  process.exit(1);
});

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

function makeClassList() {
  const set = new Set();
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    contains: (n) => set.has(n),
    toggle(n, force) {
      const on = force === undefined ? !set.has(n) : Boolean(force);
      if (on) set.add(n);
      else set.delete(n);
      return on;
    },
  };
}

function makeElement(tag, id) {
  const attrs = new Map();
  const el = makeEventTarget({
    tagName: String(tag || 'div').toUpperCase(),
    id: id || '',
    children: [],
    options: [],
    parentElement: null,
    isConnected: true,
    textContent: '',
    value: '',
    checked: false,
    disabled: false,
    className: '',
    scrollTop: 0,
    childElementCount: 0,
    style: makeStyle(),
    dataset: {},
    classList: makeClassList(),
    appendChild(child) {
      el.children.push(child);
      if (child && typeof child === 'object') child.parentElement = el;
      return child;
    },
    remove() {
      el.isConnected = false;
    },
    setAttribute(k, v) {
      attrs.set(String(k), String(v));
    },
    getAttribute(k) {
      return attrs.has(String(k)) ? attrs.get(String(k)) : null;
    },
    removeAttribute(k) {
      attrs.delete(String(k));
    },
    hasAttribute(k) {
      return attrs.has(String(k));
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    closest() {
      return null;
    },
    focus() {},
    select() {},
  });
  return el;
}

// autoCreate: getElementById() invents an element per id (settings page, whose
// markup lives in index.html). Without it lookups miss, like a host page that
// has no settings dialog open (modal injector).
function makeDocument({ autoCreate }) {
  const byId = new Map();
  const doc = makeEventTarget({
    documentElement: makeElement('html'),
    body: makeElement('body'),
    activeElement: null,
    visibilityState: 'visible',
    byId,
    getElementById(id) {
      if (byId.has(id)) return byId.get(id);
      if (!autoCreate) return null;
      const el = makeElement('div', id);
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
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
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
  fn.by = (method, pathPrefix) =>
    calls.filter((c) => c.method === method && c.path.startsWith(pathPrefix));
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
];

// Settings page (ui/app.js). With boot=true the two boot requests are answered
// from the fixture and the fetch log is cleared, so a scenario starts idle.
async function loadApp({ boot = true } = {}) {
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
    AbortController,
    MutationObserver: makeMutationObserverClass(observers),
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
  'bridgeCall',
  'loadState',
  'loadImported',
  'saveConfig',
  'resetConfig',
  'runAction',
  'runTwoStepPrune',
  'refreshDisplayTimestamps',
  'setTabOpen',
];

// Native Settings modal integration (ui/settings_modal_injector.js) running in a
// host page that has no settings dialog open. `calls` records every CDP binding
// invocation; nothing is answered unless the scenario replies.
function loadInjector({ binding = true } = {}) {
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
      calls.push(JSON.parse(raw));
    };
  }
  win.window = win;
  vm.runInContext(
    exposeInternals(readUi('settings_modal_injector.js'), INJECTOR_INTERNALS, '__injTest'),
    vm.createContext(win),
    { filename: 'settings_modal_injector.js' }
  );
  const env = {
    win,
    doc,
    timers,
    observers,
    calls,
    confirms,
    api: win.__injTest,
    by: (method) => calls.filter((c) => c.method === method),
    reply(call, data, { ok = true, status = 200 } = {}) {
      win.__cliSyncBridgeReply({ id: call.id, ok, status, data });
    },
  };
  return env;
}

async function main(scenario) {
  try {
    await scenario({
      assert,
      clone,
      flush,
      deferred,
      fixture: FIXTURE,
      loadPreload,
      loadApp,
      loadInjector,
    });
  } catch (err) {
    console.error(err && err.stack ? err.stack : err);
    process.exit(1);
  }
  process.exit(0);
}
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


class NodeScenarioTestCase(unittest.TestCase):
    """Runs a JavaScript scenario against the shipped ui/*.js inside the Node harness."""

    _fixture: Optional[Dict[str, Any]] = None

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if NODE_BIN is None:
            raise unittest.SkipTest("node is not available on PATH")
        if NodeScenarioTestCase._fixture is None:
            NodeScenarioTestCase._fixture = _build_fixture()

    def run_scenario(self, scenario_js: str) -> None:
        assert NODE_BIN is not None
        with tempfile.TemporaryDirectory(prefix="agy_fe_node_") as tmp:
            script = Path(tmp) / "scenario.js"
            fixture = Path(tmp) / "fixture.json"
            script.write_text(
                HARNESS_JS + "\nmain(async (h) => {\nconst { assert } = h;\n" + scenario_js + "\n});\n",
                encoding="utf-8",
            )
            fixture.write_text(json.dumps(self._fixture), encoding="utf-8")
            proc = subprocess.run(
                [NODE_BIN, str(script), str(UI_DIR), str(fixture)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=NODE_TIMEOUT_SEC,
                check=False,
            )
        if proc.returncode != 0:
            self.fail(f"scenario failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")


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

    def test_settings_page_boots_and_arms_one_status_poll(self) -> None:
        self.run_scenario(
            r"""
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
            """
        )

    def test_modal_injector_boots_without_a_settings_dialog(self) -> None:
        self.run_scenario(
            r"""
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
            """
        )


class PreloadThemeMessageTests(NodeScenarioTestCase):
    """ui/preload_fallback.js applies host theme variables from `message` events."""

    def test_theme_message_from_a_foreign_or_missing_source_is_ignored(self) -> None:
        self.run_scenario(
            r"""
            const page = h.loadPreload({ framed: true });
            const msg = (vars) => ({ type: 'theme-change', payload: { cssVariables: vars } });

            page.post(null, msg({ '--background': '#000000' }));
            assert.strictEqual(page.props.size, 0, 'a message without a source must be ignored');

            const stranger = { name: 'another-frame' };
            page.post(stranger, msg({ '--background': '#000000' }));
            assert.strictEqual(page.props.size, 0, 'a message from a foreign window must be ignored');

            page.post(page.parent, msg({ '--background': '#111111' }));
            assert.strictEqual(page.props.get('--background'), '#111111', 'the embedding host is trusted');
            """
        )

    def test_top_level_page_still_accepts_messages_from_itself(self) -> None:
        self.run_scenario(
            r"""
            const page = h.loadPreload({ framed: false });
            assert.strictEqual(page.parent, page.self, 'a top-level window is its own parent');
            page.post(page.self, { type: 'theme-change', payload: { cssVariables: { '--foreground': '#eeeeee' } } });
            assert.strictEqual(page.props.get('--foreground'), '#eeeeee');

            page.post({ name: 'opener-or-popup' }, { type: 'theme-change', payload: { cssVariables: { '--foreground': '#000000' } } });
            assert.strictEqual(page.props.get('--foreground'), '#eeeeee', 'other windows stay untrusted');
            """
        )

    def test_theme_message_only_applies_well_formed_custom_properties(self) -> None:
        self.run_scenario(
            r"""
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
            """
        )

    def test_theme_message_applies_a_bounded_number_of_variables(self) -> None:
        self.run_scenario(
            r"""
            const page = h.loadPreload({ framed: true });
            const vars = {};
            for (let i = 0; i < 400; i += 1) vars[`--v${i}`] = String(i);
            page.post(page.parent, { type: 'theme-change', payload: { cssVariables: vars } });
            assert.strictEqual(page.props.size, 256, 'at most 256 variables per message');
            assert.strictEqual(page.props.get('--v0'), '0');
            assert.strictEqual(page.props.has('--v399'), false);
            """
        )

    def test_malformed_theme_payloads_are_ignored_without_throwing(self) -> None:
        self.run_scenario(
            r"""
            const page = h.loadPreload({ framed: true });
            for (const data of [null, undefined, 'theme-change', 42, {}, { type: 'theme-change' },
                                { type: 'theme-change', payload: null },
                                { type: 'theme-change', payload: { cssVariables: null } },
                                { type: 'theme-change', payload: { cssVariables: 'nope' } }]) {
              page.post(page.parent, data);
            }
            assert.strictEqual(page.props.size, 0);
            assert.strictEqual(typeof page.win.sidecar.fetch, 'function', 'fallback bridge stays installed');
            """
        )


if __name__ == "__main__":
    unittest.main()
