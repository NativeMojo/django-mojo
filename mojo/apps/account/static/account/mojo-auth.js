/**
 * mojo-auth
 * Standalone, vanilla JS authentication library for MOJO backends.
 * No dependencies. No HTML. No CSS. You own the markup.
 *
 * Usage (script tag):
 *   <script src="mojo-auth.umd.js"></script>
 *   <script>
 *     MojoAuth.init({ baseURL: 'https://api.example.com' });
 *     await MojoAuth.login('alice', 'password');
 *   </script>
 *
 * Usage (ES module):
 *   import MojoAuth from './mojo-auth.es.js';
 *   MojoAuth.init({ baseURL: 'https://api.example.com' });
 *
 * localStorage keys (aligned with web-mojo TokenManager):
 *   access_token, refresh_token, token_type, token_expires_at
 *
 * Two kinds of access token can land in access_token:
 *   a platform JWT (the default), and a group-scoped token — a "gt1." string
 *   confined to ONE group, sent as "Authorization: grouptoken <t>". A group
 *   token has NO refresh token and cannot be traded for a JWT; when it
 *   expires the app re-bounces through the auth origin. token_expires_at is
 *   how its lifetime is known, because a gt1. payload carries no exp claim.
 */

(function (root, factory) {
    if (typeof define === 'function' && define.amd) {
        define([], factory);
    } else if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
    } else {
        root.MojoAuth = factory();
    }
}(typeof globalThis !== 'undefined' ? globalThis : typeof window !== 'undefined' ? window : this, function () {

    // -------------------------------------------------------------------------
    // Internal state
    // -------------------------------------------------------------------------

    var _baseURL = '';
    var _endpoints = {};
    var _bouncerTokenProvider = null;

    var KEYS = {
        access:  'access_token',
        refresh: 'refresh_token',
        type:    'token_type',
        expires: 'token_expires_at'
    };

    // Version tag of a group-scoped token (mojo/apps/account/services/
    // group_token.py TOKEN_VERSION). It is signed as part of the HMAC, not
    // merely prefixed, so the prefix is a trustworthy kind marker.
    var GROUP_TOKEN_PREFIX = 'gt1.';

    var DEFAULT_ENDPOINTS = {
        login:              '/api/login',
        forgotPassword:     '/api/auth/forgot',
        resetWithCode:      '/api/auth/password/reset/code',
        resetWithToken:     '/api/auth/password/reset/token',
        forcedPassword:     '/api/auth/password/forced',
        magicSend:          '/api/auth/magic/send',
        magicLogin:         '/api/auth/magic/login',
        passkeyLoginBegin:  '/api/auth/passkeys/login/begin',
        passkeyLoginComplete: '/api/auth/passkeys/login/complete',
        passkeyRegisterBegin: '/api/account/passkeys/register/begin',
        passkeyRegisterComplete: '/api/account/passkeys/register/complete',
        smsLogin:           '/api/auth/sms/login',
        smsVerify:          '/api/auth/sms/verify',
        totpVerify:         '/api/auth/totp/verify',
        totpRecover:        '/api/auth/totp/recover',
        oauthBegin:         '/api/auth/oauth/{provider}/begin',
        oauthComplete:      '/api/auth/oauth/{provider}/complete',
        oauthVerifyEmail:   '/api/auth/oauth/{provider}/verify_email',
        oauthResendEmail:   '/api/auth/oauth/{provider}/verify_email/resend',
        register:           '/api/auth/register',
        phoneRegisterStart: '/api/auth/phone/register/start',
        phoneRegisterVerify:'/api/auth/phone/register/verify',
        authConfig:         '/api/auth/config',
        refreshToken:       '/api/refresh_token',
        handoff:            '/api/auth/handoff',
        exchange:           '/api/auth/exchange'
    };

    // -------------------------------------------------------------------------
    // Helpers
    // -------------------------------------------------------------------------

    function _bouncerToken() {
        try { return (window.MojoBouncer && window.MojoBouncer.getToken()) || null; } catch (e) { return null; }
    }

    function _duid() {
        try {
            if (window.MojoBouncer && window.MojoBouncer.getDuid) return window.MojoBouncer.getDuid();
            var d = localStorage.getItem('mojo_device_uid')
                || localStorage.getItem('mojo_duid')
                || null;
            if (d) return d;
            var m = document.cookie.match(/(?:^|; )mojo_device_uid=([^;]+)/);
            return m ? m[1] : null;
        } catch (e) { return null; }
    }

    function _withDevice(payload) {
        var bt = _bouncerToken();
        var duid = _duid();
        if (bt) payload.bouncer_token = bt;
        if (duid) payload.duid = duid;
        return payload;
    }

    function ep(key, params) {
        var path = _endpoints[key] || DEFAULT_ENDPOINTS[key] || '';
        if (params) {
            Object.keys(params).forEach(function (k) {
                path = path.replace('{' + k + '}', params[k]);
            });
        }
        return _baseURL.replace(/\/$/, '') + path;
    }

    // An optional AbortSignal cancels the request, and _live() re-checks it
    // before any token is adopted: aborting fetch cannot stop a response that
    // has already resolved, so the abandoned attempt must refuse it here.
    function _abortError() {
        var e = new Error('Sign-in attempt was cancelled');
        e.name = 'AbortError';
        return e;
    }

    function _live(signal) {
        if (signal && signal.aborted) throw _abortError();
    }

    function post(url, body, headers, signal) {
        if (signal && signal.aborted) return Promise.reject(_abortError());
        var h = Object.assign({ 'Content-Type': 'application/json' }, headers || {});
        var init = {
            method: 'POST',
            headers: h,
            body: JSON.stringify(body || {})
        };
        if (signal) init.signal = signal;
        return fetch(url, init).then(function (res) {
            return res.json().then(function (json) {
                if (!res.ok) throw json;
                return json;
            });
        });
    }

    function protectedPost(url, body, purpose, signal) {
        var payload = _withDevice(body);
        if (!_bouncerTokenProvider) return post(url, payload, null, signal);
        function attempt(retried) {
            return MojoAuth.getBouncerToken(purpose, {duid: payload.duid || ''}).then(function (token) {
                if (!token) throw new Error('Verification is unavailable. Reload the page to continue.');
                payload.bouncer_token = token;
                return post(url, payload, null, signal).catch(function (error) {
                    // This rejection is raised by the Bouncer decorator before
                    // credentials or an action are processed. Never replay an
                    // uncertain network outcome or an actual credential failure.
                    if (!retried && !(signal && signal.aborted) && error && error.error === 'Invalid bouncer token' && error.code === 403) return attempt(true);
                    throw error;
                });
            });
        }
        return attempt(false);
    }

    function get(url, headers, signal) {
        if (signal && signal.aborted) return Promise.reject(_abortError());
        var init = {
            method: 'GET',
            headers: Object.assign({ 'Content-Type': 'application/json' }, headers || {})
        };
        if (signal) init.signal = signal;
        return fetch(url, init).then(function (res) {
            return res.json().then(function (json) {
                if (!res.ok) throw json;
                return json;
            });
        });
    }

    function authedPost(url, body) {
        var auth = MojoAuth.getAuthHeader();
        if (!auth) return Promise.reject(new Error('Not authenticated'));
        return post(url, body, { 'Authorization': auth });
    }

    function _tokenType(t) {
        // The TOKEN STRING decides the kind, never the stored marker: a marker
        // left behind by an earlier session must never be able to mislabel a
        // live token into the wrong Authorization scheme.
        if (!t) return null;
        return t.indexOf(GROUP_TOKEN_PREFIX) === 0 ? 'grouptoken' : 'bearer';
    }

    function _isTokenString(t) {
        return typeof t === 'string' && /^\S+$/.test(t);
    }

    // A response the server marked as failed is an error even when it arrived
    // with a 2xx status. It is never a challenge or a session.
    function _checkEnvelope(data) {
        if (data && data.status === false) {
            var e = new Error((data && data.error) || 'Sign-in failed');
            e.error = data.error;
            e.code = data.code;
            throw e;
        }
        return (data && data.data) ? data.data : data;
    }

    function saveTokens(data, signal) {
        // Response shape: { status, data: { access_token, refresh_token, user } }
        // or, for a gated destination: { access_token: "gt1.…", token_type,
        // expires_in, group, user } — with NO refresh_token. Two answers are
        // successful but deliberately carry no access token, and are returned
        // to the caller unsaved instead of being treated as a malformed login:
        // an MFA challenge ({ mfa_required, mfa_token, mfa_methods }) and a
        // temporary-password challenge ({ requires_password_change,
        // forced_password_token }). Neither writes or clears storage, so an
        // earlier session is left exactly as it was.
        //
        // The attempt that asked for this answer may have been abandoned while
        // it was in flight. Then neither a session nor a challenge belongs to
        // anyone: refuse it. This function is synchronous from here to the
        // last write, so nothing can abandon the attempt in between.
        _live(signal);
        var d = _checkEnvelope(data);
        if (d && d.mfa_required) return d;
        if (d && d.requires_password_change) return d;
        if (!d || !d.access_token) throw new Error('No access_token in response');
        // Validate everything before the first write (#13060 review): a
        // malformed answer must leave the earlier session exactly as it was.
        // A token is a non-empty string with no whitespace. A refresh token
        // is either absent (null, undefined or "") or a valid token.
        if (!_isTokenString(d.access_token)) throw new Error('Malformed access_token in response');
        var hasRefresh = d.refresh_token != null && d.refresh_token !== '';
        if (hasRefresh && !_isTokenString(d.refresh_token)) {
            throw new Error('Malformed refresh_token in response');
        }
        localStorage.setItem(KEYS.access, d.access_token);
        // CLEAR on absence, never leave the previous one behind. A response
        // that carries no refresh token is a deliberately non-refreshable
        // session; a stale refresh token from an earlier JWT session would let
        // any later refreshToken() trade it for a full platform pair — the
        // exact upgrade a group-scoped session exists to prevent.
        if (hasRefresh) localStorage.setItem(KEYS.refresh, d.refresh_token);
        else localStorage.removeItem(KEYS.refresh);
        localStorage.setItem(KEYS.type, _tokenType(d.access_token));
        // Absolute expiry, because a gt1. payload has no exp claim. Same
        // clear-on-absence rule: a JWT response carries no expires_in and must
        // not inherit the previous session's deadline.
        if (d.expires_in > 0) {
            localStorage.setItem(
                KEYS.expires, String(Math.floor(Date.now() / 1000) + d.expires_in));
        } else {
            localStorage.removeItem(KEYS.expires);
        }
        return d;
    }

    // -------------------------------------------------------------------------
    // WebAuthn friendly-error mapping
    //
    // The browser collapses no-passkey / user-cancelled / timed-out into a
    // single NotAllowedError (a WebAuthn privacy guarantee), so one copy string
    // has to cover all three. Raw DOMExceptions must NEVER reach the UI — they
    // carry a W3C spec URL and read as a stack trace to a player.
    // -------------------------------------------------------------------------

    var WEBAUTHN_LOGIN_COPY = {
        NotAllowedError:   'Passkey sign-in was cancelled, timed out, or no passkey was found on this device.',
        AbortError:        'Passkey sign-in was cancelled, timed out, or no passkey was found on this device.',
        TimeoutError:      'Passkey sign-in was cancelled, timed out, or no passkey was found on this device.',
        SecurityError:     "Passkeys can't be used on this connection. Open the site at its normal secure address and try again.",
        NotSupportedError: "This device or browser doesn't support passkeys.",
        _default:          'Passkey sign-in failed. Please try again or use another sign-in method.'
    };

    var WEBAUTHN_ENROLL_COPY = Object.assign({}, WEBAUTHN_LOGIN_COPY, {
        NotAllowedError:   'Passkey setup was cancelled or timed out. You can try again.',
        AbortError:        'Passkey setup was cancelled or timed out. You can try again.',
        TimeoutError:      'Passkey setup was cancelled or timed out. You can try again.',
        InvalidStateError: 'This device may already have a passkey for this account.',
        _default:          'Could not add a passkey. Please try again.'
    });

    // Map a WebAuthn DOMException to a plain Error carrying friendly copy. The
    // real error is logged (QA needs it) and preserved on .cause; .name is kept
    // so a caller can still branch on the DOMException name.
    function friendlyWebAuthnError(err, copy) {
        try { console.error('WebAuthn error:', err); } catch (e) { /* no console */ }
        var friendly = new Error(copy[err && err.name || ''] || copy._default);
        if (err && err.name) friendly.name = err.name;
        friendly.cause = err;
        return friendly;
    }

    // Strip spec URLs / "See: http…" fragments out of a message string so a raw
    // browser error can never surface a W3C link in the UI. Non-strings pass
    // through untouched.
    function stripUrls(msg) {
        if (typeof msg !== 'string') return msg;
        return msg
            .replace(/\s*\(?See:?\s+https?:\/\/[^\s)]+\)?/gi, '')
            .replace(/https?:\/\/[^\s)]+/gi, '')
            .replace(/\s{2,}/g, ' ')
            .trim();
    }

    function displayErrorMessage(message) {
        if (typeof message !== 'string') return '';
        var text = stripUrls(message);
        // A machine code is diagnostic data, not an explanation for a player.
        return /^(?:[a-z\d]+(?:_[a-z\d]+)+|[A-Z\d_-]+)$/.test(text) ? '' : text;
    }

    function getError(err) {
        var fallback = 'We could not complete your request. Please try again or contact support for help.';
        if (!err) return fallback;
        if (typeof err === 'string') return displayErrorMessage(err) || fallback;
        // Backstop: any raw browser credential error that escaped a mapping
        // layer is mapped here rather than leaking its spec-URL message.
        if (typeof DOMException !== 'undefined' && err instanceof DOMException) {
            return WEBAUTHN_LOGIN_COPY[err.name] || WEBAUTHN_LOGIN_COPY._default;
        }
        // A rate-limit refusal: say what happened and, when the backend sent
        // the wait (retry_after, in seconds), how long. Rounded up, so the
        // user is never told to come back before the limit has lifted.
        if (err.code === 429) {
            var wait = Number(err.retry_after);
            if (!(wait > 0)) return 'Too many attempts. Try again later.';
            var minutes = Math.ceil(wait / 60);
            return 'Too many attempts. Try again in ' + minutes +
                (minutes === 1 ? ' minute.' : ' minutes.');
        }
        if (err.error === 'geofence_blocked') {
            var geoCopy = {
                country_not_allowed: 'This service is not available in your country. If you think this is a mistake, please contact support.',
                region_not_allowed: 'This service is not available in your region. If you think this is a mistake, please contact support.',
                lookup_failed: 'We could not verify your location. Please try again in a moment.',
                private_ip: 'This service requires a regular home or mobile internet connection. Please switch networks and try again.',
                datacenter_detected: 'This service requires a regular home or mobile internet connection. Please switch networks and try again.',
                no_rules_strict: 'Access is currently unavailable. Please contact support for help.',
                rule_invalid: 'Access is currently unavailable. Please contact support for help.'
            };
            var connections = { vpn_detected: 'VPN', proxy_detected: 'proxy', tor_detected: 'Tor connection' };
            if (Object.prototype.hasOwnProperty.call(connections, err.reason)) {
                return 'This service does not allow access through a ' + connections[err.reason] +
                    '. Please use your regular internet connection and try again.';
            }
            return Object.prototype.hasOwnProperty.call(geoCopy, err.reason) ? geoCopy[err.reason] :
                'We could not allow access from your current location or connection. Please contact support for help.';
        }
        var first = Array.isArray(err.errors) && err.errors[0] || {};
        var messages = [err.message, err.detail, first.message, first.detail, err.error];
        for (var i = 0; i < messages.length; i++) {
            var msg = displayErrorMessage(messages[i]);
            if (msg) return msg;
        }
        return fallback;
    }

    // -------------------------------------------------------------------------
    // WebAuthn helpers
    // -------------------------------------------------------------------------

    function base64urlToBuffer(base64url) {
        var base64 = base64url.replace(/-/g, '+').replace(/_/g, '/');
        var binary = atob(base64);
        var bytes = new Uint8Array(binary.length);
        for (var i = 0; i < binary.length; i++) {
            bytes[i] = binary.charCodeAt(i);
        }
        return bytes.buffer;
    }

    function bufferToBase64url(buffer) {
        var bytes = new Uint8Array(buffer);
        var binary = '';
        for (var i = 0; i < bytes.byteLength; i++) {
            binary += String.fromCharCode(bytes[i]);
        }
        return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=/g, '');
    }

    // -------------------------------------------------------------------------
    // Public API
    // -------------------------------------------------------------------------

    var MojoAuth = {

        /**
         * Initialize the library. Must be called before any auth method.
         * @param {object} config
         * @param {string} config.baseURL  - API base URL e.g. 'https://api.example.com'
         * @param {object} [config.endpoints] - Override any default endpoint paths
         * @param {function} [config.bouncerTokenProvider] - Async single-use token provider by purpose
         */
        init: function (config) {
            if (!config || !config.baseURL) throw new Error('MojoAuth.init: baseURL is required');
            _baseURL = config.baseURL;
            _endpoints = Object.assign({}, config.endpoints || {});
            _bouncerTokenProvider = typeof config.bouncerTokenProvider === 'function' ? config.bouncerTokenProvider : null;
        },

        getBouncerToken: function (purpose, context) {
            if (!_bouncerTokenProvider) return Promise.resolve(_bouncerToken());
            return Promise.resolve().then(function () { return _bouncerTokenProvider(purpose, context || {}); });
        },

        // -----------------------------------------------------------------------
        // JWT Login
        // -----------------------------------------------------------------------

        /**
         * Login with username/email and password.
         * Stores access_token and refresh_token in localStorage on success.
         * @param {string} username
         * @param {string} password
         * @param {object} [options] - Optional extras. Supported keys:
         *   - group_uuid {string}: operator/group UUID forwarded to the
         *     server so request.group middleware and USER_LOGIN_HANDLER
         *     receive multi-tenant context.
         *   - signal {AbortSignal}: abandons the attempt; a late answer is
         *     then refused instead of stored.
         * @returns {Promise<object>} response data ({ access_token, refresh_token, user })
         *
         * NOTE: An incomplete login returns a challenge instead of tokens:
         * { mfa_required: true, mfa_token, mfa_methods, expires_in } for MFA
         * (finish it with verifyTotp() or recoverTotp()), or
         * { requires_password_change: true, forced_password_token, ... } for
         * an administrator-issued temporary password. Check both flags before
         * assuming login is complete. A challenge stores nothing.
         */
        login: function (username, password, options) {
            var payload = { username: username, password: password };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            var signal = options && options.signal;
            return protectedPost(ep('login'), payload, 'login', signal)
                .then(function (resp) { return saveTokens(resp, signal); });
        },

        // -----------------------------------------------------------------------
        // Registration
        // -----------------------------------------------------------------------

        /**
         * Register a new account.
         * Forwards every key from the supplied payload to the server. Required
         * keys: email, password. Optional keys: first_name, last_name, group
         * (UUID), plus any keys whitelisted by the server's
         * REGISTRATION_EXTRA_FIELDS setting. Unknown keys are silently dropped
         * by the server.
         *
         * If the backend requires email verification the response will contain
         * { requires_verification: true } and no tokens are stored. Otherwise
         * tokens are stored and the user is logged in immediately.
         * @param {object} payload - { email, password, ...any other fields }
         * @returns {Promise<object>}
         */
        register: function (payload) {
            return protectedPost(ep('register'), Object.assign({}, payload || {}), 'registration')
                .then(function (resp) {
                    var d = resp.data || resp;
                    if (d.requires_verification) return d;
                    return saveTokens(resp);
                });
        },

        // -----------------------------------------------------------------------
        // Pre-registration phone verification (verify-then-register).
        // Use these BEFORE calling MojoAuth.register() when the server schema
        // marks phone with verify="sms". The returned verified_phone_token is
        // passed back in the register payload.
        // -----------------------------------------------------------------------

        /**
         * Send an SMS code to begin pre-registration phone verification.
         * @param {string} phone - Phone number in any common format; the
         *                         server normalizes to E.164.
         * @param {object} [options]
         * @param {string} [options.group_uuid] - The page's group, sent as the hosted pages'
         *                                 other calls send it.
         * @returns {Promise<{session_token, expires_in}>}
         */
        startPhoneRegister: function (phone, options) {
            var payload = { phone: phone };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return protectedPost(ep('phoneRegisterStart'), payload, 'registration')
                .then(function (resp) { return resp.data || resp; });
        },

        /**
         * Verify the SMS code and obtain a verified_phone_token. The token
         * is included as `verified_phone_token` in the subsequent
         * MojoAuth.register() payload.
         * @param {string} sessionToken - From startPhoneRegister.
         * @param {string} code         - 6-digit code from the SMS.
         * @returns {Promise<{verified_phone_token, expires_in}>}
         */
        verifyPhoneRegister: function (sessionToken, code) {
            return post(ep('phoneRegisterVerify'), _withDevice({
                session_token: sessionToken,
                code: code,
            })).then(function (resp) { return resp.data || resp; });
        },

        // -----------------------------------------------------------------------
        // Password Reset — Code method
        // -----------------------------------------------------------------------

        /**
         * Request a 6-digit reset code. Dispatched via email by default; pass
         * channel="sms" to force an SMS dispatch (also automatic when the
         * identifier is a phone-only user with no email on file).
         * @param {string} identifier - Email or phone number.
         * @param {string} [channel]  - "email" (default) or "sms".
         * @param {object} [options]
         * @param {string} [options.group_uuid] - The page's group. The emailed link then uses
         *                                 that group's own website when it may.
         * @returns {Promise<object>}
         */
        forgotPasswordCode: function (identifier, channel, options) {
            var ch = channel || (identifier && identifier.indexOf('@') === -1 ? 'sms' : 'email');
            var payload = { method: 'code' };
            if (ch === 'sms') {
                payload.phone_number = identifier;
                payload.channel = 'sms';
            } else {
                payload.email = identifier;
            }
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return post(ep('forgotPassword'), _withDevice(payload));
        },

        /**
         * Complete password reset using the 6-digit code.
         * Stores tokens on success (logs user in automatically).
         * @param {string} identifier - Email or phone number used in the forgot request.
         * @param {string} code        - 6-digit code from email or SMS.
         * @param {string} newPassword
         * @param {string} [channel]   - "email" (default) or "sms".
         * @returns {Promise<object>}
         */
        resetWithCode: function (identifier, code, newPassword, channel) {
            var ch = channel || (identifier && identifier.indexOf('@') === -1 ? 'sms' : 'email');
            var payload = { code: code, new_password: newPassword };
            if (ch === 'sms') payload.phone_number = identifier;
            else payload.email = identifier;
            return post(ep('resetWithCode'), payload).then(saveTokens);
        },

        // -----------------------------------------------------------------------
        // Password Reset — Link / Token method
        // -----------------------------------------------------------------------

        /**
         * Request a password reset link (pr: token) sent to the user's email.
         * @param {string} email
         * @param {object} [options]
         * @param {string} [options.group_uuid] - The page's group. The emailed link then uses
         *                                 that group's own website when it may.
         * @returns {Promise<object>}
         */
        forgotPasswordLink: function (email, options) {
            var payload = { email: email, method: 'link' };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return post(ep('forgotPassword'), _withDevice(payload));
        },

        /**
         * Complete password reset using the token from the reset link email.
         * Stores tokens on success.
         * @param {string} token      - pr: prefixed token from URL
         * @param {string} newPassword
         * @returns {Promise<object>}
         */
        resetWithToken: function (token, newPassword) {
            return post(ep('resetWithToken'), {
                token: token,
                new_password: newPassword
            }).then(saveTokens);
        },

        /**
         * Replace an administrator-issued temporary password, then store the
         * normal login tokens returned on success. Keep the tp: credential in
         * page memory only; never persist it in browser storage or telemetry.
         * @param {string} token       - tp: credential from a login challenge
         * @param {string} newPassword
         * @returns {Promise<object>}
         */
        completeForcedPassword: function (token, newPassword, options) {
            var signal = options && options.signal;
            return post(ep('forcedPassword'), _withDevice({
                token: token,
                new_password: newPassword
            }), null, signal).then(function (resp) { return saveTokens(resp, signal); });
        },

        // -----------------------------------------------------------------------
        // Magic Login (passwordless email link)
        // -----------------------------------------------------------------------

        /**
         * Send a magic login link (ml: token) to the user's email.
         * @param {string} email
         * @param {object} [options]
         * @param {string} [options.group_uuid] - The page's group. The emailed link then uses
         *                                 that group's own website when it may.
         * @returns {Promise<object>}
         */
        sendMagicLink: function (email, options) {
            var payload = { email: email };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return post(ep('magicSend'), _withDevice(payload));
        },

        /**
         * Complete login using the ml: token from the magic link URL.
         * Stores tokens on success.
         * @param {string} token  - ml: prefixed token from URL ?token=ml:...
         * @returns {Promise<object>}
         */
        loginWithMagicToken: function (token) {
            return post(ep('magicLogin'), _withDevice({ token: token })).then(saveTokens);
        },

        /**
         * Convenience: read ?token= from current URL and login if it's a magic link token.
         * Cleans the token from the URL after reading it.
         * @returns {Promise<object|null>} resolves with auth data or null if no token found
         */
        handleMagicTokenFromURL: function () {
            var params = new URLSearchParams(window.location.search);
            var token = params.get('token');
            if (!token || token.indexOf('ml:') !== 0) return Promise.resolve(null);

            // Clean token from URL
            params.delete('token');
            var newUrl = params.toString()
                ? window.location.pathname + '?' + params.toString()
                : window.location.pathname;
            window.history.replaceState({}, '', newUrl);

            return MojoAuth.loginWithMagicToken(token);
        },

        // -----------------------------------------------------------------------
        // Passkey Login (WebAuthn)
        // -----------------------------------------------------------------------

        /**
         * Check if WebAuthn passkeys are supported in this browser.
         * @returns {boolean}
         */
        isPasskeySupported: function () {
            return typeof window !== 'undefined' &&
                typeof window.PublicKeyCredential !== 'undefined' &&
                typeof navigator.credentials !== 'undefined' &&
                typeof navigator.credentials.get === 'function';
        },

        /**
         * Login with a passkey (WebAuthn) without requiring a username.
         * Uses discoverable credentials — browser shows all passkeys for this domain.
         * Handles the full begin → browser prompt → complete flow.
         * Stores tokens on success.
         * @param {object} [options] - { group_uuid } for brand login context
         * @returns {Promise<object>}
         */
        loginWithPasskeyDiscoverable: function (options) {
            if (!MojoAuth.isPasskeySupported()) {
                return Promise.reject(new Error('Passkeys are not supported in this browser'));
            }

            // Step 1: Begin with no username — server returns empty allowCredentials
            var payload = {};
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return post(ep('passkeyLoginBegin'), payload)
                .then(function (resp) {
                    var d = resp.data || resp;
                    var challengeId = d.challenge_id;
                    var publicKey = d.publicKey;

                    publicKey.challenge = base64urlToBuffer(publicKey.challenge);
                    if (publicKey.allowCredentials) {
                        publicKey.allowCredentials = publicKey.allowCredentials.map(function (c) {
                            return Object.assign({}, c, { id: base64urlToBuffer(c.id) });
                        });
                    }

                    return navigator.credentials.get({ publicKey: publicKey })
                        .catch(function (err) { throw friendlyWebAuthnError(err, WEBAUTHN_LOGIN_COPY); })
                        .then(function (credential) {
                            if (!credential) throw new Error('No credential received from authenticator');

                            var payload = {
                                challenge_id: challengeId,
                                credential: {
                                    id: credential.id,
                                    rawId: bufferToBase64url(credential.rawId),
                                    type: credential.type,
                                    response: {
                                        clientDataJSON:    bufferToBase64url(credential.response.clientDataJSON),
                                        authenticatorData: bufferToBase64url(credential.response.authenticatorData),
                                        signature:         bufferToBase64url(credential.response.signature),
                                        userHandle:        credential.response.userHandle
                                            ? bufferToBase64url(credential.response.userHandle)
                                            : null
                                    }
                                }
                            };
                            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
                            return post(ep('passkeyLoginComplete'), _withDevice(payload));
                        });
                })
                .then(saveTokens);
        },

        /**
         * Login with a passkey (WebAuthn).
         * Handles the full begin → browser prompt → complete flow.
         * Stores tokens on success.
         * @param {string} username  - username or email
         * @param {object} [options] - { group_uuid } for brand login context
         * @returns {Promise<object>}
         */
        loginWithPasskey: function (username, options) {
            if (!MojoAuth.isPasskeySupported()) {
                return Promise.reject(new Error('Passkeys are not supported in this browser'));
            }

            // Step 1: Begin
            var payload = { username: username };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return post(ep('passkeyLoginBegin'), payload)
                .then(function (resp) {
                    var d = resp.data || resp;
                    var challengeId = d.challenge_id;
                    var publicKey = d.publicKey;

                    // Decode base64url fields the browser expects as ArrayBuffers
                    publicKey.challenge = base64urlToBuffer(publicKey.challenge);
                    if (publicKey.allowCredentials) {
                        publicKey.allowCredentials = publicKey.allowCredentials.map(function (c) {
                            return Object.assign({}, c, { id: base64urlToBuffer(c.id) });
                        });
                    }

                    // Step 2: Browser authenticator prompt
                    return navigator.credentials.get({ publicKey: publicKey })
                        .catch(function (err) { throw friendlyWebAuthnError(err, WEBAUTHN_LOGIN_COPY); })
                        .then(function (credential) {
                            if (!credential) throw new Error('No credential received from authenticator');

                            // Step 3: Complete
                            var payload = {
                                challenge_id: challengeId,
                                credential: {
                                    id: credential.id,
                                    rawId: bufferToBase64url(credential.rawId),
                                    type: credential.type,
                                    response: {
                                        clientDataJSON:    bufferToBase64url(credential.response.clientDataJSON),
                                        authenticatorData: bufferToBase64url(credential.response.authenticatorData),
                                        signature:         bufferToBase64url(credential.response.signature),
                                        userHandle:        credential.response.userHandle
                                            ? bufferToBase64url(credential.response.userHandle)
                                            : null
                                    }
                                }
                            };
                            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
                            return post(ep('passkeyLoginComplete'), _withDevice(payload));
                        });
                })
                .then(saveTokens);
        },

        // -----------------------------------------------------------------------
        // Passkey Registration (WebAuthn) — requires an authenticated session
        // -----------------------------------------------------------------------

        /**
         * Register a new passkey for the currently authenticated user.
         * Runs the full begin → navigator.credentials.create() → complete
         * round-trip. Requires a stored access token (sent as Bearer auth).
         * @param {string} [friendlyName] - optional label for the passkey
         * @returns {Promise<object>} the saved passkey record
         */
        registerPasskey: function (friendlyName) {
            if (typeof navigator === 'undefined' || !navigator.credentials ||
                typeof navigator.credentials.create !== 'function') {
                return Promise.reject(
                    new Error('Passkeys are not supported in this browser'));
            }
            return authedPost(ep('passkeyRegisterBegin'), {})
                .then(function (resp) {
                    var d = resp.data || resp;
                    var challengeId = d.challenge_id;
                    var publicKey = d.publicKey;

                    publicKey.challenge = base64urlToBuffer(publicKey.challenge);
                    publicKey.user.id = base64urlToBuffer(publicKey.user.id);
                    if (publicKey.excludeCredentials) {
                        publicKey.excludeCredentials = publicKey.excludeCredentials.map(
                            function (c) {
                                return Object.assign({}, c,
                                    { id: base64urlToBuffer(c.id) });
                            });
                    }

                    return navigator.credentials.create({ publicKey: publicKey })
                        .catch(function (err) { throw friendlyWebAuthnError(err, WEBAUTHN_ENROLL_COPY); })
                        .then(function (credential) {
                            if (!credential) {
                                throw new Error('No credential created by authenticator');
                            }
                            var transports = [];
                            try {
                                if (credential.response.getTransports) {
                                    transports = credential.response.getTransports();
                                }
                            } catch (e) { transports = []; }

                            var body = {
                                challenge_id: challengeId,
                                credential: {
                                    id: credential.id,
                                    rawId: bufferToBase64url(credential.rawId),
                                    type: credential.type,
                                    response: {
                                        clientDataJSON:    bufferToBase64url(credential.response.clientDataJSON),
                                        attestationObject: bufferToBase64url(credential.response.attestationObject)
                                    },
                                    transports: transports
                                }
                            };
                            if (friendlyName) body.friendly_name = friendlyName;
                            return authedPost(ep('passkeyRegisterComplete'), body);
                        });
                })
                .then(function (resp) { return resp.data || resp; });
        },

        // -----------------------------------------------------------------------
        // SMS-code login (passwordless)
        // -----------------------------------------------------------------------

        /**
         * Start a passwordless SMS-code login — sends a 6-digit code to the
         * phone on file. The server returns a generic success even for
         * unknown accounts, to avoid user enumeration. Carries a bouncer
         * token like login(), so it rejects when verification is unavailable.
         * @param {string} phone - phone number / username
         * @param {object} [options] - { group_uuid }
         * @returns {Promise<object>}
         */
        startSmsLogin: function (phone, options) {
            var payload = { username: phone };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return protectedPost(ep('smsLogin'), payload, 'login');
        },

        /**
         * Complete a passwordless SMS-code login. Stores tokens on success.
         * @param {string} identifier - phone number / username used to start
         * @param {string} code       - 6-digit code from the SMS
         * @param {object} [options] - { group_uuid } for brand login context
         * @returns {Promise<object>}
         */
        verifySmsLogin: function (identifier, code, options) {
            var payload = { username: identifier, code: code };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            return post(ep('smsVerify'), _withDevice(payload)).then(saveTokens);
        },

        // -----------------------------------------------------------------------
        // Authenticator (TOTP) second factor
        // -----------------------------------------------------------------------

        /**
         * Finish an MFA challenge from login() or completeOAuthLogin() with an
         * authenticator code. Stores tokens on success. The answer can itself be
         * a { requires_password_change } challenge, returned unsaved.
         *
         * The server spends the mfa_token BEFORE it checks the code, so a wrong
         * code, an expired token or an unknown network outcome ends this
         * challenge: start sign-in again. Never retry with the same token.
         * Keep the token in page memory only.
         * @param {string} mfaToken - mfa_token from the challenge
         * @param {string} code     - 6-digit authenticator code
         * @param {object} [options] - { group_uuid, signal }
         * @returns {Promise<object>}
         */
        verifyTotp: function (mfaToken, code, options) {
            var payload = { mfa_token: mfaToken, code: code };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            var signal = options && options.signal;
            return post(ep('totpVerify'), _withDevice(payload), null, signal)
                .then(function (resp) { return saveTokens(resp, signal); });
        },

        /**
         * Finish an MFA challenge with one of the account's recovery codes
         * instead of an authenticator code. Same rules as verifyTotp(): the
         * challenge is spent by any submission, success or not.
         * @param {string} mfaToken     - mfa_token from the challenge
         * @param {string} recoveryCode - a recovery code
         * @param {object} [options]    - { group_uuid, signal }
         * @returns {Promise<object>}
         */
        recoverTotp: function (mfaToken, recoveryCode, options) {
            var payload = { mfa_token: mfaToken, recovery_code: recoveryCode };
            if (options && options.group_uuid) payload.group_uuid = options.group_uuid;
            var signal = options && options.signal;
            return post(ep('totpRecover'), _withDevice(payload), null, signal)
                .then(function (resp) { return saveTokens(resp, signal); });
        },

        // -----------------------------------------------------------------------
        // Auth config
        // -----------------------------------------------------------------------

        /**
         * Fetch the resolved auth config (theme + which registration and
         * login methods are offered) so a custom front-end can render its
         * own login UI. Public — no authentication required.
         * @param {string} [groupUuid] - operator/group UUID
         * @returns {Promise<object>}
         */
        getAuthConfig: function (groupUuid) {
            var url = ep('authConfig');
            if (groupUuid) url += '?group_uuid=' + encodeURIComponent(groupUuid);
            return get(url).then(function (resp) { return resp.data || resp; });
        },

        // -----------------------------------------------------------------------
        // Google OAuth
        // -----------------------------------------------------------------------

        /**
         * Start Google OAuth login.
         * Fetches the authorization URL from the backend and redirects the browser.
         * @returns {Promise<void>}
         */
        /**
         * Start an OAuth login flow for any provider.
         * Stores the provider in sessionStorage so the callback page knows which provider to complete.
         * @param {string} provider     - e.g. 'google', 'apple', 'github', 'microsoft'
         * @param {string} [callbackUrl] - URL the provider should redirect back to.
         *                                 Defaults to the current page URL, keeping its
         *                                 query string (minus code/state) and stripping the
         *                                 hash — so ?redirect= survives the OAuth round-trip.
         *                                 Must be registered in the provider's console AND
         *                                 allowed by the backend (the ALLOWED_REDIRECT_URLS
         *                                 setting, or the resolved group's
         *                                 metadata["allowed_redirect_urls"]).
         * @param {object} [options]
         * @param {string} [options.group_uuid] - Group to begin under. The backend then
         *                                 applies that group's registration rules to a
         *                                 new account and adds it to the group. The
         *                                 hosted auth pages pass their own GROUP_UUID.
         * @returns {Promise<void>}
         */
        startOAuthLogin: function (provider, callbackUrl, options) {
            // options.signal: a begin abandoned while in flight never
            // navigates (#13060), so a newer sign-in on the page is not
            // carried off to the provider.
            var signal = options && options.signal;
            if (signal && signal.aborted) return Promise.reject(_abortError());
            // Preserve the page's query string (e.g. ?redirect=) so the user
            // returns to the right place after the provider round-trip. Drop
            // code/state, which are stale completion params from a prior attempt.
            var qp = new URLSearchParams(window.location.search);
            qp.delete('code');
            qp.delete('state');
            var qs = qp.toString();
            var redirectUri = callbackUrl ||
                (window.location.origin + window.location.pathname + (qs ? '?' + qs : ''));
            var url = ep('oauthBegin', { provider: provider }) + '?redirect_uri=' + encodeURIComponent(redirectUri);
            if (options && options.group_uuid) url += '&group_uuid=' + encodeURIComponent(options.group_uuid);
            return get(url, null, signal)
                .then(function (resp) {
                    _live(signal);
                    var d = resp.data || resp;
                    if (!d.auth_url) throw new Error('No auth_url in OAuth begin response');
                    // Stored only by the begin that navigates, so the
                    // callback always completes with the provider the
                    // person was sent to, never an abandoned one.
                    sessionStorage.setItem('oauth_provider', provider);
                    window.location.href = d.auth_url;
                });
        },

        /** Provider shortcuts for startOAuthLogin: (callbackUrl, options) are passed through. */
        startGoogleLogin: function (callbackUrl, options) {
            return MojoAuth.startOAuthLogin('google', callbackUrl, options);
        },

        startAppleLogin: function (callbackUrl, options) {
            return MojoAuth.startOAuthLogin('apple', callbackUrl, options);
        },

        startGitHubLogin: function (callbackUrl, options) {
            return MojoAuth.startOAuthLogin('github', callbackUrl, options);
        },

        startMicrosoftLogin: function (callbackUrl, options) {
            return MojoAuth.startOAuthLogin('microsoft', callbackUrl, options);
        },

        /**
         * Complete OAuth login for any provider — call this on your OAuth callback page.
         * Reads ?code and ?state from the current URL automatically.
         * Stores tokens on success.
         *
         * NOTE: a new account whose email the provider did not confirm
         * (often a personal Microsoft account) gets no tokens yet. The answer is returned unsaved:
         * { email_verification_required: true, pending_token, email,
         *   expires_in, provider }. A 6-digit code was emailed; pass it to
         * verifyOAuthEmail() with the pending_token. Keep the token in memory.
         *
         * An account that must pass MFA gets { mfa_required, mfa_token,
         * mfa_methods } instead, also unsaved; finish it with verifyTotp() or
         * recoverTotp(). Never call this again for the same ?code: a provider
         * authorization code is single-use (RFC 6749 4.1.2), so a restart means
         * a new startOAuthLogin().
         * @param {string} provider  - e.g. 'google'
         * @param {object} [options] - { signal }
         * @returns {Promise<object>}
         */
        completeOAuthLogin: function (provider, options) {
            var params = new URLSearchParams(window.location.search);
            var code  = params.get('code');
            var state = params.get('state');
            var signal = options && options.signal;
            if (!code) return Promise.reject(new Error('No OAuth code in URL'));
            return post(ep('oauthComplete', { provider: provider }), _withDevice({
                code: code,
                state: state
            }), null, signal).then(function (resp) {
                // A failed envelope is an error, never an email-proof answer.
                _live(signal);
                var d = _checkEnvelope(resp);
                // Email proof pending — tokens not issued yet, return raw for caller to handle
                if (d && d.email_verification_required) return d;
                return saveTokens(resp, signal);
            });
        },

        /**
         * Finish an OAuth sign-up held for email proof. Stores tokens on success.
         * @param {string} provider     - The provider from the pending answer.
         * @param {string} pendingToken - pending_token from completeOAuthLogin.
         * @param {string} code         - 6-digit code from the email.
         * @returns {Promise<object>}
         */
        verifyOAuthEmail: function (provider, pendingToken, code) {
            return post(ep('oauthVerifyEmail', { provider: provider }), _withDevice({
                pending_token: pendingToken,
                code: code
            })).then(saveTokens);
        },

        /**
         * Ask for a fresh code for a held OAuth sign-up. The answer is the same
         * whether or not the sign-up is still waiting.
         * @param {string} provider
         * @param {string} pendingToken
         * @returns {Promise<object>}
         */
        resendOAuthEmail: function (provider, pendingToken) {
            return post(ep('oauthResendEmail', { provider: provider }), _withDevice({
                pending_token: pendingToken
            }));
        },

        /** @deprecated use completeOAuthLogin('google') */
        completeGoogleLogin: function () {
            return MojoAuth.completeOAuthLogin('google');
        },

        // -----------------------------------------------------------------------
        // Session helpers
        // -----------------------------------------------------------------------

        /**
         * Log out — clears tokens from localStorage.
         */
        logout: function () {
            localStorage.removeItem(KEYS.access);
            localStorage.removeItem(KEYS.refresh);
            localStorage.removeItem(KEYS.type);
            localStorage.removeItem(KEYS.expires);
        },

        /**
         * Check if the user has a stored access token.
         * Does not validate expiry — use getTokenPayload() for that.
         * @returns {boolean}
         */
        isAuthenticated: function () {
            return !!localStorage.getItem(KEYS.access);
        },

        /**
         * Get the raw access token string.
         * @returns {string|null}
         */
        getToken: function () {
            return localStorage.getItem(KEYS.access);
        },

        /**
         * Get the raw refresh token string.
         * @returns {string|null}
         */
        getRefreshToken: function () {
            return localStorage.getItem(KEYS.refresh);
        },

        /**
         * Which kind of access token is stored: "bearer" (a platform JWT),
         * "grouptoken" (scoped to one group), or null when none is stored.
         * @returns {string|null}
         */
        getTokenType: function () {
            return _tokenType(localStorage.getItem(KEYS.access));
        },

        /**
         * Get the Authorization header value for use in API requests.
         * @returns {string|null}  e.g. "Bearer eyJhbGci..." or "grouptoken gt1..."
         */
        getAuthHeader: function () {
            var t = localStorage.getItem(KEYS.access);
            if (!t) return null;
            // Scheme is derived per call from the CURRENT token, never cached:
            // a session can change kind mid-page (a JWT replaced by a group
            // token, or the reverse) and a stale scheme is a 401.
            return (_tokenType(t) === 'grouptoken' ? 'grouptoken ' : 'Bearer ') + t;
        },

        /**
         * Decode the JWT access token payload (client-side only, no signature verification).
         * @returns {object|null}
         */
        getTokenPayload: function () {
            var token = localStorage.getItem(KEYS.access);
            if (!token) return null;
            try {
                var parts = token.split('.');
                if (parts.length !== 3) return null;
                var base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
                var padding = 4 - (base64.length % 4);
                if (padding !== 4) base64 += '===='.slice(0, padding);
                return JSON.parse(atob(base64));
            } catch (_) {
                return null;
            }
        },

        /**
         * Check if the stored access token is expired.
         *
         * JWT: the exp claim. Group token: the stored token_expires_at, since
         * a gt1. payload has no exp — decoding one as a JWT would report a
         * perfectly valid token as expired.
         *
         * Returns true if expired, missing, or undecodable (fail closed).
         * @returns {boolean}
         */
        isTokenExpired: function () {
            if (MojoAuth.getTokenType() === 'grouptoken') {
                // Missing or unparsable counts as EXPIRED: one re-bounce
                // through the auth origin is cheap; a request carrying a dead
                // group token is a 401 the app has to handle anyway.
                var expiresAt = parseInt(localStorage.getItem(KEYS.expires), 10);
                if (!expiresAt) return true;
                return Math.floor(Date.now() / 1000) >= expiresAt;
            }
            var payload = MojoAuth.getTokenPayload();
            if (!payload || !payload.exp) return true;
            return Math.floor(Date.now() / 1000) >= payload.exp;
        },

        /**
         * Refresh the access token using the stored refresh token.
         * Stores the new tokens on success.
         * @param {object} [options] - { signal }: a refresh abandoned while in
         *                             flight stores nothing.
         * @returns {Promise<object>}
         */
        refreshToken: function (options) {
            // A group-scoped session has no refresh path BY DESIGN — the whole
            // point is that it cannot become a platform JWT. Refuse before the
            // network call so a refresh token stranded by an earlier session
            // can never be spent on behalf of this one.
            if (MojoAuth.getTokenType() === 'grouptoken') {
                return Promise.reject(
                    new Error('A group-scoped session cannot be refreshed'));
            }
            var refreshToken = localStorage.getItem(KEYS.refresh);
            if (!refreshToken) return Promise.reject(new Error('No refresh token stored'));
            var signal = options && options.signal;
            return post(ep('refreshToken'), { refresh_token: refreshToken }, null, signal)
                .then(function (resp) { return saveTokens(resp, signal); });
        },

        // -----------------------------------------------------------------------
        // Cross-origin auth handoff
        //
        // The auth-origin page calls requestHandoffCode() to mint a short-lived,
        // single-use code, appends ?auth_code=<code> to the redirect URL, and the
        // consuming app calls handleAuthCodeFromURL() (or exchangeAuthCode()) on
        // bootstrap to swap the code for a JWT.
        // -----------------------------------------------------------------------

        /**
         * Mint a short-lived handoff code on behalf of the current authenticated
         * session. Requires a stored access token — sends it as Bearer auth.
         *
         * A destination is required by THIS CLIENT and always sent. Whether the
         * server also enforces it is a deployment opt-in: with no allowlist
         * configured the server mints for any destination and files a monitor
         * incident; with AUTH_HANDOFF_ALLOWED_URLS or AUTH_HANDOFF_RESOLVER set
         * it refuses an unlisted one with a 400. Always sending the destination
         * is what makes the monitor incidents and the audit trail useful, and
         * keeps this client correct on a deployment that later opts in.
         *
         * A rejection here means "do not navigate" — never fall back to sending
         * the user to the destination anyway.
         *
         * @param {string} destination - absolute URL the code will be handed to
         * @returns {Promise<{code: string, expires_in: number}>}
         */
        requestHandoffCode: function (destination) {
            // A group-scoped session cannot mint a handoff code — the server
            // refuses it (denies_key_backed_session), and minting one would be
            // a route from a confined credential back to a platform JWT pair.
            if (MojoAuth.getTokenType() === 'grouptoken') {
                return Promise.reject(
                    new Error('A group-scoped session cannot mint a handoff code'));
            }
            var authHeader = MojoAuth.getAuthHeader();
            if (!authHeader) return Promise.reject(new Error('Not authenticated'));
            if (!destination) return Promise.reject(new Error('No handoff destination provided'));
            return post(ep('handoff'), { redirect_uri: destination }, { 'Authorization': authHeader })
                .then(function (resp) {
                    var d = (resp && resp.data) ? resp.data : resp;
                    if (!d || !d.code) throw new Error('No code in handoff response');
                    return d;
                });
        },

        /**
         * Exchange a handoff code for access + refresh tokens. Stores them on success.
         * @param {string} code  - opaque code from ?auth_code=
         * @returns {Promise<object>}
         */
        exchangeAuthCode: function (code) {
            if (!code) return Promise.reject(new Error('No code provided'));
            return post(ep('exchange'), { code: code }).then(saveTokens);
        },

        /**
         * Convenience: read ?auth_code= from current URL and exchange it for a JWT.
         * Cleans the param from the URL after reading. Resolves to null if no
         * auth_code is present.
         * @returns {Promise<object|null>}
         */
        handleAuthCodeFromURL: function () {
            var params = new URLSearchParams(window.location.search);
            var code = params.get('auth_code');
            if (!code) return Promise.resolve(null);

            params.delete('auth_code');
            var newUrl = params.toString()
                ? window.location.pathname + '?' + params.toString()
                : window.location.pathname;
            window.history.replaceState({}, '', newUrl);

            return MojoAuth.exchangeAuthCode(code);
        },

        // -----------------------------------------------------------------------
        // Error helper
        // -----------------------------------------------------------------------

        /**
         * Extract a human-readable error message from a caught error.
         * Works with the MOJO backend error shapes.
         * @param {any} err  - the caught error (object, string, etc.)
         * @returns {string}
         */
        getError: getError,

        /**
         * Strip URLs and spec links (e.g. a raw WebAuthn "See: https://…"
         * message) out of user-facing error text.
         * @param {string} msg
         * @returns {string}
         */
        sanitizeMessage: stripUrls

    };

    return MojoAuth;

}));
