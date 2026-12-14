// Verify the shared vote button state machine & 3-second error toast extracted from base.html.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const baseHtml = fs.readFileSync(
  path.join(__dirname, '..', 'app', 'templates', 'base.html'),
  'utf8'
);
const startMarker = '/* Shared vote UI:';
const startIdx = baseHtml.indexOf(startMarker);
assert(startIdx !== -1, 'Could not find shared vote UI script in base.html');
const endIdx = baseHtml.indexOf('</script>', startIdx);
assert(endIdx !== -1, 'Could not find closing </script> for vote UI');
const voteScript = baseHtml.slice(startIdx, endIdx);

// Minimal DOM + fake clock harness
let nowMs = 10000;
let nextTimerId = 1;
const timers = new Map();

function fakeSetTimeout(fn, delay) {
  const id = nextTimerId++;
  timers.set(id, { fn, at: nowMs + (delay || 0) });
  return id;
}
function fakeClearTimeout(id) {
  timers.delete(id);
}
function advance(ms) {
  const target = nowMs + ms;
  while (true) {
    let soonestId = null;
    let soonest = null;
    for (const [id, t] of timers.entries()) {
      if (t.at <= target && (!soonest || t.at < soonest.at)) {
        soonestId = id;
        soonest = t;
      }
    }
    if (!soonest) break;
    timers.delete(soonestId);
    nowMs = soonest.at;
    soonest.fn();
  }
  nowMs = target;
}

class FakeClassList {
  constructor(initial = []) { this.set = new Set(initial); }
  add(...xs) { xs.forEach(x => this.set.add(x)); }
  remove(...xs) { xs.forEach(x => this.set.delete(x)); }
  contains(x) { return this.set.has(x); }
  toggle(x, force) {
    if (force === undefined) {
      if (this.set.has(x)) { this.set.delete(x); return false; }
      this.set.add(x); return true;
    }
    if (force) this.set.add(x); else this.set.delete(x);
    return !!force;
  }
}

class FakeElement {
  constructor(tag, attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.id = attrs.id || '';
    this.dataset = Object.assign({}, attrs.dataset || {});
    this.classList = new FakeClassList(attrs.classes || []);
    this.style = {};
    this.attrs = {};
    this.children = [];
    this.listeners = new Map();
    this.textContent = attrs.text || '';
    this.innerText = attrs.text || '';
    this.parent = null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(el) { el.parent = this; this.children.push(el); return el; }
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter(c => c !== this);
      this.parent = null;
    }
  }
  querySelector(sel) {
    if (sel === '.vote-charge-ring') {
      return this.children.find(c => c.classList.contains('vote-charge-ring') || c.className === 'vote-charge-ring') || null;
    }
    return null;
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    if (!this.listeners.has(type)) return;
    this.listeners.set(type, this.listeners.get(type).filter(f => f !== fn));
  }
  dispatch(type, evt = {}) {
    evt.preventDefault = evt.preventDefault || (() => {});
    evt.stopPropagation = evt.stopPropagation || (() => {});
    for (const fn of [...(this.listeners.get(type) || [])]) fn(evt);
  }
}

const upBtn = new FakeElement('div', { classes: ['vote-btn'], dataset: { id: '42', dir: 'up', double: '1' }, text: '🔥' });
const downBtn = new FakeElement('div', { classes: ['vote-btn'], dataset: { id: '42', dir: 'down' }, text: '💩' });
const scoreEl = new FakeElement('div', { id: 'score-42', text: '5' });
const bodyEl = new FakeElement('body');
const winListeners = new Map();

const windowObj = {
  addEventListener(type, fn) {
    if (!winListeners.has(type)) winListeners.set(type, []);
    winListeners.get(type).push(fn);
  },
  removeEventListener(type, fn) {
    if (!winListeners.has(type)) return;
    winListeners.set(type, winListeners.get(type).filter(f => f !== fn));
  },
  dispatch(type, evt = {}) {
    for (const fn of [...(winListeners.get(type) || [])]) fn(evt);
  },
};

const documentObj = {
  readyState: 'complete',
  body: bodyEl,
  createElement(tag) { return new FakeElement(tag); },
  addEventListener() {},
  getElementById(id) {
    if (id === 'score-42') return scoreEl;
    return bodyEl.children.find(c => c.id === id) || null;
  },
  querySelector(sel) {
    if (sel === '.vote-btn[data-id="42"][data-dir="up"]') return upBtn;
    if (sel === '.vote-btn[data-id="42"][data-dir="down"]') return downBtn;
    return null;
  },
  querySelectorAll(sel) {
    if (sel === '.vote-btn' || sel === '.vote-btn[data-id="42"]') return [upBtn, downBtn];
    return [];
  },
};

let fetchCalls = [];
let nextFetchImpl = null;
function fakeFetch(url, opts) {
  fetchCalls.push({ url, body: JSON.parse(opts.body), opts });
  return nextFetchImpl(url, opts);
}

const FakeDate = { now: () => nowMs };
const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: { vibrate: () => {} },
  fetch: fakeFetch,
  AbortController,
  Date: FakeDate,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  console: { error() {}, log() {} },
};
vm.runInNewContext(voteScript, sandbox);

async function run() {
  // 1) Quick tap (<2s) fires +1 and suppresses trailing synthetic click
  nextFetchImpl = async () => ({
    ok: true, status: 200, redirected: false,
    headers: { get: () => 'application/json' },
    json: async () => ({ score: 6, user_vote: 1, tallies: { super: 0, up: 1, down: 0 } }),
  });
  upBtn.dispatch('pointerdown', { pointerId: 1, pointerType: 'touch', clientX: 20, clientY: 20 });
  advance(120);
  windowObj.dispatch('pointerup', { pointerId: 1, clientX: 24, clientY: 22 });
  upBtn.dispatch('click', {}); // synthetic click right after pointerup must not double-fire
  await new Promise(r => setImmediate(r));
  assert.strictEqual(fetchCalls.length, 1);
  assert.deepStrictEqual(fetchCalls[0].body, { direction: 'up', strength: 1 });
  assert.strictEqual(scoreEl.innerText, 6);

  // 2) Hold 2s with 15px thumb wobble auto-fires +2 at 2.0s; releasing later does NOT double-fire
  fetchCalls = [];
  nextFetchImpl = async () => ({
    ok: true, status: 200, redirected: false,
    headers: { get: () => 'application/json' },
    json: async () => ({ score: 7, user_vote: 2, tallies: { super: 1, up: 0, down: 0 } }),
  });
  upBtn.dispatch('pointerdown', { pointerId: 2, pointerType: 'touch', clientX: 20, clientY: 20 });
  advance(1000);
  windowObj.dispatch('pointermove', { pointerId: 2, clientX: 30, clientY: 30 }); // ~14px wobble
  advance(1000); // hits 2000ms -> auto-fires +2!
  await new Promise(r => setImmediate(r));
  assert.strictEqual(fetchCalls.length, 1);
  assert.deepStrictEqual(fetchCalls[0].body, { direction: 'up', strength: 2 });
  assert.strictEqual(upBtn.textContent, '💥');
  // Releasing 3s later must not send another vote
  advance(3000);
  windowObj.dispatch('pointerup', { pointerId: 2, clientX: 30, clientY: 30 });
  assert.strictEqual(fetchCalls.length, 1);

  // 3) Dragging > 36px cancels hold cleanly without voting
  fetchCalls = [];
  upBtn.dispatch('pointerdown', { pointerId: 3, pointerType: 'touch', clientX: 20, clientY: 20 });
  advance(500);
  windowObj.dispatch('pointermove', { pointerId: 3, clientX: 20, clientY: 80 }); // 60px drag
  advance(2000);
  windowObj.dispatch('pointerup', { pointerId: 3, clientX: 20, clientY: 80 });
  assert.strictEqual(fetchCalls.length, 0);

  // 4) Failed vote (401 session expired) pops 3-second error toast and auto-hides after 3000ms
  fetchCalls = [];
  nextFetchImpl = async () => ({
    ok: false, status: 401, redirected: false,
    headers: { get: () => 'application/json' },
    json: async () => ({ error: 'Session expired — please log in again.' }),
  });
  upBtn.dispatch('pointerdown', { pointerId: 4, pointerType: 'touch', clientX: 20, clientY: 20 });
  advance(50);
  windowObj.dispatch('pointerup', { pointerId: 4, clientX: 20, clientY: 20 });
  await new Promise(r => setImmediate(r));
  const toast = documentObj.getElementById('bfh-vote-error-toast');
  assert(toast, 'Error toast element should be created');
  assert(toast.classList.contains('is-visible'), 'Error toast should be visible');
  assert(toast.textContent.includes('Session expired'), 'Toast should show server error');
  advance(2900);
  assert(toast.classList.contains('is-visible'), 'Toast should remain visible before 3s');
  advance(200);
  assert(!toast.classList.contains('is-visible'), 'Toast should hide after 3s');

  // 5) Keyboard/standalone click (>500ms after last pointer) works as +1 fallback
  advance(600);
  fetchCalls = [];
  nextFetchImpl = async () => ({
    ok: true, status: 200, redirected: false,
    headers: { get: () => 'application/json' },
    json: async () => ({ score: 6, user_vote: 1, tallies: { super: 0, up: 1, down: 0 } }),
  });
  upBtn.dispatch('click', {});
  await new Promise(r => setImmediate(r));
  assert.strictEqual(fetchCalls.length, 1);
  assert.deepStrictEqual(fetchCalls[0].body, { direction: 'up', strength: 1 });

  console.log('check_vote_ui: ALL 5 CHECKS PASSED');
}

run().catch(err => { console.error(err); process.exit(1); });
