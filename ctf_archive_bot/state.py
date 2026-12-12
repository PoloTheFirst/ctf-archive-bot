import json
import sqlite3
import time
from dataclasses import dataclass

from .archive import EVENT, challenge_id, competition_number, replaced_paths
from .migrations import bootstrap, migrate

STATES = {"unfinished": ("Unfinished", ""), "solved": ("Solved live", "✅"), "upsolved": ("Upsolved", "☑️")}


@dataclass
class Card:
    parent: int
    message: int | None
    signature: str
    status: str
    applied: str


@dataclass
class Submission:
    id: int
    parent: int
    challenge: str
    author_id: int
    flag_hash: str
    note: str
    state: str
    created_at: int


@dataclass
class Writeup:
    id: int
    parent: int
    challenge: str
    author_id: int
    author_name: str
    body: str
    visibility: str
    link: str | None
    state: str
    folder: str | None
    created_at: int


@dataclass
class Preset:
    id: int
    guild: int
    event: str
    name: str
    config: str
    created_by: int
    created_at: int


@dataclass
class Alarm:
    id: str
    guild: int
    channel: int
    event_slug: str
    event_name: str
    start_at: int
    end_at: int | None
    ctftime_id: str | None
    offsets: str
    mention: str | None
    sync_event: int
    auto_crawl: int
    state: str
    fired: str
    created_by: int
    created_at: int


@dataclass
class Job:
    id: str
    kind: str
    guild: int | None
    channel: int | None
    requested_by: int | None
    config: str
    state: str
    progress: int
    total: int
    error: str | None
    artifact: str | None
    created_at: int
    started_at: int | None
    finished_at: int | None
    artifact_sha256: str | None = None
    artifact_bytes: int | None = None


@dataclass
class ThreadPullRule:
    guild: int
    channel: int
    enabled: int
    include_invoker: int
    member_ids: str
    updated_at: int


@dataclass
class ThreadPullEvent:
    id: int
    guild: int
    channel: int
    thread: int
    added: int
    skipped: int
    failed: str
    created_at: int


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA foreign_keys=ON")
        if str(path) != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        bootstrap(self.db)
        self.schema = migrate(self.db)

    def delivered(self, parent):
        return dict(self.db.execute("SELECT key,stamp FROM watch_delivery WHERE parent=?", (parent,)))

    def finish_delivery(self, parent, key, stamp):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO watch_delivery VALUES(?,?,?)", (parent, key, stamp))

    def channels(self, guild, first_number=0):
        rows = self.db.execute("SELECT event,channel FROM channels WHERE guild=?", (guild,))
        return {
            event: channel
            for event, channel in rows
            if EVENT.match(event) and competition_number(event) >= first_number
        }

    def bind(self, guild, event, channel):
        with self.db:
            self.db.execute(
                "INSERT INTO channels VALUES(?,?,?) ON CONFLICT(guild,event) "
                "DO UPDATE SET channel=excluded.channel",
                (guild, event, channel),
            )

    def unbind(self, guild, event):
        with self.db:
            return self.db.execute("DELETE FROM channels WHERE guild=? AND event=?", (guild, event)).rowcount

    def setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def remember(self, key, value):
        with self.db:
            self.db.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def competition_alias(self, guild, folder):
        row = self.db.execute(
            "SELECT canonical FROM competition_alias WHERE guild=? AND folder=?", (guild, folder)
        ).fetchone()
        return row[0] if row else None

    def remember_competition_alias(self, guild, folder, canonical):
        with self.db:
            self.db.execute(
                "INSERT INTO competition_alias VALUES(?,?,?,?) ON CONFLICT(guild,folder) "
                "DO UPDATE SET canonical=excluded.canonical",
                (guild, folder, canonical, int(time.time())),
            )

    def card(self, parent, key):
        row = self.db.execute(
            "SELECT parent,message,signature,status,applied FROM cards WHERE parent=? AND key=?",
            (parent, key),
        ).fetchone()
        return Card(*row) if row else None

    def card_by_message(self, parent, message):
        return self.db.execute(
            "SELECT key,parent,message,signature,status,applied FROM cards WHERE parent=? AND message=?",
            (parent, message),
        ).fetchone()

    def tracked_threads(self, parent):
        return dict(
            self.db.execute("SELECT message,key FROM cards WHERE parent=? AND message IS NOT NULL", (parent,))
        )

    def reserve(self, parent, key):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO cards(parent,key) VALUES(?,?)", (parent, key))

    def retire_moved(self, guild, archive, catalog, live_keys, paths=None):
        channels = self.channels(guild)
        with self.db:
            for old in replaced_paths(archive, catalog, live_keys, paths):
                parent = channels.get(old[0])
                key = challenge_id(old)
                card = self.card(parent, key)
                if card is None:
                    continue
                if card.message:
                    self.db.execute(
                        "INSERT OR IGNORE INTO retired_threads VALUES(?,?)", (parent, card.message)
                    )
                self.db.execute("DELETE FROM cards WHERE parent=? AND key=?", (parent, key))
                self.db.execute("DELETE FROM watch_delivery WHERE parent=? AND key=?", (parent, key))

    def was_retired(self, parent, message):
        return (
            self.db.execute(
                "SELECT 1 FROM retired_threads WHERE parent=? AND message=?", (parent, message)
            ).fetchone()
            is not None
        )

    def checkpoint(self, parent, key, **fields):
        if fields.keys() - {"message", "signature", "status", "applied"}:
            raise ValueError("Unknown card field")
        updates = ", ".join(f"{name}=?" for name in fields)
        with self.db:
            self.db.execute(
                f"UPDATE cards SET {updates} WHERE parent=? AND key=?",  # noqa: S608  # Only allowlisted column names enter SQL. Values are bound.
                (*fields.values(), parent, key),
            )

    # --- audit ---------------------------------------------------------
    def audit(self, actor, action, subject, detail=""):
        with self.db:
            self.db.execute(
                "INSERT INTO audit(at,actor_id,action,subject,detail) VALUES(?,?,?,?,?)",
                (int(time.time()), actor, action, subject, detail[:2000]),
            )

    def audit_trail(self, subject, limit=20):
        return self.db.execute(
            "SELECT at,actor_id,action,detail FROM audit WHERE subject=? ORDER BY id DESC LIMIT ?",
            (subject, limit),
        ).fetchall()

    # --- submissions ---------------------------------------------------
    def active_submission(self, parent, challenge):
        row = self.db.execute(
            "SELECT id,parent,challenge,author_id,flag_hash,note,state,created_at "
            "FROM submissions WHERE parent=? AND challenge=? AND reverted_at IS NULL",
            (parent, challenge),
        ).fetchone()
        return Submission(*row) if row else None

    def add_submission(self, parent, challenge, author, flag_hash, cipher, nonce, note=""):
        with self.db:
            cur = self.db.execute(
                "INSERT INTO submissions(parent,challenge,author_id,flag_hash,flag_cipher,flag_nonce,note,"
                "state,created_at) VALUES(?,?,?,?,?,?,?,'confirmed',?)",
                (parent, challenge, author, flag_hash, cipher, nonce, note[:1000], int(time.time())),
            )
        return cur.lastrowid

    def revert_submission(self, parent, challenge, actor, reason):
        with self.db:
            cur = self.db.execute(
                "UPDATE submissions SET reverted_at=?,reverted_by=?,revert_reason=? "
                "WHERE parent=? AND challenge=? AND reverted_at IS NULL",
                (int(time.time()), actor, reason[:500], parent, challenge),
            )
        return cur.rowcount

    def flag_material(self, submission_id):
        row = self.db.execute(
            "SELECT flag_cipher,flag_nonce,flag_hash FROM submissions WHERE id=?", (submission_id,)
        ).fetchone()
        return row or (None, None, None)

    def solved_challenges(self, parent):
        return {
            row[0]
            for row in self.db.execute(
                "SELECT challenge FROM submissions WHERE parent=? AND reverted_at IS NULL", (parent,)
            )
        }

    # --- write-ups -----------------------------------------------------
    def add_writeup(self, parent, challenge, author, author_name, body, visibility, link):
        with self.db:
            cur = self.db.execute(
                "INSERT INTO writeups(parent,challenge,author_id,author_name,body,"
                "visibility,link,state,created_at) VALUES(?,?,?,?,?,?,?,'posted',?)",
                (parent, challenge, author, author_name, body, visibility, link, int(time.time())),
            )
        return cur.lastrowid

    def add_writeup_file(self, writeup, name, size, sha256, stored):
        with self.db:
            self.db.execute(
                "INSERT INTO writeup_files(writeup,name,bytes,sha256,stored) VALUES(?,?,?,?,?)",
                (writeup, name, size, sha256, stored),
            )

    def writeup(self, writeup_id):
        row = self.db.execute(
            "SELECT id,parent,challenge,author_id,author_name,body,visibility,link,state,folder,"
            "created_at FROM writeups WHERE id=?",
            (writeup_id,),
        ).fetchone()
        return Writeup(*row) if row else None

    def pending_writeups(self, challenge):
        rows = self.db.execute(
            "SELECT id,parent,challenge,author_id,author_name,body,visibility,link,state,folder,"
            "created_at FROM writeups WHERE challenge=? AND state='posted' "
            "ORDER BY created_at,id",
            (challenge,),
        ).fetchall()
        return [Writeup(*row) for row in rows]

    def writeup_files(self, writeup_id):
        return self.db.execute(
            "SELECT name,bytes,sha256,stored FROM writeup_files WHERE writeup=? ORDER BY name", (writeup_id,)
        ).fetchall()

    def settle_writeup(self, writeup_id, state, folder=None, actor=None):
        with self.db:
            self.db.execute(
                "UPDATE writeups SET state=?,folder=?,accepted_at=?,accepted_by=? WHERE id=?",
                (state, folder, int(time.time()), actor, writeup_id),
            )

    # --- presets -------------------------------------------------------
    def presets(self, guild, event):
        rows = self.db.execute(
            "SELECT id,guild,event,name,config,created_by,created_at FROM pull_presets "
            "WHERE guild=? AND event=? ORDER BY name",
            (guild, event),
        )
        return {row[3]: Preset(*row) for row in rows}

    def save_preset(self, guild, event, name, config, actor):
        with self.db:
            self.db.execute(
                "INSERT INTO pull_presets(guild,event,name,config,created_by,created_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(guild,event,name) DO UPDATE SET "
                "config=excluded.config,created_by=excluded.created_by,created_at=excluded.created_at",
                (guild, event, name, config, actor, int(time.time())),
            )

    def delete_preset(self, guild, event, name):
        with self.db:
            return self.db.execute(
                "DELETE FROM pull_presets WHERE guild=? AND event=? AND name=?", (guild, event, name)
            ).rowcount

    # --- alarms --------------------------------------------------------
    def add_alarm(
        self,
        alarm_id,
        guild,
        channel,
        slug,
        name,
        start_at,
        end_at,
        ctftime_id,
        offsets,
        mention,
        sync_event,
        auto_crawl,
        actor,
    ):
        with self.db:
            self.db.execute(
                "INSERT INTO event_alarms(id,guild,channel,event_slug,event_name,start_at,end_at,ctftime_id,"
                "offsets,mention,sync_event,auto_crawl,state,fired,created_by,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'active','[]',?,?)",
                (
                    alarm_id,
                    guild,
                    channel,
                    slug,
                    name,
                    start_at,
                    end_at,
                    ctftime_id,
                    offsets,
                    mention,
                    int(sync_event),
                    int(auto_crawl),
                    actor,
                    int(time.time()),
                ),
            )

    def alarm(self, alarm_id):
        row = self.db.execute(
            "SELECT id,guild,channel,event_slug,event_name,start_at,end_at,ctftime_id,"
            "offsets,mention,sync_event,auto_crawl,state,fired,created_by,created_at "
            "FROM event_alarms WHERE id=?",
            (alarm_id,),
        ).fetchone()
        return Alarm(*row) if row else None

    def alarms(self, guild=None, states=("active",)):
        marks = ",".join("?" * len(states))
        sql = (
            "SELECT id,guild,channel,event_slug,event_name,start_at,end_at,ctftime_id,offsets,mention,"  # noqa: S608  # Only placeholder markers are expanded. All states are bound parameters.
            "sync_event,auto_crawl,state,fired,created_by,created_at FROM event_alarms "
            f"WHERE state IN ({marks})"
        )
        args = list(states)
        if guild is not None:
            sql += " AND guild=?"
            args.append(guild)
        return [Alarm(*row) for row in self.db.execute(sql + " ORDER BY start_at", args)]

    def set_alarm(self, alarm_id, **fields):
        allowed = {"fired", "state", "end_at", "sync_event", "auto_crawl"}
        if fields.keys() - allowed:
            raise ValueError("Unknown alarm field")
        updates = ", ".join(f"{name}=?" for name in fields)
        with self.db:
            self.db.execute(f"UPDATE event_alarms SET {updates} WHERE id=?", (*fields.values(), alarm_id))  # noqa: S608  # Only column names from the checked allowlist enter SQL. Values are bound.

    def cancel_alarm(self, alarm_id, actor):
        with self.db:
            return self.db.execute(
                "UPDATE event_alarms SET state='cancelled',cancelled_at=? WHERE id=? AND state='active'",
                (int(time.time()), alarm_id),
            ).rowcount

    # --- jobs ----------------------------------------------------------
    def create_job(self, job_id, kind, guild, channel, requested_by, config):
        with self.db:
            self.db.execute(
                "INSERT INTO archive_jobs(id,kind,guild,channel,requested_by,config,state,"
                "created_at) VALUES(?,?,?,?,?,?,'queued',?)",
                (job_id, kind, guild, channel, requested_by, config, int(time.time())),
            )

    def job(self, job_id):
        row = self.db.execute(
            "SELECT id,kind,guild,channel,requested_by,config,state,progress,total,error,"
            "artifact,created_at,started_at,finished_at,artifact_sha256,artifact_bytes "
            "FROM archive_jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        return Job(*row) if row else None

    def update_job(self, job_id, **fields):
        allowed = {
            "state",
            "progress",
            "total",
            "error",
            "artifact",
            "artifact_sha256",
            "artifact_bytes",
            "started_at",
            "finished_at",
        }
        if fields.keys() - allowed:
            raise ValueError("Unknown job field")
        updates = ", ".join(f"{name}=?" for name in fields)
        with self.db:
            self.db.execute(f"UPDATE archive_jobs SET {updates} WHERE id=?", (*fields.values(), job_id))  # noqa: S608  # Only column names from the checked allowlist enter SQL. Values are bound.

    def recent_jobs(self, limit=20):
        rows = self.db.execute(
            "SELECT id,kind,guild,channel,requested_by,config,state,progress,total,error,"
            "artifact,created_at,started_at,finished_at,artifact_sha256,artifact_bytes "
            "FROM archive_jobs "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [Job(*row) for row in rows]

    # --- thread auto-pull ----------------------------------------------
    def thread_pull_rules(self, guild):
        rows = self.db.execute(
            "SELECT guild,channel,enabled,include_invoker,member_ids,updated_at "
            "FROM thread_pull_rules WHERE guild=? ORDER BY channel",
            (guild,),
        )
        return [ThreadPullRule(*row) for row in rows]

    def thread_pull_rule(self, guild, channel):
        row = self.db.execute(
            "SELECT guild,channel,enabled,include_invoker,member_ids,updated_at "
            "FROM thread_pull_rules WHERE guild=? AND channel=?",
            (guild, channel),
        ).fetchone()
        return ThreadPullRule(*row) if row else None

    def save_thread_pull_rule(self, guild, channel, enabled, include_invoker, member_ids):
        stamp = int(time.time())
        with self.db:
            self.db.execute(
                "INSERT INTO thread_pull_rules(guild,channel,enabled,include_invoker,member_ids,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(guild,channel) DO UPDATE SET "
                "enabled=excluded.enabled,include_invoker=excluded.include_invoker,"
                "member_ids=excluded.member_ids,updated_at=excluded.updated_at",
                (
                    guild,
                    channel,
                    int(bool(enabled)),
                    int(bool(include_invoker)),
                    json.dumps([int(item) for item in member_ids]),
                    stamp,
                ),
            )
        return self.thread_pull_rule(guild, channel)

    def delete_thread_pull_rule(self, guild, channel):
        with self.db:
            return self.db.execute(
                "DELETE FROM thread_pull_rules WHERE guild=? AND channel=?", (guild, channel)
            ).rowcount

    def record_thread_pull(self, guild, channel, thread, added, skipped, failed):
        with self.db:
            self.db.execute(
                "INSERT INTO thread_pull_events(guild,channel,thread,added,skipped,failed,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    guild,
                    channel,
                    thread,
                    int(added),
                    int(skipped),
                    json.dumps([int(item) for item in failed]),
                    int(time.time()),
                ),
            )

    def recent_thread_pulls(self, guild, limit=20):
        rows = self.db.execute(
            "SELECT id,guild,channel,thread,added,skipped,failed,created_at FROM thread_pull_events "
            "WHERE guild=? ORDER BY id DESC LIMIT ?",
            (guild, limit),
        )
        return [ThreadPullEvent(*row) for row in rows]
