"""Stands in for workers/desktop/main.js: same line protocol, one small in-memory app."""

import json
import sys

controls = [
    {"id": "1", "role": "textbox", "name": "Your name", "enabled": True, "focused": False, "value": ""},
    {"id": "2", "role": "button", "name": "Greet", "enabled": True, "focused": False},
    {"id": "3", "role": "button", "name": "Greet again", "enabled": False, "focused": False},
    {"id": "4", "role": "text", "name": "Ready", "enabled": True, "focused": False},
    {"id": "5", "role": "button", "name": "Crash", "enabled": True, "focused": False},
    {"id": "6", "role": "button", "name": "Twin", "enabled": True, "focused": False},
    {"id": "7", "role": "button", "name": "Twin", "enabled": True, "focused": False},
    {"id": "8", "role": "textbox", "name": "PIN", "enabled": True, "focused": False, "secure": True},
    {"id": "9", "role": "button", "name": "Hang", "enabled": True, "focused": False},
]
for i, c in enumerate(controls):
    c.update(x=0, y=20 * i, width=100, height=18)
apps, stopped, truncated = [], None, "--truncated" in sys.argv
log = open(sys.argv[1], "a")  # noqa: SIM115


def handle(op, r):
    global stopped
    if op == "stop":
        stopped = r.get("reason")
        return {}
    if op == "quit":
        return {}
    if stopped:
        raise KeyError("stopped", stopped)
    if op == "launch":
        if r["app"] == "missing":
            raise KeyError("not_installed", "missing is not installed on this computer.")
        apps.append({"app": r["app"], "crashed": False, "exit_code": None, "signal": None, "stderr": "warning: x\n"})
    if op in ("click", "fill"):
        target = next(c for c in controls if c["id"] == r["control"]["id"])
        if op == "fill" and not target.get("secure"):
            target["value"] = r["text"]
        if target["name"] == "Greet":
            controls[3]["name"] = "Hello " + controls[0]["value"]
        if target["name"] == "Crash":
            apps[0].update(crashed=True, exit_code=3)
        if target["name"] == "Hang":
            return None
    if op == "snapshot":
        return {"controls": controls, "truncated": truncated,
                "window": {"title": "Greeter", "x": 0, "y": 0, "width": 200, "height": 200}}
    if op == "capture":
        return {"png": "iVBORw0KGgo="}
    if op == "status":
        return {"stopped": stopped, "apps": apps}
    return {}


for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({k: v for k, v in request.items() if k != "id"}), file=log, flush=True)
    try:
        result = handle(request["op"], request)
        if result is None:
            continue
        reply = {"id": request["id"], "ok": True, "result": result}
    except KeyError as e:
        reply = {"id": request["id"], "ok": False, "error": {"code": e.args[0], "message": e.args[1]}}
    print(json.dumps(reply), flush=True)
    if request["op"] == "quit":
        break
