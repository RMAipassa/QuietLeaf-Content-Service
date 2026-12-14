from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.metadata
import json
import os
import secrets
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from dotenv import load_dotenv

from . import __version__
from .adapters import MAX_CHAPTER_ID_LENGTH, CatalogSource, HtmlSource, Source, SourceError, require_chapter_id, require_id
from .archive import (
    MAX_ARCHIVE_CONCURRENCY,
    MAX_CHECK_INTERVAL_SECONDS,
    MIN_CHECK_INTERVAL_SECONDS,
    ArchiveStore,
    ArchiveWorker,
)
from .home import HomeFeedWorker
from .novelping import NovelPingSource
from .wtrlab import WtrLabSource
from .private_library import MAX_UPLOAD_BYTES, PrivateLibrarySource
from .metadata import publication_status
from .library_sort import BookSort, book_sort_key
from .login_limits import LoginLimits
from .document_limits import document_preflight


class BookSelection(BaseModel):
    source: str
    bookId: str


class ArchiveBatch(BaseModel):
    items: list[BookSelection] = Field(min_length=1, max_length=50)


class ChapterRange(BaseModel):
    model_config = {"extra": "forbid"}
    startChapter: int | None = Field(default=None, ge=1, le=100_000, strict=True)
    endChapter: int | None = Field(default=None, ge=1, le=100_000, strict=True)


class ArchiveRefreshBatch(ChapterRange):
    items: list[BookSelection] = Field(min_length=1, max_length=50)


class ReadingProgressUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    chapterId: str = Field(min_length=1, max_length=MAX_CHAPTER_ID_LENGTH)
    fraction: float = Field(ge=0, le=1, allow_inf_nan=False, strict=True)
    baseRevision: int = Field(ge=0, lt=2 ** 63 - 1, strict=True)
    clientId: str = Field(min_length=8, max_length=100)
    eventId: str = Field(min_length=8, max_length=100)


class OperationalConfiguration(BaseModel):
    archiveConcurrency: int = Field(ge=1, le=MAX_ARCHIVE_CONCURRENCY)
    followIntervalSeconds: int = Field(
        ge=MIN_CHECK_INTERVAL_SECONDS, le=MAX_CHECK_INTERVAL_SECONDS
    )
    activeIntervalSeconds: int = Field(
        ge=MIN_CHECK_INTERVAL_SECONDS, le=MAX_CHECK_INTERVAL_SECONDS
    )


ADMIN_COOKIE = "quietleaf_admin"
ADMIN_SESSION_SECONDS = 30 * 24 * 60 * 60
ADMIN_LOGIN_BODY_BYTES = 16 * 1024
ADMIN_LOGIN_BODY_SECONDS = 10


def make_app(sources: list[Source], token: str = "", archive_dir: Path | None = None,
             archive_max_bytes: int = 2 * 1024 * 1024 * 1024,
             follow_interval: int = 3600, active_interval: int = 1800,
              admin_password: str = "", archive_concurrency: int = 3,
               private_max_bytes: int = 10 * 1024 ** 3, private_max_upload_bytes: int = MAX_UPLOAD_BYTES,
               allow_anonymous_sample: bool = False) -> FastAPI:
    if not (token or admin_password):
        if not allow_anonymous_sample:
            raise ValueError("Configure API/admin authentication; anonymous sample mode must be explicitly enabled")
        if archive_dir is not None or any(isinstance(source, PrivateLibrarySource) for source in sources):
            raise ValueError("Anonymous sample mode cannot open persistent archive/private storage")
    if admin_password and not 12 <= len(admin_password) <= 1024:
        raise ValueError("Admin password must contain between 12 and 1024 characters")
    archive = ArchiveStore(
        archive_dir, archive_max_bytes, follow_interval, active_interval,
        archive_concurrency=archive_concurrency,
    ) if archive_dir else None
    private_library = PrivateLibrarySource(archive_dir / "private-library", private_max_bytes, private_max_upload_bytes,
                                          progress_database=archive.database) if archive and (token or admin_password) else None
    sources = [*sources, private_library] if private_library else list(sources)
    by_id = {source.id: source for source in sources}
    if len(by_id) != len(sources):
        raise ValueError("Duplicate source identifier")
    worker = ArchiveWorker(archive, sources, archive.archive_concurrency) if archive else None
    home_feed_worker = HomeFeedWorker(sources)

    @asynccontextmanager
    async def lifespan(_):
        try:
            home_feed_worker.start()
            if worker:
                worker.start()
            yield
        finally:
            try:
                home_feed_worker.stop()
            finally:
                if worker:
                    worker.stop()
                for source in sources:
                    close = getattr(source, "close", None)
                    if callable(close):
                        await asyncio.to_thread(close)

    app = FastAPI(title="QuietLeaf Content API", version=__version__, docs_url=None,
                  redoc_url=None, lifespan=lifespan)
    app.state.archive_worker = worker
    app.state.archive_store = archive
    app.state.home_feed_worker = home_feed_worker
    app.state.private_library = private_library
    upload_gate = asyncio.Semaphore(2)
    web_root = Path(__file__).with_name("web")
    app.mount("/admin/assets", StaticFiles(directory=web_root), name="admin-assets")
    effective_admin_password = admin_password or token
    session_key = hashlib.scrypt(
        effective_admin_password.encode("utf-8"),
        salt=b"quietleaf-admin-session-v1",
        n=2 ** 14,
        r=8,
        p=1,
        dklen=32,
    ) if effective_admin_password else b""
    login_limits = LoginLimits()
    app.state.login_limits = login_limits
    public_paths = {
        "/", "/admin", "/admin/", "/healthz",
        "/admin/assets/admin.css", "/admin/assets/admin.js",
        "/reader", "/reader/", "/admin/assets/reader.css", "/admin/assets/reader.js",
        "/admin/assets/progress.js",
        "/admin/assets/library.js",
        "/favicon.svg", "/favicon.ico",
    }
    protected_response_paths = public_paths | {"/admin/login", "/admin/logout"}

    def issue_admin_session() -> str:
        payload = f"{int(time.time()) + ADMIN_SESSION_SECONDS}.{secrets.token_urlsafe(24)}"
        signature = hmac.new(session_key, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{signature}"

    def valid_admin_session(value: str) -> bool:
        if not value or not session_key:
            return False
        try:
            payload, supplied_signature = value.rsplit(".", 1)
            expires_text, _ = payload.split(".", 1)
            expires = int(expires_text)
            payload_bytes = payload.encode("ascii")
            supplied_signature_bytes = bytes.fromhex(supplied_signature)
        except (TypeError, UnicodeEncodeError, ValueError):
            return False
        expected_signature = hmac.new(session_key, payload_bytes, hashlib.sha256).digest()
        return (secrets.compare_digest(supplied_signature_bytes, expected_signature) and
                expires >= int(time.time()))

    def use_secure_cookie(request: Request) -> bool:
        forwarded_scheme = request.headers.get("x-forwarded-proto", "").partition(",")[0].strip()
        if request.url.scheme == "https" or forwarded_scheme == "https":
            return True
        hostname = request.url.hostname or ""
        try:
            local = ip_address(hostname).is_loopback
        except ValueError:
            local = hostname.casefold() == "localhost"
        return not local

    @app.middleware("http")
    async def bearer_auth(request, call_next):
        public = ((request.method in {"GET", "HEAD"} and request.url.path in public_paths) or
                  (request.method == "POST" and request.url.path == "/admin/login"))
        if (token or admin_password) and not public:
            scheme, separator, supplied = request.headers.get("authorization", "").partition(" ")
            valid_bearer = bool(token and separator and scheme.lower() == "bearer" and supplied and
                                secrets.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")))
            valid_session = valid_admin_session(request.cookies.get(ADMIN_COOKIE, ""))
            if not valid_bearer and not valid_session:
                return JSONResponse({"detail": "Authentication required"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer", "Cache-Control": "private, no-store",
                                             "X-Content-Type-Options": "nosniff"})
            if (valid_session and not valid_bearer and request.method not in {"GET", "HEAD"} and
                    request.headers.get("x-quietleaf-admin") != "1"):
                return JSONResponse({"detail": "Admin request confirmation required"}, status_code=403,
                                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
        response = await call_next(request)
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path in protected_response_paths:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "connect-src 'self'; img-src 'self' blob:; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'none'"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        return response

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def root():
        return RedirectResponse("/admin", status_code=307)

    @app.api_route("/admin", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/admin/", methods=["GET", "HEAD"], include_in_schema=False)
    def admin():
        return FileResponse(web_root / "index.html", media_type="text/html")

    @app.api_route("/reader", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/reader/", methods=["GET", "HEAD"], include_in_schema=False)
    def web_reader():
        return FileResponse(web_root / "reader.html", media_type="text/html")

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    def health_probe():
        return {"status": "ok"}

    @app.api_route("/favicon.svg", methods=["GET", "HEAD"], include_in_schema=False)
    def favicon_svg():
        return FileResponse(web_root / "favicon.svg", media_type="image/svg+xml")

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
    def favicon_ico():
        return FileResponse(web_root / "favicon.ico", media_type="image/vnd.microsoft.icon")

    @app.post("/admin/login", include_in_schema=False)
    async def admin_login(request: Request, response: Response):
        if not effective_admin_password:
            raise HTTPException(status_code=503, detail="Admin password is not configured")
        address = request.client.host if request.client else "unknown"
        retry_after = login_limits.reserve(address)
        if retry_after:
            raise HTTPException(status_code=429, detail="Too many login attempts",
                                headers={"Retry-After": str(retry_after)})
        success = False
        try:
            try:
                declared_size = int(request.headers.get("content-length", "0"))
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid request size")
            if declared_size < 0 or declared_size > ADMIN_LOGIN_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Login request is too large")
            body = bytearray()
            try:
                async with asyncio.timeout(ADMIN_LOGIN_BODY_SECONDS):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > ADMIN_LOGIN_BODY_BYTES:
                            raise HTTPException(status_code=413, detail="Login request is too large")
                        body.extend(chunk)
            except TimeoutError:
                raise HTTPException(status_code=408, detail="Login request timed out")
            try:
                login_data = json.loads(body)
                password = login_data.get("password") if isinstance(login_data, dict) else None
                if not isinstance(password, str) or not 1 <= len(password) <= 1024:
                    raise ValueError
                password_bytes = password.encode("utf-8")
            except (ValueError, UnicodeError, RecursionError):
                raise HTTPException(status_code=422, detail="Password is required")
            if not secrets.compare_digest(password_bytes, effective_admin_password.encode("utf-8")):
                raise HTTPException(status_code=401, detail="Invalid admin password")
            success = True
            response.set_cookie(
                ADMIN_COOKIE, issue_admin_session(), max_age=ADMIN_SESSION_SECONDS, path="/",
                secure=use_secure_cookie(request), httponly=True, samesite="strict",
            )
            return {"authenticated": True, "expiresInSeconds": ADMIN_SESSION_SECONDS}
        finally:
            login_limits.release(address, success=success)

    @app.post("/admin/logout", include_in_schema=False)
    def admin_logout(request: Request, response: Response):
        response.delete_cookie(
            ADMIN_COOKIE,
            path="/",
            secure=use_secure_cookie(request),
            httponly=True,
            samesite="strict",
        )
        return {"authenticated": False}

    def source_for(source_id: str) -> Source:
        try:
            return by_id[require_id(source_id)]
        except (KeyError, SourceError):
            raise HTTPException(status_code=404, detail="Unknown source")

    def writable_archive() -> ArchiveStore:
        if archive is None:
            raise HTTPException(status_code=501, detail="Archive is not configured")
        if not (token or admin_password):
            raise HTTPException(status_code=403, detail="Set an API token or admin password before enabling archive management")
        return archive

    def private_store() -> PrivateLibrarySource:
        if private_library is None:
            raise HTTPException(status_code=503, detail="Private library requires archive storage and an API token or admin password")
        return private_library

    @app.get("/v1/reader/books")
    def reader_books(q: str = Query(default="", max_length=100), sort: BookSort = "added_desc",
                     offset: int = Query(default=0, ge=0, le=100000), limit: int = Query(default=100, ge=1, le=200)):
        storage = writable_archive()
        books = [{**item, "mediaType": "text"} for item in storage.list_books(q, limit=offset + limit, sort=sort)]
        private = private_library.listing(q, limit=offset + limit, sort=sort) if private_library else {"items": [], "total": 0}
        books.extend(private["items"])
        books.sort(key=lambda item: book_sort_key(item, sort))
        return {"items": books[offset:offset + limit], "total": storage.book_count(q) + private["total"]}

    @app.get("/v1/reader/books/{source_id}/{book_id}")
    def reader_book(source_id: str, book_id: str):
        storage = writable_archive()
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        if source_id == "private":
            item = apply(private_store().details, book_id)
            rows = [{**row, "archived": True} for row in apply(private_store().chapters, book_id)]
        else:
            item = storage.stats(source_id, book_id)
            if item is None:
                raise HTTPException(status_code=404, detail="Book is not saved on this service")
            item["mediaType"] = "text"
            rows = storage.chapters(source_id, book_id)
        return {"book": item, "chapters": rows, "progress": storage.reading_position(source_id, book_id)}

    @app.get("/v1/reader/books/{source_id}/{book_id}/chapters/{chapter_id}")
    def reader_chapter(source_id: str, book_id: str, chapter_id: str, plain: bool = False, raw: bool = False):
        storage = writable_archive()
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        chapter_id = apply(require_chapter_id, chapter_id)
        if source_id == "private":
            item = apply(private_store().details, book_id)
            rows = apply(private_store().chapters, book_id)
            row = next((row for row in rows if row["id"] == chapter_id), None)
            if row is None:
                raise HTTPException(status_code=404, detail="Private chapter not found")
            if item["mediaType"] != "text":
                if plain:
                    raise HTTPException(status_code=422, detail="This item is read as pages")
                return {**row, "mediaType": item["mediaType"], "pageCount": item["pageCount"],
                        "origin": "private-library", "savedAt": item["uploadedAt"], "storedBytes": item["originalBytes"]}
            text = apply(private_store().text, book_id, chapter_id)
            result = {**row, "text": text, "characters": len(text), "storedBytes": len(text.encode("utf-8")),
                      "savedAt": item["uploadedAt"], "origin": "private-library", "mediaType": "text"}
        else:
            result = storage.inspected_chapter(source_id, book_id, chapter_id, raw=raw)
            if result is None:
                raise HTTPException(status_code=404, detail="Chapter is not archived yet; this reader only opens saved copies")
        if plain:
            return PlainTextResponse(result["text"], media_type="text/plain; charset=utf-8")
        return result

    @app.get("/v1/reading-progress")
    def reading_progress_list(offset: int = Query(default=0, ge=0), limit: int = Query(default=200, ge=1, le=500)):
        return writable_archive().reading_positions(offset, limit)

    @app.get("/v1/reading-progress/{source_id}/{book_id}")
    def reading_progress(source_id: str, book_id: str):
        value = writable_archive().reading_position(apply(require_id, source_id), apply(require_id, book_id))
        return {"progress": value}

    @app.put("/v1/reading-progress/{source_id}/{book_id}")
    def update_reading_progress(source_id: str, book_id: str, update: ReadingProgressUpdate):
        storage = writable_archive()
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        chapter_id = apply(require_chapter_id, update.chapterId)
        if source_id == "private":
            rows = apply(private_store().chapters, book_id)
        else:
            rows = storage.chapters(source_id, book_id)
            if not rows and source_id not in by_id and storage.book(source_id, book_id) is None:
                raise HTTPException(status_code=404, detail="Unknown reading-progress source")
        if rows and not any(row["id"] == chapter_id for row in rows):
            raise HTTPException(status_code=422, detail="Reading-progress chapter is not in this book's index")
        accepted, value = apply(storage.save_reading_position, source_id, book_id, chapter_id, update.fraction,
                                update.baseRevision, update.clientId, update.eventId)
        if not accepted:
            return JSONResponse({"detail": "Reading progress changed on another device", "progress": value}, status_code=409)
        if source_id != "private":
            storage.record_activity(source_id, book_id)
        return {"progress": value}

    @app.get("/v1/private/books")
    def private_books(q: str = Query(default="", max_length=100), offset: int = Query(default=0, ge=0),
                      limit: int = Query(default=100, ge=1, le=100), sort: BookSort = "added_desc"):
        return private_store().listing(q, offset, limit, sort)

    @app.post("/v1/private/books", status_code=201)
    async def upload_private_book(request: Request, filename: str = Query(max_length=250),
                                  title: str = Query(default="", max_length=250), author: str = Query(default="", max_length=250)):
        store = private_store()
        if Path(filename).suffix.lower() not in {".txt", ".epub", ".cbz", ".pdf"}:
            raise HTTPException(status_code=422, detail="Choose a TXT, EPUB, CBZ, or PDF file")
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid upload size")
        if declared < 0 or declared > store.max_upload_bytes:
            raise HTTPException(status_code=413, detail="The file exceeds the private upload size limit")
        async with upload_gate:
            with tempfile.TemporaryDirectory(prefix=".upload-", dir=store.root) as directory:
                path = Path(directory) / "upload"
                received = 0
                with path.open("wb") as output:
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > store.max_upload_bytes:
                            raise HTTPException(status_code=413, detail="The file exceeds the private upload size limit")
                        await asyncio.to_thread(output.write, chunk)
                if not received:
                    raise HTTPException(status_code=422, detail="The upload is empty")
                return await asyncio.to_thread(apply, store.import_file, path, filename, title, author)

    @app.get("/v1/private/books/{book_id}/file")
    def private_original(book_id: str):
        path, filename = apply(private_store().original, book_id)
        return FileResponse(path, media_type="application/octet-stream", filename=filename)

    @app.get("/v1/private/books/{book_id}/pages/{number}")
    def private_page(book_id: str, number: int):
        return Response(apply(private_store().page, book_id, number), media_type="image/jpeg")

    @app.get("/v1/private/books/{book_id}/download")
    def private_offline_document(book_id: str):
        path, filename = apply(private_store().offline_document, book_id)
        return FileResponse(path, media_type="application/octet-stream", filename=filename)

    @app.delete("/v1/private/books/{book_id}")
    def delete_private_book(book_id: str):
        return {"deleted": apply(private_store().delete, book_id)}

    def apply(method, *args):
        try:
            return method(*args)
        except SourceError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except Exception:
            raise HTTPException(status_code=502, detail="Source temporarily unavailable")

    def combined(selected, operation, *params):
        books = []
        errors = []
        for src in selected:
            try:
                for entry in getattr(src, operation)(*params):
                    item = {"source": src.id, **entry}
                    item["publicationStatus"] = publication_status(item.get("publicationStatus"))
                    if archive and archive.has_cover(src.id, entry["id"]):
                        item["coverArchived"] = True
                    books.append(item)
            except Exception:
                errors.append({"source": src.id, "message": "Source temporarily unavailable"})
        if archive:
            query = params[0] if operation == "search" and params else ""
            found = {(item["source"], item["id"]): item for item in books}
            for item in archive.list_books(query):
                key = item["source"], item["id"]
                if key in found:
                    if found[key].get("publicationStatus", "unknown") == "unknown":
                        found[key]["publicationStatus"] = item.get("publicationStatus", "unknown")
                else:
                    if operation != "search" or not params[1] or params[1].casefold() in item["genre"].casefold():
                        books.append(item)
                        found[key] = item
        return {"items": books, "errors": errors}

    @app.get("/v1/health")
    def health():
        return {"service": "quietleaf-content-api", "version": 1, "readingProgressSync": archive is not None and bool(token or admin_password),
                "releaseVersion": __version__,
                "archiveEnabled": archive is not None,
                "archiveJobCount": archive.job_count() if archive else 0,
                "archivedBookCount": archive.book_count() if archive else 0,
                "privateLibraryEnabled": private_library is not None,
                "sourceCapabilities": {source.id: {
                    "genreSearch": bool(getattr(source, "supports_genre_search", True)),
                    **({"chapterTextMode": source.chapter_text_mode} if hasattr(source, "chapter_text_mode") else {}),
                } for source in sources},
                "privateMaxUploadBytes": private_library.max_upload_bytes if private_library else 0,
                "archiveWorkerRunning": bool(worker and worker.is_running()),
                "archiveConcurrency": worker.concurrency if worker else 0,
                "activeArchiveJobs": worker.active_count() if worker else 0,
                "followIntervalSeconds": archive.poll_seconds if archive else None,
                "activeIntervalSeconds": archive.active_poll_seconds if archive else None,
                "sources": [{"id": s.id, "name": s.name} for s in sources]}

    @app.get("/v1/diagnostics")
    def diagnostics():
        if not (token or admin_password):
            raise HTTPException(status_code=403, detail="Configure API/admin authentication before inspecting diagnostics")
        packages = {}
        for package in ("Pillow", "cryptography", "pypdfium2", "fastapi", "starlette", "uvicorn", "camoufox", "playwright"):
            try:
                packages[package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                packages[package] = None
        try:
            from pypdfium2 import PDFIUM_INFO
            packages["PDFium"] = str(PDFIUM_INFO)
        except ImportError:
            packages["PDFium"] = None
        source_status = []
        private_values = {value for value in (token, admin_password) if value}
        for source in sources:
            item = {"id": source.id, "name": source.name}
            if hasattr(source, "chapter_text_mode"):
                item["chapterTextMode"] = source.chapter_text_mode
                item["accountSessionConfigured"] = bool(getattr(source, "_session_cookie", ""))
                cookie = getattr(source, "_session_cookie", "")
                if cookie:
                    private_values.add(cookie)
                    private_values.update(part.strip().partition("=")[2] for part in cookie.split(";")
                                          if len(part.strip().partition("=")[2]) >= 8)
                item["browserState"] = getattr(source, "browser_state", "disabled")
                from .wtrlab_browser import browser_preflight
                item["browserSetup"] = browser_preflight(os.getenv("QUIETLEAF_WTRLAB_BROWSER_PATH", ""))
                inspect_browser = getattr(source, "browser_diagnostics", None)
                if callable(inspect_browser):
                    item["browser"] = inspect_browser()
            source_status.append(item)
        jobs = [{key: job[key] for key in ("id", "source", "book_id", "status", "downloaded", "total", "error", "updated_at", "range_start", "range_end")}
                for job in (archive.jobs()[:20] if archive else [])]
        active_jobs = [{key: job[key] for key in ("id", "source", "book_id", "status", "downloaded", "total", "error", "updated_at", "range_start", "range_end")}
                       for job in (archive.active_jobs() if archive else [])]
        for job in jobs + active_jobs:
            for private in sorted(private_values, key=len, reverse=True):
                job["error"] = job["error"].replace(private, "[redacted]")
        return JSONResponse({"releaseVersion": __version__, "pythonVersion": sys.version.split()[0],
                             "platform": sys.platform, "sources": source_status,
                             "browserPackages": {name: packages[name] for name in ("camoufox", "playwright")},
                             "dependencyVersions": packages,
                             "documentProcessing": document_preflight(),
                             "archiveWorkerRunning": bool(worker and worker.is_running()),
                             "activeArchiveJobs": worker.active_count() if worker else 0,
                             "activeJobs": active_jobs, "recentJobs": jobs}, headers={"Cache-Control": "private, no-store"})

    @app.get("/v1/search")
    def search(q: str = Query(default="", max_length=100),
               genre: str = Query(default="", max_length=60), source: str = ""):
        if source:
            apply(require_id, source)
            if source not in by_id and not archive:
                raise HTTPException(status_code=404, detail="Unknown source")
            selected = [by_id[source]] if source in by_id else []
        else:
            selected = sources
        result = combined(selected, "search", q, genre)
        if source:
            result["items"] = [item for item in result["items"] if item["source"] == source]
        return result

    @app.get("/v1/home")
    def home(source: str = ""):
        if source:
            apply(require_id, source)
            if source not in by_id:
                raise HTTPException(status_code=404, detail="Unknown source")
        categories = ("popular", "completed", "fresh", "new", "hot")
        result = {category: [] for category in categories}
        seen = {category: set() for category in categories}
        errors = []
        archived_metadata = {(item["source"], item["id"]): item for item in archive.list_books()} if archive else {}
        for src in ([by_id[source]] if source else sources):
            capability = getattr(src, "home_feed", None)
            if not callable(capability):
                continue
            try:
                feed = capability()
                if not isinstance(feed, dict):
                    raise TypeError("Invalid home feed")
                additions = {category: [] for category in categories}
                pending = {category: set() for category in categories}
                for category in categories:
                    entries = feed.get(category, [])
                    if not isinstance(entries, list):
                        raise TypeError("Invalid home feed section")
                    for entry in entries:
                        if len(result[category]) + len(additions[category]) >= 20:
                            break
                        if not isinstance(entry, dict):
                            raise TypeError("Invalid home feed item")
                        key = (src.id, entry["id"])
                        if key in seen[category] or key in pending[category]:
                            continue
                        item = {**entry, "source": src.id}
                        item["publicationStatus"] = publication_status(item.get("publicationStatus"))
                        if item["publicationStatus"] == "unknown":
                            item["publicationStatus"] = archived_metadata.get(key, {}).get("publicationStatus", "unknown")
                        if archive and archive.has_cover(src.id, entry["id"]):
                            item["coverArchived"] = True
                        additions[category].append((key, item))
                        pending[category].add(key)
            except Exception:
                if len(errors) < 20:
                    errors.append({"source": src.id, "message": "Source temporarily unavailable"})
                continue
            for category in categories:
                for key, item in additions[category]:
                    seen[category].add(key)
                    result[category].append(item)
        result["errors"] = errors
        return result

    @app.delete("/v1/home/cache")
    async def clear_home_cache():
        target = home_feed_worker.request_refresh()
        await asyncio.to_thread(home_feed_worker.wait_for, target)
        return {"clearedSources": home_feed_worker.source_count}

    @app.get("/v1/recent")
    def recent(source: str = ""):
        if source:
            apply(require_id, source)
            if source not in by_id:
                raise HTTPException(status_code=404, detail="Unknown source")
        result = combined([by_id[source]] if source else sources, "recent")
        if source:
            result["items"] = [item for item in result["items"] if item["source"] == source]
        return result

    @app.get("/v1/books/{source_id}/{book_id}")
    def book(source_id: str, book_id: str, refresh: bool = False):
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        src = by_id.get(source_id)
        cached = archive.book(source_id, book_id) if archive else None
        if cached and not refresh:
            return cached
        if src:
            try:
                result = {"source": source_id, **src.details(book_id)}
                result["publicationStatus"] = publication_status(result.get("publicationStatus"))
                if cached:
                    archive.save_book(source_id, result)
                if archive and archive.has_cover(source_id, book_id):
                    result["coverArchived"] = True
                return result
            except SourceError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            except Exception:
                raise HTTPException(status_code=502, detail="Source metadata refresh failed; saved details were retained" if cached else "Source offline and book not archived")
        if cached:
            raise HTTPException(status_code=422, detail="Source is not configured; saved book details were retained")
        raise HTTPException(status_code=404, detail="Book not found")

    @app.get("/v1/books/{source_id}/{book_id}/cover")
    def archived_cover(source_id: str, book_id: str):
        if source_id == "private" and private_library:
            return Response(apply(private_library.cover, book_id), media_type="image/jpeg")
        if archive is None:
            raise HTTPException(status_code=404, detail="Cover unavailable")
        cover = archive.cover(apply(require_id, source_id), apply(require_id, book_id))
        if cover is None:
            raise HTTPException(status_code=404, detail="Cover not archived")
        return Response(content=cover[1], media_type=cover[0],
                        headers={"Cache-Control": "private, max-age=86400",
                                 "X-Content-Type-Options": "nosniff"})

    @app.get("/v1/books/{source_id}/{book_id}/chapters")
    def chapters(source_id: str, book_id: str):
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        src = by_id.get(source_id)
        cached_book = archive.book(source_id, book_id) if archive else None
        cached = archive.chapters(source_id, book_id) if archive else []
        if cached_book:
            return {"items": cached}
        if src:
            try:
                fresh = src.chapters(book_id)
                existing = {row["id"]: row for row in cached}
                for row in fresh:
                    if row["id"] in existing and existing[row["id"]]["archived"]:
                        row["archived"] = True
                if archive and archive.book(source_id, book_id):
                    archive.save_chapters(source_id, book_id, fresh)
                seen = {row["id"] for row in fresh}
                merged = fresh + [row for row in cached if row["id"] not in seen]
                merged.sort(key=lambda row: (row["ordinal"], row["id"]))
                return {"items": merged}
            except Exception:
                raise HTTPException(status_code=502, detail="Source offline and chapter list not archived")
        raise HTTPException(status_code=404, detail="Chapter list not found")

    @app.get("/v1/books/{source_id}/{book_id}/chapters/{chapter_id}/text", response_class=PlainTextResponse)
    def chapter_text(source_id: str, book_id: str, chapter_id: str):
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        chapter_id = apply(require_chapter_id, chapter_id)
        stored = archive.text(source_id, book_id, chapter_id) if archive else None
        if stored is not None:
            return PlainTextResponse(stored, media_type="text/plain; charset=utf-8")
        src = by_id.get(source_id)
        if not src:
            raise HTTPException(status_code=404, detail="Chapter not archived and source unavailable")
        return PlainTextResponse(apply(src.text, book_id, chapter_id),
                                 media_type="text/plain; charset=utf-8")

    @app.get("/v1/archive/books")
    def archived_books(q: str = Query(default="", max_length=100), sort: BookSort = "added_desc",
                       offset: int = Query(default=0, ge=0), limit: int = Query(default=200, ge=1, le=500)):
        storage = writable_archive()
        items = storage.list_books(q, limit=limit, sort=sort, offset=offset)
        return {"items": items, "total": storage.book_count(q)}

    @app.get("/v1/archive/books/{source_id}/{book_id}")
    def archived_book(source_id: str, book_id: str):
        storage = writable_archive()
        item = apply(storage.stats, source_id, book_id)
        if not item:
            raise HTTPException(status_code=404, detail="Book not archived")
        item["follow"] = storage.follow_status(source_id, book_id)
        return item

    @app.delete("/v1/archive/books/{source_id}/{book_id}")
    def delete_archived_book(source_id: str, book_id: str):
        writable_archive()
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        return {"deleted": apply(worker.delete_book, source_id, book_id)}

    @app.post("/v1/archive/{source_id}/{book_id}", status_code=202)
    def archive_book(source_id: str, book_id: str):
        storage = writable_archive()
        if source_id == "private":
            raise HTTPException(status_code=409, detail="Private library items are already stored on this server")
        source_for(source_id)
        apply(storage.follow, source_id, book_id)
        job = apply(storage.enqueue, source_id, book_id)
        worker.wake()
        return job

    @app.post("/v1/archive/{source_id}/{book_id}/refresh", status_code=202)
    def refresh_archived_book(source_id: str, book_id: str, chapter_range: ChapterRange | None = None):
        storage = writable_archive()
        if source_id == "private":
            raise HTTPException(status_code=409, detail="Private library originals cannot be re-archived from a source")
        source_for(source_id)
        bounds = chapter_range or ChapterRange()
        job = apply(storage.enqueue, source_id, book_id, True, bounds.startChapter, bounds.endChapter)
        worker.wake()
        return job

    @app.post("/v1/archive/refresh", status_code=202)
    def refresh_archived_batch(selection: ArchiveRefreshBatch):
        storage = writable_archive()
        normalized = list(dict.fromkeys(
            (apply(require_id, item.source), apply(require_id, item.bookId)) for item in selection.items
        ))
        for source_id, _ in normalized:
            if source_id == "private":
                raise HTTPException(status_code=409, detail="Private library originals cannot be re-archived from a source")
            source_for(source_id)
        jobs = apply(storage.enqueue_refresh_batch, normalized, selection.startChapter, selection.endChapter)
        worker.wake()
        return {"items": jobs, "queued": len(jobs), "phoneDownload": False}

    @app.post("/v1/archive/batch", status_code=202)
    def batch_archive(selection: ArchiveBatch):
        storage = writable_archive()
        normalized = list(dict.fromkeys(
            (apply(require_id, item.source), apply(require_id, item.bookId))
            for item in selection.items
        ))
        for source_id, _ in normalized:
            if source_id == "private":
                raise HTTPException(status_code=409, detail="Private library items are already stored on this server")
            source_for(source_id)
        jobs = []
        for source_id, book_id in normalized:
            storage.follow(source_id, book_id)
            jobs.append(storage.enqueue(source_id, book_id))
        worker.wake()
        return {"items": jobs, "queued": len(jobs), "phoneDownload": False}

    @app.get("/v1/archive/follows")
    def followed_books():
        return {"items": writable_archive().follows()}

    @app.delete("/v1/archive/follows/{source_id}/{book_id}")
    def stop_following(source_id: str, book_id: str):
        return {"updated": apply(writable_archive().unfollow, source_id, book_id)}

    @app.post("/v1/archive/follows/{source_id}/{book_id}/resume")
    def resume_following(source_id: str, book_id: str):
        storage = writable_archive()
        source_id, book_id = apply(require_id, source_id), apply(require_id, book_id)
        source_for(source_id)
        if source_id == "private":
            raise HTTPException(status_code=409, detail="Private uploads do not need automatic source checks")
        follow = apply(storage.resume_follow, source_id, book_id)
        if follow is None:
            raise HTTPException(status_code=404, detail="This novel has no existing follow to resume")
        worker.wake()
        return {"follow": follow}

    @app.post("/v1/archive/activity/{source_id}/{book_id}")
    def reading_activity(source_id: str, book_id: str):
        return {"recorded": apply(writable_archive().record_activity, source_id, book_id)}

    @app.get("/v1/archive/jobs")
    def archive_jobs(history_only: bool = False, offset: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=500)):
        storage = writable_archive()
        return {"items": storage.jobs(history_only=history_only, offset=offset, limit=limit), "total": storage.job_count(history_only)}

    @app.get("/v1/archive/jobs/active")
    def active_archive_jobs():
        return {"items": writable_archive().active_jobs()}

    @app.get("/v1/archive/config")
    def archive_configuration():
        return writable_archive().operational_settings()

    @app.put("/v1/archive/config")
    def update_archive_configuration(configuration: OperationalConfiguration):
        writable_archive()
        settings = apply(
            worker.update_operational_settings,
            configuration.archiveConcurrency,
            configuration.followIntervalSeconds,
            configuration.activeIntervalSeconds,
        )
        return settings

    @app.get("/v1/archive/jobs/{job_id}")
    def archive_job(job_id: str):
        job = writable_archive().job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.post("/v1/archive/jobs/{job_id}/{action}")
    def archive_control(job_id: str, action: str):
        result = apply(writable_archive().control, job_id, action)
        if action in {"resume", "retry"}:
            worker.wake()
        return result

    return app


def build_from_env() -> FastAPI:
    load_dotenv(Path.cwd() / ".env", override=False)
    token = os.getenv("QUIETLEAF_API_TOKEN", "")
    admin_password = os.getenv("QUIETLEAF_ADMIN_PASSWORD", "")
    anonymous_sample = (not (token or admin_password) and
                        os.getenv("QUIETLEAF_ALLOW_ANONYMOUS_SAMPLE", "").lower() in {"1", "true", "yes"})
    if not (token or admin_password) and not anonymous_sample:
        raise ValueError("Configure QUIETLEAF_API_TOKEN or QUIETLEAF_ADMIN_PASSWORD before starting the service")
    if anonymous_sample and (os.getenv("QUIETLEAF_ARCHIVE_DIR", "") or os.getenv("QUIETLEAF_HTML_SOURCES", "") or
                             any(os.getenv(name, "").lower() in {"1", "true", "yes"} for name in
                                 ("QUIETLEAF_ENABLE_NOVELPING", "QUIETLEAF_ENABLE_WTRLAB"))):
        raise ValueError("Anonymous sample mode cannot use archive storage or live source adapters")
    root = Path(os.getenv("QUIETLEAF_CATALOG_DIR", str(Path(__file__).resolve().parent.parent / "catalog")))
    sources: list[Source] = [CatalogSource(root)]
    config_path = os.getenv("QUIETLEAF_HTML_SOURCES", "")
    if config_path:
        configs = json.loads(Path(config_path).read_text(encoding="utf-8"))
        sources.extend(HtmlSource(item) for item in configs)
    if os.getenv("QUIETLEAF_ENABLE_NOVELPING", "").lower() in {"1", "true", "yes"}:
        sources.append(NovelPingSource(
            base_url=os.getenv("QUIETLEAF_NOVELPING_BASE_URL", "https://novelping.com"),
            search_path=os.getenv("QUIETLEAF_NOVELPING_SEARCH_PATH", "/search?keyword={query}"),
            image_hosts=tuple(host.strip() for host in os.getenv("QUIETLEAF_NOVELPING_IMAGE_HOSTS", "").split(",") if host.strip()),
            access_authorized=os.getenv("QUIETLEAF_NOVELPING_ACCESS_AUTHORIZED", "").lower() in {"1", "true", "yes"},
        ))
    if os.getenv("QUIETLEAF_ENABLE_WTRLAB", "").lower() in {"1", "true", "yes"}:
        source_class = WtrLabSource
        browser_options = {}
        if os.getenv("QUIETLEAF_WTRLAB_READER_UI", "").lower() in {"1", "true", "yes"}:
            from .wtrlab_browser import WtrLabReaderUiSource
            source_class = WtrLabReaderUiSource
            browser_options["browser_path"] = os.getenv("QUIETLEAF_WTRLAB_BROWSER_PATH", "")
        sources.append(source_class(
            base_url=os.getenv("QUIETLEAF_WTRLAB_BASE_URL", "https://wtr-lab.com"),
            access_authorized=os.getenv("QUIETLEAF_WTRLAB_ACCESS_AUTHORIZED", "").lower() in {"1", "true", "yes"},
            session_cookie=os.getenv("QUIETLEAF_WTRLAB_COOKIE", ""),
            **browser_options,
        ))
    archive_dir = None if anonymous_sample else Path(os.getenv("QUIETLEAF_ARCHIVE_DIR", str(Path(__file__).resolve().parent.parent / "archive")))
    archive_cap = int(os.getenv("QUIETLEAF_ARCHIVE_MAX_BYTES", str(2 * 1024 * 1024 * 1024)))
    return make_app(
        sources,
        token=token,
        archive_dir=archive_dir,
        archive_max_bytes=archive_cap,
        follow_interval=int(os.getenv("QUIETLEAF_FOLLOW_INTERVAL_SECONDS", "3600")),
        active_interval=int(os.getenv("QUIETLEAF_ACTIVE_INTERVAL_SECONDS", "1800")),
        admin_password=admin_password,
        archive_concurrency=int(os.getenv("QUIETLEAF_ARCHIVE_CONCURRENCY", "3")),
        private_max_bytes=int(os.getenv("QUIETLEAF_PRIVATE_MAX_BYTES", str(10 * 1024 ** 3))),
        private_max_upload_bytes=int(os.getenv("QUIETLEAF_PRIVATE_MAX_UPLOAD_BYTES", str(MAX_UPLOAD_BYTES))),
        allow_anonymous_sample=anonymous_sample,
    )


app = build_from_env()
