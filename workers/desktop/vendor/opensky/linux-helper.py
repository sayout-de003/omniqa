# Upstream: saadkamal/opensky app/controls/linux.js (its embedded Python helper) at 750e35a77b5ab84864f2268a798d408f5f34c7a8 (MIT, see LICENSE).
# Changes: a test needs the text under test, so this reads names, labels and field values, which upstream filters
# out. Password fields are still never read. Answers many requests per process; covers every showing window of the
# given processes; reports the process at a point, the pointer and the window title; drops pressing, matching and
# keyboard-focus requests, which lib/driver.js does with ordinary input. A property name that X does not know counts
# as not set.
import hashlib
import json
import sys
import time
from collections import deque

import dbus
from Xlib import Xatom, display

ACCESSIBLE = 'org.a11y.atspi.Accessible'
COMPONENT = 'org.a11y.atspi.Component'
APPLICATION = 'org.a11y.atspi.Application'
TEXT = 'org.a11y.atspi.Text'
VALUE = 'org.a11y.atspi.Value'
REGISTRY = ('org.a11y.atspi.Registry', '/org/a11y/atspi/accessible/root')
# Numeric AtspiRole and AtspiStateType values are stable on the wire.
ROLES = {7: 'checkbox', 8: 'menuitem', 11: 'combobox', 16: 'dialog', 23: 'window', 27: 'img', 29: 'text',
         32: 'listitem', 33: 'menuitem', 35: 'menuitem', 37: 'tab', 40: 'textbox', 43: 'button', 44: 'radio',
         45: 'menuitem', 51: 'slider', 52: 'spinbutton', 54: 'status', 56: 'cell', 60: 'textbox', 61: 'textbox',
         62: 'button', 69: 'window', 73: 'text', 79: 'textbox', 83: 'heading', 88: 'link', 91: 'listitem',
         116: 'text', 130: 'switch'}
PASSWORD = 40
WINDOWS = {16, 23, 69}
WITH_TEXT = {29, 40, 52, 54, 60, 61, 73, 79, 83, 116}
CHECKED = 1 << 4
FOCUSED = 1 << 12
SELECTED = 1 << 23
SENSITIVE = 1 << 24
SHOWING = 1 << 25
VISIBLE = SHOWING | (1 << 30)
INDETERMINATE = 1 << 32
DEAD = (1 << 6) | (1 << 15) | (1 << 27)  # defunct, iconified, stale
LIMIT = 1500
BUDGET = 3.0


def identity(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def xproperty(win, name, kind):
    atom = x.intern_atom(name, only_if_exists=True)
    if not atom:  # no program has used this name yet, so no window can have the property
        return None
    found = win.get_property(atom, kind, 0, 4096)
    return found.value if found else None


def xpid(win):
    value = xproperty(win, '_NET_WM_PID', Xatom.CARDINAL)
    return int(value[0]) if value else None


def xwindow(wid):
    return x.create_resource_object('window', wid)


def xframe(wid):
    # Where a window is on the screen, without the shadow it draws itself.
    win = xwindow(wid)
    size, at = win.get_geometry(), root.translate_coords(win, 0, 0)
    shadow = xproperty(win, '_GTK_FRAME_EXTENTS', Xatom.CARDINAL)
    left, right, top, bottom = shadow[:4] if shadow else (0, 0, 0, 0)
    return (at.x + left, at.y + top, size.width - left - right, size.height - top - bottom)


def active():
    value = xproperty(root, '_NET_ACTIVE_WINDOW', Xatom.WINDOW)
    if not value or not value[0]:
        return None
    wid = int(value[0])
    # The window manager can lag behind the real input focus, so ask X as well.
    focus = x.get_input_focus().focus
    for _ in range(8):
        if not hasattr(focus, 'id') or focus == root:
            return None
        if focus.id == wid:
            return wid
        focus = focus.query_tree().parent
    return None


def front(_request):
    wid = active()
    pid = wid and xpid(xwindow(wid))
    if not pid:
        return None
    left, top, width, height = xframe(wid)
    title = xproperty(xwindow(wid), '_NET_WM_NAME', x.intern_atom('UTF8_STRING'))
    if isinstance(title, bytes):
        title = title.decode('utf8', 'replace')
    return dict(pid=pid, window=str(wid), title=title or '',
                frame=dict(x=left, y=top, width=width, height=height))


def owner_at(request):
    # Ask X which stacked window contains this point. Descend through window-manager decorations without moving
    # the pointer, and keep the innermost window that names its process.
    at, owner = root, None
    for _ in range(12):
        child = at.translate_coords(root, int(request['x']), int(request['y'])).child
        if not child:
            break
        at = child
        owner = xpid(at) or owner
    return owner


def window_of(request):
    pids = set(request['pids'])
    stack = xproperty(root, '_NET_CLIENT_LIST_STACKING', Xatom.WINDOW) or ()
    for wid in reversed(stack):
        if xpid(xwindow(wid)) in pids:
            return str(wid)
    return None


def pointer(_request):
    at = root.query_pointer()
    return dict(x=at.root_x, y=at.root_y)


def call(obj, method, signature='', *args, interface=ACCESSIBLE):
    return bus.call_blocking(*obj, interface, method, signature, args, timeout=0.25)


def prop(obj, name, interface=ACCESSIBLE):
    return call(obj, 'Get', 'ss', interface, name, interface='org.freedesktop.DBus.Properties')


def optional(read, *args, **options):
    # Not every app or control has it. One that doesn't answer is another matter.
    try:
        return read(*args, **options)
    except dbus.DBusException as error:
        if (error.get_dbus_name() or '').endswith('.NoReply'):
            raise
        return None


def state(obj):
    low, high = call(obj, 'GetState')
    return int(low) | (int(high) << 32)


def children(obj):
    return [(str(c[0]), str(c[1])) for c in call(obj, 'GetChildren')]


def extents(obj, grid):
    kind, left, top, scale = grid
    ox, oy, width, height = call(obj, 'GetExtents', 'u', kind, interface=COMPONENT)
    return (left + ox * scale, top + oy * scale, width * scale, height * scale)


def place(app, win, frame):
    # GTK 4 only knows where things are inside its own window and says 0, 0 for the screen. It also leaves out how
    # large it is drawn.
    if optional(prop, app, 'ToolkitName', APPLICATION) != 'GTK' or not frame:
        return (0, 0, 0, 1)
    if extents(win, (0, 0, 0, 1))[:2] != (0, 0) or frame[:2] == (0, 0):
        return (0, 0, 0, 1)
    inner = extents(win, (1, 0, 0, 1))
    return (1, frame[0], frame[1], max(1, round(frame[2] / inner[2])) if inner[2] else 1)


def describe(obj, role, bits, grid):
    left, top, width, height = extents(obj, grid)
    if width <= 0 or height <= 0:
        return None
    kind = ROLES[role]
    name = str(optional(prop, obj, 'Name') or '').strip()[:300]
    control = dict(id=identity(obj), role=kind, name=name, enabled=bool(bits & SENSITIVE),
                   focused=bool(bits & FOCUSED), x=int(left), y=int(top), width=int(width), height=int(height))
    test_id = optional(prop, obj, 'AccessibleId')
    if test_id:
        control['test_id'] = str(test_id)[:300]
    if role == PASSWORD:
        control['secure'] = True
    elif role in WITH_TEXT:
        text = optional(call, obj, 'GetText', 'ii', 0, -1, interface=TEXT)
        if text:
            control['value'] = str(text)[:10000]
            if kind == 'text' and not name:
                control['name'] = control['value'][:300]
    elif kind == 'slider':
        value = optional(prop, obj, 'CurrentValue', VALUE)
        if value is not None:
            control['value'] = str(float(value))
    if kind in ('checkbox', 'radio', 'switch') and not bits & INDETERMINATE:
        control['checked'] = bool(bits & CHECKED)
    elif kind == 'tab':
        control['checked'] = bool(bits & SELECTED)
    return control


def label_for(obj):
    # AtspiRelationType 2 is LABELLED_BY.
    for kind, targets in optional(call, obj, 'GetRelationSet') or ():
        if kind == 2 and targets:
            label = (str(targets[0][0]), str(targets[0][1]))
            return str(optional(prop, label, 'Name') or '').strip()[:300]
    return ''


def snapshot(request):
    pids = set(request['pids'])
    wid = active()
    frame = xframe(wid) if wid and xpid(xwindow(wid)) in pids else None
    until = time.monotonic() + BUDGET
    controls, truncated, seen, found = [], False, set(), False
    pending = deque()
    for app in children(REGISTRY):
        if not app[0].startswith(':'):
            continue
        owner = bus.call_blocking('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                  'GetConnectionUnixProcessID', 's', (app[0],), timeout=0.25)
        if int(owner) not in pids:
            continue
        found = True
        for win in children(app):
            if state(win) & VISIBLE == VISIBLE:
                pending.append((win, place(app, win, frame)))
    while pending:
        if len(seen) >= LIMIT or time.monotonic() > until:
            truncated = True
            break
        obj, grid = pending.popleft()
        if obj in seen:
            continue
        seen.add(obj)
        try:
            bits, role = state(obj), int(call(obj, 'GetRole'))
            if bits & DEAD or bits & VISIBLE != VISIBLE:
                continue
            if role in ROLES:
                control = describe(obj, role, bits, grid)
                if control:
                    if not control['name'] and control['role'] in ('textbox', 'combobox', 'slider', 'spinbutton'):
                        control['name'] = label_for(obj)
                    controls.append(control)
            if role != PASSWORD:
                pending.extend((child, grid) for child in children(obj) if child[0] == obj[0])
        except dbus.DBusException:
            truncated = True  # Unread, so nothing can be said to be absent.
    return dict(controls=controls, truncated=truncated) if found else None


OPS = dict(front=front, owner_at=owner_at, window_of=window_of, pointer=pointer, snapshot=snapshot,
           check=lambda _request: True)


def main():
    global x, root, bus
    x = display.Display()
    # A window can vanish between two requests; that must not end this process.
    x.set_error_handler(lambda *_: None)
    root = x.screen().root
    address = dbus.SessionBus().call_blocking('org.a11y.Bus', '/org/a11y/bus', 'org.a11y.Bus', 'GetAddress', '', (),
                                              timeout=2)
    bus = dbus.bus.BusConnection(address)
    for line in sys.stdin:
        request = json.loads(line)
        try:
            reply = dict(id=request['id'], ok=True, result=OPS[request['op']](request))
        except Exception as error:
            reply = dict(id=request['id'], ok=False, error=type(error).__name__)
        print(json.dumps(reply), flush=True)


if __name__ == '__main__':
    main()
