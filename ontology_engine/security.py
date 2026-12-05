"""Markings, sign-in and the security log.

Markings are mandatory controls, as in Foundry. They are defined in
actions.yaml (for example kyc, fiu). A dataset carries markings, and a user
holds markings: a user sees a dataset's statements only if they hold every
marking on it. That holds for admins too. Datasets with no markings, such as
the public sanctions lists, are visible to every user.

Since everything in the store is a statement with a dataset, one rule hides
marked objects, values and links everywhere: object pages, search, the graph,
functions, lineage, the match queue. What an action writes inherits the
markings of the objects it touches (see actions.py), and a mapped file's
dataset takes the markings its mapping declares (see ingest/mapped.py).

Sign-in is for the web app. Passwords are stored as PBKDF2-SHA256 hashes with
a random salt. Sessions are random tokens kept as SHA-256 hashes; they end
after an idle hour or twelve hours in all. Five failed attempts in a row lock
an account for fifteen minutes. Sign-ins, failures, lockouts, password changes,
role changes and every marking granted, revoked, applied or removed go to the
security log.

The command line trusts the computer account running it (`--as` picks the
user), so protect the database file itself with the operating system's file
permissions.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from .store import Store, now

ITERATIONS = 600_000  # OWASP's 2023 figure for PBKDF2-SHA256
MIN_PASSWORD = 12
MAX_FAILURES = 5
LOCKOUT = timedelta(minutes=15)
IDLE = timedelta(hours=1)
LIFETIME = timedelta(hours=12)
TOUCH = timedelta(minutes=1)  # how often a session's last_seen is written
ADMIN = "admin"
SIGN_IN_FAILED = ("Wrong name or password. After 5 failed attempts in a row, an account is locked for 15 minutes.")


class SecurityError(ValueError):
    """A security change or sign-in that is not allowed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(text)


# --- Security log ---------------------------------------------------------------------

def log(store: Store, actor: str, event: str, target: str = "", detail: str = "") -> None:
    with store.transaction():
        store.db.execute("INSERT INTO security_log (at, actor, event, target, detail) VALUES (?, ?, ?, ?, ?)",
                         (now(), actor, event, target, detail))


def events(store: Store, limit: int = 50) -> list[dict]:
    return [dict(r) for r in store.db.execute("SELECT * FROM security_log ORDER BY id DESC LIMIT ?", (limit,))]


# --- Markings -------------------------------------------------------------------------

def user_markings(store: Store, user: str) -> set[str]:
    return {r["marking"] for r in store.db.execute("SELECT marking FROM user_markings WHERE user = ?", (user,))}


def all_user_markings(store: Store) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for r in store.db.execute("SELECT user, marking FROM user_markings"):
        found.setdefault(r["user"], set()).add(r["marking"])
    return found


def dataset_markings(store: Store) -> dict[str, set[str]]:
    """Markings of every marked dataset."""
    found: dict[str, set[str]] = {}
    for r in store.db.execute("SELECT dataset, marking FROM dataset_markings"):
        found.setdefault(r["dataset"], set()).add(r["marking"])
    return found


def visible_datasets(store: Store, user: str) -> frozenset[str]:
    held = user_markings(store, user)
    marked = dataset_markings(store)
    return frozenset(r["id"] for r in store.db.execute("SELECT id FROM datasets")
                     if marked.get(r["id"], set()) <= held)


def view(store: Store, user: str) -> Store:
    """The store as `user` may see it."""
    return store.restricted(visible_datasets(store, user), user_markings(store, user), viewer=user)


def _role(store: Store, user: str) -> str | None:
    row = store.db.execute("SELECT role FROM users WHERE name = ?", (user,)).fetchone()
    return row["role"] if row else None


def _admin(store: Store, by: str) -> None:
    if _role(store, by) != ADMIN:
        raise SecurityError(f"only an admin can do this; {by} is {_role(store, by) or 'not a user'}")


def _known(defined, marking: str) -> None:
    if marking not in defined.markings:
        raise SecurityError(f"unknown marking {marking!r}; markings are {', '.join(defined.markings) or 'none'} "
                            "(defined in actions.yaml)")


def grant(store: Store, defined, by: str, user: str, marking: str) -> None:
    """Let a user see data with this marking. Admins only."""
    _admin(store, by)
    _known(defined, marking)
    if _role(store, user) is None:
        raise SecurityError(f"no user {user!r}")
    with store.transaction():
        store.db.execute("INSERT OR IGNORE INTO user_markings (user, marking, granted_by, granted_at) "
                         "VALUES (?, ?, ?, ?)", (user, marking, by, now()))
        log(store, by, "marking granted", user, marking)


def revoke(store: Store, defined, by: str, user: str, marking: str) -> None:
    _admin(store, by)
    _known(defined, marking)
    with store.transaction():
        store.db.execute("DELETE FROM user_markings WHERE user = ? AND marking = ?", (user, marking))
        log(store, by, "marking revoked", user, marking)


def ensure_dataset_markings(store: Store, dataset: str, markings, by: str) -> list[str]:
    """Add markings to a dataset (never removes any). Returns those added.

    Call it inside the transaction that writes the dataset's statements, before
    writing them, so they are never visible unmarked.
    """
    have = dataset_markings(store).get(dataset, set())
    added = sorted(set(markings) - have)
    with store.transaction():
        for marking in added:
            store.db.execute("INSERT INTO dataset_markings (dataset, marking, set_by, set_at) VALUES (?, ?, ?, ?)",
                             (dataset, marking, by, now()))
            log(store, by, "dataset marked", dataset, marking)
    return added


def mark_dataset(store: Store, defined, by: str, dataset: str, marking: str) -> None:
    """Mark a dataset. Admins only; users without the marking stop seeing it at once."""
    _admin(store, by)
    _known(defined, marking)
    if not store.db.execute("SELECT 1 FROM datasets WHERE id = ?", (dataset,)).fetchone():
        raise SecurityError(f"no dataset {dataset!r}")
    ensure_dataset_markings(store, dataset, [marking], by)


def unmark_dataset(store: Store, defined, by: str, dataset: str, marking: str) -> None:
    """Remove a marking from a dataset: declassification. Admins who hold the marking only."""
    _admin(store, by)
    _known(defined, marking)
    if marking not in user_markings(store, by):
        raise SecurityError(f"removing the {marking} marking needs you to hold it")
    with store.transaction():
        if not store.db.execute("DELETE FROM dataset_markings WHERE dataset = ? AND marking = ?",
                                (dataset, marking)).rowcount:
            raise SecurityError(f"{dataset} is not marked {marking}")
        log(store, by, "dataset unmarked", dataset, marking)


# --- Passwords ------------------------------------------------------------------------

def hash_password(password: str, iterations: int | None = None) -> str:
    iterations = iterations or ITERATIONS
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, digest = stored.split("$")
    except ValueError:
        return False
    if scheme != "pbkdf2_sha256":
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations))
    return hmac.compare_digest(candidate.hex(), digest)


def check_password(password: str, user: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise SecurityError(f"a password needs at least {MIN_PASSWORD} characters")
    if password.strip().lower() == user.strip().lower():
        raise SecurityError("a password cannot be the user's name")


def set_password(store: Store, by: str, user: str, password: str) -> None:
    """Set a user's web sign-in password. Admins for anyone; users for themselves. Ends their sessions."""
    if by != user:
        _admin(store, by)
    if _role(store, user) is None:
        raise SecurityError(f"no user {user!r}")
    check_password(password, user)
    hashed = hash_password(password)
    with store.transaction():
        store.db.execute(
            "INSERT INTO credentials (user, password_hash, set_by, set_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user) DO UPDATE SET password_hash = excluded.password_hash, set_by = excluded.set_by, "
            "set_at = excluded.set_at, failures = 0, locked_until = NULL", (user, hashed, by, now()))
        store.db.execute("DELETE FROM sessions WHERE user = ?", (user,))
        log(store, by, "password set", user)


def clear_password(store: Store, by: str, user: str) -> None:
    """Remove a user's password, so they cannot sign in, and end their sessions. Admins only."""
    _admin(store, by)
    with store.transaction():
        store.db.execute("DELETE FROM credentials WHERE user = ?", (user,))
        ended = store.db.execute("DELETE FROM sessions WHERE user = ?", (user,)).rowcount
        log(store, by, "password cleared", user, f"{ended} session(s) ended")


def has_password(store: Store, user: str) -> bool:
    return store.db.execute("SELECT 1 FROM credentials WHERE user = ?", (user,)).fetchone() is not None


def anyone_can_sign_in(store: Store) -> bool:
    return store.db.execute("SELECT 1 FROM credentials c JOIN users u ON u.name = c.user LIMIT 1").fetchone() is not None


# --- Sessions -------------------------------------------------------------------------

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sign_in(store: Store, name: str, password: str, where: str = "") -> str:
    """Check a password and start a session. Returns the session token, or raises SecurityError."""
    name = name.strip()
    row = store.db.execute(
        "SELECT c.* FROM credentials c JOIN users u ON u.name = c.user WHERE c.user = ?", (name,)).fetchone()
    moment = _now()
    if row is None:
        hash_password(password)  # the same work as a real check, so timing does not reveal who exists
        log(store, name or "?", "sign-in failed", name, f"unknown user or no password {where}".strip())
        raise SecurityError(SIGN_IN_FAILED)
    if row["locked_until"] and _parse(row["locked_until"]) > moment:
        log(store, name, "sign-in refused", name, f"locked until {row['locked_until']} {where}".strip())
        raise SecurityError(SIGN_IN_FAILED)
    if not verify_password(password, row["password_hash"]):
        failures = row["failures"] + 1
        locked = _stamp(moment + LOCKOUT) if failures >= MAX_FAILURES else None
        with store.transaction():
            store.db.execute("UPDATE credentials SET failures = ?, locked_until = ? WHERE user = ?",
                             (0 if locked else failures, locked, name))
            log(store, name, "account locked" if locked else "sign-in failed", name,
                (f"{failures} failures in a row; locked until {locked}" if locked else "wrong password")
                + (f" {where}" if where else ""))
        raise SecurityError(SIGN_IN_FAILED)
    token = secrets.token_urlsafe(32)
    with store.transaction():
        store.db.execute("UPDATE credentials SET failures = 0, locked_until = NULL WHERE user = ?", (name,))
        store.db.execute("DELETE FROM sessions WHERE expires_at < ?", (_stamp(moment),))
        store.db.execute("INSERT INTO sessions (token_hash, user, created_at, last_seen, expires_at) "
                         "VALUES (?, ?, ?, ?, ?)",
                         (_token_hash(token), name, _stamp(moment), _stamp(moment), _stamp(moment + LIFETIME)))
        log(store, name, "signed in", name, where)
    return token


def session_user(store: Store, token: str | None) -> str | None:
    """The user a session token belongs to, or None if it is unknown, expired or idle too long."""
    if not token:
        return None
    key = _token_hash(token)
    row = store.db.execute(
        "SELECT s.* FROM sessions s JOIN users u ON u.name = s.user JOIN credentials c ON c.user = s.user "
        "WHERE s.token_hash = ?", (key,)).fetchone()
    if row is None:
        return None
    moment = _now()
    last_seen = _parse(row["last_seen"])
    if _parse(row["expires_at"]) <= moment or last_seen + IDLE <= moment:
        with store.transaction():
            store.db.execute("DELETE FROM sessions WHERE token_hash = ?", (key,))
        return None
    if moment - last_seen >= TOUCH:
        with store.transaction():
            store.db.execute("UPDATE sessions SET last_seen = ? WHERE token_hash = ?", (_stamp(moment), key))
    return row["user"]


def sign_out(store: Store, token: str | None) -> None:
    if not token:
        return
    with store.transaction():
        row = store.db.execute("SELECT user FROM sessions WHERE token_hash = ?", (_token_hash(token),)).fetchone()
        store.db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        if row:
            log(store, row["user"], "signed out", row["user"])
