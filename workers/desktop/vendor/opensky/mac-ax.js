// Upstream: saadkamal/opensky app/controls/mac.js at 750e35a77b5ab84864f2268a798d408f5f34c7a8 (MIT, see LICENSE).
// Changes: a test needs the text under test, so this reads titles, static text and field values, which upstream
// never does. Values of secure fields are still never read. Walks every window of one given process instead of the
// focused window; ids are positions in the tree, compared by role, name and place before use; adds raising the
// app; drops AXPress, hit testing and focus tracking (lib/driver.js checks the window at the point).
const roles = new Map([
  ["AXButton", "button"], ["AXMenuButton", "button"], ["AXDisclosureTriangle", "button"], ["AXLink", "link"],
  ["AXCheckBox", "checkbox"], ["AXSwitch", "switch"], ["AXRadioButton", "radio"], ["AXTab", "tab"],
  ["AXTabButton", "tab"], ["AXMenuItem", "menuitem"], ["AXMenuBarItem", "menuitem"], ["AXTextField", "textbox"],
  ["AXTextArea", "textbox"], ["AXComboBox", "combobox"], ["AXPopUpButton", "combobox"], ["AXSlider", "slider"],
  ["AXIncrementor", "spinbutton"], ["AXStaticText", "text"], ["AXHeading", "heading"], ["AXImage", "img"],
  ["AXRow", "row"], ["AXCell", "cell"], ["AXWindow", "window"], ["AXSheet", "dialog"],
]);
const subroles = new Map([
  ["AXSwitch", "switch"], ["AXTabButton", "tab"], ["AXSearchField", "searchbox"], ["AXDialog", "dialog"],
]);
const windowButtons = new Map([
  ["AXCloseButton", "Close"], ["AXMinimizeButton", "Minimize"], ["AXZoomButton", "Zoom"],
  ["AXFullScreenButton", "Full screen"],
]);
const attributes = [
  "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXEnabled", "AXFocused", "AXPosition", "AXSize", "AXHidden",
  "AXIdentifier", "AXPlaceholderValue",
];

function createReader(ffi, { limit = 1500, budget = 2500 } = {}) {
  const lib = ffi.load("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices");
  const bind = (prototype) => lib.func(prototype);
  const trusted = bind("bool AXIsProcessTrusted(void)");
  const application = bind("void *AXUIElementCreateApplication(int)");
  const timeout = bind("int AXUIElementSetMessagingTimeout(void *, float)");
  const attribute = bind("int AXUIElementCopyAttributeValue(void *, void *, _Out_ void **)");
  const multiple = bind(
    "int AXUIElementCopyMultipleAttributeValues(void *, void *, uint32_t, _Out_ void **)",
  );
  const set = bind("int AXUIElementSetAttributeValue(void *, void *, void *)");
  const unbox = bind("bool AXValueGetValue(void *, uint32_t, void *)");
  const release = bind("void CFRelease(void *)");
  const type = bind("unsigned long CFGetTypeID(void *)");
  const bool = bind("bool CFBooleanGetValue(void *)");
  const length = bind("long CFStringGetLength(void *)");
  const makeString = bind("void *CFStringCreateWithCString(void *, const char *, uint32_t)");
  const getString = bind("bool CFStringGetCString(void *, void *, long, uint32_t)");
  const makeArray = bind("void *CFArrayCreate(void *, void **, long, void *)");
  const count = bind("long CFArrayGetCount(void *)");
  const at = bind("void *CFArrayGetValueAtIndex(void *, long)");
  const getNumber = bind("bool CFNumberGetValue(void *, long, void *)");
  const elementType = bind("unsigned long AXUIElementGetTypeID(void)")();
  const arrayType = bind("unsigned long CFArrayGetTypeID(void)")();
  const stringType = bind("unsigned long CFStringGetTypeID(void)")();
  const booleanType = bind("unsigned long CFBooleanGetTypeID(void)")();
  const numberType = bind("unsigned long CFNumberGetTypeID(void)")();
  const valueType = bind("unsigned long AXValueGetTypeID(void)")();
  const utf8 = 0x08000100;
  const cfTrue = ffi.decode(lib.symbol("kCFBooleanTrue", "void *"), "void *");
  // Kept for the life of the process: a handful of constant strings.
  const keys = new Map();
  const key = (name) => {
    if (!keys.has(name)) keys.set(name, makeString(null, name, utf8));
    return keys.get(name);
  };
  const wanted = makeArray(null, attributes.map(key), attributes.length, null);

  function string(ref, max = 300) {
    if (!ref || type(ref) !== stringType) return "";
    const buf = Buffer.alloc(length(ref) * 4 + 1);
    if (!getString(ref, buf, buf.length, utf8)) return "";
    return buf.toString("utf8", 0, buf.indexOf(0)).slice(0, max);
  }
  const flag = (ref) => (ref != null && type(ref) === booleanType ? bool(ref) : null);
  function choice(ref) {
    if (ref == null) return null;
    if (type(ref) === booleanType) return bool(ref);
    const out = new Float64Array(1);
    // kCFNumberDoubleType. A checkbox can also be mixed.
    if (type(ref) !== numberType || !getNumber(ref, 13, out) || (out[0] !== 0 && out[0] !== 1)) return null;
    return out[0] === 1;
  }
  function bounds(position, size) {
    // kAXValueTypeCGPoint and kAXValueTypeCGSize both store two CGFloats.
    const point = new Float64Array(2),
      extent = new Float64Array(2);
    if (
      !position || !size || type(position) !== valueType || type(size) !== valueType ||
      !unbox(position, 1, point) || !unbox(size, 2, extent)
    )
      return null;
    const [x, y] = point,
      [width, height] = extent;
    return [x, y, width, height].every(Number.isFinite) && width > 0 && height > 0 ? { x, y, width, height } : null;
  }

  function withApp(pid, work) {
    const owned = [];
    const own = (ref) => (ref && owned.push(ref), ref);
    const copy = (fn, el, ...args) => {
      const out = [null];
      return fn(el, ...args, out) ? null : own(out[0]);
    };
    try {
      const app = own(application(pid));
      if (!app || timeout(app, 0.25)) return null;
      return work(app, copy);
    } finally {
      while (owned.length) release(owned.pop());
    }
  }

  return {
    trusted,
    frontmost: (pid) => withApp(pid, (app, copy) => flag(copy(attribute, app, key("AXFrontmost")))) === true,
    raise: (pid) => withApp(pid, (app) => set(app, key("AXFrontmost"), cfTrue) === 0) === true,
    // { controls, truncated }, or null if the app didn't answer.
    snapshot: (pid) =>
      withApp(pid, (app, copy) => {
        const deadline = performance.now() + budget;
        const windows = copy(attribute, app, key("AXWindows"));
        if (!windows || type(windows) !== arrayType) return null;
        const queue = [];
        const enqueue = (list, path) => {
          if (!list || type(list) !== arrayType) return;
          for (let i = 0; i < count(list); i++) queue.push([at(list, i), path + "/" + i]);
        };
        enqueue(windows, pid + ":w");
        const controls = [];
        let truncated = false;
        for (let i = 0; i < queue.length; i++) {
          if (i >= limit || performance.now() > deadline) {
            truncated = true;
            break;
          }
          const [el, id] = queue[i];
          if (type(el) !== elementType) continue;
          timeout(el, 0.25);
          const values = copy(multiple, el, wanted, 0);
          if (!values || count(values) !== attributes.length) {
            truncated = true; // Unread, so nothing can be said to be absent.
            continue;
          }
          const v = Object.fromEntries(attributes.map((name, n) => [name, at(values, n)]));
          if (flag(v.AXHidden)) continue;
          const kind = string(v.AXRole),
            sub = string(v.AXSubrole);
          const secure = sub === "AXSecureTextField";
          const role = subroles.get(sub) ?? roles.get(kind);
          const box = bounds(v.AXPosition, v.AXSize);
          if (role && box) {
            const control = {
              id,
              role,
              name: (string(v.AXTitle) || string(v.AXDescription) || windowButtons.get(sub) || "").trim(),
              enabled: flag(v.AXEnabled) !== false,
              focused: flag(v.AXFocused) === true,
              ...box,
            };
            const testId = string(v.AXIdentifier);
            if (testId) control.test_id = testId;
            const placeholder = string(v.AXPlaceholderValue);
            if (placeholder) control.placeholder = placeholder;
            if (secure) control.secure = true;
            else if (["checkbox", "radio", "switch", "tab"].includes(role)) {
              const checked = choice(copy(attribute, el, key("AXValue")));
              if (checked != null) control.checked = checked;
            } else if (!["button", "link", "menuitem", "window", "dialog", "row", "img"].includes(role)) {
              const text = string(copy(attribute, el, key("AXValue")), 10000);
              if (text && role === "text" && !control.name) control.name = text;
              else if (text) control.value = text;
            }
            if (!control.name && !secure && ["textbox", "searchbox", "combobox", "slider"].includes(role)) {
              // A field is often named by a separate label.
              const label = copy(attribute, el, key("AXTitleUIElement"));
              if (label && type(label) === elementType)
                control.name = string(copy(attribute, label, key("AXValue"))) ||
                  string(copy(attribute, label, key("AXTitle")));
            }
            controls.push(control);
          }
          if (!secure) enqueue(copy(attribute, el, key("AXChildren")), id);
        }
        return { controls, truncated };
      }),
  };
}
module.exports = { createReader };
