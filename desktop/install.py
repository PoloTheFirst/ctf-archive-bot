"""Install the laptop application in the current user's Linux app menu."""
import argparse
import os
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf

APP = "io.github.PoloTheFirst.CtfArchiveBot"
root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--icon", type=Path, default=root / ".runtime/deployment/sophie-head.png",
                    help="PNG avatar to use for the desktop launcher and app")
args = parser.parse_args()
data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
icon = data / "icons/hicolor/256x256/apps" / (APP + ".png")
icon.parent.mkdir(parents=True, exist_ok=True)
avatar = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(args.icon), 256, 256, True)
avatar.savev(str(icon), "png", [], [])
apps = data / "applications"
apps.mkdir(parents=True, exist_ok=True)
script = str(root / "desktop/monitor.py")
# Desktop Entry Exec quoting has a second escaping layer for string values.
for char in ('\\', '"', '`', '$'):
    script = script.replace(char, '\\' + char)
script = script.replace('\\', '\\\\').replace('%', '%%')
(apps / (APP + ".desktop")).write_text(
    f"""[Desktop Entry]
Type=Application
Name=CTF Archive Bot
Comment=Monitor the Discord bot and archive watcher
Exec=/usr/bin/python3 "{script}"
Icon={APP}
Terminal=false
Categories=Network;
StartupNotify=true
""")
print(apps / (APP + ".desktop"))
