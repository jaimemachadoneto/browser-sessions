from pathlib import Path

import pytest

from browser_sessions.store import Store, StoreError


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def test_token_verifies_only_for_its_session(store: Store) -> None:
    _, token_a = store.create("school-mail", "fake", "https://a.test/")
    _, token_b = store.create("bank", "fake", "https://b.test/")
    assert store.verify_token("school-mail", token_a)
    assert not store.verify_token("school-mail", token_b)
    assert not store.verify_token("school-mail", "")
    assert not store.verify_token("missing", token_a)


def test_several_tokens_and_revocation(store: Store) -> None:
    _, first = store.create("school-mail", "fake", "https://a.test/")
    info, second = store.create_token("school-mail", "Paperclip")
    assert info.label == "Paperclip" and second.startswith(info.hint)
    assert store.verify_token("school-mail", first) and store.verify_token("school-mail", second)

    assert store.revoke_token("school-mail", info.id)
    assert not store.revoke_token("school-mail", info.id)  # already revoked
    assert store.verify_token("school-mail", second) is None
    assert store.verify_token("school-mail", first) is not None

    third_info, third = store.create_token("school-mail", "Laptop")
    assert store.revoke_other_tokens("school-mail", third_info.id) == 1
    assert store.verify_token("school-mail", first) is None
    assert store.verify_token("school-mail", third) is not None
    assert [t.label for t in store.tokens("school-mail")][0] == "Laptop"  # active first


def test_token_use_is_recorded(store: Store) -> None:
    _, token = store.create("school-mail", "fake", "https://a.test/")
    assert store.tokens("school-mail")[0].last_used_at is None
    store.verify_token("school-mail", token)
    assert store.tokens("school-mail")[0].last_used_at is not None


def test_expired_tokens_stop_working(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    import browser_sessions.store as store_mod

    _, forever = store.create("school-mail", "fake", "https://a.test/")
    info, week = store.create_token("school-mail", "Week", ttl_days=7)
    assert info.expires_at is not None and info.active
    later = store_mod.time.time() + 8 * 86400
    monkeypatch.setattr(store_mod.time, "time", lambda: later)
    assert store.verify_token("school-mail", week) is None
    assert store.verify_token("school-mail", forever) is not None  # no expiry
    assert store.get_token("school-mail", info.id).expired  # type: ignore[union-attr]


def test_tokens_of_old_databases_keep_working(tmp_path: Path) -> None:
    import sqlite3

    from browser_sessions.store import hash_token

    db = sqlite3.connect(tmp_path / "state.db")
    db.execute(
        "CREATE TABLE sessions (name TEXT PRIMARY KEY, driver TEXT, start_url TEXT,"
        " token_hash TEXT, created_at REAL, disabled_tools TEXT DEFAULT '[]')"
    )
    db.execute(
        "INSERT INTO sessions VALUES ('mail', 'fake', 'https://a', ?, 0, '[]')",
        (hash_token("bws_old-token"),),
    )
    db.commit()
    db.close()
    store = Store(tmp_path / "state.db")
    info = store.verify_token("mail", "bws_old-token")
    assert info is not None and info.label == "Original token" and info.expires_at is None


def test_outlook_sessions_become_educamos(tmp_path: Path) -> None:
    # The outlook driver became part of educamos: a stored session keeps working.
    Store(tmp_path / "state.db").close()
    store = Store(tmp_path / "state.db")
    store.create("escola", "outlook", "https://outlook.office.com/mail/")
    store.create("other", "fake", "https://a.test/")
    store.set_disabled_tools("escola", {"send_message"})
    store.close()
    store = Store(tmp_path / "state.db")
    record = store.get("escola")
    assert record is not None
    assert record.driver == "educamos"
    assert record.start_url == "https://outlook.office.com/mail/"
    # The tools the session did not have before stay off until the owner turns them on:
    # a token that only read mail must not read the school's data on its own.
    assert record.disabled_tools == {
        "send_message", "educamos_overview", "list_notices", "read_notice", "list_circulars",
        "read_circular", "list_receipts", "get_timetable", "list_incidents",
        "list_authorizations",
    }  # fmt: skip
    store.set_disabled_tools("escola", {"send_message"})
    store.close()
    # Migrated once: the owner's choice stays when the store opens again.
    store = Store(tmp_path / "state.db")
    assert store.get("escola").disabled_tools == {"send_message"}  # type: ignore[union-attr]
    assert store.get("other").driver == "fake"  # type: ignore[union-attr]


def test_username(store: Store) -> None:
    store.create("escola", "fake", "https://a.test/")
    assert store.get("escola").username == ""  # type: ignore[union-attr]
    store.set_username("escola", "pau.serra")
    assert store.get("escola").username == "pau.serra"  # type: ignore[union-attr]


def test_tokens_are_not_stored_in_clear(store: Store, tmp_path: Path) -> None:
    _, token = store.create("school-mail", "fake", "https://a.test/")
    assert token.encode() not in (tmp_path / "state.db").read_bytes()


@pytest.mark.parametrize("name", ["a", "Admin", "admin", "healthz", "-x", "x_y", "x" * 41, "a/b"])
def test_rejects_bad_names(store: Store, name: str) -> None:
    with pytest.raises(StoreError):
        store.create(name, "fake", "https://a.test/")


def test_duplicate_name(store: Store) -> None:
    store.create("school-mail", "fake", "https://a.test/")
    with pytest.raises(StoreError):
        store.create("school-mail", "fake", "https://a.test/")


def test_disabled_tools_and_delete(store: Store) -> None:
    store.create("school-mail", "fake", "https://a.test/")
    store.set_disabled_tools("school-mail", {"reply"})
    record = store.get("school-mail")
    assert record is not None and record.disabled_tools == {"reply"}
    store.delete("school-mail")
    assert store.get("school-mail") is None


def test_memory_of_a_process_tree() -> None:
    import os
    import subprocess
    import sys

    from browser_sessions import resources

    if not resources.available():
        pytest.skip("needs /proc")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        used, count = resources.measure([os.getpid()])
        assert count >= 2 and used > 1 << 20  # this test process and its child
        assert child.pid in resources.tree([os.getpid()])
    finally:
        child.kill()
        child.wait()
    assert resources.human(640 << 20) == "640 MB" and resources.human(3 << 29) == "1.5 GB"


def test_approvals_of_old_databases_get_a_place(tmp_path: Path) -> None:
    import sqlite3

    Store(tmp_path / "state.db").queue_approval("mail", "send", {"to": "a"}, "ctx")
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("ALTER TABLE approvals DROP COLUMN place")
    db.commit()
    db.close()
    store = Store(tmp_path / "state.db")
    assert store.get_approval(1).place == {}  # type: ignore[union-attr]
    queued = store.queue_approval("mail", "send", {"to": "b"}, "ctx", {"folder": "inbox"})
    assert store.get_approval(queued.id).place == {"folder": "inbox"}  # type: ignore[union-attr]


def test_only_interrupted_sends_fail_at_startup(store: Store) -> None:
    for to in ("a", "b", "c"):
        store.queue_approval("mail", "send", {"to": to}, "ctx")
    store.decide(1, "approved", "admin:me")
    store.decide(2, "approved", "admin:me")
    store.decide(2, "sent", "", "ok", expect="approved")
    failed = store.fail_interrupted("restarted")
    assert [a.id for a in failed] == [1]
    statuses = [store.get_approval(i).status for i in (1, 2, 3)]  # type: ignore[union-attr]
    assert statuses == ["failed", "sent", "pending"]
    assert store.get_approval(1).note == "restarted"  # type: ignore[union-attr]


def test_send_to_is_saved_and_old_databases_allow_nobody(tmp_path: Path) -> None:
    import sqlite3

    store = Store(tmp_path / "state.db")
    store.create("mail", "fake", "https://a")
    assert store.get("mail").send_to == ()  # type: ignore[union-attr]
    store.set_send_to("mail", ["@school.cat", "*"])
    assert store.get("mail").send_to == ("@school.cat", "*")  # type: ignore[union-attr]
    store.close()
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("ALTER TABLE sessions DROP COLUMN send_to")
    db.commit()
    db.close()
    assert Store(tmp_path / "state.db").get("mail").send_to == ()  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("text", "entries"),
    [
        ("Teacher@School.cat\n@school.cat, *", ["teacher@school.cat", "@school.cat", "*"]),
        ("a@b.cat a@b.cat", ["a@b.cat"]),
        ("  ", []),
    ],
)
def test_parse_send_to(text: str, entries: list[str]) -> None:
    from browser_sessions.sessions import parse_send_to

    assert parse_send_to(text) == entries


@pytest.mark.parametrize("bad", ["school.cat", "a@b", "<a@b.cat>", "@", "a@b.cat)"])
def test_parse_send_to_refuses(bad: str) -> None:
    from browser_sessions.sessions import parse_send_to

    with pytest.raises(ValueError, match="not an address"):
        parse_send_to(bad)


def test_sign_in_failures(tmp_path: Path) -> None:
    import sqlite3

    store = Store(tmp_path / "state.db")
    store.create("mail", "fake", "https://a")
    assert store.get("mail").sign_in_failures == 0  # type: ignore[union-attr]
    store.set_sign_in_failures("mail", 2)
    store.close()
    # A restart keeps the count: the lock must hold after a restart.
    assert Store(tmp_path / "state.db").get("mail").sign_in_failures == 2  # type: ignore[union-attr]
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("ALTER TABLE sessions DROP COLUMN sign_in_failures")
    db.commit()
    db.close()
    assert Store(tmp_path / "state.db").get("mail").sign_in_failures == 0  # type: ignore[union-attr]


def test_sealed_password(store: Store) -> None:
    store.create("escola", "fake", "https://a")
    assert store.get("escola").sealed_password == ""  # type: ignore[union-attr]
    store.set_sealed_password("escola", "sealed-value")
    assert store.get("escola").sealed_password == "sealed-value"  # type: ignore[union-attr]
    assert "sealed-value" not in repr(store.get("escola"))


def test_a_failed_try_adds_one_in_the_database(store: Store) -> None:
    store.create("escola", "fake", "https://a")
    store.set_sign_in_failures("escola", 1)
    store.add_sign_in_failure("escola")
    assert store.get("escola").sign_in_failures == 2  # type: ignore[union-attr]
