// Runs the pay page's own script against a small stand-in for a browser. The page is on
// stdin. The first argument says which buttons to `press`, what the server has to `reply` to
// that, how the `payment` is doing then, or from the start when nothing is pressed, and what the
// `bill` has besides. With `gone` the server knows the link no more after the first one. Prints
// what the customer sees after that. A button they cannot press is `off`.
//
// Two ids in one text are pressed before there is an answer. Besides ids, `press` takes "all",
// which opens the list of what is on the bill, "again" for the button in its message, and
// {"search": "zoo"} or {"plan": "Pro"} for what they type or choose.
// `lines` is what is on the list, and `lost` how many times asking for it has no answer.
const vm = require("node:vm");
const page = require("node:fs").readFileSync(0, "utf8");
const script = page.match(/<script nonce="[^"]*">([\s\S]*?)<\/script>/)[1];
const {press, reply, payment, bill: more, gone, lines = [], lost = 0} = JSON.parse(process.argv[2]);

const found = {}, sent = [], went = [], asked = [], read = [], heard = {};
let link = null, focus = null, missed = 0;
const paper = {getAttribute: () => "Invoice 1", style: {getPropertyValue: () => ""}};
const PATHS = '{"invoice": "invoice", "pay": "pay", "payment": "payment", "lines": "lines"}';

class Element {
  constructor(id) { Object.assign(this, {id, inside: [], className: "", value: "", own: id === "paths" ? PATHS : ""}); }
  get textContent() { return this.own + this.inside.map((one) => one.textContent ?? one).join(""); }
  set textContent(text) { this.own = text; this.inside = []; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, call) { this[name] = call; }
  append(...all) {
    this.inside.push(...all);
    if (this.id === "say") link = [all[1].href, all[1].target];
  }
  replaceChildren(...all) { this.own = ""; this.inside = all; }
  querySelector(name) { return name === ".bill" ? paper : bill.list ? at("all") : null; }
  focus() { focus = this.id; }
}
const at = (id) => found[id] ||= new Element(id);
const bill = {revision: 1, status: "open", number: "INV-1", pay_with: ["card"], balance_text: "$1.00", list: null,
  html: {invoice: "x", receipt: ""}, ...more};
const answer = (status, body) => ({ok: status < 400, status, json: async () => body, blob: async () => body});
const settled = (wait = 20) => new Promise((done) => setTimeout(done, wait));
let pressed = false;

const states = [null];
const move = () => heard.popstate({state: states[states.length - 1]});
const history = {
  get state() { return states[states.length - 1]; },
  replaceState(state) { states[states.length - 1] = state; }, pushState(state) { states.push(state); },
  back() { states.pop(); move(); },
};

function listed({search, title, start, size, download_format: file}) {
  if (missed++ < lost) return answer(500, {});
  if (file) return answer(200, lines);
  const all = lines.filter((one) => one.name.toLowerCase().includes(search.toLowerCase()) && (!title || one.title === title));
  return answer(200, {status: true, count: all.length, data: all.slice(start, start + size)});
}

vm.runInNewContext(script, {
  document: {
    getElementById: at, documentElement: {style: {setProperty() {}}},
    createElement: (name) => Object.assign(new Element(name), {click() { went.push(this.download); }}),
  },
  location: {hash: "#token", pathname: "/", reload() {}, assign: (url) => went.push(url)},
  sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  history, window: {addEventListener(name, call) { heard[name] = call; }, scrollTo() {}},
  crypto: globalThis.crypto, setTimeout, clearTimeout, URL: {createObjectURL: () => "blob", revokeObjectURL() {}},
  fetch: async (path, {body}) => {
    const {token, ...values} = JSON.parse(body);
    if (path === "pay") sent.push(JSON.parse(body));
    if (path === "lines") asked.push(values);
    if (path === "invoice") read.push(values);
    if (path === "pay" || (gone && pressed)) return answer(...reply);
    if (path === "invoice") return answer(200, {status: true, data: bill});
    if (path === "lines") return listed(values);
    if (payment && (pressed || !press.length)) return answer(200, {status: true, data: payment});
    return answer(404, {status: false, error_code: "not_found"});
  },
});

(async () => {
  await settled();
  for (const one of press) {
    pressed = true;
    if (one === "again") at("list_say").inside[1].click();
    else if (typeof one === "string") one.split(" ").forEach((id) => at(id).disabled || at(id).click());
    else {
      const [[id, value]] = Object.entries(one);
      at(id).value = value;
      at(id)[id === "search" ? "input" : "change"]();
    }
    await settled(one.search === undefined ? 20 : 300);
  }
  const back = !at("bar").hidden && !at("back").hidden;
  const seen = (id) => at(id).textContent;
  const list = at("page").className !== "listing" ? null : {
    title: seen("list_title"), about: seen("list_about"), plans: at("plan").inside.map((one) => one.textContent),
    says: seen("list_say"), typed: at("search").value,
    rows: at("table").hidden ? [] : at("rows").inside.map((row) => row.inside.map((cell) => cell.textContent)),
    range: at("turn").hidden ? "" : seen("range"),
    buttons: at("turn").hidden ? [] : ["previous", "next"].filter((id) => !at(id).disabled)};
  const result = JSON.stringify({
    says: seen("say"), link, sent, went, list, asked, read, focus,
    buttons: ["pay", "transfer"].filter((id) => !at(id).hidden).map((id) => id + (at(id).disabled ? " off" : "")),
    back: back ? [at("back").href, at("back_label").textContent] : null});
  process.stdout.write(result, () => process.exit());     // a download leaves a timer
})();
