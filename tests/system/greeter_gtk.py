#!/usr/bin/python3
"""A small GTK 3 app for the desktop smoke test. Uses the system Python, which has the GTK bindings."""

import os

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

window = Gtk.Window(title="Greeter", default_width=360, default_height=240)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
entry, result = Gtk.Entry(), Gtk.Label(label="Ready")
label = Gtk.Label(label="Your name", mnemonic_widget=entry)
password = Gtk.Entry(visibility=False, input_purpose=Gtk.InputPurpose.PASSWORD)
greet, crash, loud = Gtk.Button(label="Greet"), Gtk.Button(label="Crash"), Gtk.CheckButton(label="Loud")


def on_greet(_button):
    text = f"Hello {entry.get_text()}"
    result.set_text(text.upper() if loud.get_active() else text)


greet.connect("clicked", on_greet)
crash.connect("clicked", lambda _button: os.abort())
window.connect("destroy", Gtk.main_quit)
for widget in (label, entry, password, loud, greet, crash, result):
    box.add(widget)
window.add(box)
window.show_all()
Gtk.main()
