// Runs the real frontend/app.js against a minimal fake page, then evaluates a test snippet
// in the same scope. Offline: Leaflet is a stub and fetch never answers.
// Usage: node frontend_harness.js <app.js> < snippet   -> prints the snippet's value as JSON
const fs = require("fs");
const vm = require("vm");

const chain = new Proxy(function () {}, {
  get: (_, k) => (k === Symbol.toPrimitive ? () => "" : chain),
  apply: () => chain,
});
const elements = {};
function element() {
  const classes = new Set();
  const el = {
    value: "", textContent: "", innerHTML: "", dataset: {}, style: {}, hidden: false, disabled: false,
    checked: false, handlers: {},
    classList: {
      add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
      toggle: (c, on = !classes.has(c)) => { on ? classes.add(c) : classes.delete(c); return on; },
    },
    addEventListener: (type, fn) => { el.handlers[type] = fn; },
    append: (x) => { el.textContent += typeof x === "string" ? x : x.textContent; },
    appendChild: () => {}, setAttribute: () => {}, focus: () => {},
    querySelector: () => null, querySelectorAll: () => [],
  };
  return el;
}
const document = {
  getElementById: (id) => (elements[id] ||= element()),
  createElement: element, querySelectorAll: () => [],
};
const context = vm.createContext({
  L: chain, document, console, navigator: {}, fetch: () => new Promise(() => {}),
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  prompt: () => "10:30",
});
context.window = context;
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
Promise.resolve(vm.runInContext(fs.readFileSync(0, "utf8"), context))
  .then((out) => process.stdout.write(JSON.stringify(out)));
