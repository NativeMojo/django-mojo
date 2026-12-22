"""Opt-in real-Chrome proof for the OAuth callback pending view (#8579).

The node harness (oauth_callback_pending.js) proves the state machine; this
proves what a person actually sees. A stub server serves the rendered callback
page with its real CSP and the real account static files, and holds the
`/complete` POST until the test releases it. A probe installed before any page
script samples every animation frame from the first one: the sign-in form must
never be displayed, and focus never inside it, until the person asks for it.

Set MOJO_BOUNCER_CHROME to an installed Chrome executable (as for
test_bouncer_recovery.browser); the harness never downloads a browser.
"""
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from testit import helpers as th

TESTIT_TIER = "extended"
ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / 'mojo/apps/account/static/account'
CALLBACK = '/auth?code=browser-code-8579&state=browser-state-8579&redirect=%2Fdashboard'

PROBE = r"""
(function () {
  if (location.search.indexOf('code=') !== -1) sessionStorage.setItem('oauth_provider', 'google');
  var p = window.__probe = {frames: 0, formShown: 0, focusInForm: 0, states: []};
  var watching = false;
  function record(state) {
    if (!window.__endedByUser && p.states[p.states.length - 1] !== state) p.states.push(state);
  }
  function tick() {
    var form = document.getElementById('mat-page');
    var view = document.getElementById('mat-pending');
    // States are recorded on every attribute change, not per frame: under load
    // the redirect state can be replaced by the navigation before a frame paints.
    if (view && !watching) {
      watching = true;
      record(view.getAttribute('data-state'));
      new MutationObserver(function () { record(view.getAttribute('data-state')); })
        .observe(view, {attributes: true, attributeFilter: ['data-state']});
    }
    if (form && !window.__endedByUser) {
      p.frames++;
      if (getComputedStyle(form).display !== 'none') p.formShown++;
      if (form.contains(document.activeElement)) p.focusInForm++;
    }
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
  // Keep the callback page's record across the navigation to the destination.
  addEventListener('pagehide', function () {
    if (document.getElementById('mat-pending')) sessionStorage.setItem('__probe', JSON.stringify(p));
  });
})();
"""


def _render(query, page_mode='login'):
    import objict
    from urllib.parse import parse_qsl, urlsplit
    from django.test import RequestFactory
    from mojo.apps.account.rest.bouncer.views import _serve_login
    params = dict(parse_qsl(urlsplit(query).query))
    request = RequestFactory().get('/auth' if page_mode == 'login' else '/register', params, HTTP_HOST='127.0.0.1', HTTP_USER_AGENT='Mozilla/5.0')
    request.DATA = objict.objict(params)
    request.muid = 'oauth-pending-browser'
    request.msid = request.mtab = request.duid = ''
    request.ip = '127.0.0.1'
    request.user_agent = 'Mozilla/5.0'

    response = _serve_login(request, page_mode=page_mode)
    return response.content, response['Content-Security-Policy']


@th.django_unit_test("real Chrome: the callback landing never shows the form while sign-in completes")
def test_callback_pending_in_chrome(opts):
    from test_account.test_admin_security_browser import _port, _json, _new_page, _stop

    executable = os.environ.get('MOJO_BOUNCER_CHROME', '')
    assert executable and Path(executable).is_file(), \
        "MOJO_BOUNCER_CHROME must select an installed Chrome executable"
    callback_html, callback_csp = _render(CALLBACK)
    # Shorten the slow threshold in this test-owned copy only, so the slow
    # state is reachable in a second rather than fifteen.
    fast_html = callback_html.replace(b'PENDING_SLOW_MS = 15000', b'PENDING_SLOW_MS = 1200')
    assert fast_html != callback_html, "the rendered page must carry PENDING_SLOW_MS = 15000"
    state = {'html': callback_html, 'posts': [], 'release': threading.Event(),
             'outcome': 'success', 'missing_script': False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, kind, csp=None):
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            if csp:
                self.send_header('Content-Security-Policy', csp)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path.startswith('/api/account/static/'):
                name = path.rsplit('/', 1)[-1]
                asset = STATIC / name
                if not asset.is_file() or (state['missing_script'] and name == 'mojo-auth.js'):
                    return self._send(404, b'not found', 'text/plain')
                kind = 'text/css' if name.endswith('.css') else 'application/javascript'
                return self._send(200, asset.read_bytes(), kind)
            if path == '/auth':
                return self._send(200, state['html'], 'text/html; charset=utf-8', callback_csp)
            if path == '/dashboard':
                return self._send(200, b'<h1>Destination reached</h1>', 'text/html')
            return self._send(404, b'not found', 'text/plain')

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
            state['posts'].append((self.path, body))
            if self.path.endswith('/complete'):
                state['release'].wait(20)
                if state['outcome'] == 'success':
                    payload = {'status': True, 'data': {
                        'access_token': 'browser.access.token', 'refresh_token': 'browser-refresh',
                        'user': {'display_name': 'Ian Starnes'}}}
                    return self._send(200, json.dumps(payload).encode(), 'application/json')
                payload = {'status': False, 'code': 401,
                           'error': 'Your sign-in expired before it could be completed.'}
                return self._send(401, json.dumps(payload).encode(), 'application/json')
            return self._send(404, b'{}', 'application/json')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    chrome = page = None

    def land(html=callback_html, outcome='success', missing_script=False):
        state.update(html=html, outcome=outcome, missing_script=missing_script, posts=[])
        state['release'] = threading.Event()
        page.failures.clear()
        page.call('Page.navigate', {'url': origin + CALLBACK})
        page.wait("!!document.getElementById('mat-pending') && !!window.__probe && __probe.frames > 3",
                  'the pending view')

    def probe():
        return page.evaluate("JSON.parse(JSON.stringify(window.__probe))")

    def left_behind():
        # The callback page's probe record, saved as it navigated away.
        return page.evaluate("JSON.parse(sessionStorage.getItem('__probe') || 'null')")

    def completes():
        return [p for p, _ in state['posts'] if p.endswith('/complete')]

    def page_errors():
        # Resource 404s (favicon, manifest) are the stub server's, not the page's.
        return [f for f in page.failures
                if 'Failed to load resource' not in f and 'Manifest fetch' not in f]

    try:
        with tempfile.TemporaryDirectory(prefix='oauth-pending-') as profile:
            port = _port()
            chrome = subprocess.Popen([
                executable, '--headless=new', '--no-first-run', '--no-default-browser-check',
                '--disable-gpu', '--disable-background-networking',
                '--remote-debugging-address=127.0.0.1', f'--remote-debugging-port={port}',
                f'--user-data-dir={profile}', 'about:blank',
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _json(f'http://127.0.0.1:{port}/json/version', time.monotonic() + 10)
            page = _new_page(port, 'about:blank')
            page.call('Page.addScriptToEvaluateOnNewDocument', {'source': PROBE})

            # 1. Held completion, then success: pending -> success -> redirect -> destination.
            land()
            assert page.evaluate("document.getElementById('mat-pending').getAttribute('data-state')==='pending'"), \
                "a held completion must show the pending state"
            assert page.evaluate("!location.search.includes('code=') && location.search.includes('redirect=')"), \
                "code/state must leave the visible URL while the destination stays"
            assert page.evaluate("getComputedStyle(document.getElementById('mat-pending')).position==='fixed'"), \
                "the theme stylesheet must lay the pending view out full screen"
            time.sleep(0.4)
            assert len(completes()) == 1, f"one completion POST while held, got {completes()}"
            state['release'].set()
            page.wait("location.pathname==='/dashboard'", 'the destination after success')
            assert len(completes()) == 1, "success must post the code exactly once"
            seen = left_behind()
            assert seen and seen['states'] == ['pending', 'success', 'redirect'], \
                f"the callback page must play pending -> success -> redirect: {seen}"
            assert seen['formShown'] == 0 and seen['focusInForm'] == 0, \
                f"the form must never paint on the way to the destination: {seen}"

            # 2. Held completion, then a refusal; the form only returns when asked for.
            land(outcome='refused')
            state['release'].set()
            page.wait("document.getElementById('mat-pending').getAttribute('data-state')==='failure'", 'the failure state')
            seen = probe()
            assert page.evaluate("document.activeElement.id==='mat-pending-retry'"), \
                "a refusal must focus Try again"
            assert page.evaluate("document.getElementById('mat-pending-sub').textContent.includes('expired')"), \
                "a refusal must show the server message"
            page.evaluate("window.__endedByUser=true;document.getElementById('mat-pending-other').click();true")
            assert page.evaluate("getComputedStyle(document.getElementById('mat-page')).display!=='none' && "
                                 "!document.getElementById('mat-page').inert && "
                                 "getComputedStyle(document.getElementById('mat-pending')).display==='none'"), \
                "Use a different sign-in method must restore a usable form"
            assert page.evaluate("document.getElementById('mat-page').contains(document.activeElement) && "
                                 "document.activeElement.matches('input, button')"), \
                "focus must move into the restored form"
            assert len(completes()) == 1, "a refusal must never be replayed"
            assert seen['formShown'] == 0 and seen['focusInForm'] == 0, \
                f"the form must stay hidden and unfocused until asked for: {seen}"
            assert not page_errors(), f"the refusal path must not raise: {page_errors()}"

            # 3. Slow, then a late success still signs in.
            land(html=fast_html)
            page.wait("document.getElementById('mat-pending').getAttribute('data-state')==='slow'", 'the slow state')
            assert page.evaluate("(()=>{const a=document.querySelector('.mat-pending-slow-actions');"
                                 "const s=getComputedStyle(a);return s.display!=='none'&&s.visibility==='visible'})()"), \
                "the slow state must show Start over"
            state['release'].set()
            page.wait("location.pathname==='/dashboard'", 'the destination after a late success')
            assert len(completes()) == 1, "a late success must still post once"
            seen = left_behind()
            assert seen and seen['states'] == ['pending', 'slow', 'success', 'redirect'], \
                f"a late result must go pending -> slow -> success -> redirect: {seen}"
            assert seen['formShown'] == 0 and seen['focusInForm'] == 0, \
                f"the form must never paint while slow: {seen}"

            # 4. mojo-auth.js missing: only the pending view ever renders.
            land(missing_script=True)
            time.sleep(1.0)
            seen = probe()
            assert seen['states'] == ['pending'], f"without the auth script the view must stay pending: {seen}"
            assert not completes(), "without the auth script nothing is posted"
            assert page.evaluate("(()=>{const s=getComputedStyle(document.querySelector('.mat-pending-slow-actions'));"
                                 "return s.visibility==='hidden' && s.animationDelay==='15s'})()"), \
                "the no-script Start over must wait for the 15s CSS reveal"
            assert page.evaluate("document.getElementById('mat-pending-restart').getAttribute('href').startsWith('/auth')"), \
                "Start over must stay a working link without script"

            seen = probe()
            assert seen['formShown'] == 0 and seen['focusInForm'] == 0, \
                f"the form must never paint while sign-in completes: {seen}"
    finally:
        if page:
            page.close()
        _stop(chrome)
        server.shutdown()
        server.server_close()


MFA_SHOTS = Path(os.environ.get('MOJO_MFA_SHOTS', tempfile.gettempdir())) / 'hosted-mfa-13060'
MFA_TOKEN = 'mfa-browser-' + 'c' * 24
CHALLENGE = {'mfa_required': True, 'mfa_token': MFA_TOKEN, 'mfa_methods': ['totp'], 'expires_in': 300}
SESSION = {'access_token': 'browser.mfa.access', 'refresh_token': 'browser-mfa-refresh',
           'user': {'display_name': 'MFA Person'}}
FORCED = {'requires_password_change': True, 'forced_password_token': 'tp:browser-13060',
          'user': {'display_name': 'MFA Person'}}


@th.django_unit_test("#13060 real Chrome: hosted MFA on login and registration, at desktop and phone widths")
def test_hosted_mfa_in_chrome(opts):
    """Synthetic responses only: no real provider, origin or credentials."""
    from test_account.test_admin_security_browser import _port, _json, _new_page, _stop

    executable = os.environ.get('MOJO_BOUNCER_CHROME', '')
    assert executable and Path(executable).is_file(), \
        "MOJO_BOUNCER_CHROME must select an installed Chrome executable"
    pages = {
        '/auth': _render('/auth?redirect=%2Fdashboard'),
        '/register': _render(CALLBACK.replace('/auth', '/register'), page_mode='register'),
    }
    # Review 314884 switches between providers: give both pages a Google
    # and a GitHub button (the default config renders none), placed before
    # the page scripts so they bind as the real buttons do.
    def _with_providers(html):
        buttons = ''.join(
            # Hidden, as the page itself hides a provider the config leaves
            # out, so the screenshots above are unchanged; the click handler
            # is what is under test.
            f'<button type="button" class="mat-btn" id="btn-{p}" style="display:none">{p}</button>'
            for p in ('google', 'github') if f'id="btn-{p}"'.encode() not in html)
        head, sep, rest = html.partition(b'<body')
        tag_end = rest.index(b'>') + 1
        return head + sep + rest[:tag_end] + buttons.encode() + rest[tag_end:]
    pages = {path: (_with_providers(html), csp) for path, (html, csp) in pages.items()}
    MFA_SHOTS.mkdir(parents=True, exist_ok=True)
    # Each endpoint answers from a queue the test fills, so every request is counted.
    # A provider begin is held on its own event until the test releases it.
    # A POST path in post_holds holds its next request (with the answer it
    # already took) until the test releases it.
    state = {'posts': [], 'answers': {}, 'begins': [], 'holds': {}, 'post_holds': {}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, kind, csp=None):
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            if csp:
                self.send_header('Content-Security-Policy', csp)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the page aborted a held request; that is the point

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path.startswith('/api/account/static/'):
                asset = STATIC / path.rsplit('/', 1)[-1]
                if not asset.is_file():
                    return self._send(404, b'not found', 'text/plain')
                kind = 'text/css' if asset.name.endswith('.css') else 'application/javascript'
                return self._send(200, asset.read_bytes(), kind)
            if path in pages:
                html, csp = pages[path]
                return self._send(200, html, 'text/html; charset=utf-8', csp)
            if path == '/dashboard':
                return self._send(200, b'<h1>Destination reached</h1>', 'text/html')
            if path.startswith('/provider/'):
                return self._send(200, b'<h1>Provider</h1>', 'text/html')
            if path.startswith('/api/auth/oauth/') and path.endswith('/begin'):
                provider = path.split('/')[4]
                state['begins'].append(provider)
                hold = state['holds'].get(provider)
                if hold is not None:
                    hold.wait(10)
                body = {'status': True, 'data': {'auth_url': f'{origin}/provider/{provider}'}}
                return self._send(200, json.dumps(body).encode(), 'application/json')
            return self._send(404, b'not found', 'text/plain')

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
            path = self.path.split('?', 1)[0]
            state['posts'].append((path, body))
            queue = state['answers'].get(path) or []
            if not queue:
                return self._send(404, b'{"status": false, "error": "unexpected"}', 'application/json')
            status, payload = queue.pop(0)
            wrapped = {'status': True, 'data': payload} if status == 200 else payload
            post_hold = state['post_holds'].pop(path, None)
            if post_hold is not None:
                post_hold.wait(10)
            return self._send(status, json.dumps(wrapped).encode(), 'application/json')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    chrome = page = None

    def answer(path, *replies):
        state['answers'][path] = list(replies)

    def posts(path):
        return [b for p, b in state['posts'] if p == path]

    def viewport(width, height, mobile):
        page.call('Emulation.setDeviceMetricsOverride',
                  {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})

    def shot(name):
        data = page.call('Page.captureScreenshot', {'format': 'png'})
        (MFA_SHOTS / f'{name}.png').write_bytes(__import__('base64').b64decode(data['data']))

    def stored_session():
        return page.evaluate("localStorage.getItem('mojo_access_token') || localStorage.getItem('access_token') || "
                             "Object.keys(localStorage).filter(k => /access/i.test(k)).map(k => localStorage.getItem(k))[0] || ''")

    def no_overflow():
        return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

    def open_page(path, provider=None):
        state['posts'].clear()
        seed = ("sessionStorage.setItem('oauth_provider', %s);" % json.dumps(provider)) if provider else ''
        # Storage is per origin: clear it from a plain page on the stub origin.
        page.call('Page.navigate', {'url': origin + '/dashboard'})
        page.wait("location.pathname==='/dashboard' && document.readyState==='complete'", 'a plain page')
        page.evaluate(f"localStorage.clear();sessionStorage.clear();{seed}true")
        target = path + ('?' + CALLBACK.split('?', 1)[1] if provider else '?redirect=%2Fdashboard')
        page.call('Page.navigate', {'url': origin + target})

    def password_challenge(reveal=False):
        answer('/api/login', (200, CHALLENGE))
        open_page('/auth')
        page.wait("!!document.getElementById('form-signin') && document.getElementById('form-signin').getClientRects().length>0",
                  'the sign-in form')
        page.evaluate("document.getElementById('signin-username').value='mfa-person';"
                      "document.getElementById('signin-password').value='first-factor';true")
        if reveal:
            # Review 314296 #1: the person showed the password first.
            page.evaluate("document.querySelector('.mat-eye[data-target=signin-password]').click();true")
            assert page.evaluate("document.getElementById('signin-password').type==='text'"), \
                "Show password must reveal the field"
        page.evaluate("document.getElementById('form-signin').requestSubmit();true")
        page.wait("!!document.getElementById('view-mfa')", 'the MFA step')

    try:
        with tempfile.TemporaryDirectory(prefix='hosted-mfa-') as profile:
            port = _port()
            chrome = subprocess.Popen([
                executable, '--headless=new', '--no-first-run', '--no-default-browser-check',
                '--disable-gpu', '--disable-background-networking',
                '--remote-debugging-address=127.0.0.1', f'--remote-debugging-port={port}',
                f'--user-data-dir={profile}', 'about:blank',
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _json(f'http://127.0.0.1:{port}/json/version', time.monotonic() + 10)
            page = _new_page(port, 'about:blank')

            # 1. Password sign-in at desktop width: the step opens, focused, nothing stored.
            viewport(1280, 860, False)
            password_challenge(reveal=True)
            assert page.evaluate("document.activeElement && document.activeElement.id==='mfa-code'"), \
                "the code field must have focus"
            assert page.evaluate("document.getElementById('view-mfa').getClientRects().length>0 && "
                                 "document.getElementById('form-signin').getClientRects().length===0"), \
                "only the MFA step must show"
            assert page.evaluate("document.getElementById('signin-password').value===''"), \
                "the first-factor password must be cleared"
            assert not stored_session(), "a challenge must not store a session"
            assert MFA_TOKEN not in page.evaluate("JSON.stringify(localStorage)+JSON.stringify(sessionStorage)+location.href"), \
                "the challenge token must stay in memory only"
            shot('login-desktop')

            # 2. A short code is refused locally; a wrong code closes the step in
            # place; only Start over brings the form back, empty and masked.
            answer('/api/auth/totp/verify', (401, {'status': False, 'code': 401, 'error': 'Invalid code'}))
            # Typed or pasted through the browser itself (review 314694 #2):
            # nothing may cut the value before it is checked.
            def insert_code(text):
                page.evaluate("var i=document.getElementById('mfa-code');i.value='';i.focus();true")
                page.call('Input.insertText', {'text': text})
                return page.evaluate("document.getElementById('mfa-code').value")

            for bad in ('12345', '1234567', '12 345'):
                typed = insert_code(bad)
                assert typed == bad, f"the field must keep the whole value {bad!r}, got {typed!r}"
                page.evaluate("document.getElementById('form-mfa').requestSubmit();true")
                assert not posts('/api/auth/totp/verify'), f"{bad!r} must not be sent"
                assert page.evaluate("!document.getElementById('btn-mfa-verify').disabled"), \
                    f"after {bad!r} the same challenge must stay usable"
            insert_code('000 000')
            page.evaluate("document.getElementById('form-mfa').requestSubmit();true")
            page.wait("document.getElementById('btn-mfa-verify').disabled && "
                      "document.activeElement && document.activeElement.id==='btn-mfa-restart'",
                      'the challenge to close')
            assert page.evaluate("document.getElementById('mat-message').textContent.includes('sign in again')"), \
                "a wrong code must say to sign in again"
            page.evaluate("document.getElementById('btn-mfa-restart').click();true")
            page.wait("!document.getElementById('view-mfa')", 'Start over to end the step')
            assert page.evaluate("document.getElementById('form-signin').getClientRects().length>0"), \
                "the sign-in form must come back"
            assert page.evaluate("var i=document.getElementById('signin-password');"
                                 "i.value==='' && i.type==='password' && "
                                 "document.querySelector('.mat-eye[data-target=signin-password]')"
                                 ".getAttribute('aria-label')==='Show password'"), \
                "the revealed password must come back empty and masked"
            assert len(posts('/api/auth/totp/verify')) == 1, "a wrong code is sent once and never retried"
            assert posts('/api/auth/totp/verify')[0]['code'] == '000000', "a spaced code is sent without spaces"
            assert posts('/api/auth/totp/verify')[0]['mfa_token'] == MFA_TOKEN, "verify carries the challenge"

            # 3. Phone width: sign in again, the step fits, the right code signs in.
            viewport(390, 844, True)
            password_challenge()
            assert no_overflow(), "the MFA step must fit a 390px screen"
            assert page.evaluate("document.activeElement && document.activeElement.id==='mfa-code'"), \
                "the code field must have focus at phone width"
            shot('login-phone')
            answer('/api/auth/totp/verify', (200, SESSION))
            page.evaluate("document.getElementById('mfa-code').value='123456';"
                          "document.getElementById('form-mfa').requestSubmit();true")
            page.wait("location.pathname==='/dashboard'", 'the destination after a verified code')
            assert len(posts('/api/auth/totp/verify')) == 1, "the right code is sent once"
            assert stored_session(), "a verified challenge must store the session"

            # 4. Registration page, OAuth landing: recovery code, then a forced password change.
            viewport(1280, 860, False)
            answer('/api/auth/oauth/google/complete', (200, CHALLENGE))
            open_page('/register', provider='google')
            page.wait("!!document.getElementById('view-mfa')", 'the MFA step on registration')
            assert page.evaluate("document.activeElement && document.activeElement.id==='mfa-code'"), \
                "the code field must have focus on registration"
            page.evaluate("document.getElementById('btn-mfa-mode').click();true")
            assert page.evaluate("document.getElementById('mfa-code').getAttribute('autocomplete')==='off' && "
                                 "document.activeElement.id==='mfa-code'"), \
                "recovery mode must keep focus in the field"
            answer('/api/auth/totp/recover', (200, FORCED))
            page.evaluate("document.getElementById('mfa-code').value='abcd-efgh-ijkl';"
                          "document.getElementById('form-mfa').requestSubmit();true")
            page.wait("!!document.getElementById('mfa-new-password')", 'the password step')
            assert page.evaluate("document.activeElement.id==='mfa-new-password'"), \
                "focus must move to the new password"
            assert not stored_session(), "a forced-password answer must not store a session"
            assert posts('/api/auth/totp/recover')[0]['recovery_code'] == 'abcd-efgh-ijkl', \
                "the recovery code is sent as typed"
            shot('register-forced-desktop')
            viewport(390, 844, True)
            assert no_overflow(), "the password step must fit a 390px screen"
            shot('register-forced-phone')
            answer('/api/auth/password/forced', (200, SESSION))
            page.evaluate("document.getElementById('mfa-new-password').value='Permanent-13060!';"
                          "document.getElementById('mfa-confirm-password').value='Permanent-13060!';"
                          "document.getElementById('form-mfa').requestSubmit();true")
            page.wait("location.pathname==='/dashboard'", 'the destination after the new password')
            forced = posts('/api/auth/password/forced')
            assert len(forced) == 1, f"one forced-password request, got {forced}"
            assert len(posts('/api/auth/oauth/google/complete')) == 1, "the provider code is used once"
            assert stored_session(), "the completed sign-in must store the session"

            # 5. Review 314884: an abandoned provider begin never navigates.
            viewport(1280, 860, False)

            def hold(*providers):
                state['begins'].clear()
                state['holds'] = {p: threading.Event() for p in providers}

            def held_until(provider, label):
                deadline = time.monotonic() + 10
                while provider not in state['begins']:
                    assert time.monotonic() < deadline, f"{label}: the {provider} begin never arrived"
                    time.sleep(0.02)

            def release(provider):
                state['holds'][provider].set()

            def stays_on(path, label):
                time.sleep(0.6)
                assert page.evaluate(f"location.pathname==={json.dumps(path)}"), \
                    f"{label}: an abandoned begin navigated to {page.evaluate('location.href')}"

            # 5a. MFA failure, Start over holds Google, then GitHub is chosen.
            hold('google', 'github')
            answer('/api/auth/oauth/google/complete', (200, CHALLENGE))
            answer('/api/auth/totp/verify', (401, {'status': False, 'code': 401, 'error': 'Invalid code'}))
            open_page('/auth', provider='google')
            page.wait("!!document.getElementById('view-mfa')", 'the MFA step after the OAuth landing')
            page.evaluate("document.getElementById('mfa-code').value='000000';"
                          "document.getElementById('form-mfa').requestSubmit();true")
            page.wait("document.getElementById('btn-mfa-verify').disabled", 'the challenge to close')
            page.evaluate("document.getElementById('btn-mfa-restart').click();true")
            held_until('google', '5a')
            page.evaluate("document.getElementById('btn-github').click();true")
            held_until('github', '5a')
            release('google')
            stays_on('/auth', '5a Google after GitHub was chosen')
            release('github')
            page.wait("location.pathname==='/provider/github'", 'GitHub, the chosen provider')
            assert page.evaluate("sessionStorage.getItem('oauth_provider')") == 'github', \
                "the stored provider must be the one navigated to"

            # 5b. Callback refusal, Try again holds Google, then another method.
            # The registration page here was rendered as a callback landing,
            # so it carries the server-rendered pending view.
            hold('google')
            answer('/api/auth/oauth/google/complete',
                   (400, {'status': False, 'code': 400, 'error': 'Your sign-in expired.'}))
            open_page('/register', provider='google')
            page.wait("!!document.getElementById('mat-pending') && "
                      "document.getElementById('mat-pending').getAttribute('data-state')==='failure'",
                      'the pending failure')
            page.evaluate("document.getElementById('mat-pending-retry').click();true")
            held_until('google', '5b')
            page.evaluate("document.getElementById('mat-pending-other').click();true")
            assert page.evaluate("!document.body.classList.contains('mat-oauth-pending')"), \
                "another method must bring the form back"
            release('google')
            stays_on('/register', '5b Google after another method was chosen')
            assert page.evaluate("document.getElementById('mat-message').textContent") == 'Your sign-in expired.', \
                "the abandoned begin must not change the message"
            state['holds'] = {}
            page.evaluate("document.getElementById('btn-github').click();true")
            page.wait("location.pathname==='/provider/github'", 'GitHub after another method')

            # 5c. Review 315000: a held password sign-in, then Forgot password
            # and Back. Sign In is usable again, the late answer (success or
            # failure) changes nothing, and a fresh submit sends one new login.
            late_answers = {
                'success': (200, SESSION),
                'failure': (401, {'status': False, 'code': 401, 'error': 'Invalid credentials'}),
            }
            for late, late_reply in late_answers.items():
                label = f'5c {late}'
                held = threading.Event()
                answer('/api/login', late_reply, (200, CHALLENGE))
                state['post_holds'] = {'/api/login': held}
                open_page('/auth')
                page.wait("!!document.getElementById('form-signin') && "
                          "document.getElementById('form-signin').getClientRects().length>0", 'the sign-in form')
                page.evaluate("document.getElementById('signin-username').value='mfa-person';"
                              "document.getElementById('signin-password').value='first-try';"
                              "document.getElementById('form-signin').requestSubmit();true")
                page.wait("document.getElementById('btn-signin').disabled", f'{label}: Sign In busy')
                deadline = time.monotonic() + 10
                while not posts('/api/login'):
                    assert time.monotonic() < deadline, f"{label}: the held login never arrived"
                    time.sleep(0.02)
                page.evaluate("document.getElementById('link-forgot').click();true")
                page.evaluate("document.getElementById('btn-back-signin').click();true")
                assert page.evaluate("!document.getElementById('btn-signin').disabled && "
                                     "!document.getElementById('btn-signin').classList.contains('is-loading')"), \
                    f"{label}: Sign In must be usable again after Back"
                held.set()
                time.sleep(0.6)
                assert page.evaluate("location.pathname==='/auth'"), f"{label}: the late login navigated"
                assert not stored_session(), f"{label}: the late login must store nothing"
                assert page.evaluate("document.getElementById('mat-message').textContent") == '', \
                    f"{label}: the late login must show nothing"
                assert page.evaluate("!document.getElementById('btn-signin').disabled"), \
                    f"{label}: the late answer must leave Sign In usable"
                page.evaluate("document.getElementById('signin-password').value='second-try';"
                              "document.getElementById('form-signin').requestSubmit();true")
                page.wait("!!document.getElementById('view-mfa')", f'{label}: the fresh login reaches MFA')
                logins = posts('/api/login')
                assert len(logins) == 2, f"{label}: exactly one fresh login, got {len(logins)} in total"
                assert logins[1].get('password') == 'second-try', f"{label}: the fresh login uses the new password"
                assert not stored_session(), f"{label}: a challenge stores nothing"
            state['post_holds'] = {}
    finally:
        if page:
            page.close()
        _stop(chrome)
        server.shutdown()
        server.server_close()
