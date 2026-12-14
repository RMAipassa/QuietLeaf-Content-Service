const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.children = []; this.listeners = new Map(); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute() {}
  removeAttribute() {}
  addEventListener(event, callback) { this.listeners.set(event, callback); }
  getBoundingClientRect() { return { top: 0 }; }
}

async function readerFixture(identifier) {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const requests = [];
  const book = { source: "fixture", id: "book", title: "Original fixture" };
  const chapter = { id: identifier, title: "Chapter 91", archived: true };
  const base = "/v1/reader/books/fixture/book";
  const storage = new Map();
  const localStorage = { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) };
  const context = vm.createContext({
    document: { getElementById: element, createElement: () => new Element(),
      documentElement: new Element(), addEventListener() {} },
    location: { search: "?source=fixture&book=book&mode=inspect" },
    history: { replaceState() {} },
    localStorage, crypto: { randomUUID: () => "fixture-client" },
    URL, URLSearchParams, Headers, AbortController,
    requestAnimationFrame: (callback) => callback(),
    window: { localStorage, addEventListener() {}, scrollTo() {}, scrollY: 0, innerHeight: 800 },
    fetch: async (url, options = {}) => {
      requests.push({ url, method: options.method || "GET" });
      let payload;
      if (url === "/v1/health") payload = {};
      else if (url.startsWith("/v1/reader/books?")) payload = { items: [book], total: 1 };
      else if (url === base) payload = { book, chapters: [chapter], progress: null };
      else if (url === base + "/chapters/" + encodeURIComponent(identifier)) {
        payload = { ...chapter, mediaType: "text", text: "An original local fixture.", characters: 26 };
      } else assert.fail("Unexpected request: " + url);
      return { ok: true, status: 200, json: async () => payload };
    },
  });
  for (const script of ["library.js", "progress.js", "reader.js"]) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, "../quietleaf_service/web/" + script), "utf8"), context);
  }
  await new Promise((resolve) => setImmediate(resolve));
  return { elements, requests };
}

for (const length of [100, 101, 133, 256]) {
  test(`saved reader opens a full ${length}-character chapter ID without writing progress in inspection mode`, async () => {
    const identifier = "chapter-91-" + "x".repeat(length - "chapter-91-".length);
    const { elements, requests } = await readerFixture(identifier);
    assert.ok(requests.some((item) => item.url.endsWith("/chapters/" + identifier)));
    assert.equal(elements.get("reader-prose").textContent, "An original local fixture.");
    assert.ok(requests.every((item) => item.method === "GET"));
  });
}

test("saved reader rejects oversized and unsafe chapter IDs before requesting content", async () => {
  for (const identifier of ["chapter-" + "x".repeat(256), "chapter/bad", "../chapter"]) {
    const { requests } = await readerFixture(identifier);
    assert.ok(requests.every((item) => !item.url.includes("/chapters/")));
  }
});
