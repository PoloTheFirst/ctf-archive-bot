import sqlite3
from dataclasses import dataclass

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

    def channels(self, guild):
        return dict(self.db.execute("SELECT event,channel FROM channels WHERE guild=?", (guild,)))

    def bind(self, guild, event, channel):
        with self.db:
            self.db.execute("INSERT INTO channels VALUES(?,?,?) ON CONFLICT(guild,event) "
                            "DO UPDATE SET channel=excluded.channel", (guild, event, channel))

    def card(self, parent, key):
        row = self.db.execute("SELECT parent,message,signature,status,applied FROM cards "
                              "WHERE parent=? AND key=?", (parent, key)).fetchone()
        return Card(*row) if row else None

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
