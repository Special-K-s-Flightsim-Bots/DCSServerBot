/* THE EMBED WIDGET HARNESS — the shipped `static/embed.js` driven against a minimal DOM.
 *
 * WHY A BROWSER-LESS HARNESS EXISTS. The widget's work is invisible in markup: it builds an iframe
 * on a page it does not own, it decides which iframe a height message belongs to, and it throttles
 * a re-measure request. This loads the REAL shipped file (no copy, no re-implementation) into a DOM
 * stub and fires the events a browser would.
 *
 * THE STUB carries every primitive the file calls: `document.{readyState,baseURI,documentElement,
 * addEventListener,querySelectorAll,createElement}`, each element's `getAttribute`/`setAttribute`/
 * `hasAttribute`/`querySelector`/`appendChild`/`children`/`style`, an iframe's `contentWindow` with a
 * recording `postMessage`, `window.{addEventListener,setTimeout,clearTimeout}` and a queued timer
 * runner. `URL` is the platform's own, so the query handling under test is the real one.
 *
 * Usage: node embed_harness.js [path to embed.js] -> one JSON object on stdout, exit 1 on any
 * failed case (`cases` lists each case with its verdict).
 */
"use strict";

const fs = require("fs");
const path = require("path");

const SOURCE = fs.readFileSync(
  process.argv[2] || path.join(__dirname, "..", "services", "webservice", "static", "embed.js"),
  "utf8",
);
const PAGE = "https://third-party.example/page.html";

/* ------------------------------------------------------------------ the minimal DOM */

function element(tag) {
  const node = {
    tagName: tag,
    children: [],
    parentNode: null,
    attributes: {},
    style: {},
    handlers: {},
    contentWindow: null,
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    },
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name); },
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    addEventListener(kind, fn) { (this.handlers[kind] = this.handlers[kind] || []).push(fn); },
    fire(kind, event) { (this.handlers[kind] || []).forEach((fn) => fn(event || {})); },
    /* the file asks each host whether it already carries a built frame */
    querySelector(selector) {
      const marker = selector.replace(/^\[|\]$/g, "");
      const walk = (root) => {
        for (let i = 0; i < root.children.length; i += 1) {
          const child = root.children[i];
          if (child.hasAttribute(marker)) { return child; }
          const found = walk(child);
          if (found) { return found; }
        }
        return null;
      };
      return walk(this);
    },
  };
  return node;
}

function allFrames(hosts) {
  const frames = [];
  const walk = (root) => {
    root.children.forEach((child) => {
      if (child.hasAttribute("data-dcssb-frame")) { frames.push(child); }
      walk(child);
    });
  };
  hosts.forEach(walk);
  return frames;
}

function makeWorld(spec) {
  const hosts = spec.hosts.map((attributes) => {
    const host = element("div");
    Object.keys(attributes).forEach((name) => host.setAttribute(name, attributes[name]));
    return host;
  });

  const timers = [];
  const posts = [];
  const windowHandlers = {};

  const window = {
    addEventListener(kind, fn) { (windowHandlers[kind] = windowHandlers[kind] || []).push(fn); },
    setTimeout(fn) { const entry = {fn, cancelled: false}; timers.push(entry); return entry; },
    clearTimeout(entry) {
      if (!entry) { return; }
      entry.cancelled = true;
      const at = timers.indexOf(entry);
      if (at >= 0) { timers.splice(at, 1); }
    },
  };

  const documentElement = {};
  const documentHandlers = {};

  const document = {
    readyState: spec.readyState || "interactive",
    baseURI: PAGE,
    documentElement,
    addEventListener(kind, fn) { (documentHandlers[kind] = documentHandlers[kind] || []).push(fn); },
    fire(kind, event) { (documentHandlers[kind] || []).forEach((fn) => fn(event || {})); },
    querySelectorAll(selector) {
      if (selector === "[data-dcssb]") { return hosts; }
      if (selector === "[data-dcssb-frame]") { return allFrames(hosts); }
      throw new Error("the shipped file asked for an unexpected selector: " + selector);
    },
    createElement(tag) {
      const node = element(tag);
      if (tag === "iframe") {
        node.contentWindow = {
          postMessage(message, targetOrigin) { posts.push({frame: node, message, targetOrigin}); },
        };
      }
      return node;
    },
  };

  const run = () => new Function("document", "window", "URL", SOURCE)(document, window, URL);

  const world = {
    hosts, window, document, documentElement, timers, posts, windowHandlers, run,
    frames: () => allFrames(hosts),
    runTimers() {
      timers.splice(0).forEach((entry) => { if (!entry.cancelled) { entry.fn(); } });
    },
    fire(kind, event) { (windowHandlers[kind] || []).forEach((fn) => fn(event || {})); },
    listeners: (kind) => (windowHandlers[kind] || []).length,
  };
  return world;
}

/* ------------------------------------------------------------------ cases */

const results = [];
const states = {};

function check(name, fn) {
  const failures = [];
  const record = (condition, message) => { if (!condition) { failures.push(message); } };
  try {
    fn(record);
  } catch (error) {
    failures.push("threw: " + String(error && error.stack ? error.stack : error));
  }
  results.push({case: name, ok: failures.length === 0, failures});
}

/* 1. ONE host, one iframe, the exact src, and the frame's own contract. */
check("builds one iframe with the right src", (record) => {
  const world = makeWorld({
    hosts: [{"data-dcssb": "https://host/group1/leaderboard", "data-theme": "light"}],
  });
  world.run();
  const frames = world.frames();
  record(frames.length === 1, "expected one iframe, got " + frames.length);
  if (!frames.length) { return; }
  const frame = frames[0];
  record(frame.getAttribute("src") === "https://host/group1/leaderboard?embed=1&theme=light",
         "src was " + frame.getAttribute("src"));
  record(frame.getAttribute("title") === "host", "title was " + frame.getAttribute("title"));
  record(frame.getAttribute("loading") === "lazy", "loading was " + frame.getAttribute("loading"));
  record(frame.getAttribute("style") === "width:100%;border:0;display:block",
         "style was " + frame.getAttribute("style"));
  record(frame.style.height === "420px", "initial height was " + frame.style.height);
  record(frame.parentNode === world.hosts[0], "the frame was not put in its host");
  states.built = {
    src: frame.getAttribute("src"),
    title: frame.getAttribute("title"),
    loading: frame.getAttribute("loading"),
    style: frame.getAttribute("style"),
    height: frame.style.height,
    marker: frame.hasAttribute("data-dcssb-frame"),
    attached: frame.parentNode === world.hosts[0],
  };
});

/* 2. THE SAME TAG TWICE: a second evaluation does not build a second iframe nor bind again. */
check("a second run does not duplicate", (record) => {
  const world = makeWorld({hosts: [{"data-dcssb": "https://host/group1/leaderboard"}]});
  world.run();
  world.run();
  record(world.frames().length === 1, "the second run built another frame");
  record(world.hosts[0].children.length === 1, "the host holds " + world.hosts[0].children.length);
  record(world.listeners("message") === 1, "message bound " + world.listeners("message") + " times");
  record(world.listeners("resize") === 1, "resize bound " + world.listeners("resize") + " times");
  states.twice = {frames: world.frames().length, children: world.hosts[0].children.length,
                  message: world.listeners("message"), resize: world.listeners("resize")};
});

/* 3. ABSENT THEME omits the parameter, and an EXISTING query survives in place. */
check("absent theme omits the param", (record) => {
  const world = makeWorld({hosts: [{"data-dcssb": "https://host/group1/leaderboard"}]});
  world.run();
  const src = world.frames()[0].getAttribute("src");
  record(src === "https://host/group1/leaderboard?embed=1", "src was " + src);
  const query = makeWorld({
    hosts: [{"data-dcssb": "https://host/group1/leaderboard?page=2&sort=name", "data-theme": "dark"}],
  });
  query.run();
  const kept = query.frames()[0].getAttribute("src");
  record(kept === "https://host/group1/leaderboard?page=2&sort=name&embed=1&theme=dark",
         "src with an existing query was " + kept);
  states.theme = {absent: src, preserved: kept};
});

/* 4. A height from the RIGHT source resizes THAT frame and nothing else. */
check("a message from the right source resizes", (record) => {
  const world = makeWorld({
    hosts: [{"data-dcssb": "https://host/group1/leaderboard"},
            {"data-dcssb": "https://other.example/group2/overview"}],
  });
  world.run();
  const [first, second] = world.frames();
  world.fire("message", {data: {type: "dcssb-embed-height", height: 900},
                         origin: "https://host", source: first.contentWindow});
  record(first.style.height === "900px", "the sender's height was not applied: " + first.style.height);
  record(second.style.height === "420px", "the other widget was resized to " + second.style.height);
  states.right_source = {first: first.style.height, second: second.style.height};
});

/* 5. A WRONG source, origin or type — and a non-numeric height — change nothing. */
check("a message from a wrong source or a wrong type does nothing", (record) => {
  const world = makeWorld({hosts: [{"data-dcssb": "https://host/group1/leaderboard"}]});
  world.run();
  const frame = world.frames()[0];
  const stranger = {postMessage() {}};

  world.fire("message", {data: {type: "dcssb-embed-height", height: 900},
                         origin: "https://host", source: stranger});
  record(frame.style.height === "420px", "an unknown source resized the frame");

  world.fire("message", {data: {type: "dcssb-embed-height", height: 900},
                         origin: "https://spoofed.example", source: frame.contentWindow});
  record(frame.style.height === "420px", "a spoofed origin resized the frame");

  world.fire("message", {data: {type: "dcssb-embed-something", height: 900},
                         origin: "https://host", source: frame.contentWindow});
  record(frame.style.height === "420px", "a wrong message type resized the frame");

  world.fire("message", {data: {type: "dcssb-embed-height", height: "900&promo=1"},
                         origin: "https://host", source: frame.contentWindow});
  record(frame.style.height === "420px", "a non-numeric height resized the frame");

  world.fire("message", {data: "dcssb-embed-height", origin: "https://host",
                         source: frame.contentWindow});
  record(frame.style.height === "420px", "a string payload resized the frame");

  states.wrong = {height: frame.style.height};
});

/* 6. CLAMP: a value under 120 and one over 4000 are held to the range. */
check("a height is clamped to 120..4000", (record) => {
  const world = makeWorld({hosts: [{"data-dcssb": "https://host/group1/leaderboard"}]});
  world.run();
  const frame = world.frames()[0];
  world.fire("message", {data: {type: "dcssb-embed-height", height: 12},
                         origin: "https://host", source: frame.contentWindow});
  record(frame.style.height === "120px", "a small height was not clamped: " + frame.style.height);
  const low = frame.style.height;
  world.fire("message", {data: {type: "dcssb-embed-height", height: 999999},
                         origin: "https://host", source: frame.contentWindow});
  record(frame.style.height === "4000px", "a large height was not clamped: " + frame.style.height);
  states.clamp = {low, high: frame.style.height};
});

/* 7. RESIZE: one post per burst, per frame, at that frame's own origin. */
check("a window resize posts one re-measure request per frame", (record) => {
  const world = makeWorld({
    hosts: [{"data-dcssb": "https://host/group1/leaderboard"},
            {"data-dcssb": "https://other.example/group2/overview"}],
  });
  world.run();
  world.fire("resize");
  world.fire("resize");
  world.fire("resize");
  record(world.posts.length === 0, "a request went out before the throttle elapsed");
  world.runTimers();
  record(world.posts.length === 2, "expected one request per frame, got " + world.posts.length);
  const [first, second] = world.frames();
  const target = world.posts.map((entry) => entry.targetOrigin);
  record(target.indexOf("https://host") >= 0, "the first frame's own origin was not used: " + target);
  record(target.indexOf("https://other.example") >= 0,
         "the second frame's own origin was not used: " + target);
  record(world.posts[0].frame === first && world.posts[1].frame === second,
         "the request did not go to each frame's own contentWindow");
  record(world.posts.every((entry) => entry.message && entry.message.type === "dcssb-embed-resize"),
         "the request's type was not dcssb-embed-resize");
  world.fire("resize");
  world.runTimers();
  record(world.posts.length === 4, "the second burst posted " + (world.posts.length - 2) + " times");
  states.resize = {posts: world.posts.length,
                   targets: world.posts.map((entry) => entry.targetOrigin),
                   types: world.posts.map((entry) => entry.message.type)};
});

/* 8. NO HOST ELEMENTS: nothing built, nothing bound — the zero-cost case on our own site. */
check("a document with no hosts does nothing", (record) => {
  const world = makeWorld({hosts: []});
  world.run();
  record(world.frames().length === 0, "a frame was built with no host");
  record(world.listeners("message") === 0, "message was bound on an empty document");
  record(world.listeners("resize") === 0, "resize was bound on an empty document");
  record(world.documentElement.__dcssbEmbedBound === undefined,
         "the document was marked bound on an empty document");
  states.empty = {frames: world.frames().length, message: world.listeners("message"),
                  resize: world.listeners("resize")};
});

/* 9. THE DEFERRED/ASYNC TAG: a document still loading waits for DOMContentLoaded. */
check("a script that runs while the document loads waits for DOMContentLoaded", (record) => {
  const world = makeWorld({readyState: "loading",
                           hosts: [{"data-dcssb": "https://host/group1/leaderboard"}]});
  world.run();
  record(world.frames().length === 0, "the frame was built before the document was parsed");
  world.document.fire("DOMContentLoaded", {});
  record(world.frames().length === 1, "the frame was not built on DOMContentLoaded");
  states.deferred = {before: 0, after: world.frames().length};
});

/* 10. A data-height and data-title are honoured. */
check("data-height and data-title are honoured", (record) => {
  const world = makeWorld({
    hosts: [{"data-dcssb": "https://host/group1/leaderboard", "data-height": "640",
             "data-title": "Group One — Leaderboard"}],
  });
  world.run();
  const frame = world.frames()[0];
  record(frame.style.height === "640px", "height was " + frame.style.height);
  record(frame.getAttribute("title") === "Group One — Leaderboard",
         "title was " + frame.getAttribute("title"));
  states.attributes = {height: frame.style.height, title: frame.getAttribute("title")};
});

/* ------------------------------------------------------------------ report */

const failed = results.filter((entry) => !entry.ok);
process.stdout.write(JSON.stringify({cases: results, states}, null, 2));
if (failed.length) {
  failed.forEach((entry) => {
    process.stderr.write("FAIL " + entry.case + "\n  " + entry.failures.join("\n  ") + "\n");
  });
  process.exit(1);
}
