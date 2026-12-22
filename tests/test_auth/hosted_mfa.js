// #13060: run the real hosted client in a browser-shaped VM against a fake
// transport and storage. Prints {calls, writes, stored, result, error} as JSON.
// No network, provider or real credential is used; every response is synthetic.
const fs = require('node:fs');
const vm = require('node:vm');

const scenario = process.argv[3];
const calls = [];
const writes = [];
const stored = new Map([
    // An earlier session the new attempt must neither overwrite nor clear
    // until it actually completes.
    ['access_token', 'old-access'],
    ['refresh_token', 'old-refresh'],
    ['token_type', 'bearer'],
]);

const CHALLENGE = { mfa_required: true, mfa_token: 'synthetic-mfa', mfa_methods: ['totp'], expires_in: 300 };
const SESSION = { access_token: 'new-access', refresh_token: 'new-refresh', user: { id: 1 } };
const FORCED = { requires_password_change: true, forced_password_token: 'tp:synthetic', user: { id: 1 } };

// What each scenario's server answers, by URL suffix. `wrap` false sends the
// data without the {status, data} envelope.
function answer(url) {
    const s = scenario;
    if (url.includes('/oauth/') && url.endsWith('/complete')) {
        if (s === 'oauth-failed') return { body: { status: false, error: 'Provider refused', code: 400 } };
        if (s === 'oauth-bare') return { body: CHALLENGE };
        if (s === 'oauth-session') return { body: { status: true, data: SESSION } };
        if (s === 'oauth-email') return { body: { status: true, data: { email_verification_required: true, pending_token: 'p', email: 'e@example.test', provider: 'microsoft' } } };
        if (s === 'oauth-unsupported') return { body: { status: true, data: { mfa_required: true, mfa_token: 'synthetic-mfa', mfa_methods: ['sms'] } } };
        return { body: { status: true, data: CHALLENGE } };
    }
    if (url.endsWith('/api/login')) {
        if (s === 'login-failed-envelope') return { body: { status: false, error: 'Nope', code: 401 } };
        return { body: { status: true, data: CHALLENGE } };
    }
    if (url.endsWith('/totp/verify') || url.endsWith('/totp/recover') || url.endsWith('/custom/verify') || url.endsWith('/custom/recover')) {
        if (s === 'verify-forced') return { body: { status: true, data: FORCED } };
        if (s === 'verify-malformed') return { body: { status: true, data: {} } };
        // Review 314296 #5: a truthy non-string token, a blank one, and a
        // valid access token paired with a malformed refresh token.
        if (s === 'verify-object-token') return { body: { status: true, data: { access_token: { a: 1 }, refresh_token: 'new-refresh' } } };
        if (s === 'verify-blank-token') return { body: { status: true, data: { access_token: '   ', refresh_token: 'new-refresh' } } };
        if (s === 'verify-object-refresh') return { body: { status: true, data: { access_token: 'new-access', refresh_token: { r: 1 } } } };
        if (s === 'verify-blank-refresh') return { body: { status: true, data: { access_token: 'new-access', refresh_token: ' ' } } };
        if (s === 'verify-failed-envelope') return { body: { status: false, error: 'Invalid code', code: 401 } };
        if (s === 'verify-wrong') return { ok: false, body: { status: false, error: 'Invalid code', code: 401 } };
        return { body: { status: true, data: SESSION } };
    }
    if (url.endsWith('/auth/password/forced')) return { body: { status: true, data: SESSION } };
    if (url.includes('/oauth/google/begin')) return { body: { status: true, data: { auth_url: 'https://provider.example.test/authorize' } } };
    if (url.endsWith('/refresh_token')) {
        // Review 314296 #4: a refresh answered with a challenge stores nothing.
        if (s === 'refresh-mfa') return { body: { status: true, data: CHALLENGE } };
        if (s === 'refresh-forced') return { body: { status: true, data: FORCED } };
        return { body: { status: true, data: SESSION } };
    }
    return { ok: false, body: { status: false, error: 'unexpected ' + url } };
}

const pending = [];
const session = {};
const context = {
    console, URLSearchParams, Promise, setTimeout,
    AbortController,
    sessionStorage: { setItem: (k, v) => { session[k] = String(v); }, getItem: k => (k in session ? session[k] : null), removeItem: k => { delete session[k]; } },
    localStorage: {
        getItem: key => (stored.has(key) ? stored.get(key) : null),
        setItem: (key, value) => { writes.push(['set', key]); stored.set(key, String(value)); },
        removeItem: key => { writes.push(['remove', key]); stored.delete(key); },
    },
    window: {
        location: { origin: 'https://auth.example.test', pathname: '/login', search: '?code=oauth-code&state=oauth-state', href: '' },
        MojoBouncer: { getToken: () => 'test-bouncer', getDuid: () => 'test-device' },
    },
    fetch: (url, options) => {
        calls.push({ url, body: options && options.body ? JSON.parse(options.body) : null, signal: !!(options && options.signal) });
        const a = answer(url);
        const response = { ok: a.ok !== false, json: async () => a.body };
        if (scenario.endsWith('-held') || scenario.startsWith('begin-')) {
            // Hold the response so the scenario can abort before it is adopted.
            return new Promise(resolve => pending.push(() => resolve(response)));
        }
        return Promise.resolve(response);
    },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);

async function run(auth) {
    const brand = { group_uuid: 'test-brand-13060' };
    switch (scenario) {
    case 'oauth-google': case 'oauth-apple': case 'oauth-github': case 'oauth-microsoft':
        return auth.completeOAuthLogin(scenario.slice(6));
    case 'oauth-bare': case 'oauth-failed': case 'oauth-session': case 'oauth-email': case 'oauth-unsupported':
        return auth.completeOAuthLogin('google');
    case 'login': case 'login-failed-envelope':
        return auth.login('test-user', 'pw', brand);
    case 'verify': case 'verify-forced': case 'verify-malformed': case 'verify-failed-envelope': case 'verify-wrong':
    case 'verify-object-token': case 'verify-blank-token': case 'verify-object-refresh': case 'verify-blank-refresh':
        return auth.verifyTotp('synthetic-mfa', '123456', brand);
    case 'begin-aborted': case 'begin-live': {
        // Review 314694 #1: a begin abandoned while its reply is held never
        // navigates; a live one does.
        const c = new AbortController();
        const p = auth.startOAuthLogin('google', undefined, { signal: c.signal });
        await new Promise(r => setTimeout(r, 5));
        if (scenario === 'begin-aborted') c.abort();
        pending.splice(0).forEach(release => release());
        try { await p; } finally { calls.push({ navigated: context.window.location.href, provider: session.oauth_provider || null }); }
        return { navigated: context.window.location.href, provider: session.oauth_provider || null };
    }
    case 'refresh-mfa': case 'refresh-forced':
        return auth.refreshToken();
    case 'verify-plain':
        return auth.verifyTotp('synthetic-mfa', '123456');
    case 'recover':
        return auth.recoverTotp('synthetic-mfa', 'abcd-efgh', brand);
    case 'verify-override':
        auth.init({ baseURL: 'https://auth.example.test', endpoints: { totpVerify: '/custom/verify', totpRecover: '/custom/recover' } });
        await auth.verifyTotp('synthetic-mfa', '123456');
        return auth.recoverTotp('synthetic-mfa', 'abcd-efgh');
    case 'verify-aborted-before': {
        const c = new AbortController();
        c.abort();
        return auth.verifyTotp('synthetic-mfa', '123456', { signal: c.signal });
    }
    case 'verify-held': case 'recover-held': case 'forced-held': case 'login-held': case 'oauth-held': case 'refresh-held': {
        const c = new AbortController();
        const kind = scenario.slice(0, -5);
        const p = {
            verify: () => auth.verifyTotp('synthetic-mfa', '123456', { signal: c.signal }),
            recover: () => auth.recoverTotp('synthetic-mfa', 'abcd-efgh', { signal: c.signal }),
            forced: () => auth.completeForcedPassword('tp:synthetic', 'New-pass-13060!', { signal: c.signal }),
            login: () => auth.login('test-user', 'pw', { signal: c.signal }),
            oauth: () => auth.completeOAuthLogin('google', { signal: c.signal }),
            refresh: () => auth.refreshToken({ signal: c.signal }),
        }[kind]();
        // Let the request go out, then abandon the attempt and release a
        // successful answer: it must not be adopted.
        await new Promise(r => setTimeout(r, 5));
        c.abort();
        pending.splice(0).forEach(release => release());
        return p;
    }
    default:
        throw new Error('unknown scenario ' + scenario);
    }
}

(async () => {
    const auth = context.MojoAuth;
    auth.init({ baseURL: 'https://auth.example.test' });
    let result = null;
    let error = null;
    try {
        result = await run(auth);
    } catch (e) {
        error = (e && (e.message || e.error)) || String(e);
    }
    process.stdout.write(JSON.stringify({
        calls, writes, result: result === undefined ? null : result, error,
        stored: Object.fromEntries(stored),
    }));
})().catch(e => { console.error(e); process.exitCode = 1; });
