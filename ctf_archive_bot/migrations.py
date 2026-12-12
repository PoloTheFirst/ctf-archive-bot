"""Append-only schema migrations keyed by PRAGMA user_version."""

SCHEMA_VERSION = 6

MIGRATIONS = (
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS pull_presets (
            id INTEGER PRIMARY KEY,
            guild INTEGER NOT NULL,
            event TEXT NOT NULL,
            name TEXT NOT NULL,
            config TEXT NOT NULL,
            created_by INTEGER,
            created_at INTEGER NOT NULL,
            UNIQUE(guild, event, name)
        );
        CREATE TABLE IF NOT EXISTS event_alarms (
            id TEXT PRIMARY KEY,
            guild INTEGER NOT NULL,
            channel INTEGER NOT NULL,
            event_slug TEXT NOT NULL,
            event_name TEXT NOT NULL,
            start_at INTEGER NOT NULL,
            end_at INTEGER,
            ctftime_id TEXT,
            offsets TEXT NOT NULL,
            mention TEXT,
            sync_event INTEGER NOT NULL DEFAULT 0,
            auto_crawl INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'active',
            fired TEXT NOT NULL DEFAULT '[]',
            created_by INTEGER,
            created_at INTEGER NOT NULL,
            cancelled_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS event_alarms_due ON event_alarms(state, start_at);
        CREATE TABLE IF NOT EXISTS archive_jobs (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            guild INTEGER,
            channel INTEGER,
            requested_by INTEGER,
            config TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued',
            progress INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            artifact TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            finished_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS archive_jobs_state ON archive_jobs(state, created_at);
    """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY,
            parent INTEGER NOT NULL,
            challenge TEXT NOT NULL,
            author_id INTEGER NOT NULL,
            flag_hash TEXT NOT NULL,
            flag_cipher BLOB,
            flag_nonce BLOB,
            note TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'confirmed',
            created_at INTEGER NOT NULL,
            reverted_at INTEGER,
            reverted_by INTEGER,
            revert_reason TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS submissions_active
            ON submissions(parent, challenge) WHERE reverted_at IS NULL;
        CREATE INDEX IF NOT EXISTS submissions_author ON submissions(author_id, created_at);
        CREATE TABLE IF NOT EXISTS writeups (
            id INTEGER PRIMARY KEY,
            parent INTEGER NOT NULL,
            challenge TEXT NOT NULL,
            author_id INTEGER NOT NULL,
            author_name TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL,
            visibility TEXT NOT NULL DEFAULT 'public',
            link TEXT,
            state TEXT NOT NULL DEFAULT 'posted',
            folder TEXT,
            created_at INTEGER NOT NULL,
            accepted_at INTEGER,
            accepted_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS writeup_files (
            id INTEGER PRIMARY KEY,
            writeup INTEGER NOT NULL REFERENCES writeups(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            stored TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY,
            at INTEGER NOT NULL,
            actor_id INTEGER,
            action TEXT NOT NULL,
            subject TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS audit_subject ON audit(subject, at);
    """,
    ),
    (
        3,
        """
        ALTER TABLE archive_jobs ADD COLUMN artifact_sha256 TEXT;
        ALTER TABLE archive_jobs ADD COLUMN artifact_bytes INTEGER;
    """,
    ),
    (
        4,
        """
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """,
    ),
    (
        5,
        """
        CREATE TABLE IF NOT EXISTS thread_pull_rules (
            guild INTEGER NOT NULL,
            channel INTEGER NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            include_invoker INTEGER NOT NULL DEFAULT 1,
            member_ids TEXT NOT NULL DEFAULT '[]',
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (guild, channel)
        );
        CREATE TABLE IF NOT EXISTS thread_pull_events (
            id INTEGER PRIMARY KEY,
            guild INTEGER NOT NULL,
            channel INTEGER NOT NULL,
            thread INTEGER NOT NULL,
            added INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0,
            failed TEXT NOT NULL DEFAULT '[]',
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS thread_pull_events_guild ON thread_pull_events(guild, id);
    """,
    ),
    (
        6,
        """
        CREATE TABLE IF NOT EXISTS competition_alias (
            guild INTEGER NOT NULL,
            folder TEXT NOT NULL,
            canonical TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY(guild, folder)
        );
    """,
    ),
)

BASELINE = """
    CREATE TABLE IF NOT EXISTS channels (
        guild INTEGER, event TEXT, channel INTEGER NOT NULL,
        PRIMARY KEY(guild, event), UNIQUE(guild, channel)
    );
    CREATE TABLE IF NOT EXISTS cards (
        parent INTEGER, key TEXT, message INTEGER, signature TEXT DEFAULT '',
        status TEXT DEFAULT 'unfinished', applied TEXT DEFAULT '',
        PRIMARY KEY(parent, key)
    );
    CREATE TABLE IF NOT EXISTS retired_threads (
        parent INTEGER, message INTEGER, PRIMARY KEY(parent, message)
    );
    CREATE TABLE IF NOT EXISTS watch_delivery (
        parent INTEGER, key TEXT, stamp TEXT, PRIMARY KEY(parent, key)
    );
"""


def bootstrap(connection):
    """Create the 1.0.x tables so a fresh database and an old one share a baseline."""
    seeded = connection.execute("SELECT 1 FROM sqlite_master WHERE name='watch_delivery'").fetchone()
    connection.executescript(BASELINE)
    if not seeded:
        # Seed only the threads published before the watcher was installed.
        with connection:
            connection.execute(
                "INSERT INTO watch_delivery SELECT parent,key,'baseline' FROM cards "
                "WHERE signature<>'' AND message IS NOT NULL"
            )


def migrate(connection):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError(f"Database schema {version} is newer than this build ({SCHEMA_VERSION})")
    for target, script in MIGRATIONS:
        if version < target:
            connection.executescript(script)
            connection.execute(f"PRAGMA user_version={target}")
            connection.commit()
            version = target
    return version
