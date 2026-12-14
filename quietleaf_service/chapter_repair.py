"""Operator-only, reviewed-ID repair; no API routes or application/worker startup."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from .adapters import MAX_TEXT_BYTES, require_chapter_id, require_id
from .content import clean_chapter_text
from .novelping import NovelPingSource


TARGET_BOOK = "im-a-tameris-raising-a-zerg-calamity-really-too-much"


class RepairError(ValueError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


class RepairNovelPingSource(NovelPingSource):
    def _page(self, path):
        page = super()._page(path)
        title = page.title.get_text(" ", strip=True).lower() if page.title else ""
        if (page.select_one('.cf-turnstile, .g-recaptcha, #challenge-form, input[type="password"], '
                            'iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"]')
                or any(marker in title for marker in
                       ("just a moment", "verify you are human", "access denied", "login required"))):
            raise RepairError("Source requested verification or authentication; stop before saving content")
        return page


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class RepairPlan:
    source: str
    book_id: str
    chapters: tuple[dict, ...]
    missing_ids: frozenset[str]
    baseline_ids: frozenset[str]

    @classmethod
    def parse(cls, payload: dict):
        source, book = require_id(payload["source"]), require_id(payload["bookId"])
        chapters = tuple({"id": require_chapter_id(row["id"]), "title": row["title"], "ordinal": index}
                         for index, row in enumerate(payload["chapters"]))
        ids = [row["id"] for row in chapters]
        missing = [require_chapter_id(item) for item in payload["missingIds"]]
        baseline = [require_chapter_id(item) for item in payload["baselineIds"]]
        if (not 1 <= len(ids) <= 100_000 or len(set(ids)) != len(ids)
                or not 1 <= len(missing) <= 100 or len(set(missing)) != len(missing)
                or not baseline or len(set(baseline)) != len(baseline)
                or set(missing) & set(baseline) or set(ids) != set(missing) | set(baseline)
                or any(not isinstance(row["title"], str) or not row["title"].strip()
                       or len(row["title"]) > 2000 for row in chapters)):
            raise RepairError("Invalid reviewed repair inventory")
        return cls(source, book, chapters, frozenset(missing), frozenset(baseline))

    @property
    def ids(self):
        return self.baseline_ids | self.missing_ids

    def check_source(self, chapters: list[dict]):
        fresh = [(row["id"], row["title"]) for row in chapters]
        approved = [(row["id"], row["title"]) for row in self.chapters]
        if fresh != approved:
            old, new = dict(approved), dict(fresh)
            raise RepairError("Source metadata changed; stop and review a new inventory before broadening scope", {
                "addedIds": sorted(new.keys() - old.keys()),
                "removedIds": sorted(old.keys() - new.keys()),
                "titleChangedIds": sorted(item for item in old.keys() & new.keys() if old[item] != new[item]),
                "orderChanged": [item for item, _ in fresh] != [item for item, _ in approved],
            })
        if not all(row.get("downloadable") for row in chapters):
            raise RepairError("A reviewed source chapter is no longer downloadable")


class ChapterRepair:
    def __init__(self, database: Path, plan: RepairPlan, max_bytes: int):
        self.database = database.resolve(strict=True)
        if not database.is_absolute() or not self.database.is_file() or max_bytes <= 0:
            raise RepairError("An explicit existing absolute archive database and storage cap are required")
        self.plan, self.max_bytes = plan, max_bytes
        self.key = plan.source, plan.book_id

    @contextmanager
    def connect(self, path: Path | None = None, write: bool = False):
        db = sqlite3.connect((path or self.database).as_uri() + "?mode=" + ("rw" if write else "ro"), uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            # Even an accidental new SQL statement or pre-existing trigger cannot
            # change progress/activity/follows/jobs/books or delete stored chapters.
            def authorize(action, table, column, _database, _trigger):
                if _trigger is not None and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                    return sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_INSERT:
                    return sqlite3.SQLITE_OK if table == "chapters" else sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_UPDATE:
                    allowed = {"title", "ordinal", "body", "bytes", "updated_at"}
                    return sqlite3.SQLITE_OK if table == "chapters" and column in allowed else sqlite3.SQLITE_DENY
                if action in (sqlite3.SQLITE_DELETE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DROP_TABLE):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def inventory(self, db):
        book = db.execute("SELECT * FROM books WHERE source=? AND id=?", self.key).fetchone()
        if book is None:
            raise RepairError("Reviewed book is absent from this database; verify the actual hosted archive path")
        if db.execute("SELECT 1 FROM follows WHERE source=? AND book_id=? AND enabled<>0", self.key).fetchone():
            raise RepairError("Target follow must be temporarily stopped before deployment and repair")
        if db.execute("""SELECT 1 FROM jobs WHERE source=? AND book_id=?
                         AND status IN ('queued','running','paused')""", self.key).fetchone():
            raise RepairError("Target has an active job; stop and coordinate before repair")
        rows = {row["id"]: dict(row) for row in db.execute(
            "SELECT * FROM chapters WHERE source=? AND book_id=? ORDER BY id", self.key)}
        if not self.plan.baseline_ids <= rows.keys() <= self.plan.ids:
            raise RepairError("Stored chapter inventory differs from the reviewed baseline plus allowlist")
        if any(rows[item]["body"] is None for item in self.plan.baseline_ids):
            raise RepairError("An original baseline body is missing; stop rather than repair outside the allowlist")
        return dict(book), rows

    def protected(self, book, rows):
        # Intentionally exclude title/ordinal: correcting ordered metadata is approved.
        original = [(item, hashlib.sha256(rows[item]["body"].encode("utf-8")).hexdigest(),
                     rows[item]["bytes"], rows[item]["updated_at"]) for item in sorted(self.plan.baseline_ids)]
        return {"bookHash": digest(book), "originalBodyHash": digest(original),
                "originalBodies": len(original)}

    def summary(self):
        with self.connect() as db:
            book, rows = self.inventory(db)
            return {"source": self.plan.source, "bookId": self.plan.book_id,
                    "storedChapters": len(rows), "reviewedChapters": len(self.plan.chapters),
                    "metadataToInsert": sorted(self.plan.ids - rows.keys()),
                    "bodiesToFetch": [row["id"] for row in self.plan.chapters
                                      if row["id"] in self.plan.missing_ids
                                      and (row["id"] not in rows or rows[row["id"]]["body"] is None)],
                    **self.protected(book, rows)}

    def backup(self, target: Path):
        if not target.is_absolute() or target.resolve() == self.database:
            raise RepairError("Backup must be a separate explicit absolute path in a private existing directory")
        # Never overwrite an earlier backup; backup() includes the live WAL consistently.
        handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(handle)
        try:
            with self.connect() as source, closing(sqlite3.connect(target)) as destination:
                self.inventory(source)
                deadline = time.monotonic() + 120
                def progress(_status, _remaining, _total):
                    if time.monotonic() > deadline:
                        raise RepairError("Online backup exceeded its bounded deadline")
                source.backup(destination, pages=256, progress=progress)
            with self.connect(target) as saved:
                if saved.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RepairError("Backup integrity check failed")
                book, rows = self.inventory(saved)
            return {"backupPath": str(target), "backupSha256": file_hash(target), "quickCheck": "ok",
                    "databasePath": str(self.database), "storedChapters": len(rows),
                    "storedBodies": sum(row["body"] is not None for row in rows.values()),
                    **self.protected(book, rows)}
        except BaseException:
            target.unlink(missing_ok=True)  # Only the file exclusively created by this invocation.
            raise

    def apply(self, adapter, backup: Path, backup_sha256: str):
        if backup.resolve() == self.database or file_hash(backup) != backup_sha256:
            raise RepairError("The separate consistent backup does not match its reviewed SHA-256")
        with self.connect(backup) as saved:
            if saved.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RepairError("Backup integrity check failed")
            book, rows = self.inventory(saved)
            protected = self.protected(book, rows)
        self.plan.check_source(adapter.chapters(self.plan.book_id))
        with self.connect(write=True) as db:
            book, rows = self.inventory(db)
            if self.protected(book, rows) != protected:
                raise RepairError("Original saved book/body state changed since backup; stop and review")
            # Never write the books table (including addedAt), reading_progress,
            # follows/activity, configuration, covers, jobs or refresh targets.
            for row in self.plan.chapters:
                db.execute("""INSERT INTO chapters(source,book_id,id,title,ordinal) VALUES(?,?,?,?,?)
                              ON CONFLICT(source,book_id,id) DO UPDATE SET
                              title=excluded.title,ordinal=excluded.ordinal""",
                           (*self.key, row["id"], row["title"], row["ordinal"]))
        fetched, inserted, skipped = [], [], []
        for chapter in self.plan.chapters:
            identifier = chapter["id"]
            if identifier not in self.plan.missing_ids:
                continue
            with self.connect() as db:
                _, rows = self.inventory(db)
                if rows[identifier]["body"] is not None:
                    skipped.append(identifier)
                    continue
            body = clean_chapter_text(self.plan.source, adapter.text(self.plan.book_id, identifier))
            fetched.append(identifier)
            size = len(body.encode("utf-8"))
            if not body.strip() or size > MAX_TEXT_BYTES:
                raise RepairError("Empty or oversized repair body; already saved bodies remain intact")
            with self.connect(write=True) as db:
                _, rows = self.inventory(db)
                if rows[identifier]["body"] is not None:
                    skipped.append(identifier)
                    continue
                used = db.execute("SELECT COALESCE(SUM(bytes),0) FROM chapters").fetchone()[0]
                used += db.execute("SELECT COALESCE(SUM(bytes),0) FROM covers").fetchone()[0]
                if used + size > self.max_bytes:
                    raise RepairError("Archive storage cap reached; already saved bodies remain intact")
                changed = db.execute("""UPDATE chapters SET body=?,bytes=?,updated_at=?
                                        WHERE source=? AND book_id=? AND id=? AND body IS NULL""",
                                     (body, size, int(time.time()), *self.key, identifier)).rowcount
                (inserted if changed else skipped).append(identifier)
        summary = self.summary()
        if {key: summary[key] for key in protected} != protected:
            raise RepairError("Original book/body preservation verification failed; do not restore stale progress")
        return {**summary, "complete": not summary["bodiesToFetch"],
                "fetchedIds": fetched, "insertedIds": inserted, "skippedSavedIds": skipped,
                "progressWrites": 0}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("backup", "dry-run", "apply"))
    parser.add_argument("--database", type=Path, required=True, help="Actual verified hosted database, never a development copy")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-sha256", required=True, help="Coordinator-reviewed plan file hash")
    parser.add_argument("--env-file", type=Path, required=True, help="Actual host's private settings, never printed")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--backup-sha256")
    parser.add_argument("--service-stopped", action="store_true", help="Operator has stopped the actual service in AMP")
    args = parser.parse_args(argv)
    repair = None
    try:
        if not args.service_stopped:
            raise RepairError("Stop the actual AMP service before using this operator procedure")
        if not args.plan.is_absolute() or args.plan.stat().st_size > 2 * 1024 * 1024 or file_hash(args.plan) != args.plan_sha256:
            raise RepairError("Plan must match the reviewed absolute file and SHA-256")
        plan = RepairPlan.parse(json.loads(args.plan.read_text(encoding="utf-8")))
        if plan.source != "novelping" or plan.book_id != TARGET_BOOK or len(plan.missing_ids) != 62 or len(plan.baseline_ids) != 1090:
            raise RepairError("This operator procedure is restricted to the approved NovelPing book and 62-ID repair")
        if not args.env_file.is_absolute() or not args.env_file.is_file():
            raise RepairError("An explicit actual host settings file is required")
        from dotenv import dotenv_values
        settings = {**dotenv_values(args.env_file, encoding="utf-8-sig"), **os.environ}
        repair = ChapterRepair(args.database, plan, int(settings.get("QUIETLEAF_ARCHIVE_MAX_BYTES") or 2 * 1024 ** 3))
        if args.phase == "backup":
            if args.backup is None:
                raise RepairError("An exclusive new backup path is required")
            result = repair.backup(args.backup)
        else:
            enabled = str(settings.get("QUIETLEAF_ENABLE_NOVELPING", "")).lower() in {"1", "true", "yes"}
            authorized = str(settings.get("QUIETLEAF_NOVELPING_ACCESS_AUTHORIZED", "")).lower() in {"1", "true", "yes"}
            if not enabled or not authorized:
                raise RepairError("Existing permitted NovelPing configuration is required")
            adapter = RepairNovelPingSource(
                base_url=settings.get("QUIETLEAF_NOVELPING_BASE_URL") or "https://novelping.com",
                search_path=settings.get("QUIETLEAF_NOVELPING_SEARCH_PATH") or "/search?keyword={query}",
                access_authorized=authorized,
            )
            adapter.min_interval = max(adapter.min_interval, float(settings.get("QUIETLEAF_NOVELPING_DELAY_SECONDS") or 2.5))
            try:
                if args.phase == "dry-run":
                    plan.check_source(adapter.chapters(plan.book_id))
                    result = repair.summary()
                else:
                    if args.backup is None or not args.backup_sha256:
                        raise RepairError("Apply requires the reviewed consistent backup path and SHA-256")
                    result = repair.apply(adapter, args.backup, args.backup_sha256)
            finally:
                adapter.client.close()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        # Upstream exceptions can include private paths/settings: do not dump them.
        message = str(exc) if isinstance(exc, RepairError) else "Repair stopped (" + type(exc).__name__ + "); inspect privately before resuming"
        remaining = {}
        if repair is not None:
            try:
                remaining = repair.summary()
            except Exception:
                pass
        print(json.dumps({**remaining, "error": message, "complete": False,
                          "reviewDetails": exc.details if isinstance(exc, RepairError) else {}}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
