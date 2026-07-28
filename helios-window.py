#!/usr/bin/env python3
"""HELIOS — native window. Renders the local control panel via WebKit2.

Runs as your user (no root). All privileged sysfs writes go through the
root-owned helios daemon on 127.0.0.1:8777, which is the only thing that
touches hardware.
"""
import sys
import urllib.request

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.0")
from gi.repository import Gtk, WebKit2, Gdk  # noqa: E402

URL = "http://127.0.0.1:8777/"


def daemon_up():
    try:
        urllib.request.urlopen(URL + "api/status", timeout=2)
        return True
    except Exception:
        return False


class Helios(Gtk.Window):
    def __init__(self):
        super().__init__(title="HELIOS")
        self.set_default_size(900, 940)
        self.set_position(Gtk.WindowPosition.CENTER)
        try:
            self.set_icon_from_file("/opt/helios/static/crest.png")
        except Exception:
            pass

        view = WebKit2.WebView()
        s = view.get_settings()
        s.set_enable_developer_extras(True)
        # the page is local and self-contained; no need for these
        s.set_enable_media_stream(False)
        s.set_enable_webaudio(False)
        view.load_uri(URL)

        # match the panel's stone background so there's no white flash
        rgba = Gdk.RGBA()
        rgba.parse("#0b0d16")
        view.set_background_color(rgba)

        self.add(view)
        self.connect("destroy", Gtk.main_quit)


if __name__ == "__main__":
    if not daemon_up():
        d = Gtk.MessageDialog(
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text="HELIOS daemon is not running",
        )
        d.format_secondary_text("Start it with:\n  sudo systemctl start helios")
        d.run()
        sys.exit(1)

    Helios().show_all()
    Gtk.main()
