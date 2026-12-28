"""A stand-in for Appium 2 with one Android device and one small app. For tests of the worker only.

As a program it serves HTTP and takes Appium's own options; as a module it is called directly."""

import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import quoteattr

APP = "dev.omniqa.sample"
ELEMENT = "element-6066-11e4-a52e-4f735466cecf"


class Phone:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.scripts: list[tuple[str, dict]] = []
        self.logs: list[str] = ["12-27 10:00:00.000   900   900 E AndroidRuntime: Process: dev.omniqa.sample, PID: 1"]
        self.installed: set[str] = set()
        self.state, self.screen, self.orientation = 1, "main", "PORTRAIT"
        self.network = {"wifi": True, "data": True}
        self.name = self.pin = self.greeting = ""
        self.show_pin = False
        self.overlay = ""  # another app in front
        self.crash_on_launch = False
        self.crash_after: int | None = None  # log requests until a delayed crash

    # ---- the app
    def node(self, cls, text="", box=(0, 0, 100, 50), **kw):
        a = {"package": APP, "class": f"android.widget.{cls}", "text": text, "bounds": "[{},{}][{},{}]".format(*box),
             "enabled": "true", "displayed": "true", "clickable": "false", "resource-id": "", **kw}
        return f"<android.widget.{cls} " + " ".join(f"{k.replace('_', '-')}={quoteattr(v)}" for k, v in a.items()) + "/>"

    def source(self):
        if self.overlay or self.state < 4:
            body = self.node("Button", "Buy now", package=self.overlay or "com.android.launcher3", clickable="true")
            return f"<hierarchy>{body}</hierarchy>"
        wide = 100 if self.orientation == "PORTRAIT" else 200
        ident = f"{APP}:id/"
        if self.screen == "settings":
            parts = [self.node("TextView", "Settings", (0, 0, wide, 50)),
                     self.node("Switch", "Dark mode", (0, 100, wide, 150), clickable="true", checkable="true", checked="false")]
        else:
            tap = {"clickable": "true"}
            pin = self.pin if self.show_pin else "•" * len(self.pin)
            parts = [
                self.node("TextView", "Greeter", (0, 0, wide, 50)),
                self.node("EditText", self.name or "Your name", (0, 100, wide, 150), **{"resource-id": ident + "name", "hint": "Your name"}, **tap),
                self.node("EditText", pin or "PIN", (0, 200, wide, 250), password=str(not self.show_pin).lower(), hint="PIN", **tap),
                self.node("Button", "Greet", (0, 300, wide, 350), **{"resource-id": ident + "greet"}, **tap),
                self.node("Button", "Help", (0, 400, wide, 450), **tap),
                self.node("Button", "Crash", (0, 500, wide, 550), **tap),
                self.node("Button", "Crash soon", (0, 600, wide, 650), **tap),
                self.node("Button", "Freeze", (0, 700, wide, 750), **tap),
                self.node("Button", "Twin", (0, 800, wide, 850), **tap), self.node("Button", "Twin", (0, 850, wide, 900), **tap),
                self.node("Button", "Delete account", (0, 900, wide, 950), **tap),
                # As Compose draws a button: the text is a child.
                self.node("FrameLayout", "", (0, 1000, wide, 1050), **tap).removesuffix("/>") + ">"
                + self.node("TextView", "Settings", (10, 1010, wide - 10, 1040)) + "</android.widget.FrameLayout>",
                self.node("TextView", self.greeting, (0, 1100, wide, 1150), **{"resource-id": ident + "greeting"}) if self.greeting else "",
                self.node("TextView", "12:30", package="com.android.systemui")]
        return f"<hierarchy>{''.join(parts)}</hierarchy>"

    def die(self, reason="java.lang.IllegalStateException: boom"):
        self.state = 1
        self.logs += ["12-27 10:00:01.000  4242  4242 E AndroidRuntime: FATAL EXCEPTION: main",
                      f"12-27 10:00:01.000  4242  4242 E AndroidRuntime: Process: {APP}, PID: 4242",
                      f"12-27 10:00:01.000  4242  4242 E AndroidRuntime: {reason}",
                      "12-27 10:00:01.000  4242  4242 E AndroidRuntime: \tat dev.omniqa.sample.MainActivity.crash(MainActivity.java:9)"]

    def tap(self, y):
        if self.state < 4 or self.overlay:
            return
        if self.screen == "settings":
            return
        match y // 50 * 50:
            case 300:
                self.greeting = f"Hello {self.name}"
            case 500:
                self.die()
            case 600:
                self.crash_after = 2
            case 700:
                self.logs.append(f"12-27 10:00:02.000   900   950 E ActivityManager: ANR in {APP} ({APP}/.MainActivity)")
            case 1000:
                self.screen = "settings"

    def launch(self):
        if self.state <= 1:
            self.screen, self.name, self.pin, self.greeting = "main", "", "", ""
            self.logs.append(f"12-27 10:00:00.500   900   901 I ActivityManager: Start proc 4242:{APP}/u0a99 for activity")
            self.logs.append("12-27 10:00:00.600  4242  4242 I Greeter: started with s3cret-pw")
            self.logs.append("12-27 10:00:00.700  7777  7777 I Mail: private subject of another app")
        self.state = 4
        if self.crash_on_launch:
            self.die()

    # ---- the protocol
    def script(self, name, a):
        self.scripts.append((name, a))
        match name:
            case "isAppInstalled":
                return a["appId"] in self.installed
            case "installApp":
                self.installed.add(APP)
            case "removeApp":
                self.installed.discard(a["appId"])
                self.state = 0
            case "activateApp":
                self.launch()
            case "deepLink":
                self.launch()
                self.screen = "settings"
            case "queryAppState":
                return self.state
            case "terminateApp":
                self.state = min(self.state, 1)
            case "backgroundApp":
                self.state = min(self.state, 3)
            case "getCurrentActivity":
                return ".SettingsActivity" if self.screen == "settings" else ".MainActivity"
            case "getConnectivity":
                return dict(self.network)
            case "setConnectivity":
                self.network = {"wifi": a["wifi"], "data": a["data"]}
            case "changePermissions":
                if a["action"] == "revoke":
                    self.state = 1
            case "isKeyboardShown":
                return False
            case "pressKey":
                return None
            case other:
                return KeyError(other)
        return None

    def handle(self, method, path, body):
        """(HTTP status, value)"""
        self.calls.append((method, path, body))
        if path == "/status":
            return 200, {"ready": True, "build": {"version": "2.19.0"}}
        if path == "/session":
            return 200, {"sessionId": "s1", "capabilities": {"platformVersion": "14", "deviceModel": "Pixel"}}
        rest = path.removeprefix("/session/s1")
        if method == "DELETE" and not rest:
            return 200, None
        match rest:
            case "/execute/sync":
                value = self.script(body["script"].removeprefix("mobile: "), body["args"][0])
                if isinstance(value, KeyError):
                    return 404, {"error": "unknown command", "message": f"Unknown mobile command {value}", "stacktrace": ""}
                return 200, value
            case "/source":
                return 200, self.source()
            case "/screenshot":
                return 200, base64.b64encode(b"\x89PNG fake").decode()
            case "/se/log":
                if self.crash_after is not None:
                    self.crash_after -= 1
                    if self.crash_after < 0:
                        self.crash_after = None
                        self.die("java.lang.RuntimeException: later")
                new, self.logs = self.logs, []
                return 200, [{"message": x} for x in new]
            case "/actions":
                first = body["actions"][0]["actions"][0]
                for _ in range(sum(a["type"] == "pointerDown" for a in body["actions"][0]["actions"])):
                    self.tap(first["y"])
                return 200, None
            case "/elements":
                box = body["value"].split('"')[1]
                return 200, [{ELEMENT: box}] if box in self.source() else []
            case "/orientation":
                if method == "POST":
                    if self.orientation != body["orientation"]:
                        self.name = ""  # the deliberate defect of the sample app
                    self.orientation = body["orientation"]
                    return 200, None
                return 200, self.orientation
            case "/window/rect":
                return 200, {"width": 1000, "height": 2000}
            case "/back":
                if self.screen == "settings":
                    self.screen = "main"
                else:
                    self.state = 3
                return 200, None
            case "/appium/start_recording_screen":
                return 200, ""
            case "/appium/stop_recording_screen":
                return 200, base64.b64encode(b"video").decode()
        if rest.startswith("/element/"):
            field = "name" if ",100]" in rest else "pin"
            setattr(self, field, "" if rest.endswith("/clear") else body["text"])
            return 200, None
        return 404, {"error": "unknown command", "message": rest, "stacktrace": ""}


def main():
    options = dict(zip(sys.argv[1::2], sys.argv[2::2], strict=False))
    phone, base = Phone(), options["--base-path"]

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or "{}")
            ok = self.path.startswith(base + "/")
            status, value = phone.handle(self.command, self.path.removeprefix(base), body) if ok else (404, None)
            data = json.dumps({"value": value}).encode()
            self.send_response(status)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = answer

        def log_message(self, *_):
            pass

    ThreadingHTTPServer((options["--address"], int(options["--port"])), Handler).serve_forever()


if __name__ == "__main__":
    main()
