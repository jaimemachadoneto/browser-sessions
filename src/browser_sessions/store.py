"""SQLite state: sessions, hashed MCP tokens, per-tool switches and the audit log.

Profiles (cookies) live next to this file on the same volume; this database
only records what the admin configured.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
# Path segments the router owns; a session can't shadow them.
RESERVED_NAMES = frozenset({"admin", "healthz", "static", "mcp"})
TOKEN_PREFIX = "bws_"  # noqa: S105 - a label, not a secret
# Characters of a new token kept in clear, to tell tokens apart in the admin UI.
HINT_CHARS = 9


class StoreError(ValueError):
    pass


def hash_token(token: str) -> str:
    # Tokens are 256-bit random, so a fast hash is enough; nothing to brute-force.
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


# The tools of the educamos driver that the outlook driver did not have. Do not add a
# later tool here: only a session of the outlook driver gets this list.
NEW_EDUCAMOS_TOOLS = frozenset({
    "educamos_overview", "list_notices", "read_notice", "list_circulars", "read_circular",
    "list_receipts", "get_timetable", "list_incidents", "list_authorizations",
})  # fmt: skip


@dataclass(frozen=True)
class SessionRecord:
    name: str
    driver: str
    start_url: str
    created_at: float
    disabled_tools: frozenset[str]
    # Tools that act (send, post) wait in the approval queue instead of running.
    require_approval: bool = True
    # Who tools that write to new addresses may write to: addresses, "@domain"
    # entries, or "*" for anyone. Empty: nobody.
    send_to: tuple[str, ...] = ()
    # The service types it in the sign-in form when the form shows.
    username: str = ""
    # The tries of automatic sign-in since the last signed-in check. At MAX_SIGN_IN_TRIES
    # (sessions.py) the service stops. The owner unlocks it, or a signed-in check clears it.
    # The count is in the database, so a restart keeps the lock.
    sign_in_failures: int = 0
    # The site password, sealed with the master key (secret_box.py). "": none.
    sealed_password: str = field(default="", repr=False)


@dataclass(frozen=True)
class Approval:
    id: int
    session: str
    tool: str
    args: dict
    # What the approver needs to decide: who it goes to, what it answers.
    context: str
    created_at: float
    status: str  # pending | approved | sent | rejected | failed
    decided_by: str | None
    decided_at: float | None
    note: str  # the approver's note to the agent, or why sending failed
    # Where the driver found what the call refers to (the list a message was in),
    # so it can find it again when the approval comes, even after a restart.
    place: dict = field(default_factory=dict)

    @property
    def open(self) -> bool:
        return self.status in ("pending", "approved")


@dataclass(frozen=True)
class TokenInfo:
    id: int
    session: str
    label: str
    # The first characters, to tell tokens apart; empty for tokens made before hints.
    hint: str
    created_at: float
    last_used_at: float | None
    revoked_at: float | None
    # None: never expires.
    expires_at: float | None = None

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= time.time()

    @property
    def active(self) -> bool:
        return self.revoked_at is None and not self.expired


@dataclass(frozen=True)
class AuditEntry:
    ts: float
    session: str
    actor: str
    action: str
    detail: str
    outcome: str


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions (
                    name TEXT PRIMARY KEY,
                    driver TEXT NOT NULL,
                    start_url TEXT NOT NULL,
                    token_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    disabled_tools TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    session TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    outcome TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS audit_session_ts ON audit(session, ts);
                CREATE TABLE IF NOT EXISTS approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    args TEXT NOT NULL,
                    context TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    decided_by TEXT,
                    decided_at REAL,
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS approvals_status ON approvals(status, created_at);
                """
            )
            columns = {r[1] for r in self._db.execute("PRAGMA table_info(sessions)")}
            if "require_approval" not in columns:  # databases from before approvals
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN require_approval INTEGER NOT NULL DEFAULT 1"
                )
            if "send_to" not in columns:  # databases from before new emails
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN send_to TEXT NOT NULL DEFAULT '[]'"
                )
            if "username" not in columns:  # databases from before usernames
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN username TEXT NOT NULL DEFAULT ''"
                )
            if "sealed_password" not in columns:  # databases from before saved passwords
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN sealed_password TEXT NOT NULL DEFAULT ''"
                )
            if "sign_in_failures" not in columns:  # databases from before automatic sign-in
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN sign_in_failures INTEGER NOT NULL DEFAULT 0"
                )
            # Rename the old driver. Then its sessions keep working. The tools that it did not
            # have stay off: a token that only read mail must not read the school's data
            # until the owner turns these tools on.
            for name, disabled in self._db.execute(
                "SELECT name, disabled_tools FROM sessions WHERE driver = 'outlook'"
            ).fetchall():
                tools = sorted(set(json.loads(disabled)) | NEW_EDUCAMOS_TOOLS)
                self._db.execute(
                    "UPDATE sessions SET driver = 'educamos', disabled_tools = ? WHERE name = ?",
                    (json.dumps(tools), name),
                )
            columns = {r[1] for r in self._db.execute("PRAGMA table_info(approvals)")}
            if "place" not in columns:  # databases from before places
                self._db.execute(
                    "ALTER TABLE approvals ADD COLUMN place TEXT NOT NULL DEFAULT '{}'"
                )
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session TEXT NOT NULL,
                    label TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    hint TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL,
                    revoked_at REAL,
                    expires_at REAL
                );
                CREATE INDEX IF NOT EXISTS tokens_session ON tokens(session);
                """
            )
            # Databases from before multiple tokens: each session's single token
            # (sessions.token_hash) becomes its first entry, still valid.
            self._db.execute(
                "INSERT INTO tokens (session, label, token_hash, hint, created_at)"
                " SELECT name, 'Original token', token_hash, '', created_at FROM sessions"
                " WHERE NOT EXISTS (SELECT 1 FROM tokens t WHERE t.session = sessions.name)"
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @staticmethod
    def validate_name(name: str) -> None:
        if not NAME_RE.match(name) or name in RESERVED_NAMES:
            raise StoreError(
                "Name must be 2-40 characters of a-z, 0-9 and '-', start with a letter or "
                f"digit, and not be one of: {', '.join(sorted(RESERVED_NAMES))}"
            )

    _SESSION_COLS = (
        "name, driver, start_url, created_at, disabled_tools, require_approval, send_to, "
        "username, sign_in_failures, sealed_password"
    )

    @staticmethod
    def _row(row: tuple) -> SessionRecord:
        return SessionRecord(
            name=row[0],
            driver=row[1],
            start_url=row[2],
            created_at=row[3],
            disabled_tools=frozenset(json.loads(row[4])),
            require_approval=bool(row[5]),
            send_to=tuple(json.loads(row[6])),
            username=row[7],
            sign_in_failures=row[8],
            sealed_password=row[9],
        )

    def create(
        self, name: str, driver: str, start_url: str, ttl_days: int | None = None
    ) -> tuple[SessionRecord, str]:
        """Create a session with a first token; returns both. The token is only known
        now: only its hash is kept."""
        self.validate_name(name)
        token = new_token()
        with self._lock:
            try:
                self._db.execute(
                    "INSERT INTO sessions (name, driver, start_url, token_hash, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (name, driver, start_url, hash_token(token), time.time()),
                )
            except sqlite3.IntegrityError as e:
                raise StoreError(f"A session named '{name}' already exists") from e
            now = time.time()
            self._db.execute(
                "INSERT INTO tokens (session, label, token_hash, hint, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    name, "First token", hash_token(token), token[:HINT_CHARS], now,
                    now + ttl_days * 86400 if ttl_days else None,
                ),
            )  # fmt: skip
        record = self.get(name)
        assert record is not None
        return record, token

    def get(self, name: str) -> SessionRecord | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._SESSION_COLS} FROM sessions WHERE name = ?",  # noqa: S608
                (name,),
            ).fetchone()
        return self._row(row) if row else None

    def list(self) -> list[SessionRecord]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {self._SESSION_COLS} FROM sessions ORDER BY name"  # noqa: S608
            ).fetchall()
        return [self._row(r) for r in rows]

    def delete(self, name: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE name = ?", (name,))
            self._db.execute("DELETE FROM tokens WHERE session = ?", (name,))

    # --- tokens --------------------------------------------------------------
    # Only hashes are stored: a token is shown once, when created, and never again.

    def create_token(
        self, name: str, label: str, ttl_days: int | None = None
    ) -> tuple[TokenInfo, str]:
        """A new token for the session, valid for `ttl_days` (None: no expiry)."""
        label = label.strip()[:60] or "Token"
        token = new_token()
        now = time.time()
        expires_at = now + ttl_days * 86400 if ttl_days else None
        with self._lock:
            if not self._db.execute("SELECT 1 FROM sessions WHERE name = ?", (name,)).fetchone():
                raise StoreError(f"No session named '{name}'")
            cur = self._db.execute(
                "INSERT INTO tokens (session, label, token_hash, hint, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (name, label, hash_token(token), token[:HINT_CHARS], now, expires_at),
            )
        info = self.get_token(name, cur.lastrowid or 0)
        assert info is not None
        return info, token

    @staticmethod
    def _token(row: tuple) -> TokenInfo:
        return TokenInfo(*row)

    _TOKEN_COLS = "id, session, label, hint, created_at, last_used_at, revoked_at, expires_at"  # noqa: S105

    def get_token(self, name: str, token_id: int) -> TokenInfo | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._TOKEN_COLS} FROM tokens WHERE session = ? AND id = ?",  # noqa: S608
                (name, token_id),
            ).fetchone()
        return self._token(row) if row else None

    def tokens(self, name: str) -> list[TokenInfo]:
        """Active tokens first, newest first; then revoked ones."""
        with self._lock:
            rows = self._db.execute(
                f"SELECT {self._TOKEN_COLS} FROM tokens WHERE session = ?"  # noqa: S608
                " ORDER BY revoked_at IS NOT NULL, id DESC",
                (name,),
            ).fetchall()
        return [self._token(r) for r in rows]

    def revoke_token(self, name: str, token_id: int) -> bool:
        with self._lock:
            cur = self._db.execute(
                "UPDATE tokens SET revoked_at = ?"
                " WHERE session = ? AND id = ? AND revoked_at IS NULL",
                (time.time(), name, token_id),
            )
        return cur.rowcount == 1

    def revoke_other_tokens(self, name: str, keep_id: int) -> int:
        with self._lock:
            cur = self._db.execute(
                "UPDATE tokens SET revoked_at = ?"
                " WHERE session = ? AND id != ? AND revoked_at IS NULL",
                (time.time(), name, keep_id),
            )
        return cur.rowcount

    def verify_token(self, name: str, token: str) -> TokenInfo | None:
        """The active token of this session matching `token`, recording the use."""
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._TOKEN_COLS} FROM tokens"  # noqa: S608
                " WHERE session = ? AND token_hash = ? AND revoked_at IS NULL"
                " AND (expires_at IS NULL OR expires_at > ?)",
                (name, hash_token(token), time.time()),
            ).fetchone()
            if row is None:
                return None
            self._db.execute(
                "UPDATE tokens SET last_used_at = ? WHERE id = ?", (time.time(), row[0])
            )
        return self._token(row)

    def set_start_url(self, name: str, url: str) -> None:
        with self._lock:
            self._db.execute("UPDATE sessions SET start_url = ? WHERE name = ?", (url, name))

    def set_username(self, name: str, username: str) -> None:
        with self._lock:
            self._db.execute("UPDATE sessions SET username = ? WHERE name = ?", (username, name))

    def set_sign_in_failures(self, name: str, failures: int) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET sign_in_failures = ? WHERE name = ?", (failures, name)
            )

    def add_sign_in_failure(self, name: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET sign_in_failures = sign_in_failures + 1 WHERE name = ?",
                (name,),
            )

    def set_sealed_password(self, name: str, sealed: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET sealed_password = ? WHERE name = ?", (sealed, name)
            )

    def set_send_to(self, name: str, entries: list[str]) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET send_to = ? WHERE name = ?", (json.dumps(entries), name)
            )

    def set_disabled_tools(self, name: str, tools: set[str]) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET disabled_tools = ? WHERE name = ?",
                (json.dumps(sorted(tools)), name),
            )

    def audit(
        self, session: str, actor: str, action: str, detail: str = "", outcome: str = "ok"
    ) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO audit (ts, session, actor, action, detail, outcome)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), session, actor, action, detail[:500], outcome[:200]),
            )

    def audit_log(self, session: str, limit: int = 100) -> list[AuditEntry]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, session, actor, action, detail, outcome FROM audit"
                " WHERE session = ? ORDER BY id DESC LIMIT ?",
                (session, limit),
            ).fetchall()
        return [AuditEntry(*r) for r in rows]

    def set_require_approval(self, name: str, required: bool) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET require_approval = ? WHERE name = ?", (int(required), name)
            )

    # --- approvals -----------------------------------------------------------

    _APPROVAL_COLS = (
        "id, session, tool, args, context, created_at, status, decided_by, decided_at, note, place"
    )

    @staticmethod
    def _approval(row: tuple) -> Approval:
        return Approval(
            id=row[0],
            session=row[1],
            tool=row[2],
            args=json.loads(row[3]),
            context=row[4],
            created_at=row[5],
            status=row[6],
            decided_by=row[7],
            decided_at=row[8],
            note=row[9],
            place=json.loads(row[10]),
        )

    def queue_approval(
        self, session: str, tool: str, args: dict, context: str, place: dict | None = None
    ) -> Approval:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO approvals (session, tool, args, context, created_at, place)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session,
                    tool,
                    json.dumps(args, ensure_ascii=False),
                    context,
                    time.time(),
                    json.dumps(place or {}, ensure_ascii=False),
                ),
            )
        approval = self.get_approval(cur.lastrowid or 0)
        assert approval is not None
        return approval

    def get_approval(self, approval_id: int) -> Approval | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {self._APPROVAL_COLS} FROM approvals WHERE id = ?",  # noqa: S608
                (approval_id,),
            ).fetchone()
        return self._approval(row) if row else None

    def approvals(
        self, status: str | None = None, limit: int = 100, session: str | None = None
    ) -> list[Approval]:
        clauses = [(c, v) for c, v in (("status = ?", status), ("session = ?", session)) if v]
        where = ("WHERE " + " AND ".join(c for c, _ in clauses)) if clauses else ""
        params = tuple(v for _, v in clauses)
        with self._lock:
            rows = self._db.execute(
                f"SELECT {self._APPROVAL_COLS} FROM approvals {where}"  # noqa: S608
                " ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._approval(r) for r in rows]

    def count_pending(self) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM approvals WHERE status = 'pending'"
            ).fetchone()[0]

    def decide(
        self, approval_id: int, status: str, by: str, note: str = "", *, expect: str = "pending"
    ) -> bool:
        """Move an approval from `expect` to `status`. False if someone got there first."""
        with self._lock:
            cur = self._db.execute(
                "UPDATE approvals SET status = ?, decided_by = COALESCE(?, decided_by),"
                " decided_at = ?, note = ? WHERE id = ? AND status = ?",
                (status, by or None, time.time(), note[:1000], approval_id, expect),
            )
        return cur.rowcount == 1

    def fail_interrupted(self, note: str) -> list[Approval]:
        """Mark approvals that were being sent when the service stopped as failed.

        An approval is 'approved' only while its call runs, so at startup one in
        that state was cut off midway: it may or may not have gone out.
        """
        with self._lock:
            rows = self._db.execute(
                f"UPDATE approvals SET status = 'failed', note = ?"  # noqa: S608
                f" WHERE status = 'approved' RETURNING {self._APPROVAL_COLS}",
                (note,),
            ).fetchall()
        return [self._approval(r) for r in rows]

    def delete_session_approvals(self, session: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE approvals SET status = 'rejected', note = 'Session deleted'"
                " WHERE session = ? AND status IN ('pending', 'approved')",
                (session,),
            )
