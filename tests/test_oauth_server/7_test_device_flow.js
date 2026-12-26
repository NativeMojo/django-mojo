// Runs the device page's real inline script against a small fake page and
// reports where the browser was sent (#11060). Input on stdin:
//   {script, signedIn, lookup, approve}; lookup/approve are HTTP statuses.
// Output: {visited: [url, ...], posted: [path, ...], messages: [text, ...]}
const vm = require('vm');

const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const CODE = 'BCDF-GHJK';
const visited = [];
const posted = [];
const messages = [];
const elements = {};

function element(id) {
  if (!elements[id]) {
    elements[id] = {
      id, value: '', textContent: '', style: {}, handlers: {},
      classList: { toggle() {} },
      appendChild() {},
      addEventListener(name, handler) { this.handlers[name] = handler; },
    };
  }
  return elements[id];
}
element('device-user-code').value = CODE;

const answer = (status, data) => Promise.resolve({
  status, ok: status < 400, json: () => Promise.resolve({ data }),
});

const context = {
  MojoAuth: {
    isAuthenticated: () => input.signedIn,
    getTokenType: () => 'bearer',
    getToken: () => 'synthetic-token',
  },
  document: {
    getElementById: element,
    querySelectorAll: () => [],
    createElement: () => ({ style: {} }),
  },
  fetch(url, options) {
    if (!options.method) return answer(200, { email: 'operator@example.com' });
    posted.push(url);
    if (url.endsWith('/lookup')) return answer(input.lookup, { user_code: CODE });
    return answer(input.approve, {});
  },
};
context.window = {
  _mat: {
    setLoading() {}, hideMessage() {},
    showMessage: (text) => messages.push(text),
  },
  _matConfig: { apiBase: '' },
  location: { assign: (url) => visited.push(url) },
};

const settle = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
  vm.runInNewContext(input.script, context);
  await settle();
  for (const id of ['btn-device-continue', 'btn-device-approve']) {
    // A page that has already navigated away takes no more clicks.
    if (visited.length) break;
    element(id).handlers.click();
    await settle();
  }
  process.stdout.write(JSON.stringify({ visited, posted, messages }));
})();
