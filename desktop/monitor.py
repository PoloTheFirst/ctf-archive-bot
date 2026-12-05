#!/usr/bin/python3
"""Native desktop control for the single running workstation service."""
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk

APP = "io.github.PoloTheFirst.CtfArchiveBot"
SERVICE = "ctf-discord-tidy.service"
HEALTH = Path(__file__).resolve().parents[1] / ".runtime" / "health.json"


class Monitor(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP)
        self.window = None
        self.data = {}

    def do_activate(self):
        if self.window:
            self.window.present()
            return
        self.window = Gtk.ApplicationWindow(application=self, title="CTF Archive Bot")
        self.window.set_icon_name(APP)
        self.window.set_default_size(510, 440)
        self.window.connect("close-request", self.on_close)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, "set_margin_" + side)(24)
        viewport = Gtk.ScrolledWindow()
        viewport.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        viewport.set_child(body)
        self.window.set_child(viewport)
        header = Gtk.Box(spacing=18)
        avatar = Gtk.Image.new_from_icon_name(APP)
        avatar.set_pixel_size(76)
        header.append(avatar)
        identity = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER)
        self.connection = Gtk.Label(xalign=0)
        self.connection.add_css_class("title-1")
        self.competition = Gtk.Label(xalign=0)
        self.competition.add_css_class("dim-label")
        identity.append(self.connection)
        identity.append(self.competition)
        header.append(identity)
        body.append(header)
        body.append(Gtk.Separator())
        grid = Gtk.Grid(row_spacing=10, column_spacing=18)
        self.fields = {}
        for i, label in enumerate(("Archive watcher", "Last scan", "Pending challenges", "Folder")):
            caption = Gtk.Label(label=label, xalign=0, valign=Gtk.Align.START)
            caption.add_css_class("dim-label")
            value = Gtk.Label(xalign=0, wrap=True, selectable=True, hexpand=True)
            self.fields[label] = value
            grid.attach(caption, 0, i, 1, 1)
            grid.attach(value, 1, i, 1, 1)
        body.append(grid)
        actions = Gtk.Box(spacing=8, valign=Gtk.Align.END, vexpand=True)
        self.discord = Gtk.Button(label="Open Discord")
        self.discord.add_css_class("suggested-action")
        self.discord.connect("clicked", lambda *_: self.open_uri(self.data["channel_url"]))
        self.folder = Gtk.Button(label="Open folder")
        self.folder.connect("clicked", lambda *_: self.open_uri(Path(self.data["archive"]).as_uri()))
        self.power = Gtk.Button()
        self.power.connect("clicked", self.toggle_service)
        for button in (self.discord, self.folder, self.power):
            actions.append(button)
        body.append(actions)
        self.feedback = Gtk.Label(xalign=0, wrap=True)
        body.append(self.feedback)
        self.feedback.set_visible(False)
        self.update_status()
        self.timer = GLib.timeout_add_seconds(3, self.update_status)
        self.window.present()

    def on_close(self, *_):
        GLib.source_remove(self.timer)
        self.window = None
        return False

    def error(self, text):
        self.feedback.set_text(text)
        self.feedback.set_visible(bool(text))

    def open_uri(self, uri):
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            self.error(exc.message)

    def toggle_service(self, *_):
        action = "stop" if self.active else "start"
        try:
            subprocess.run(["systemctl", "--user", "--no-block", action, SERVICE], check=True,
                           timeout=3, capture_output=True)
            self.error("")
        except (OSError, subprocess.SubprocessError):
            self.error(f"Could not {action} the workstation service.")
        self.update_status()

    def update_status(self):
        try:
            self.data = json.loads(HEALTH.read_text())
        except (OSError, ValueError):
            self.data = {}
        try:
            state = subprocess.run(["systemctl", "--user", "is-active", SERVICE], capture_output=True,
                                   text=True, timeout=2).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            state = "unavailable"
        self.active = state in ("active", "activating", "reloading")
        fresh = time.time() - self.data.get("updated", 0) < 25
        live = self.active and fresh and self.data.get("online")
        self.connection.set_text("Online" if live else ("Connecting…" if self.active else "Offline"))
        self.competition.set_text(self.data.get("competition", "CTF Archive Bot"))
        self.fields["Archive watcher"].set_text(self.data.get("watcher", "Starting") if live else "Paused")
        last = self.data.get("last_scan")
        self.fields["Last scan"].set_text(datetime.fromtimestamp(last).astimezone().strftime("%H:%M:%S %Z") if last else "—")
        self.fields["Pending challenges"].set_text(str(self.data.get("pending", "—")) if live else "—")
        location = self.data.get("archive")
        self.fields["Folder"].set_text(location or "—")
        self.folder.set_sensitive(bool(location))
        self.discord.set_sensitive(bool(self.data.get("channel_url")))
        self.power.set_label("Stop bot" if self.active else "Start bot")
        self.power.set_sensitive(state != "unavailable")
        return True


if __name__ == "__main__":
    raise SystemExit(Monitor().run(None))
