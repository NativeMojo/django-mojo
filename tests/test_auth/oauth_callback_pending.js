// Run the hosted login page's real inline scripts against a small fake DOM, a
// controllable clock and a MojoAuth stub whose OAuth completion is held, then
// drive the #8579 pending view through every outcome.
//
// stdin: {"url": <callback URL>, "tree": <element tree>, "scripts": [<inline script>...]}
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const input = JSON.parse(fs.readFileSync(0, 'utf8'));

// ---------------------------------------------------------------- fake DOM
function camel(name) { return name.replace(/-([a-z])/g, (_, c) => c.toUpperCase()); }
function kebab(name) { return name.replace(/[A-Z]/g, c => '-' + c.toLowerCase()); }

class El {
  constructor(doc, node, parent) {
    this.ownerDocument = doc;
    this.tagName = (node.tag || 'div').toUpperCase();
    this.attrs = new Map(Object.entries(node.attrs || {}));
    this.parentNode = parent || null;
    this.listeners = {};
    this.style = {};
    this.offsetWidth = 0;
    this.value = this.attrs.get('value') || '';
    this.type = this.attrs.get('type') || '';
    this._text = this.tagName === 'SCRIPT' && !this.attrs.has('id') ? '' : (node.text || '');
    this.children = (node.children || []).map(child => new El(doc, child, this));
  }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
  removeAttribute(name) { this.attrs.delete(name); }
  hasAttribute(name) { return this.attrs.has(name); }
  get id() { return this.getAttribute('id') || ''; }
  get className() { return this.getAttribute('class') || ''; }
  set className(value) { this.setAttribute('class', value); }
  get hidden() { return this.attrs.has('hidden'); }
  set hidden(on) { if (on) this.attrs.set('hidden', ''); else this.attrs.delete('hidden'); }
  get disabled() { return this.attrs.has('disabled'); }
  set disabled(on) { if (on) this.attrs.set('disabled', ''); else this.attrs.delete('disabled'); }
  get href() { return this.getAttribute('href') || ''; }
  set href(value) { this.setAttribute('href', value); }
  get classList() {
    const el = this;
    const list = () => el.className.split(/\s+/).filter(Boolean);
    const write = items => el.setAttribute('class', items.join(' '));
    return {
      contains: c => list().includes(c),
      add: (...cs) => write([...new Set([...list(), ...cs])]),
      remove: (...cs) => write(list().filter(c => !cs.includes(c))),
      toggle: (c, force) => {
        const on = force === undefined ? !list().includes(c) : !!force;
        if (on) write([...new Set([...list(), c])]); else write(list().filter(x => x !== c));
        return on;
      },
    };
  }
  get dataset() {
    const el = this;
    return new Proxy({}, {
      get: (_, key) => el.getAttribute('data-' + kebab(String(key))) ?? undefined,
      set: (_, key, value) => { el.setAttribute('data-' + kebab(String(key)), value); return true; },
    });
  }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  set textContent(value) { this._text = String(value); this.children = []; }
  set innerHTML(value) { this._text = ''; this.children = []; }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; return child; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  dispatch(type, extra) {
    const event = Object.assign({ type, target: this, defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} }, extra || {});
    (this.listeners[type] || []).forEach(fn => fn.call(this, event));
    return event;
  }
  click() { if (!this.disabled) this.dispatch('click'); }
  focus() { this.ownerDocument.activeElement = this; }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
  contains(other) { for (let n = other; n; n = n.parentNode) if (n === this) return true; return false; }
  *walk() { for (const child of this.children) { yield child; yield* child.walk(); } }
  matches(selector) { return selector.split(',').some(s => matchCompound(this, s.trim())); }
  querySelectorAll(selector) { return [...this.walk()].filter(el => el.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function matchCompound(el, sel) {
  const m = /^([a-zA-Z][\w-]*)?((?:[#.][\w-]+|\[[^\]]+\]|:[\w-]+)*)$/.exec(sel);
  if (!m) throw new Error('fake DOM: unsupported selector ' + JSON.stringify(sel));
  if (m[1] && el.tagName !== m[1].toUpperCase()) return false;
  const parts = m[2].match(/[#.][\w-]+|\[[^\]]+\]|:[\w-]+/g) || [];
  return parts.every(part => {
    if (part[0] === '#') return el.id === part.slice(1);
    if (part[0] === '.') return el.classList.contains(part.slice(1));
    if (part[0] === ':') return part === ':checked' ? el.hasAttribute('checked') : false;
    const a = /^\[([\w-]+)(?:="?([^"]*)"?)?\]$/.exec(part);
    return a[2] === undefined ? el.hasAttribute(a[1]) : el.getAttribute(a[1]) === a[2];
  });
}

// ---------------------------------------------------------------- one page load
function boot(options) {
  options = options || {};
  const doc = { activeElement: null, listeners: {} };
  const root = new El(doc, input.tree, null);
  doc.documentElement = root.querySelector('html') || root;
  doc.body = root.querySelector('body');
  doc.activeElement = doc.body;
  doc.getElementById = id => root.querySelector('#' + id);
  doc.querySelector = sel => root.querySelector(sel);
  doc.querySelectorAll = sel => root.querySelectorAll(sel);
  doc.createElement = tag => new El(doc, { tag, attrs: {}, children: [] }, null);
  doc.addEventListener = (type, fn) => { (doc.listeners[type] = doc.listeners[type] || []).push(fn); };
  // Provider buttons the rendered config left out (review 314884 drives
  // switching between them); added before the page scripts bind.
  for (const name of options.providerButtons || []) {
    if (!root.querySelector('#btn-' + name)) {
      doc.body.appendChild(new El(doc, { tag: 'button', attrs: { id: 'btn-' + name, type: 'button' } }, doc.body));
    }
  }

  // Controllable clock: timers fire only when the test advances time.
  let now = 0, nextTimer = 1;
  const timers = new Map();
  const setTimeout = (fn, ms) => { const id = nextTimer++; timers.set(id, { at: now + (ms || 0), fn }); return id; };
  const clearTimeout = id => { timers.delete(id); };
  function advance(ms) {
    const until = now + ms;
    for (let fired = 0; ; fired++) {
      // A runaway timer (one that keeps rescheduling itself) must fail the
      // test, not grow memory until the host kills node.
      if (fired > 10000) throw new Error('advance(): more than 10000 timers fired; timer loop');
      const due = [...timers.entries()].filter(([, t]) => t.at <= until).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      timers.delete(due[0]);
      now = due[1].at;
      due[1].fn();
    }
    now = until;
  }

  // Location + history, recording every navigation the page asks for.
  let current = new URL(options.url || input.url);
  const navigations = [];
  const reloads = [];
  const location = {
    get href() { return current.href; },
    set href(value) { navigations.push(String(value)); },
    get origin() { return current.origin; },
    get pathname() { return current.pathname; },
    get search() { return current.search; },
    get hash() { return current.hash; },
    reload() { reloads.push(current.href); },
    assign(value) { navigations.push(String(value)); },
    replace(value) { navigations.push(String(value)); },
  };
  const replaced = [];
  const history = {
    state: null,
    replaceState(state, _title, url) { this.state = state; current = new URL(url, current); replaced.push(current.pathname + current.search); },
  };

  const store = new Map(Object.entries(options.storage || {}));
  const sessionStorage = options.storageThrows ? {
    getItem() { throw new Error('storage blocked'); },
    setItem() { throw new Error('storage blocked'); },
    removeItem() { throw new Error('storage blocked'); },
  } : {
    getItem: k => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: k => store.delete(k),
  };

  // MojoAuth stub: the completion is held until the test settles it.
  const completions = [], begins = [], verifies = [], resends = [];
  // #13060: password login, TOTP verify/recover, forced password and the
  // startup refresh, each held until the scenario settles it.
  const logins = [], totps = [], forced = [], refreshes = [], logouts = [];
  let held = null, heldVerify = null, heldLogin = null, heldTotp = null, heldForced = null, heldRefresh = null, heldBegin = null;
  const beginOpts = [], heldBegins = [], heldLogins = [];
  const holdInto = setter => new Promise((resolve, reject) => setter({ resolve, reject }));
  // #11282: a scenario passes `session` to hold a stored session it can
  // replace, as another tab would; like the real library, every read is live.
  const session = options.session || { auth: 'Bearer fresh-access' };
  const handoffs = [];
  const MojoAuth = {
    init() {}, getTokenType: () => session.type || options.tokenType || 'bearer', getAuthHeader: () => session.auth, getRefreshToken: () => options.refresh || null,
    isPasskeySupported: () => false, isAuthenticated: () => !!(options.session && session.auth),
    logout() { logouts.push(1); },
    login(username, password, opts) {
      logins.push({ username, password, opts });
      return holdInto(h => { heldLogin = h; heldLogins.push(h); });
    },
    verifyTotp(token, code, opts) {
      totps.push({ kind: 'verify', token, code, opts });
      return holdInto(h => { heldTotp = h; });
    },
    recoverTotp(token, code, opts) {
      totps.push({ kind: 'recover', token, code, opts });
      return holdInto(h => { heldTotp = h; });
    },
    completeForcedPassword(token, password, opts) {
      forced.push({ token, password, opts });
      return holdInto(h => { heldForced = h; });
    },
    refreshToken(opts) {
      refreshes.push({ opts });
      return holdInto(h => { heldRefresh = h; });
    },
    sanitizeMessage: text => text,
    getError(err) {
      if (!err) return 'We could not complete your request.';
      if (err.code === 429) return 'Too many attempts. Try again later.';
      if (err.error === 'geofence_blocked') return 'This service is not available in your country.';
      return err.error || err.message || 'We could not complete your request.';
    },
    completeOAuthLogin(provider, opts) {
      completions.push({ provider, search: current.search, opts });
      if (options.completionThrows) throw new Error('completion exploded');
      return new Promise((resolve, reject) => { held = { resolve, reject }; });
    },
    startOAuthLogin(provider, callbackUrl, opts) {
      begins.push(provider);
      beginOpts.push(opts || {});
      // Settled with an auth URL, it behaves as the real begin does: an
      // aborted signal refuses, otherwise the provider is stored and the
      // page navigates (hosted_mfa.js checks the real code).
      const signal = opts && opts.signal;
      return holdInto(h => { heldBegin = h; heldBegins.push(h); }).then(url => {
        if (signal && signal.aborted) {
          const e = new Error('Sign-in attempt was cancelled'); e.name = 'AbortError'; throw e;
        }
        store.set('oauth_provider', provider);
        location.href = url;
      });
    },
    // The public shortcuts, as the real library defines them.
    startGoogleLogin(cb, opts) { return MojoAuth.startOAuthLogin('google', cb, opts); },
    startAppleLogin(cb, opts) { return MojoAuth.startOAuthLogin('apple', cb, opts); },
    startGitHubLogin(cb, opts) { return MojoAuth.startOAuthLogin('github', cb, opts); },
    startMicrosoftLogin(cb, opts) { return MojoAuth.startOAuthLogin('microsoft', cb, opts); },
    verifyOAuthEmail(provider, token, code) {
      verifies.push({ provider, token, code });
      return new Promise((resolve, reject) => { heldVerify = { resolve, reject }; });
    },
    resendOAuthEmail(provider, token) {
      resends.push({ provider, token });
      return Promise.resolve({ status: true });
    },
    requestHandoffCode: target => { handoffs.push({ target, auth: session.auth }); return new Promise(() => {}); },
    loginWithMagicToken: () => new Promise(() => {}),
  };

  // #11282: the account-name lookup, held until the scenario answers it.
  const fetches = [];
  const fetch = (url, opts) => new Promise((resolve, reject) => fetches.push({ url, opts, resolve, reject }));

  const windowListeners = {};
  const context = {
    document: doc, location, history, sessionStorage, MojoAuth,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
    URL, URLSearchParams, Promise, JSON, Math, Date, Array, Object, String, Number, Error,
    AbortController, fetch,
    console,
    addEventListener: (type, fn) => { (windowListeners[type] = windowListeners[type] || []).push(fn); },
  };
  context.window = context;
  vm.createContext(context);
  for (const source of options.scripts || input.scripts) vm.runInContext(source, context);

  const $ = id => doc.getElementById(id);
  return {
    $, doc, advance, navigations, reloads, replaced, completions, begins, store, verifies, resends,
    logins, totps, forced, refreshes, logouts, beginOpts, fetches, handoffs,
    settle(which, ok, value) {
      const h = { login: heldLogin, totp: heldTotp, forced: heldForced, refresh: heldRefresh, begin: heldBegin }[which];
      (ok ? h.resolve : h.reject)(value);
      return flush();
    },
    settleLogin(i, ok, value) { (ok ? heldLogins[i].resolve : heldLogins[i].reject)(value); return flush(); },
    settleBegin(i, ok, value) { (ok ? heldBegins[i].resolve : heldBegins[i].reject)(value); return flush(); },
    pagehide: () => (windowListeners.pagehide || []).forEach(fn => fn({ persisted: true })),
    resolveVerify(data) { heldVerify.resolve(data); return flush(); },
    rejectVerify(err) { heldVerify.reject(err); return flush(); },
    get url() { return current.pathname + current.search; },
    resolve(data) { held.resolve(data); return flush(); },
    reject(err) { held.reject(err); return flush(); },
    state: () => $('mat-pending').getAttribute('data-state'),
    title: () => $('mat-pending-title').textContent,
    sub: () => $('mat-pending-sub').textContent,
    pageshow: persisted => (windowListeners.pageshow || []).forEach(fn => fn({ persisted })),
  };
}

const flush = async () => { for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r)); };
const formHidden = page => page.doc.body.classList.contains('mat-oauth-pending')
  && page.$('mat-page').hasAttribute('inert') && page.$('mat-page').getAttribute('aria-hidden') === 'true';

// ---------------------------------------------------------------- scenarios
if (input.mode === 'mfa') {
  mfaScenarios().catch(error => { console.error(error && error.stack || error); process.exitCode = 1; });
} else if (input.mode === 'continue_as') {
  continueAsScenarios().catch(error => { console.error(error && error.stack || error); process.exitCode = 1; });
} else if (input.mode === 'continue_as_changed') {
  runCases('session-changed', sessionChangedCases());
} else if (input.mode === 'continue_as_names') {
  runCases('contact-name', contactNameCases());
} else if (input.mode === 'no_session_check') {
  const p = boot({ refresh: 'old-refresh' });
  flush().then(() => {
    p.advance(5000);
    assert.equal(p.refreshes.length + p.fetches.length + p.logouts.length, 0, 'the stored session is never touched');
    assert.equal(p.$('view-continue-as'), null, 'no prompt');
    assert.deepEqual(p.navigations, [], 'the visitor stays on the page');
    console.log('no session check passed');
  }).catch(error => { console.error(error && error.stack || error); process.exitCode = 1; });
} else (async () => {
  // (a) held completion -> success -> redirect
  let p = boot({ storage: { oauth_provider: 'google' } });
  assert.equal(p.completions.length, 1, '(a) the callback must fire exactly one completion');
  assert.ok(p.completions[0].search.includes('code=cb-code-8579'), '(a) the completion must read the code at call time');
  assert.equal(p.completions[0].provider, 'google', '(a) the stored provider completes');
  assert.equal(p.url, '/auth?redirect=%2Fdashboard', '(a) code/state are stripped right after the call');
  assert.equal(p.store.has('oauth_provider'), false, '(a) the stored provider is consumed');
  assert.equal(p.state(), 'pending', '(a) the page lands pending');
  assert.ok(formHidden(p), '(a) the form stays hidden and inert while pending');
  assert.ok(p.sub().includes('Google'), '(a) the subtitle names the provider: ' + p.sub());
  p.advance(14999);
  assert.equal(p.state(), 'pending', '(a) still pending just under the slow threshold');
  await p.resolve({ user: { display_name: 'Ian Starnes' } });
  assert.equal(p.state(), 'success', '(a) a completed sign-in shows the success state');
  assert.equal(p.title(), 'Welcome back, Ian', '(a) greets the first name');
  assert.equal(p.$('mat-pending-initials').textContent, 'IS', '(a) shows the initials');
  assert.equal(p.$('mat-pending').getAttribute('data-named'), '1', '(a) named success');
  assert.ok(formHidden(p), '(a) the form never shows on success');
  p.advance(900);
  assert.equal(p.state(), 'redirect', '(a) moves on to the redirect state');
  assert.ok(/^Taking you to .+…$/.test(p.sub()), '(a) the redirect line names the destination: ' + p.sub());
  assert.deepEqual(p.navigations, ['https://auth.example.test/dashboard'], '(a) navigates to the preserved destination');
  assert.equal(p.completions.length, 1, '(a) still exactly one completion');

  // (b) refusal -> failure -> Try again begins a fresh provider redirect
  p = boot({ storage: { oauth_provider: 'github' } });
  await p.reject({ error: 'Your sign-in expired before it could be completed.', code: 400 });
  assert.equal(p.state(), 'failure', '(b) a refusal shows the failure state');
  assert.equal(p.title(), 'We couldn’t finish signing in', '(b) failure title');
  assert.equal(p.sub(), 'Your sign-in expired before it could be completed.', '(b) shows the server message');
  assert.equal(p.$('mat-pending-retry').hidden, false, '(b) Try again is offered');
  assert.equal(p.$('mat-pending-retry-label').textContent, 'Try again with GitHub', '(b) Try again names the provider');
  assert.equal(p.doc.activeElement, p.$('mat-pending-retry'), '(b) focus moves to Try again');
  assert.ok(formHidden(p), '(b) the form stays hidden on failure until asked for');
  p.$('mat-pending-retry').click();
  p.$('mat-pending-retry').click();
  assert.deepEqual(p.begins, ['github'], '(b) Try again starts one fresh begin flow');
  assert.equal(p.completions.length, 1, '(b) Try again never replays the completion');

  // (c) refusal -> use a different sign-in method restores the form in place
  p = boot({ storage: { oauth_provider: 'google' } });
  await p.reject({ error: 'That account is disabled.' });
  p.$('mat-pending-other').click();
  assert.equal(p.doc.body.classList.contains('mat-oauth-pending'), false, '(c) the pending body class is removed');
  assert.equal(p.$('mat-page').hasAttribute('inert'), false, '(c) the form is no longer inert');
  assert.equal(p.$('mat-page').hasAttribute('aria-hidden'), false, '(c) the form is exposed to screen readers');
  assert.equal(p.$('mat-overlay').hasAttribute('aria-hidden'), false, '(c) the overlay aria-hidden is restored');
  assert.equal(p.$('mat-message').textContent, 'That account is disabled.', '(c) the failure message stays visible');
  assert.ok(p.$('mat-message').classList.contains('is-error'), '(c) as an error');
  assert.ok(p.$('mat-page').contains(p.doc.activeElement) && p.doc.activeElement.tagName !== 'BODY',
            '(c) focus moves into the restored form');
  assert.equal(p.completions.length, 1, '(c) no second completion');

  // (d) slow -> late success still signs in
  p = boot({ storage: { oauth_provider: 'apple' } });
  p.advance(15000);
  assert.equal(p.state(), 'slow', '(d) the slow state appears at 15s');
  assert.equal(p.title(), 'Still signing you in', '(d) slow title');
  await p.resolve({ user: { display_name: 'Ian Starnes' } });
  assert.equal(p.state(), 'success', '(d) a late result still succeeds');
  p.advance(900);
  assert.equal(p.state(), 'redirect', '(d) and redirects');
  assert.equal(p.navigations.length, 1, '(d) one navigation');

  // (e) slow -> Start over abandons; a late result before unload is ignored
  p = boot({ storage: { oauth_provider: 'google' } });
  p.advance(15000);
  const restart = p.$('mat-pending-restart');
  assert.ok(restart.href.startsWith('/auth') && !restart.href.includes('code='), '(e) Start over opens a fresh sign-in page');
  restart.click();
  await p.resolve({ user: { display_name: 'Ian Starnes' } });
  p.advance(5000);
  assert.equal(p.state(), 'slow', '(e) an abandoned completion never changes the view');
  assert.deepEqual(p.navigations, [], '(e) an abandoned completion never navigates');
  assert.ok(formHidden(p), '(e) Start over never flashes the form');

  // (f) temporary password -> the set-password view
  p = boot({ storage: { oauth_provider: 'google' } });
  await p.resolve({ requires_password_change: true, forced_password_token: 'tp:fixture' });
  assert.equal(p.doc.body.classList.contains('mat-oauth-pending'), false, '(f) the pending view ends');
  assert.equal(p.$('mat-page').hasAttribute('inert'), false, '(f) the form is usable');
  assert.ok(p.$('view-set-password').classList.contains('is-active'), '(f) the set-password view opens');
  assert.deepEqual(p.navigations, [], '(f) never redirects a tokenless response');

  // (g) names
  for (const [data, label] of [[{ user: {} }, 'empty user'], [{ user: { display_name: '   ' } }, 'blank name'], [{}, 'no user']]) {
    p = boot({ storage: { oauth_provider: 'google' } });
    await p.resolve(data);
    assert.equal(p.title(), 'You’re signed in', `(g) ${label}: plain signed-in title`);
    assert.equal(p.$('mat-pending').getAttribute('data-named'), '0', `(g) ${label}: plain check, no initials`);
  }
  p = boot({ storage: { oauth_provider: 'google' } });
  await p.resolve({ user: { display_name: 'Ian Starnes' }, is_new_user: true });
  assert.equal(p.title(), 'Welcome, Ian', '(g) a brand-new account is welcomed, not welcomed back');
  p = boot({ storage: { oauth_provider: 'google' } });
  await p.resolve({ user: { display_name: 'Élodie de la Ünal' } });
  assert.equal(p.$('mat-pending-initials').textContent, 'ÉÜ', '(g) initials take the first and last words');

  // (h) settling just before the slow threshold is never overwritten by it
  p = boot({ storage: { oauth_provider: 'google' } });
  p.advance(14999);
  await p.resolve({ user: { display_name: 'Ian' } });
  p.advance(2000);
  assert.equal(p.state(), 'redirect', '(h) success at 14.999s stays on redirect');
  p = boot({ storage: { oauth_provider: 'google' } });
  p.advance(14999);
  await p.reject({ error: 'Nope.' });
  p.advance(2000);
  assert.equal(p.state(), 'failure', '(h) failure at 14.999s stays failure (no slow actions)');

  // (i) blocked sessionStorage still completes once
  p = boot({ storageThrows: true });
  assert.equal(p.completions.length, 1, '(i) blocked storage still fires one completion');
  assert.ok(p.sub().includes('your provider'), '(i) an unknown provider is described generically: ' + p.sub());

  // (j) a synchronous throw lands in failure, with the URL cleaned
  p = boot({ storage: { oauth_provider: 'google' }, completionThrows: true });
  await flush();
  assert.equal(p.state(), 'failure', '(j) a throwing completion shows the failure state');
  assert.equal(p.url, '/auth?redirect=%2Fdashboard', '(j) and still strips code/state');

  // (k) retrying cannot help a rate limit or a location block
  for (const err of [{ code: 429, error: 'Too many requests' }, { error: 'geofence_blocked', reason: 'country_not_allowed', code: 403 }]) {
    p = boot({ storage: { oauth_provider: 'google' } });
    await p.reject(err);
    assert.equal(p.state(), 'failure', '(k) failure state');
    assert.equal(p.$('mat-pending-retry').hidden, true, '(k) Try again is hidden for ' + JSON.stringify(err));
    assert.equal(p.doc.activeElement, p.$('mat-pending-other'), '(k) focus goes to the different-method link');
  }

  // (l) back from bfcache while still pending reloads instead of freezing
  p = boot({ storage: { oauth_provider: 'google' } });
  p.pageshow(true);
  assert.equal(p.reloads.length, 1, '(l) a persisted pageshow while pending reloads');
  p = boot({ storage: { oauth_provider: 'google' } });
  p.pageshow(false);
  assert.equal(p.reloads.length, 0, '(l) a normal pageshow does not');

  // (m) an unconfirmed provider email (#12255): the code view replaces the
  // pending view, Verify sends one code, Resend asks for another, and the
  // pending token stays in memory only.
  const TOKEN = 'a'.repeat(32);
  const PENDING = { email_verification_required: true, pending_token: TOKEN,
                    email: 'j***@example.com', expires_in: 600, provider: 'microsoft' };
  p = boot({ storage: { oauth_provider: 'microsoft' } });
  await p.resolve(PENDING);
  const codeView = p.$('view-oauth-email');
  assert.ok(codeView && codeView.classList.contains('is-active'), '(m) the code view is shown');
  assert.equal(p.doc.body.classList.contains('mat-oauth-pending'), false, '(m) the pending view ends');
  assert.equal(p.$('mat-page').hasAttribute('inert'), false, '(m) the page is usable');
  assert.ok(codeView.textContent.includes('Microsoft'), '(m) names the provider: ' + codeView.textContent);
  assert.ok(codeView.textContent.includes('j***@example.com'), '(m) shows the masked email');
  assert.equal(p.$('view-signin').style.display, 'none', '(m) the sign-in form is hidden behind the code view');
  assert.equal(p.doc.activeElement, p.$('oauth-email-code'), '(m) focus goes to the code field');
  assert.ok(![...p.store.values()].some(v => String(v).includes(TOKEN)), '(m) the pending token is never stored');
  assert.ok(!p.url.includes(TOKEN), '(m) the pending token never reaches the URL');
  assert.deepEqual(p.navigations, [], '(m) no redirect without a session');
  const form = codeView.querySelector('form');
  form.dispatch('submit');
  assert.equal(p.verifies.length, 0, '(m) an empty code is not sent');
  assert.ok(p.$('mat-message').classList.contains('is-error'), '(m) an empty code asks for the code');
  p.$('oauth-email-code').value = ' 123456 ';
  form.dispatch('submit');
  form.dispatch('submit');
  assert.deepEqual(p.verifies, [{ provider: 'microsoft', token: TOKEN, code: '123456' }],
                   '(m) Verify sends the code once, with the token and provider');
  await p.rejectVerify({ error: 'Invalid code', code: 400 });
  assert.equal(p.$('mat-message').textContent, 'Invalid code', '(m) a wrong code shows the server message');
  assert.equal(p.$('btn-oauth-email-verify').disabled, false, '(m) Verify is usable again after a wrong code');
  p.$('btn-oauth-email-resend').click();
  await flush();
  assert.deepEqual(p.resends, [{ provider: 'microsoft', token: TOKEN }], '(m) Resend asks once for a new code');
  assert.ok(p.$('mat-message').textContent.includes('j***@example.com'), '(m) Resend confirms where it went');
  p.$('oauth-email-code').value = '654321';
  form.dispatch('submit');
  await p.resolveVerify({ access_token: 'jwt', user: { display_name: 'Jo Doe' }, is_new_user: true });
  assert.ok(p.$('mat-overlay').classList.contains('is-visible'), '(m) a verified code signs in');
  p.advance(800);
  assert.deepEqual(p.navigations, ['https://auth.example.test/dashboard'], '(m) and goes to the destination');
  assert.equal(p.completions.length, 1, '(m) the OAuth code is never posted again');

  // (n) the code view's "different method" restores the form
  p = boot({ storage: { oauth_provider: 'microsoft' } });
  await p.resolve(PENDING);
  p.$('btn-oauth-email-other').click();
  assert.equal(p.$('view-oauth-email'), null, '(n) the code view is removed');
  assert.notEqual(p.$('view-signin').style.display, 'none', '(n) the sign-in form is back');
  assert.equal(p.verifies.length + p.resends.length, 0, '(n) nothing is sent');

  // (o) review 314884: Try again is held, then "Use a different sign-in
  // method". The abandoned begin never navigates or speaks; the provider
  // chosen next is the only one that can navigate.
  for (const late of ['success', 'failure']) {
    p = boot({ storage: { oauth_provider: 'google' }, providerButtons: ['google', 'github'] });
    await p.reject({ error: 'That account is disabled.' });
    p.$('mat-pending-retry').click();
    assert.deepEqual(p.begins, ['google'], `(o ${late}) Try again begins once`);
    const retrySignal = p.beginOpts[0].signal;
    assert.ok(retrySignal && !retrySignal.aborted, `(o ${late}) the retry carries a live signal`);
    p.$('mat-pending-other').click();
    assert.ok(retrySignal.aborted, `(o ${late}) another method aborts the held retry`);
    assert.equal(formHidden(p), false, `(o ${late}) the form is back`);
    assert.equal(p.$('mat-pending-retry').disabled, false, `(o ${late}) Try again is not left spinning`);
    if (late === 'success') await p.settleBegin(0, true, 'https://google.example.test/auth');
    else await p.settleBegin(0, false, { error: 'Provider unavailable' });
    assert.deepEqual(p.navigations, [], `(o ${late}) the abandoned begin never navigates`);
    assert.equal(p.store.has('oauth_provider'), false, `(o ${late}) nor stores its provider`);
    assert.equal(p.$('mat-message').textContent, 'That account is disabled.', `(o ${late}) nor changes the message`);
    p.$('btn-github').click();
    assert.deepEqual(p.begins, ['google', 'github'], `(o ${late}) the new choice begins`);
    await p.settleBegin(1, true, 'https://github.example.test/auth');
    assert.deepEqual(p.navigations, ['https://github.example.test/auth'], `(o ${late}) only the new choice navigates`);
    assert.equal(p.store.get('oauth_provider'), 'github', `(o ${late}) and the stored provider matches it`);
  }

  console.log('oauth callback pending state machine passed');
})().catch(error => { console.error(error && error.stack || error); process.exitCode = 1; });

// ---------------------------------------------------------------- #13060 MFA
// The hosted pages' shared authenticator step, driven through the real inline
// scripts. input.kind is "callback" (an OAuth landing) or "plain" (the
// password form). Every response is synthetic.
// Fake elements link to the whole page graph; assert.equal's failure diff
// inspects both sides in full and can exhaust memory. Compare elements by
// identity and print only a short tag.
const tag = el => (el && el.tagName ? `<${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}>` : String(el));
const same = (actual, expected, message) =>
  assert.ok(actual === expected, `${message} (got ${tag(actual)}, expected ${tag(expected)})`);

async function mfaScenarios() {
  const TOKEN = 'mfa-' + 'b'.repeat(28);
  const CHALLENGE = { mfa_required: true, mfa_token: TOKEN, mfa_methods: ['totp'], expires_in: 300 };
  const SESSION = { access_token: 'jwt', user: { display_name: 'Jo Doe' } };
  const FORCED = { requires_password_change: true, forced_password_token: 'tp:fixture-13060' };
  const page = input.page;
  const leaks = p => [...p.store.values()].some(v => String(v).includes(TOKEN)) || p.url.includes(TOKEN)
    || p.navigations.some(n => n.includes(TOKEN));
  const view = p => p.$('view-mfa');
  const submitMfa = (p, value) => { p.$('mfa-code').value = value; view(p).querySelector('form').dispatch('submit'); };
  const message = p => p.$('mat-message').textContent;
  const eye = p => p.doc.querySelectorAll('.mat-eye').find(b => b.getAttribute('data-target') === 'signin-password');
  // The first-factor password is empty and masked again, eye control included.
  const passwordReset = (p, label) => {
    if (!p.$('signin-password')) return;
    assert.equal(p.$('signin-password').value, '', `${label}: the password field is empty`);
    assert.equal(p.$('signin-password').type, 'password', `${label}: the password field is masked again`);
    assert.equal(eye(p).getAttribute('aria-label'), 'Show password', `${label}: the eye control is reset`);
  };

  async function challenge(options) {
    const p = boot(Object.assign({ storage: { oauth_provider: 'google' } }, options || {}));
    if (input.kind === 'callback') {
      assert.equal(p.completions.length, 1, `${page}: one completion`);
      assert.ok(p.completions[0].opts && p.completions[0].opts.signal, `${page}: the completion carries the attempt signal`);
      await p.resolve(CHALLENGE);
    } else {
      p.$('signin-username').value = 'test-user';
      p.$('signin-password').value = 'first-factor-pw';
      // Review 314296 #1: the person revealed the password before signing in.
      eye(p).click();
      assert.equal(p.$('signin-password').type, 'text', `${page}: Show password reveals the field`);
      p.$('form-signin').dispatch('submit');
      p.$('form-signin').dispatch('submit');
      assert.equal(p.logins.length, 1, `${page}: a repeated submit sends one login`);
      assert.ok(p.logins[0].opts.signal, `${page}: login carries the attempt signal`);
      assert.equal(p.logins[0].opts.group_uuid, '', `${page}: login keeps the page group`);
      await p.settle('login', true, CHALLENGE);
    }
    return p;
  }

  // (1) the challenge opens the shared view; nothing is stored or navigated
  let p = await challenge();
  assert.ok(view(p) && view(p).classList.contains('is-active'), `${page} (1): the MFA view is shown`);
  assert.equal(p.doc.body.classList.contains('mat-oauth-pending'), false, `${page} (1): the pending view ends`);
  assert.equal(p.$('mat-page').hasAttribute('inert'), false, `${page} (1): the page is usable`);
  same(p.doc.activeElement, p.$('mfa-code'), `${page} (1): focus goes to the code field`);
  assert.equal(p.$('mfa-code').getAttribute('autocomplete'), 'one-time-code', `${page} (1): one-time-code autocomplete`);
  assert.equal(p.$('mfa-code').getAttribute('inputmode'), 'numeric', `${page} (1): numeric keypad`);
  assert.equal(p.$('mfa-code').getAttribute('aria-describedby'), 'mfa-sub', `${page} (1): the field is described`);
  assert.ok(p.doc.querySelector('label[for=mfa-code]'), `${page} (1): the field has a label`);
  assert.deepEqual(p.navigations, [], `${page} (1): no redirect without a session`);
  assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (1): no signed-in overlay`);
  assert.ok(!leaks(p), `${page} (1): the MFA token never reaches storage or the URL`);
  passwordReset(p, `${page} (1)`);

  // (2) empty code sends nothing; a code is sent once with the group; success signs in
  submitMfa(p, '  ');
  assert.equal(p.totps.length, 0, `${page} (2): an empty code is not sent`);
  assert.ok(p.$('mat-message').classList.contains('is-error'), `${page} (2): asks for the code`);
  // Review 314296 #6: a value that cannot be an authenticator code is never
  // sent, because the server spends the challenge before comparing.
  assert.equal(p.$('mfa-code').getAttribute('maxlength'), null,
               `${page} (2): no raw length limit that could cut a pasted code (review 314694 #2)`);
  for (const bad of ['12345', '1234567', '12345678', '12 345', '12345a', 'abcdef']) {
    submitMfa(p, bad);
    assert.equal(p.totps.length, 0, `${page} (2): ${JSON.stringify(bad)} is not sent`);
    assert.equal(message(p), 'Authenticator codes are six digits. Check the code and enter it again.',
                 `${page} (2): explains ${JSON.stringify(bad)}: ${message(p)}`);
    assert.equal(p.$('mfa-code').disabled, false, `${page} (2): the same challenge stays usable`);
  }
  submitMfa(p, ' 123 456 ');
  view(p).querySelector('form').dispatch('submit');
  assert.equal(p.totps.length, 1, `${page} (2): double submit sends one verification`);
  assert.equal(p.totps[0].kind, 'verify', `${page} (2): authenticator mode verifies`);
  assert.equal(p.totps[0].token, TOKEN, `${page} (2): with the challenge token`);
  assert.equal(p.totps[0].code, '123456', `${page} (2): with the trimmed code`);
  assert.ok(p.totps[0].opts.signal && 'group_uuid' in p.totps[0].opts, `${page} (2): with the signal and page group`);
  assert.equal(p.$('btn-mfa-mode').disabled, true, `${page} (2): mode switch is disabled while sending`);
  p.$('btn-mfa-mode').click();
  assert.equal(p.$('mfa-code').getAttribute('autocomplete'), 'one-time-code', `${page} (2): mode cannot change mid-request`);
  await p.settle('totp', true, SESSION);
  same(view(p), null, `${page} (2): the view is removed`);
  assert.ok(p.$('mat-overlay').classList.contains('is-visible') || p.$('mat-pending'), `${page} (2): signed in`);
  p.advance(2000);
  assert.deepEqual(p.navigations, ['https://auth.example.test/dashboard'], `${page} (2): goes to the destination once`);
  assert.equal(p.completions.length, input.kind === 'callback' ? 1 : 0, `${page} (2): the OAuth code is never re-posted`);

  // (3) recovery mode uses the same pending challenge
  p = await challenge();
  p.$('btn-mfa-mode').click();
  assert.equal(p.doc.querySelector('label[for=mfa-code]').textContent, 'Recovery code', `${page} (3): recovery label`);
  assert.equal(p.$('mfa-code').getAttribute('inputmode'), 'text', `${page} (3): recovery codes are text`);
  submitMfa(p, 'abcd-efgh');
  assert.deepEqual(p.totps.map(t => [t.kind, t.token, t.code]), [['recover', TOKEN, 'abcd-efgh']],
                   `${page} (3): one recovery request with the same challenge`);

  // (4) a wrong code closes the challenge in place: nothing is retried or
  // started until the person clicks Start over (review 314296 #3).
  const closedInPlace = (p, label) => {
    assert.ok(view(p), `${label}: the closed step stays to explain`);
    assert.ok(message(p).endsWith('Please sign in again.'), `${label}: says to sign in again: ${message(p)}`);
    assert.equal(p.$('btn-mfa-verify').disabled, true, `${label}: Verify is disabled`);
    same(p.doc.activeElement, p.$('btn-mfa-restart'), `${label}: focus goes to Start over`);
    assert.deepEqual(p.begins, [], `${label}: no provider flow starts by itself`);
    assert.deepEqual(p.navigations, [], `${label}: no navigation`);
    p.advance(60000);
    assert.deepEqual(p.begins, [], `${label}: nor after a wait`);
  };
  p = await challenge();
  submitMfa(p, '000000');
  await p.settle('totp', false, { error: 'Invalid code', code: 401 });
  assert.equal(message(p), 'Invalid code. Please sign in again.', `${page} (4): ${message(p)}`);
  closedInPlace(p, `${page} (4)`);
  view(p).querySelector('form').dispatch('submit');
  assert.equal(p.totps.length, 1, `${page} (4): the verification is never retried`);
  const restartBtn = p.$('btn-mfa-restart');
  restartBtn.click();
  restartBtn.click();
  same(view(p), null, `${page} (4): Start over removes the step`);
  if (input.kind === 'callback') {
    assert.deepEqual(p.begins, ['google'], `${page} (4): one click begins exactly one provider flow`);
    assert.equal(p.completions.length, 1, `${page} (4): the authorization code is never re-posted`);
  } else {
    assert.deepEqual(p.begins, [], `${page} (4): a password restart starts no provider flow`);
    assert.notEqual(p.$('view-signin').style.display, 'none', `${page} (4): the sign-in form is back`);
    passwordReset(p, `${page} (4)`);
    assert.equal(p.logins.length, 1, `${page} (4): login is not re-sent`);
  }

  // (4b) a held provider restart belongs to its attempt: a newer sign-in or
  // leaving the page aborts it, and its late answer changes nothing
  // (review 314694 #1). The real begin navigates only while its signal is
  // live; hosted_mfa.js proves that half.
  if (input.kind === 'callback') {
    for (const replace of ['pagehide', 'password']) {
      p = await challenge();
      submitMfa(p, '000000');
      await p.settle('totp', false, { error: 'Invalid code', code: 401 });
      p.$('btn-mfa-restart').click();
      assert.deepEqual(p.begins, ['google'], `${page} (4b ${replace}): one begin`);
      const restartSignal = p.beginOpts[0].signal;
      assert.ok(restartSignal && !restartSignal.aborted, `${page} (4b ${replace}): the begin carries a live signal`);
      if (replace === 'pagehide') {
        p.pagehide();
        p.pageshow(true);
      } else if (p.$('form-signin')) {
        p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
        p.$('form-signin').dispatch('submit');
        assert.equal(p.logins.length, 1, `${page} (4b): the newer password sign-in starts`);
      } else {
        continue;
      }
      assert.ok(restartSignal.aborted, `${page} (4b ${replace}): the older begin is aborted`);
      const before = message(p);
      await p.settle('begin', false, { error: 'Provider unavailable' });
      assert.equal(message(p), before, `${page} (4b ${replace}): a late begin failure shows nothing`);
      if (replace === 'password') {
        await p.settle('login', true, CHALLENGE);
        assert.ok(view(p), `${page} (4b): the newer attempt reaches its own challenge`);
      }
    }
  }

  // (4c) review 314884: Start over holds a Google begin, then the person
  // picks GitHub. Google is aborted: late success or failure changes
  // nothing, and only GitHub navigates, with GitHub stored. Every provider
  // button goes through the same attempt.
  if (input.kind === 'callback') {
    for (const late of ['success', 'failure']) {
      p = await challenge({ providerButtons: ['google', 'github'] });
      submitMfa(p, '000000');
      await p.settle('totp', false, { error: 'Invalid code', code: 401 });
      p.$('btn-mfa-restart').click();
      assert.deepEqual(p.begins, ['google'], `${page} (4c ${late}): Start over begins Google`);
      const googleSignal = p.beginOpts[0].signal;
      p.$('btn-github').click();
      assert.deepEqual(p.begins, ['google', 'github'], `${page} (4c ${late}): GitHub begins`);
      assert.ok(googleSignal.aborted, `${page} (4c ${late}): choosing GitHub aborts the Google begin`);
      const githubSignal = p.beginOpts[1].signal;
      assert.ok(githubSignal && !githubSignal.aborted, `${page} (4c ${late}): GitHub's begin is live`);
      const before = message(p);
      if (late === 'success') await p.settleBegin(0, true, 'https://google.example.test/auth');
      else await p.settleBegin(0, false, { error: 'Provider unavailable' });
      assert.deepEqual(p.navigations, [], `${page} (4c ${late}): the abandoned Google begin never navigates`);
      assert.equal(p.store.has('oauth_provider'), false, `${page} (4c ${late}): nor stores Google`);
      assert.equal(message(p), before, `${page} (4c ${late}): nor shows anything`);
      assert.ok(p.$('btn-github').classList.contains('is-loading'), `${page} (4c ${late}): GitHub is still starting`);
      await p.settleBegin(1, true, 'https://github.example.test/auth');
      assert.deepEqual(p.navigations, ['https://github.example.test/auth'], `${page} (4c ${late}): only GitHub navigates`);
      assert.equal(p.store.get('oauth_provider'), 'github', `${page} (4c ${late}): GitHub is the stored provider`);
    }
    // Button to button: the older button stops spinning when it is replaced.
    p = await challenge({ providerButtons: ['google', 'github'] });
    p.$('btn-google').click();
    p.$('btn-github').click();
    await p.settleBegin(0, true, 'https://google.example.test/auth');
    assert.deepEqual(p.navigations, [], `${page} (4c): a replaced button's begin never navigates`);
    assert.equal(p.$('btn-google').classList.contains('is-loading'), false, `${page} (4c): the replaced button stops spinning`);
    assert.equal(p.$('btn-google').disabled, false, `${page} (4c): and can be chosen again`);
  } else {
    // (4d) a held provider begin, then a password sign-in: the begin is
    // aborted and never navigates.
    p = boot({ providerButtons: ['google'] });
    p.$('btn-google').click();
    const googleSignal = p.beginOpts[0].signal;
    p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
    p.$('form-signin').dispatch('submit');
    assert.ok(googleSignal.aborted, `${page} (4d): a password sign-in aborts the held provider begin`);
    await p.settleBegin(0, true, 'https://google.example.test/auth');
    assert.deepEqual(p.navigations, [], `${page} (4d): the provider never navigates`);
    await p.settle('login', true, CHALLENGE);
    assert.ok(view(p), `${page} (4d): the password attempt reaches its challenge`);
    // Switching to another view is choosing another method too.
    assert.ok(p.$('link-forgot'), `${page} (4d): the rendered page offers Forgot password`);
    p = boot({ providerButtons: ['google'] });
    p.$('btn-google').click();
    p.$('link-forgot').click();
    assert.ok(p.beginOpts[0].signal.aborted, `${page} (4d): another view aborts the held provider begin`);
    await p.settleBegin(0, true, 'https://google.example.test/auth');
    assert.deepEqual(p.navigations, [], `${page} (4d): and it never navigates`);
  }

  // (5) forced password after MFA, on this page, including weak-password retry
  p = await challenge();
  submitMfa(p, '123456');
  await p.settle('totp', true, FORCED);
  assert.ok(view(p), `${page} (5): the challenge view moves on to the password step`);
  same(p.$('mfa-code'), null, `${page} (5): the code field is gone`);
  same(p.doc.activeElement, p.$('mfa-new-password'), `${page} (5): focus goes to the new password`);
  assert.deepEqual(p.navigations, [], `${page} (5): tokenless, so no redirect`);
  p.$('mfa-new-password').value = 'New-pass-13060!';
  p.$('mfa-confirm-password').value = 'different';
  view(p).querySelector('form').dispatch('submit');
  assert.equal(p.forced.length, 0, `${page} (5): mismatched passwords are not sent`);
  p.$('mfa-confirm-password').value = 'New-pass-13060!';
  view(p).querySelector('form').dispatch('submit');
  view(p).querySelector('form').dispatch('submit');
  assert.equal(p.forced.length, 1, `${page} (5): one forced-password request`);
  assert.equal(p.forced[0].token, 'tp:fixture-13060', `${page} (5): with the tp: credential`);
  assert.ok(p.forced[0].opts.signal, `${page} (5): and the attempt signal`);
  await p.settle('forced', false, { error: 'Password is too weak.', code: 400 });
  assert.ok(view(p), `${page} (5): a weak password keeps the step`);
  assert.equal(message(p), 'Password is too weak.', `${page} (5): shows why`);
  p.$('mfa-new-password').value = 'Stronger-pass-13060!';
  p.$('mfa-confirm-password').value = 'Stronger-pass-13060!';
  view(p).querySelector('form').dispatch('submit');
  assert.equal(p.forced.length, 2, `${page} (5): the still-valid credential is used again`);
  assert.equal(p.forced[1].token, 'tp:fixture-13060', `${page} (5): same credential`);
  await p.settle('forced', true, SESSION);
  p.advance(2000);
  assert.deepEqual(p.navigations, ['https://auth.example.test/dashboard'], `${page} (5): finishes sign-in`);
  assert.ok(![...p.store.values()].some(v => String(v).includes('tp:')), `${page} (5): tp: never stored`);

  // (5b) an invalid forced credential restarts
  p = await challenge();
  submitMfa(p, '123456');
  await p.settle('totp', true, FORCED);
  p.$('mfa-new-password').value = 'New-pass-13060!';
  p.$('mfa-confirm-password').value = 'New-pass-13060!';
  view(p).querySelector('form').dispatch('submit');
  await p.settle('forced', false, { error: 'Invalid forced password credential', code: 403 });
  closedInPlace(p, `${page} (5b)`);
  assert.equal(p.$('mfa-new-password').value, '', `${page} (5b): the new password is cleared`);

  // (6) Start over while a verification is in flight: its late success is ignored
  p = await challenge();
  submitMfa(p, '123456');
  p.$('btn-mfa-restart').click();
  same(view(p), null, `${page} (6): Start over removes the view`);
  passwordReset(p, `${page} (6)`);
  await p.settle('totp', true, SESSION);
  p.advance(2000);
  assert.deepEqual(p.navigations, [], `${page} (6): a late verification never navigates`);
  assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (6): nor shows signed in`);
  assert.ok(p.totps[0].opts.signal.aborted, `${page} (6): the abandoned request is aborted`);

  // (7) an expired / unknown-outcome failure restarts the same way
  p = await challenge();
  submitMfa(p, '123456');
  await p.settle('totp', false, new Error('Failed to fetch'));
  closedInPlace(p, `${page} (7)`);

  // (8) an unsupported method fails closed
  p = boot({ storage: { oauth_provider: 'google' } });
  const unsupported = { mfa_required: true, mfa_token: TOKEN, mfa_methods: ['sms', 'passkey'] };
  if (input.kind === 'callback') await p.resolve(unsupported);
  else {
    p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
    p.$('form-signin').dispatch('submit');
    await p.settle('login', true, unsupported);
  }
  assert.ok(view(p), `${page} (8): the view explains`);
  assert.equal(p.$('mfa-code').disabled, true, `${page} (8): no code entry`);
  view(p).querySelector('form').dispatch('submit');
  assert.equal(p.totps.length, 0, `${page} (8): nothing is sent`);
  assert.ok(p.$('mat-message').classList.contains('is-error'), `${page} (8): an error is shown`);
  same(p.doc.activeElement, p.$('btn-mfa-restart'), `${page} (8): focus goes to Start over`);

  // (9) leaving the page drops the in-memory challenge
  p = await challenge();
  p.pagehide();
  same(view(p), null, `${page} (9): pagehide clears the challenge`);
  assert.ok(message(p).includes('sign in again'), `${page} (9): restored pages say to sign in again`);
  passwordReset(p, `${page} (9)`);

  // (9b) leaving after a verified code, before the delayed redirect: the
  // restored page never navigates (review 314296 #2)
  p = await challenge();
  submitMfa(p, '123456');
  await p.settle('totp', true, SESSION);
  p.pagehide();
  p.pageshow(true);
  p.advance(5000);
  assert.deepEqual(p.navigations, [], `${page} (9b): a scheduled redirect dies with the page`);
  assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (9b): no Signed in overlay after restore`);

  // (9c) leaving mid-verification: the held answer is never adopted
  p = await challenge();
  submitMfa(p, '123456');
  p.pagehide();
  assert.ok(p.totps[0].opts.signal.aborted, `${page} (9c): the held verification is aborted`);
  p.pageshow(true);
  await p.settle('totp', true, SESSION);
  p.advance(5000);
  assert.deepEqual(p.navigations, [], `${page} (9c): no navigation`);
  assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (9c): no Signed in overlay`);

  if (input.kind === 'callback') {
    // (10) Start over on the pending view abandons a held completion's challenge
    p = boot({ storage: { oauth_provider: 'google' } });
    p.$('mat-pending-restart').click();
    await p.resolve(CHALLENGE);
    same(view(p), null, `${page} (10): an abandoned completion never opens the challenge`);
  } else {
    // (9d) leaving before the first response: the held login is never adopted
    p = boot();
    p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
    p.$('form-signin').dispatch('submit');
    assert.equal(p.$('btn-signin').disabled, true, `${page} (9d): signing in`);
    p.pagehide();
    assert.ok(p.logins[0].opts.signal.aborted, `${page} (9d): the held login is aborted`);
    p.pageshow(true);
    assert.equal(p.$('btn-signin').disabled, false, `${page} (9d): the restored form is usable`);
    await p.settle('login', true, SESSION);
    p.advance(5000);
    assert.deepEqual(p.navigations, [], `${page} (9d): a late login never navigates`);
    assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (9d): nor shows signed in`);
    await (async () => {
      p = boot();
      p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
      p.$('form-signin').dispatch('submit');
      p.pagehide(); p.pageshow(true);
      await p.settle('login', true, CHALLENGE);
      same(view(p), null, `${page} (9d): a late challenge never opens`);
    })();

    // (9f) review 315000: a held password sign-in, then Forgot password and
    // Back. The abandoned attempt releases Sign In; its late success or
    // failure changes nothing, and a fresh submit sends exactly one new login
    // that the late answer cannot reset, whichever arrives first.
    for (const late of ['success', 'failure']) {
      for (const order of ['late-first', 'fresh-first']) {
        const tag = `${page} (9f ${late} ${order})`;
        p = boot();
        const btn = p.$('btn-signin');
        p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p1';
        p.$('form-signin').dispatch('submit');
        assert.equal(btn.disabled, true, `${tag}: signing in`);
        p.$('link-forgot').click();
        assert.ok(p.logins[0].opts.signal.aborted, `${tag}: Forgot password aborts the held login`);
        p.$('btn-back-signin').click();
        assert.equal(btn.disabled, false, `${tag}: Sign In is usable again after Back`);
        assert.equal(btn.classList.contains('is-loading'), false, `${tag}: and no longer spinning`);
        const storeBefore = JSON.stringify([...p.store.entries()]);
        const settleOld = () => late === 'success'
          ? p.settleLogin(0, true, SESSION)
          : p.settleLogin(0, false, { error: 'Invalid credentials', code: 401 });
        if (order === 'late-first') {
          await settleOld();
          assert.equal(btn.disabled, false, `${tag}: the late answer leaves Sign In usable`);
          assert.equal(message(p), '', `${tag}: the late answer shows nothing`);
        }
        p.$('signin-password').value = 'p2';
        p.$('form-signin').dispatch('submit');
        assert.equal(p.logins.length, 2, `${tag}: the fresh submit sends exactly one new login`);
        assert.equal(p.logins[1].password, 'p2', `${tag}: with the new password`);
        assert.ok(!p.logins[1].opts.signal.aborted, `${tag}: the fresh login is live`);
        assert.equal(btn.disabled, true, `${tag}: Sign In is busy with the fresh login`);
        if (order === 'fresh-first') {
          await settleOld();
          assert.equal(btn.disabled, true, `${tag}: the late answer does not reset the newer submit`);
          assert.ok(btn.classList.contains('is-loading'), `${tag}: which is still spinning`);
          assert.equal(message(p), '', `${tag}: the late answer shows nothing`);
        }
        p.advance(5000);
        assert.deepEqual(p.navigations, [], `${tag}: the late answer never navigates`);
        assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${tag}: nor shows signed in`);
        assert.equal(JSON.stringify([...p.store.entries()]), storeBefore, `${tag}: nor writes storage`);
        await p.settleLogin(1, true, CHALLENGE);
        assert.ok(view(p), `${tag}: the fresh login reaches its challenge`);
        assert.equal(p.logins.length, 2, `${tag}: no further login is sent`);
      }
    }

    // (9e) leaving during the startup session check: nothing late happens
    p = boot({ refresh: 'old-refresh' });
    p.pagehide();
    assert.ok(p.refreshes[0].opts.signal.aborted, `${page} (9e): the held refresh is aborted`);
    p.pageshow(true);
    assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (9e): the checking overlay is gone`);
    await p.settle('refresh', true, SESSION);
    p.advance(5000);
    assert.deepEqual(p.navigations, [], `${page} (9e): a late refresh never navigates`);
    assert.equal(p.logouts.length, 0, `${page} (9e): and never logs out`);

    // (12) a refresh that answers with a challenge is not a session
    // (review 314296 #4): no Signed in, redirect or logout
    for (const answer of [CHALLENGE, FORCED]) {
      p = boot({ refresh: 'old-refresh' });
      await p.settle('refresh', true, answer);
      p.advance(5000);
      assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), `${page} (12): no Signed in overlay`);
      assert.deepEqual(p.navigations, [], `${page} (12): no redirect or handoff`);
      assert.equal(p.logouts.length, 0, `${page} (12): the stored session is not logged out`);
      same(view(p), null, `${page} (12): no challenge step from a session check`);
    }

    // (11) a startup session refresh cannot finish a newer explicit attempt
    p = boot({ refresh: 'old-refresh' });
    assert.equal(p.refreshes.length, 1, `${page} (11): the stored session is checked`);
    p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
    p.$('form-signin').dispatch('submit');
    assert.ok(p.refreshes[0].opts.signal.aborted, `${page} (11): the explicit attempt aborts the check`);
    await p.settle('refresh', true, SESSION);
    p.advance(2000);
    assert.deepEqual(p.navigations, [], `${page} (11): a late refresh never redirects`);
    await p.settle('login', true, CHALLENGE);
    assert.ok(view(p), `${page} (11): the new attempt still reaches its challenge`);
    p = boot({ refresh: 'old-refresh' });
    p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
    p.$('form-signin').dispatch('submit');
    await p.settle('refresh', false, new Error('aborted'));
    assert.equal(p.logouts.length, 0, `${page} (11): an aborted check never logs out`);
  }
  console.log(`hosted MFA scenarios passed: ${page}`);
}

// ---------------------------------------------------------------- #11282
// A stored session is named and offered, never continued silently.
async function continueAsScenarios() {
  const page = input.page;
  const SESSION = { access_token: 'jwt', refresh_token: 'r2' };
  const JANE = { display_name: 'Jane Doe', email: 'jane@example.com', phone_number: '+15550001142' };
  const view = p => p.$('view-continue-as');
  const overlay = p => p.$('mat-overlay').classList.contains('is-visible');
  const main = p => p.doc.querySelector('.mat-main');
  const ownViews = p => main(p).children.filter(el =>
    el.id !== 'mat-message' && el.id !== 'view-continue-as' && !el.classList.contains('mat-header'));
  const answer = (p, user) => {
    p.fetches[0].resolve({ ok: true, json: () => Promise.resolve({ status: true, data: user }) });
    return flush();
  };
  const refreshed = async () => {
    const p = boot({ refresh: 'old-refresh' });
    await p.settle('refresh', true, SESSION);
    return p;
  };
  const prompted = async user => { const p = await refreshed(); await answer(p, user); return p; };

  // (a) the prompt names the account and nothing continues by itself
  let p = await refreshed();
  assert.equal(p.fetches.length, 1, `${page} (a): one account lookup`);
  assert.equal(p.fetches[0].url, 'https://auth.example.test/api/user/me', `${page} (a): asks who this is`);
  assert.equal(p.fetches[0].opts.headers.Authorization, 'Bearer fresh-access', `${page} (a): with the refreshed token`);
  assert.ok(overlay(p), `${page} (a): the checking overlay stays while the name loads`);
  same(view(p), null, `${page} (a): no prompt before the name`);
  await answer(p, JANE);
  p.advance(60000);
  assert.deepEqual(p.navigations, [], `${page} (a): never continues without an answer`);
  assert.ok(!overlay(p), `${page} (a): the overlay is gone`);
  assert.equal(view(p).querySelector('.mat-view-title').textContent, 'Continue as Jane Doe?', `${page} (a): title`);
  assert.equal(view(p).querySelector('.mat-view-sub').textContent, 'j***@example.com', `${page} (a): masked email`);
  assert.ok(ownViews(p).length && ownViews(p).every(el => el.style.display === 'none'), `${page} (a): the form is hidden`);
  same(p.doc.activeElement, p.$('btn-continue-as'), `${page} (a): focus goes to Continue`);
  const everything = p.doc.documentElement.textContent
    + [...p.doc.documentElement.walk()].map(el => [...el.attrs.values()].join(' ')).join(' ');
  assert.ok(!everything.includes('jane@example.com'), `${page} (a): the full email never reaches the page`);
  assert.ok(!everything.includes('5550001142'), `${page} (a): nor the phone number`);
  assert.ok(![...p.store.values()].some(v => String(v).includes('jane@')) && !p.url.includes('jane'),
            `${page} (a): nor storage or the URL`);
  assert.equal(p.logouts.length, 0, `${page} (a): nothing is logged out`);

  // (b) Continue goes on as the check used to, once
  p.$('btn-continue-as').click();
  p.$('btn-continue-as').click();
  assert.ok(overlay(p), `${page} (b): overlay`);
  assert.equal(p.$('mat-overlay-title').textContent, 'Signed in!', `${page} (b): signed in`);
  p.advance(799);
  assert.deepEqual(p.navigations, [], `${page} (b): not before 800 ms`);
  p.advance(5000);
  assert.deepEqual(p.navigations, ['https://auth.example.test/dashboard'], `${page} (b): one navigation`);
  assert.equal(p.logouts.length, 0, `${page} (b): no logout`);

  // (b2) leaving right after Continue: the restored prompt is usable
  p = await prompted(JANE);
  p.$('btn-continue-as').click();
  p.pagehide();
  p.pageshow(true);
  p.advance(5000);
  assert.deepEqual(p.navigations, [], `${page} (b2): the scheduled redirect dies with the page`);
  assert.equal(p.$('btn-continue-as').disabled, false, `${page} (b2): Continue is usable again`);

  // (c) another account forgets the session and shows the form
  p = await prompted(JANE);
  p.$('btn-continue-other').click();
  p.advance(5000);
  assert.equal(p.logouts.length, 1, `${page} (c): one logout`);
  same(view(p), null, `${page} (c): the prompt is removed`);
  assert.ok(ownViews(p).every(el => el.style.display !== 'none'), `${page} (c): the form is back`);
  assert.equal(p.doc.activeElement.tagName, 'INPUT', `${page} (c): focus goes to a field`);
  assert.ok(main(p).querySelector('.mat-view.is-active').contains(p.doc.activeElement), `${page} (c): in the active view`);
  assert.deepEqual(p.navigations, [], `${page} (c): no navigation`);

  // (d) no name: still asks, never continues or logs out
  const failures = {
    network: p => p.fetches[0].reject(new Error('Failed to fetch')),
    refused: p => p.fetches[0].resolve({ ok: false, status: 401, json: () => Promise.resolve({ data: JANE }) }),
    malformed: p => p.fetches[0].resolve({ ok: true, json: () => Promise.reject(new Error('not JSON')) }),
    nameless: p => p.fetches[0].resolve({ ok: true, json: () => Promise.resolve({ data: { display_name: '  ', email: 'jane@example.com' } }) }),
  };
  for (const [label, fail] of Object.entries(failures)) {
    p = await refreshed();
    fail(p);
    await flush();
    p.advance(5000);
    assert.ok(view(p), `${page} (d ${label}): still asks`);
    assert.equal(view(p).querySelector('.mat-view-title').textContent,
                 'Continue with the account saved in this browser?', `${page} (d ${label}): generic title`);
    same(view(p).querySelector('.mat-view-sub'), null, `${page} (d ${label}): no hint line`);
    assert.deepEqual(p.navigations, [], `${page} (d ${label}): no navigation`);
    assert.equal(p.logouts.length, 0, `${page} (d ${label}): no logout`);
  }
  p.$('btn-continue-as').click();
  p.advance(800);
  assert.equal(p.navigations.length, 1, `${page} (d): Continue still works`);

  // (e) markup in the name is text; a long name is cut
  p = await prompted({ display_name: '<img src=x onerror=alert(1)>', email: 'x@example.com' });
  assert.equal(view(p).querySelector('.mat-view-title').textContent,
               'Continue as <img src=x onerror=alert(1)>?', `${page} (e): shown as text`);
  same(view(p).querySelector('img'), null, `${page} (e): no element is created`);
  p = await prompted({ display_name: 'n'.repeat(200) });
  assert.equal(view(p).querySelector('.mat-view-title').textContent, `Continue as ${'n'.repeat(80)}?`, `${page} (e): cut to 80`);

  // (f) phone-only account
  p = await prompted({ display_name: 'Swift Otter', email: null, phone_number: '+15550001142' });
  assert.equal(view(p).querySelector('.mat-view-sub').textContent, 'phone ending 42', `${page} (f): phone hint`);

  // (g) a late name changes nothing
  p = await refreshed();
  p.pagehide();
  assert.ok(p.fetches[0].opts.signal.aborted, `${page} (g): leaving aborts the lookup`);
  p.pageshow(true);
  await answer(p, JANE);
  p.advance(5000);
  same(view(p), null, `${page} (g): no prompt after leaving`);
  assert.deepEqual(p.navigations, [], `${page} (g): no navigation`);
  assert.equal(p.logouts.length, 0, `${page} (g): no logout`);
  if (p.$('form-signin')) {
    p = await refreshed();
    p.$('signin-username').value = 'u'; p.$('signin-password').value = 'p';
    p.$('form-signin').dispatch('submit');
    await answer(p, JANE);
    p.advance(5000);
    same(view(p), null, `${page} (g): no prompt over an explicit sign-in`);
    assert.deepEqual(p.navigations, [], `${page} (g): nor a navigation`);
  }

  // (h) landings that never check the stored session
  const base = 'https://auth.example.test' + new URL(input.url).pathname;
  for (const [label, options] of Object.entries({
    'sign-in link': { url: base + '?token=ml:x', refresh: 'old-refresh' },
    'provider return': { url: base + '?code=c&state=s', refresh: 'old-refresh' },
    'group session': { refresh: 'old-refresh', tokenType: 'grouptoken' },
    'no stored session': {},
  })) {
    p = boot(options);
    await flush();
    p.advance(5000);
    assert.equal(p.refreshes.length, 0, `${page} (h ${label}): no refresh`);
    assert.equal(p.fetches.length, 0, `${page} (h ${label}): no lookup`);
    same(view(p), null, `${page} (h ${label}): no prompt`);
    assert.equal(p.logouts.length, 0, `${page} (h ${label}): no logout`);
  }
  // force_reauth and signed_out are decided by the server's render.
  for (const [label, scripts] of Object.entries(input.variants)) {
    p = boot({ refresh: 'old-refresh', scripts });
    await flush();
    p.advance(5000);
    assert.equal(p.refreshes.length + p.fetches.length, 0, `${page} (h ${label}): no refresh or lookup`);
    same(view(p), null, `${page} (h ${label}): no prompt`);
    assert.equal(p.logouts.length, label === 'signed_out' ? 1 : 0, `${page} (h ${label}): logouts`);
  }
  console.log(`continue-as scenarios passed: ${page}`);
}

// Review of #11282: every case runs, so a failure lists all that broke.
async function runCases(label, cases) {
  const failed = [];
  for (const [name, run] of Object.entries(cases)) {
    try { await run(); } catch (error) { failed.push(`${name}: ${error && error.message || error}`); }
  }
  const total = Object.keys(cases).length;
  if (failed.length) {
    console.error(`${input.page} ${label}: ${failed.length} of ${total} cases failed\n- ${failed.join('\n- ')}`);
    process.exitCode = 1;
  } else {
    console.log(`${label} cases passed: ${input.page} ${total}`);
  }
}

const promptTitle = p => p.$('view-continue-as') && p.$('view-continue-as').querySelector('.mat-view-title').textContent;
const answerLookup = (p, i, user) => {
  p.fetches[i].resolve({ ok: !!user, json: () => Promise.resolve({ status: true, data: user }) });
  return flush();
};
async function promptFor(user, options) {
  const p = boot({ refresh: 'old-refresh', ...options });
  await p.settle('refresh', true, { access_token: 'jwt', refresh_token: 'r2' });
  await answerLookup(p, 0, user);
  return p;
}

// The page names account A; another tab then changes the stored session.
function sessionChangedCases() {
  const A = { display_name: 'Account A', email: 'a@example.com' };
  const B = { display_name: 'Account B', email: 'b@example.com' };
  const SAME = 'https://auth.example.test/dashboard', CROSS = 'https://app.example.net/home';
  const base = 'https://auth.example.test' + new URL(input.url).pathname;
  const cases = {};
  const went = p => p.navigations.length + p.handoffs.length;
  const arrived = (p, dest, auth) => {
    if (dest === SAME) {
      assert.deepEqual([p.navigations, p.handoffs], [[SAME], []], 'one same-site navigation');
    } else {
      assert.deepEqual([p.navigations, p.handoffs], [[], [{ target: CROSS, auth }]], 'one handoff, for the account shown');
    }
  };
  for (const [site, dest] of [['same-site', SAME], ['cross-site', CROSS]]) {
    const open = async user => {
      const session = { auth: 'Bearer A' };
      const p = await promptFor(user, { session, url: base + '?redirect=' + encodeURIComponent(dest) });
      return { p, session };
    };
    const cont = p => p.$('btn-continue-as').click();
    const when = {
      'before the click': (p, change) => { change(); cont(p); },
      'during the wait': (p, change) => { cont(p); p.advance(799); change(); p.advance(1); },
    };
    cases[`${site}, unchanged`] = async () => {
      const { p } = await open(A);
      assert.equal(promptTitle(p), 'Continue as Account A?');
      cont(p); p.advance(5000);
      arrived(p, dest, 'Bearer A');
      assert.equal(p.fetches.length, 1, 'asked once');
    };
    for (const [moment, act] of Object.entries(when)) {
      for (const [prompt, user] of [['named', A], ['generic', null]]) {
        cases[`${site}, ${prompt} prompt, replaced ${moment}`] = async () => {
          const { p, session } = await open(user);
          act(p, () => { session.auth = 'Bearer B'; });
          p.advance(5000);
          assert.equal(went(p), 0, 'must not continue as the other account');
          assert.equal(p.fetches.length, 2, 'the session now stored is looked up');
          assert.equal(p.fetches[1].opts.headers.Authorization, 'Bearer B', 'with its own token');
          assert.ok(p.$('mat-overlay').classList.contains('is-visible'), 'the overlay covers the form meanwhile');
          assert.equal(p.$('mat-overlay-title').textContent, 'Checking session\u2026', 'and no longer says "Signed in!"');
          await answerLookup(p, 1, B);
          p.advance(5000);
          assert.equal(promptTitle(p), 'Continue as Account B?', 'the prompt names the new account');
          assert.equal(p.doc.querySelectorAll('.mat-view-title').filter(el => /^Continue (as|with)/.test(el.textContent)).length, 1, 'one prompt');
          assert.equal(went(p), 0, 'and waits for an answer');
          assert.equal(p.logouts.length, 0, 'nothing is logged out');
          cont(p); p.advance(5000);
          arrived(p, dest, 'Bearer B');
        };
      }
      for (const [label, change] of [
        ['removed', s => { s.auth = null; }],
        ['replaced by a group session', s => { s.auth = 'grouptoken gt1'; s.type = 'grouptoken'; }],
      ]) {
        cases[`${site}, ${label} ${moment}`] = async () => {
          const { p, session } = await open(A);
          act(p, () => change(session));
          await flush();
          p.advance(5000);
          assert.equal(went(p), 0, 'must not continue');
          assert.equal(promptTitle(p), null, 'the prompt is gone');
          assert.ok(!p.$('mat-overlay').classList.contains('is-visible'), 'no overlay over the form');
          assert.ok(p.doc.querySelector('.mat-main').children
            .filter(el => el.id !== 'mat-message').every(el => el.style.display !== 'none'), 'the form is back');
          assert.equal(p.doc.activeElement.tagName, 'INPUT', 'focus goes to the form');
          assert.equal(p.logouts.length, 0, 'nothing is logged out');
        };
      }
    }
  }
  cases['another account, after being asked again'] = async () => {
    const session = { auth: 'Bearer A' };
    const p = await promptFor(A, { session });
    session.auth = 'Bearer B';
    p.$('btn-continue-as').click();
    await answerLookup(p, 1, B);
    p.$('btn-continue-other').click();
    p.advance(5000);
    assert.equal(p.logouts.length, 1, 'one logout');
    assert.equal(promptTitle(p), null, 'the prompt is gone');
    assert.ok(p.doc.querySelector('.mat-main').children
      .filter(el => el.id !== 'mat-message').every(el => el.style.display !== 'none'), 'the form is back');
    assert.equal(went(p), 0, 'no navigation');
  };
  return cases;
}

// A display name that spells out the email or phone number is not shown.
function contactNameCases() {
  const email = 'jane@example.com', phone_number = '+15550001142';
  const MASKED = 'Continue as j***@example.com?', PHONE = 'Continue as phone ending 42?';
  const table = {
    'the email': [{ display_name: email, email }, MASKED],
    'the email in another case, inside text': [{ display_name: 'Me (JANE@Example.com)', email }, MASKED],
    'the email across the 80-character cut': [{ display_name: 'n'.repeat(66) + email + 'zzz', email }, MASKED],
    'the phone number': [{ display_name: phone_number, email: null, phone_number }, PHONE],
    'the phone number, formatted': [{ display_name: 'Call +1 (555) 000-1142', email: null, phone_number }, PHONE],
    'the phone number without its country code': [{ display_name: '555-000-1142', email: null, phone_number }, PHONE],
    'the phone number after another digit': [{ display_name: 'Team 2 (555) 000-1142', email: null, phone_number }, PHONE],
    'the phone number before another digit': [{ display_name: '555-000-1142 ext 3', email: null, phone_number }, PHONE],
    'the phone number between other digits': [{ display_name: '2 (555) 000-1142 ext 3', email: null, phone_number }, PHONE],
    'the phone number, on an account with an email': [{ display_name: '1.555.000.1142', email, phone_number }, MASKED],
    'an ordinary name with a few digits': [{ display_name: 'Jane 1142', email, phone_number }, 'Continue as Jane 1142?', 'j***@example.com'],
  };
  const cases = {};
  for (const [name, [user, title, sub]] of Object.entries(table)) {
    cases[name] = async () => {
      const p = await promptFor(user);
      assert.equal(promptTitle(p), title);
      const line = p.$('view-continue-as').querySelector('.mat-view-sub');
      assert.equal(line ? line.textContent : null, sub || null, 'the second line');
    };
  }
  return cases;
}
