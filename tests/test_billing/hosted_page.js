// Runs the pay page's own script against a small stand-in for a browser. The page is on
// stdin. The first argument says which buttons to `press`, what the server has to `reply` to
// that, how the `payment` is doing then, or from the start when nothing is pressed, and what the
// `bill` has besides. With `gone` the server knows the link no more after the first one. Prints
// what the customer sees after that. A button they cannot press is `off`.
const vm = require("node:vm");
const page = require("node:fs").readFileSync(0, "utf8");
const script = page.match(/<script nonce="[^"]*">([\s\S]*?)<\/script>/)[1];
const {press, reply, payment, bill: more, gone} = JSON.parse(process.argv[2]);

const found = {}, sent = [], went = [];
let link = null;
const paper = {getAttribute: () => "Invoice 1", style: {getPropertyValue: () => ""}};
const at = (id) => found[id] ||= {
  id, textContent: id === "paths" ? '{"invoice": "invoice", "pay": "pay", "payment": "payment"}' : "",
  setAttribute(name, value) { this[name] = value; }, querySelector: () => paper,
  addEventListener(name, call) { this[name] = call; },
  append(space, one) { this.textContent += space + one.textContent; link = [one.href, one.target]; },
};
const bill = {revision: 1, status: "open", pay_with: ["card"], balance_text: "USD 1.00", html: {invoice: "x", receipt: ""}, ...more};
const answer = (status, body) => ({ok: status < 400, status, json: async () => body});
const settled = () => new Promise((done) => setTimeout(done, 20));
let pressed = false;

vm.runInNewContext(script, {
  document: {
    getElementById: at, documentElement: {style: {setProperty() {}}},
    createElement: () => ({setAttribute(name, value) { this[name] = value; }}),
  },
  location: {hash: "#token", pathname: "/", reload() {}, assign: (url) => went.push(url)},
  sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  history: {replaceState() {}}, window: {addEventListener() {}}, crypto: globalThis.crypto, setTimeout,
  fetch: async (path, {body}) => {
    if (path === "pay") sent.push(JSON.parse(body));
    if (path === "pay" || (gone && pressed)) return answer(...reply);
    if (path === "invoice") return answer(200, {status: true, data: bill});
    if (payment && (pressed || !press.length)) return answer(200, {status: true, data: payment});
    return answer(404, {status: false, error_code: "not_found"});
  },
});

(async () => {
  await settled();
  for (const id of press) {
    pressed = true;
    at(id).click();
    await settled();
  }
  const back = !at("bar").hidden && !at("back").hidden;
  console.log(JSON.stringify({
    says: at("say").textContent, link, sent, went,
    buttons: ["pay", "transfer"].filter((id) => !at(id).hidden).map((id) => id + (at(id).disabled ? " off" : "")),
    back: back ? [at("back").href, at("back_label").textContent] : null}));
})();
