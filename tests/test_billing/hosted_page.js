// Runs the pay page's own script against a small stand-in for a browser. The page is on
// stdin. The first argument is what the server answers when Pay is pressed.
// Prints what the customer sees after that.
const vm = require("node:vm");
const page = require("node:fs").readFileSync(0, "utf8");
const script = page.match(/<script nonce="[^"]*">([\s\S]*?)<\/script>/)[1];
const refused = JSON.parse(process.argv[2]);

const found = {};
const paper = {getAttribute: () => "Invoice 1", style: {getPropertyValue: () => ""}};
const at = (id) => found[id] ||= {
  id, textContent: id === "paths" ? '{"invoice": "invoice", "pay": "pay", "payment": "payment"}' : "",
  setAttribute() {}, querySelector: () => paper,
  addEventListener(name, call) { this[name] = call; },
};
const bill = {revision: 1, status: "open", can_pay: true, balance_text: "USD 1.00", html: {invoice: "x", receipt: ""}};
const answer = (status, body) => ({ok: status < 400, status, json: async () => body});
const settled = () => new Promise((done) => setTimeout(done, 20));

vm.runInNewContext(script, {
  document: {getElementById: at, documentElement: {style: {setProperty() {}}}},
  location: {hash: "#token", pathname: "/", reload() {}, assign() {}},
  sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  history: {replaceState() {}}, window: {addEventListener() {}}, crypto: globalThis.crypto, setTimeout,
  fetch: async (path) => path === "pay" ? answer(...refused) : answer(200, {status: true, data: bill}),
});

(async () => {
  await settled();
  at("pay").click();
  await settled();
  console.log(JSON.stringify({says: at("say").textContent, can_pay: !at("pay").hidden && !at("pay").disabled}));
})();
