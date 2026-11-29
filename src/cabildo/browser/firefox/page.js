// The operations of the browser tools on one page, in the Firefox extension. It runs as a content
// script, after injected.js: Playwright's own page script, which makes the snapshot, its element
// refs and the selectors, so they are the same as in cabildo's other browsers.
//
// Events made by a script are not "trusted" (event.isTrusted is false), except the text that
// execCommand inserts. A script's key press does nothing by itself, so `press` does the default
// action of the keys agents use.

globalThis.cabildoPage ??= (() => {
  const injected = globalThis.cabildoInjected;
  const WAIT_MS = 15000;
  const FOCUSABLE = "a[href], button, input, select, textarea, summary, [tabindex]";
  let chooser = null; // the file input that was clicked last

  const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

  function matches(target) {
    return injected.querySelectorAll(injected.parseSelector(target), document);
  }

  /** The one element `target` names, once it is in every state of `states`. */
  async function element(target, states = []) {
    const end = Date.now() + WAIT_MS;
    // A hidden tab draws no frames, so "stable" would never be answered.
    const wanted = document.hidden ? states.filter((s) => s !== "stable") : states;
    let problem = "no element matches";
    for (;;) {
      const found = matches(target);
      if (found.length > 1) {
        throw new Error(`${found.length} elements match ${target}: use a ref from the snapshot`);
      }
      if (found.length === 1) {
        const state = wanted.length
          ? await injected.checkElementStates(found[0], wanted, true)
          : undefined;
        if (state === undefined) {
          return found[0];
        }
        problem = `the element is not ${state.missingState ?? "in the page"}`;
      }
      if (Date.now() > end) {
        throw new Error(`${problem}: ${target}`);
      }
      await sleep(100);
    }
  }

  /** The centre of `el`, scrolled into view. Throws when another element covers it. */
  function pointOn(el) {
    el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    const box = el.getBoundingClientRect();
    const point = { x: box.left + box.width / 2, y: box.top + box.height / 2 };
    const hit = injected.expectHitTarget(point, el);
    if (hit !== "done") {
      throw new Error(`${hit.hitTargetDescription} intercepts the pointer`);
    }
    return point;
  }

  function fire(el, Kind, type, init) {
    return el.dispatchEvent(
      new Kind(type, { bubbles: true, cancelable: true, composed: true, ...init }),
    );
  }

  function over(el, at) {
    fire(el, PointerEvent, "pointerover", at);
    fire(el, MouseEvent, "mouseover", at);
    fire(el, PointerEvent, "pointerenter", { ...at, bubbles: false });
    fire(el, MouseEvent, "mouseenter", { ...at, bubbles: false });
    fire(el, PointerEvent, "pointermove", at);
    fire(el, MouseEvent, "mousemove", at);
  }

  function fileInput(el) {
    const control = el.closest("label")?.control ?? el;
    return control.matches("input[type=file]") ? control : null;
  }

  async function click({ target, button = "left", count = 1, modifiers = [] }) {
    const el = await element(target, ["visible", "enabled", "stable"]);
    const file = fileInput(el);
    if (file) {
      chooser = file; // only a person's own click opens the file dialog
      return { chooser: true };
    }
    const point = pointOn(el);
    const control = modifiers.includes("ControlOrMeta") && !navigator.platform.startsWith("Mac");
    const meta = modifiers.includes("ControlOrMeta") && !control;
    const which = { left: 0, middle: 1, right: 2 }[button];
    const at = {
      clientX: point.x,
      clientY: point.y,
      button: which,
      altKey: modifiers.includes("Alt"),
      ctrlKey: control || modifiers.includes("Control"),
      metaKey: meta || modifiers.includes("Meta"),
      shiftKey: modifiers.includes("Shift"),
    };
    over(el, at);
    for (let detail = 1; detail <= count; detail++) {
      const held = { ...at, detail, buttons: which === 2 ? 2 : which === 1 ? 4 : 1 };
      fire(el, PointerEvent, "pointerdown", held);
      if (fire(el, MouseEvent, "mousedown", held)) {
        el.closest(FOCUSABLE)?.focus();
      }
      fire(el, PointerEvent, "pointerup", { ...at, detail });
      fire(el, MouseEvent, "mouseup", { ...at, detail });
      if (which === 2) {
        fire(el, MouseEvent, "contextmenu", { ...at, detail });
      } else {
        fire(el, MouseEvent, which === 0 ? "click" : "auxclick", { ...at, detail });
      }
    }
    if (count === 2 && which === 0) {
      fire(el, MouseEvent, "dblclick", { ...at, detail: 2 });
    }
    return {};
  }

  async function hover({ target }) {
    const el = await element(target, ["visible", "stable"]);
    const point = pointOn(el);
    over(el, { clientX: point.x, clientY: point.y });
  }

  /** Type `text` at the cursor of the focused element, as the editor of the page would. */
  function insert(text) {
    return document.execCommand(text ? "insertText" : "delete", false, text);
  }

  async function fill({ target, value }) {
    const el = await element(target, ["visible", "enabled", "editable"]);
    const result = injected.fill(el, value);
    if (result === "error:notconnected") {
      throw new Error(`the element left the page: ${target}`);
    }
    if (result !== "needsinput") {
      return;
    }
    insert(value);
    const field = injected.retarget(el, "follow-label");
    if (field.matches("input, textarea") && field.value !== value) {
      field.value = value; // the editor refused, as a number field can
      fire(field, Event, "input");
    }
  }

  async function type({ target, text }) {
    const el = await element(target, ["visible", "enabled", "editable"]);
    const field = injected.retarget(el, "follow-label");
    // A window in the background has no focus, but its active element keeps the cursor.
    if (document.activeElement !== field) {
      injected.focusNode(field, true);
    }
    for (const key of text) {
      const goes = fire(document.activeElement, KeyboardEvent, "keydown", { key });
      if (goes) {
        insert(key);
      }
      fire(document.activeElement, KeyboardEvent, "keyup", { key });
    }
  }

  function focusNext(from, back) {
    const all = [...document.querySelectorAll(FOCUSABLE)].filter(
      (el) => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length,
    );
    const at = all.indexOf(from);
    const to = at === -1 ? 0 : (at + (back ? -1 : 1) + all.length) % all.length;
    all[to]?.focus();
  }

  /** What a browser does itself when a person presses `key` on `el`. */
  function act(el, key, held) {
    const command = held.ctrlKey || held.metaKey;
    if (command && key.toLowerCase() === "a") {
      document.execCommand("selectAll");
    } else if (command || held.altKey) {
      return;
    } else if (key === "Enter") {
      if (el.matches("textarea")) {
        insert("\n");
      } else if (el.isContentEditable) {
        document.execCommand("insertParagraph");
      } else if (el.matches("input") && el.form) {
        const submits = "button:not([type]), [type=submit], [type=image]";
        el.form.requestSubmit(el.form.querySelector(submits) ?? undefined);
      } else if (el.matches("a[href], button, summary, input")) {
        el.click();
      }
    } else if (key === " " && el.matches("button, input[type=checkbox], input[type=radio]")) {
      el.click();
    } else if (key === "Backspace") {
      document.execCommand("delete");
    } else if (key === "Delete") {
      document.execCommand("forwardDelete");
    } else if (key === "Tab") {
      focusNext(el, held.shiftKey);
    } else if (key.length === 1) {
      insert(key);
    }
  }

  /** `key` is a key name, or modifiers and a key joined by "+", as in "Control+A". */
  async function press({ target, key }) {
    let el = document.activeElement ?? document.body;
    if (target) {
      el = await element(target, ["visible"]);
      injected.focusNode(el, false);
    }
    const names = key === "+" ? [] : key.split("+");
    const named = key === "+" ? key : names.pop();
    const pressed = named === "Space" ? " " : named;
    const mac = navigator.platform.startsWith("Mac");
    const either = names.includes("ControlOrMeta");
    const held = {
      altKey: names.includes("Alt"),
      ctrlKey: names.includes("Control") || (either && !mac),
      metaKey: names.includes("Meta") || (either && mac),
      shiftKey: names.includes("Shift"),
    };
    if (fire(el, KeyboardEvent, "keydown", { key: pressed, ...held })) {
      act(el, pressed, held);
    }
    fire(el, KeyboardEvent, "keyup", { key: pressed, ...held });
  }

  async function select({ target, options }) {
    const el = await element(target, ["visible", "enabled"]);
    const end = Date.now() + WAIT_MS;
    for (;;) {
      const result = injected.selectOptions(el, options);
      if (Array.isArray(result)) {
        return result;
      }
      if (Date.now() > end) {
        throw new Error(`cannot select those options (${result}): ${target}`);
      }
      await sleep(100);
    }
  }

  async function check({ target, checked }) {
    const el = injected.retarget(await element(target, ["visible", "enabled"]), "follow-label");
    const is = () => el.checked ?? el.getAttribute("aria-checked") === "true";
    if (is() !== checked) {
      await click({ target });
      if (is() !== checked) {
        throw new Error(`clicking did not change the element: ${target}`);
      }
    }
  }

  async function snapshot({ target, depth, boxes }) {
    const node = target ? await element(target) : (document.body ?? document.documentElement);
    return injected.ariaSnapshot(node, {
      mode: "ai",
      depth: depth ?? undefined,
      boxes: Boolean(boxes),
    });
  }

  /** How many visible elements show `text`, in any case. */
  function shows({ text }) {
    const found = matches(`internal:text=${JSON.stringify(text)}i`);
    return found.filter((el) => injected.utils.isElementVisible(el)).length;
  }

  /** The part of the document a screenshot takes: `target`, or all of it. */
  async function rect({ target }) {
    if (!target) {
      const root = document.documentElement;
      return { x: 0, y: 0, width: root.scrollWidth, height: root.scrollHeight };
    }
    const el = await element(target, ["visible"]);
    el.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
    const box = el.getBoundingClientRect();
    return { x: box.x + scrollX, y: box.y + scrollY, width: box.width, height: box.height };
  }

  /** Name `target` with an attribute, so a script in the page's own world can find it. */
  async function mark({ target }) {
    const el = await element(target);
    const id = String(Math.random()).slice(2);
    el.setAttribute("data-cabildo-target", id);
    return id;
  }

  async function field({ target }) {
    const el = await element(target);
    return [el.ownerDocument.location.origin, el.tagName, el.type || ""];
  }

  /** Give the file input clicked last these files; none cancels. */
  function files({ payloads }) {
    const input = chooser;
    chooser = null;
    if (!input?.isConnected) {
      throw new Error("the file input is gone");
    }
    if (payloads.length) {
      const problem = injected.setInputFiles(input, payloads);
      if (problem) {
        throw new Error(problem);
      }
    }
  }

  const operations = {
    check,
    click,
    field,
    files,
    fill,
    hover,
    mark,
    press,
    rect,
    select,
    shows,
    snapshot,
    type,
  };

  return {
    /** `{value}`, or `{error}`: a thrown error does not reach the background script whole. */
    async run(name, args) {
      try {
        return { value: (await operations[name](args)) ?? null };
      } catch (failed) {
        return { error: String(failed?.message ?? failed) };
      }
    },
  };
})();
