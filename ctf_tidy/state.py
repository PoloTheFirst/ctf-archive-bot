import sqlite3
from dataclasses import dataclass

from .archive import EVENT, competition_number

STATES = {"unfinished": ("Unfinished", ""), "solved": ("Solved live", "✅"),
          "upsolved": ("Upsolved", "☑️")}


@dataclass
class Card:
    parent: int
    message: int | None
    signature: str
    status: str
    applied: str


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS channels (
                guild INTEGER, event TEXT, channel INTEGER NOT NULL,
                PRIMARY KEY(guild, event), UNIQUE(guild, channel)
            );
            CREATE TABLE IF NOT EXISTS cards (
                parent INTEGER, key TEXT, message INTEGER, signature TEXT DEFAULT '',
                status TEXT DEFAULT 'unfinished', applied TEXT DEFAULT '',
                PRIMARY KEY(parent, key)
            );
        """)

        # Seed only the threads published before the watcher was installed.
        with self.db:
            if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='watch_delivery'").fetchone():
                self.db.execute("CREATE TABLE watch_delivery(parent INTEGER, key TEXT, stamp TEXT, "
                                "PRIMARY KEY(parent,key))")
                self.db.execute("INSERT INTO watch_delivery SELECT parent,key,'baseline' FROM cards "
                                "WHERE signature<>'' AND message IS NOT NULL")

    def delivered(self, parent):
        return dict(self.db.execute("SELECT key,stamp FROM watch_delivery WHERE parent=?", (parent,)))

    def finish_delivery(self, parent, key, stamp):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO watch_delivery VALUES(?,?,?)", (parent, key, stamp))

    def channels(self, guild, first_number=0):
        rows = self.db.execute("SELECT event,channel FROM channels WHERE guild=?", (guild,))
        return {event: channel for event, channel in rows
                if EVENT.match(event) and competition_number(event) >= first_number}

    def bind(self, guild, event, channel):
        with self.db:
            self.db.execute("INSERT INTO channels VALUES(?,?,?) ON CONFLICT(guild,event) "
                            "DO UPDATE SET channel=excluded.channel", (guild, event, channel))

    def card(self, parent, key):
        row = self.db.execute("SELECT parent,message,signature,status,applied FROM cards "
                              "WHERE parent=? AND key=?", (parent, key)).fetchone()
        return Card(*row) if row else None

    def tracked_threads(self, parent):
        return dict(self.db.execute("SELECT message,key FROM cards WHERE parent=? AND message IS NOT NULL",
                                    (parent,)))

    def reserve(self, parent, key):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO cards(parent,key) VALUES(?,?)", (parent, key))

    def checkpoint(self, parent, key, **fields):
        if fields.keys() - {"message", "signature", "status", "applied"}:
            raise ValueError("Unknown card field")
        updates = ", ".join(f"{name}=?" for name in fields)
        with self.db:
            self.db.execute(f"UPDATE cards SET {updates} WHERE parent=? AND key=?",
                            (*fields.values(), parent, key))
