#!/usr/bin/env python3
"""Render the HELIOS UI offscreen with WebKit2 and save a PNG.
Same engine the real window uses, so this is a true preview."""
import sys
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.0")
from gi.repository import Gtk, WebKit2, GLib  # noqa: E402

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/helios-preview.png"
W, H = 920, 1060

win = Gtk.OffscreenWindow()
win.set_default_size(W, H)
view = WebKit2.WebView()
view.set_size_request(W, H)
win.add(view)
win.show_all()

def shoot():
    view.get_snapshot(
        WebKit2.SnapshotRegion.FULL_DOCUMENT,
        WebKit2.SnapshotOptions.NONE,
        None,
        on_snap,
    )
    return False

def on_snap(v, res):
    try:
        surf = v.get_snapshot_finish(res)
        surf.write_to_png(OUT)
        print("saved", OUT, f"{surf.get_width()}x{surf.get_height()}")
    except Exception as e:
        print("snapshot failed:", e)
    Gtk.main_quit()

def loaded(v, ev):
    if ev == WebKit2.LoadEvent.FINISHED:
        GLib.timeout_add(2500, shoot)   # let art + first poll settle

view.connect("load-changed", loaded)
view.load_uri("http://127.0.0.1:8777/")
GLib.timeout_add(20000, Gtk.main_quit)  # hard timeout
Gtk.main()
