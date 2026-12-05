from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from .delivery import DeliveryError
from .discord import STATUS_PROFILE
from .sources import Notice, canonical_link


SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    baselined_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    page TEXT NOT NULL,
    pdf TEXT NOT NULL,
    document_key TEXT UNIQUE,
    permalink_key TEXT,
    first_seen REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS notices_by_permalink ON notices(permalink_key);
CREATE INDEX IF NOT EXISTS notices_by_title ON notices(title_key);
CREATE TABLE IF NOT EXISTS observations (
    source TEXT NOT NULL REFERENCES sources(name),
    notice_id INTEGER NOT NULL REFERENCES notices(id),
    observed_title TEXT NOT NULL,
    PRIMARY KEY (source, notice_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL CHECK (channel IN ('whatsapp', 'discord')),
    notice_id INTEGER REFERENCES notices(id),
    source TEXT NOT NULL DEFAULT '',
    body TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL,
    UNIQUE (channel, notice_id),
    CHECK ((notice_id IS NULL) = (body IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS deliveries_due ON deliveries(channel, status, next_attempt);
CREATE TABLE IF NOT EXISTS whatsapp_health (
    session TEXT PRIMARY KEY,
    action_required INTEGER NOT NULL CHECK (action_required IN (0, 1))
);
"""


def title_key(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).casefold()
    return " ".join(re.findall(r"[^\W_]+", normalized))


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        with self.transaction():
            if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                # Old WAHA outage alerts could have been queued on a timeout.
                self.db.execute("UPDATE whatsapp_health SET action_required = 0")
                self.db.execute(
                    "DELETE FROM deliveries WHERE channel = 'discord' AND source = ? "
                    "AND notice_id IS NULL AND status = 'pending'", (STATUS_PROFILE,),
                )
                self.db.execute("PRAGMA user_version = 1")
            previous_outbox = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outbox'"
            ).fetchone()
            if previous_outbox:
                self.db.execute("""
                    INSERT OR IGNORE INTO deliveries(channel, notice_id, status, attempts, next_attempt)
                    SELECT 'whatsapp', notice_id, status, attempts, next_attempt FROM outbox
                """)
                self.db.execute("DROP TABLE outbox")

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def close(self) -> None:
        self.db.close()

    def register(self, notice: Notice, now: float) -> tuple[int, bool]:
        key = canonical_link(notice.pdf or notice.permalink) if notice.pdf or notice.permalink else None
        normalized = title_key(notice.title)
        permalink = canonical_link(notice.permalink) if notice.permalink else None
        existing = self.db.execute(
            """SELECT id, document_key, pdf FROM notices WHERE document_key = ? OR permalink_key = ?
            ORDER BY document_key = ? DESC LIMIT 1""", (key, permalink, key),
        ).fetchone() if key else None
        if existing is None:
            # Match by title only when at least one copy lacks a link.
            candidates = self.db.execute(
                """SELECT id, document_key, pdf FROM notices
                WHERE title_key = ? AND (document_key IS NULL OR ? IS NULL)
                LIMIT 2""",
                (normalized, key),
            ).fetchall()
            if len(candidates) == 1:
                existing = candidates[0]
        if existing is None:
            result = self.db.execute(
                """INSERT INTO notices(title, title_key, page, pdf, document_key, permalink_key, first_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (notice.title, normalized, notice.page, notice.pdf, key, permalink, now),
            )
            return result.lastrowid, True
        if key and (not existing["document_key"] or (notice.pdf and not existing["pdf"])):
            self.db.execute(
                """UPDATE notices SET page = ?, pdf = ?, document_key = ?,
                permalink_key = COALESCE(?, permalink_key) WHERE id = ?""",
                (notice.page, notice.pdf, key, permalink, existing["id"]),
            )
        return existing["id"], False

    def record(
        self,
        snapshots: dict[str, list[Notice]],
        matches: Callable[[Notice], bool],
        channels: tuple[str, ...],
        now: float,
    ) -> tuple[list[tuple[str, int]], list[Notice]]:
        baselines = []
        alerts = {}
        new_ids = set()
        with self.transaction():
            initialized = {row["name"] for row in self.db.execute("SELECT name FROM sources")}
            # Check existing sources before a new source can baseline a shared notice.
            for source in sorted(snapshots, key=lambda name: name not in initialized):
                baseline = source not in initialized
                if baseline:
                    self.db.execute("INSERT INTO sources VALUES (?, ?)", (source, now))
                    baselines.append((source, len(snapshots[source])))
                for notice in snapshots[source]:
                    notice_id, new = self.register(notice, now)
                    self.db.execute(
                        """INSERT INTO observations VALUES (?, ?, ?)
                        ON CONFLICT(source, notice_id) DO UPDATE SET observed_title = excluded.observed_title""",
                        (source, notice_id, notice.title),
                    )
                    if not baseline and new:
                        new_ids.add(notice_id)
                    if not baseline and notice_id in new_ids and matches(notice):
                        chosen_source, chosen_notice = alerts.get(notice_id, (source, notice))
                        if notice.pdf and not chosen_notice.pdf:
                            chosen_notice = notice
                        alerts[notice_id] = (chosen_source, chosen_notice)
            self.db.executemany(
                "INSERT INTO deliveries(channel, notice_id, source, next_attempt) VALUES (?, ?, ?, ?)",
                ((channel, notice_id, source, now) for notice_id, (source, _) in alerts.items()
                 for channel in channels),
            )
        return baselines, [notice for _, notice in alerts.values()]

    def record_whatsapp_health(self, session: str, status: str, now: float) -> None:
        pairing_required = status in {
            "SCAN_QR_CODE", "PASSKEY_REQUIRED", "PASSKEY_CONFIRMATION_REQUIRED", "LOGGED_OUT",
        }
        if not pairing_required and status != "WORKING":
            return
        with self.transaction():
            previous = self.db.execute(
                "SELECT action_required FROM whatsapp_health WHERE session = ?", (session,)
            ).fetchone()
            self.db.execute(
                """INSERT INTO whatsapp_health (session, action_required) VALUES (?, ?)
                ON CONFLICT(session) DO UPDATE SET action_required = excluded.action_required""",
                (session, pairing_required),
            )
            if pairing_required and not (previous and previous["action_required"]):
                body = (
                    f"**WhatsApp pairing required**\nThe WAHA session {session} reported {status}.\n\n"
                    "Open the WAHA dashboard through your SSH tunnel and follow the pairing prompt. "
                    "For a QR code, open WhatsApp > Linked devices on the burner."
                )
                self.db.execute(
                    "INSERT INTO deliveries(channel, source, body, next_attempt) VALUES ('discord', ?, ?, ?)",
                    (STATUS_PROFILE, body, now),
                )
            elif status == "WORKING":
                self.db.execute(
                    """DELETE FROM deliveries WHERE channel = 'discord' AND notice_id IS NULL
                    AND status = 'pending'"""
                )

    def claim(self, channel: str, now: float) -> sqlite3.Row | None:
        with self.transaction():
            row = self.db.execute(
                """SELECT deliveries.id, deliveries.attempts, deliveries.body, deliveries.source,
                notices.title, notices.pdf, notices.page
                FROM deliveries LEFT JOIN notices ON notices.id = deliveries.notice_id
                WHERE channel = ? AND status = 'pending' AND next_attempt <= ?
                ORDER BY next_attempt, deliveries.id LIMIT 1""",
                (channel, now),
            ).fetchone()
            if row is not None:
                # Reserve the job for five minutes so a crash can't strand it.
                self.db.execute(
                    "UPDATE deliveries SET next_attempt = ?, attempts = attempts + 1 WHERE id = ?",
                    (now + 300, row["id"]),
                )
            return row

    def complete(self, delivery_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE deliveries SET status = 'sent' WHERE id = ?", (delivery_id,))

    def retry(self, delivery_id: int, previous_attempts: int, now: float, retry_after: int) -> int:
        delay = max(retry_after, min(3600, 60 * 2 ** min(previous_attempts, 6)))
        with self.db:
            self.db.execute(
                "UPDATE deliveries SET next_attempt = ? WHERE id = ?", (now + delay, delivery_id),
            )
        return delay


def drain(
    state: State,
    channel: str,
    send: Callable[[Notice | str, str], None],
    on_failure: Callable[[int, int, Exception], None],
    on_sent: Callable[[int], None],
    clock: Callable[[], float] = time.time,
    limit: int = 10,
) -> int:
    failures = 0
    for _ in range(limit):
        row = state.claim(channel, clock())
        if row is None:
            break
        try:
            message = row["body"] or Notice(row["title"], row["page"], row["pdf"])
            send(message, row["source"])
        except DeliveryError as error:
            delay = state.retry(row["id"], row["attempts"], clock(), error.retry_after)
            on_failure(row["id"], delay, error)
            failures += 1
        else:
            state.complete(row["id"])
            on_sent(row["id"])
    return failures
