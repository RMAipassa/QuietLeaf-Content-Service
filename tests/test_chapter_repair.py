import copy
import sqlite3

import httpx
import pytest

from quietleaf_service.archive import ArchiveStore
from quietleaf_service.adapters import MAX_TEXT_BYTES, SourceError
from quietleaf_service.chapter_repair import (
    ChapterRepair, RepairError, RepairNovelPingSource, RepairPlan, file_hash, main,
)


LONG_IDS = [f"chapter-{n}-" + "original-fixture-" * 8 for n in (91, 92, 93)]
CHAPTERS = [{"id": item, "title": f"Chapter {n}", "ordinal": index, "downloadable": True}
            for index, (n, item) in enumerate([(90, "chapter-90"), *zip((91, 92, 93), LONG_IDS), (94, "chapter-94")])]


class FixtureSource:
    def __init__(self):
        self.calls = []
        self.rows = copy.deepcopy(CHAPTERS)
        self.fail = ""
        self.on_fetch = None

    def chapters(self, book):
        assert book == "book"
        return self.rows

    def text(self, book, chapter):
        assert book == "book" and chapter in LONG_IDS
        self.calls.append(chapter)
        if self.on_fetch:
            self.on_fetch(chapter)
        if chapter == self.fail:
            raise ConnectionError("Original fixture failure; not an upstream request")
        return "Wholly original fictional fixture for " + chapter


def fixture(tmp_path):
    store = ArchiveStore(tmp_path / "archive")
    store.save_book("fixture", {"id": "book", "title": "Original repair fixture"})
    store.save_book("other", {"id": "unrelated", "title": "Unrelated original fixture"})
    original = [CHAPTERS[0], {**CHAPTERS[-1], "ordinal": 1}]
    store.save_chapters("fixture", "book", original)
    for row in original:
        store.save_text("fixture", "book", row["id"], "Original saved body for " + row["id"])
    store.save_reading_position("fixture", "book", "chapter-90", 0.4, 0, "fixture-client", "fixture-event")
    store.follow("fixture", "book")
    store.unfollow("fixture", "book")
    plan = RepairPlan.parse({"source": "fixture", "bookId": "book", "chapters": CHAPTERS,
                             "missingIds": LONG_IDS, "baselineIds": [row["id"] for row in original]})
    repair = ChapterRepair(store.database, plan, store.max_bytes)
    return store, repair, FixtureSource()


def snapshot(store):
    with store._connect() as db:
        return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("books", "reading_progress", "follows", "jobs", "configuration", "covers")}


def backup(repair, tmp_path):
    target = tmp_path / "actual-host-online-backup.sqlite3"
    evidence = repair.backup(target)
    assert evidence["quickCheck"] == "ok" and evidence["storedBodies"] == 2
    assert evidence["backupSha256"] == file_hash(target)
    assert evidence["databasePath"] == str(repair.database)
    return target, evidence["backupSha256"]


def test_dry_run_backup_apply_and_retry_preserve_originals_and_protected_tables(tmp_path):
    store, repair, source = fixture(tmp_path)
    before = snapshot(store)
    initial = repair.summary()
    assert initial["storedChapters"] == 2 and initial["bodiesToFetch"] == LONG_IDS
    assert source.calls == [] and snapshot(store) == before
    target, checksum = backup(repair, tmp_path)
    result = repair.apply(source, target, checksum)
    assert result["complete"] and result["progressWrites"] == 0
    assert result["fetchedIds"] == result["insertedIds"] == LONG_IDS
    assert result["originalBodyHash"] == initial["originalBodyHash"]
    assert result["bookHash"] == initial["bookHash"]
    assert snapshot(store) == before
    assert [row["id"] for row in store.chapters("fixture", "book")] == [row["id"] for row in CHAPTERS]
    with store._connect() as db:
        bodies = [tuple(row) for row in db.execute("SELECT id,body,bytes,updated_at FROM chapters ORDER BY id")]
    again = repair.apply(source, target, checksum)
    assert again["complete"] and again["fetchedIds"] == [] and again["skippedSavedIds"] == LONG_IDS
    assert source.calls == LONG_IDS and snapshot(store) == before
    with store._connect() as db:
        assert bodies == [tuple(row) for row in db.execute("SELECT id,body,bytes,updated_at FROM chapters ORDER BY id")]
    with pytest.raises(FileExistsError):
        repair.backup(target)


@pytest.mark.parametrize("change", ["new-source-id", "missing-source-id", "title", "order", "unavailable"])
def test_source_drift_stops_before_metadata_or_body_writes(tmp_path, change):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    if change == "new-source-id":
        source.rows.append({"id": "new-unapproved", "title": "New", "downloadable": True})
    elif change == "missing-source-id":
        source.rows.pop()
    elif change == "title":
        source.rows[0]["title"] = "Source title changed"
    elif change == "order":
        source.rows.reverse()
    else:
        source.rows[0]["downloadable"] = False
    with pytest.raises(RepairError):
        repair.apply(source, target, checksum)
    assert len(store.chapters("fixture", "book")) == 2 and source.calls == []


def test_failure_keeps_new_rows_metadata_only_and_retry_fetches_only_remaining_allowlist(tmp_path):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    source.fail = LONG_IDS[1]
    with pytest.raises(ConnectionError):
        repair.apply(source, target, checksum)
    rows = store.chapters("fixture", "book")
    assert [row["archived"] for row in rows] == [True, True, False, False, True]
    assert repair.summary()["bodiesToFetch"] == LONG_IDS[1:]
    source.fail = ""
    result = repair.apply(source, target, checksum)
    assert result["insertedIds"] == LONG_IDS[1:] and result["skippedSavedIds"] == LONG_IDS[:1]
    assert source.calls.count(LONG_IDS[0]) == 1


def test_legitimate_read_during_fetch_is_never_rolled_back_or_overwritten(tmp_path):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    def read(_chapter):
        if store.reading_position("fixture", "book")["revision"] == 1:
            store.save_reading_position("fixture", "book", "chapter-94", 0.8, 1, "other-client", "new-reader-event")
    source.on_fetch = read
    assert repair.apply(source, target, checksum)["complete"]
    actual = store.reading_position("fixture", "book")
    assert actual["chapterId"] == "chapter-94" and actual["fraction"] == 0.8 and actual["revision"] == 2


@pytest.mark.parametrize("block", ["follow", "job", "unexpected-id", "changed-body", "bad-backup"])
def test_current_state_guards_refuse_unsafe_repair(tmp_path, block):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    if block == "follow":
        store.follow("fixture", "book")
    elif block == "job":
        store.enqueue("fixture", "book")
    elif block == "unexpected-id":
        store.save_chapters("fixture", "book", [{"id": "unexpected", "title": "Unexpected"}])
    elif block == "changed-body":
        store.save_text("fixture", "book", "chapter-90", "Legitimate replacement after the backup.")
    else:
        checksum = "wrong"
    with pytest.raises(RepairError):
        repair.apply(source, target, checksum)
    assert len(source.calls) == 0


def test_guard_rechecks_job_state_after_fetch_before_body_commit(tmp_path):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    source.on_fetch = lambda _chapter: store.enqueue("fixture", "book")
    with pytest.raises(RepairError, match="active job"):
        repair.apply(source, target, checksum)
    assert source.calls == LONG_IDS[:1]
    assert store.text("fixture", "book", LONG_IDS[0]) is None


def test_no_overwrite_when_body_arrives_concurrently_and_sql_cannot_write_progress(tmp_path):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    def concurrent(identifier):
        store.save_text("fixture", "book", identifier, "A body saved concurrently; never replace.")
    source.on_fetch = concurrent
    result = repair.apply(source, target, checksum)
    assert result["insertedIds"] == [] and result["skippedSavedIds"] == LONG_IDS
    assert all(store.text("fixture", "book", item) == "A body saved concurrently; never replace." for item in LONG_IDS)
    with pytest.raises(sqlite3.DatabaseError):
        with repair.connect(write=True) as db:
            db.execute("UPDATE reading_progress SET fraction=0")


@pytest.mark.parametrize("failure", ["empty", "oversized", "storage"])
def test_body_validation_failure_leaves_metadata_unsaved_and_originals_intact(tmp_path, failure):
    store, repair, source = fixture(tmp_path)
    target, checksum = backup(repair, tmp_path)
    original = repair.summary()["originalBodyHash"]
    if failure == "storage":
        repair.max_bytes = 1
    else:
        source.text = lambda *_: "" if failure == "empty" else "x" * (MAX_TEXT_BYTES + 1)
    with pytest.raises(RepairError):
        repair.apply(source, target, checksum)
    assert repair.summary()["originalBodyHash"] == original
    assert repair.summary()["bodiesToFetch"] == LONG_IDS


@pytest.mark.parametrize("invalid", ["empty", "overlap", "duplicate", "unsafe"])
def test_invalid_plan_rejected(invalid):
    payload = {"source": "fixture", "bookId": "book", "chapters": CHAPTERS,
               "missingIds": LONG_IDS[:], "baselineIds": ["chapter-90", "chapter-94"]}
    if invalid == "empty":
        payload["missingIds"] = []
    elif invalid == "overlap":
        payload["baselineIds"].append(LONG_IDS[0])
    elif invalid == "duplicate":
        payload["missingIds"].append(LONG_IDS[0])
    else:
        payload["missingIds"] = ["../unsafe"]
    with pytest.raises((RepairError, SourceError)):
        RepairPlan.parse(payload)


@pytest.mark.parametrize("marker", [
    '<title>Just a moment...</title>',
    '<div class="cf-turnstile"></div>',
    '<input type="password">',
])
def test_repair_stops_on_verification_or_login_instead_of_saving_an_article(marker):
    html = marker + "<article><p>" + "Not permitted chapter prose. " * 10 + "</p></article>"
    adapter = RepairNovelPingSource(
        access_authorized=True, client=httpx.Client(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, text=html))),
    )
    try:
        with pytest.raises(RepairError, match="verification or authentication"):
            adapter.text("book", LONG_IDS[0])
    finally:
        adapter.client.close()


def test_operator_cli_requires_maintenance_acknowledgement_before_opening_any_path(tmp_path, capsys):
    absent = str(tmp_path / "must-not-create.sqlite3")
    assert main(["backup", "--database", absent, "--plan", absent,
                 "--plan-sha256", "not-reviewed", "--env-file", absent]) == 1
    assert "Stop the actual AMP service" in capsys.readouterr().out
    assert not (tmp_path / "must-not-create.sqlite3").exists()


def test_online_backup_includes_committed_hot_wal_and_unrelated_durable_state(tmp_path):
    store, repair, _source = fixture(tmp_path)
    with store._connect() as writer:
        writer.execute("UPDATE chapters SET body='Original fixture committed in WAL' WHERE id='chapter-90'")
        writer.commit()
        assert store.database.with_name(store.database.name + "-wal").stat().st_size > 0
        target, _checksum = backup(repair, tmp_path)
        with sqlite3.connect(target) as saved:
            assert saved.execute("SELECT body FROM chapters WHERE id='chapter-90'").fetchone()[0] == "Original fixture committed in WAL"
            assert saved.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 2
            assert saved.execute("SELECT revision FROM reading_progress").fetchone()[0] == 1


def test_existing_trigger_cannot_mutate_an_unrelated_chapter_during_repair(tmp_path):
    store, repair, source = fixture(tmp_path)
    store.save_chapters("other", "unrelated", [{"id": "keep", "title": "Keep"}])
    store.save_text("other", "unrelated", "keep", "Unrelated original content.")
    with store._connect() as db:
        db.execute("""CREATE TRIGGER unexpected_write AFTER INSERT ON chapters BEGIN
                      UPDATE chapters SET body='Must never happen' WHERE source='other'; END""")
    target, checksum = backup(repair, tmp_path)
    with pytest.raises(sqlite3.DatabaseError):
        repair.apply(source, target, checksum)
    assert store.text("other", "unrelated", "keep") == "Unrelated original content."
    assert len(store.chapters("fixture", "book")) == 2
