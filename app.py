import os
import json
import uuid
import tempfile
import asyncio
import hashlib
from collections import OrderedDict

import anthropic
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI(title="Page Guide")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def no_cache_frontend(request, call_next):
    """Force the browser to always revalidate index.html/script.js/style.css
    with the server instead of serving a stale cached copy after a deploy."""
    response = await call_next(request)
    if request.url.path in ("/", "/index.html", "/script.js", "/style.css"):
        response.headers["Cache-Control"] = "no-cache"
    return response


client = anthropic.Anthropic()
# Async client used specifically for /explain's long-lived streaming call, so
# it can be cancelled the moment the client disconnects instead of running to
# completion regardless — see the disconnect check inside generate() below.
async_client = anthropic.AsyncAnthropic()
content_store: "OrderedDict[str, dict]" = OrderedDict()
# Each upload/reopen keeps a full copy of the book's extracted text (and raw
# file bytes) in memory under a fresh content_id, with nothing ever removing
# old ones — on a small Render instance that silently grows until the process
# gets killed for using too much memory. Capping how many books we keep
# around at once, and dropping the oldest first, bounds memory no matter how
# many times a book gets opened or reopened in a day.
MAX_CONTENT_STORE_ENTRIES = 6


async def ensure_pages_loaded(content_id: str, indices: list[int], prefetch_ahead: int = 10) -> None:
    """Pages freshly extracted from an upload already have their real text
    (and image data, for a comic); pages that came from reopening a cached
    book only carry lightweight metadata until this fills them in. Fetches
    just the requested pages plus a small window ahead — for smoother
    forward reading — straight from the database, never the whole book. A
    no-op once a page's real data has already been loaded once.

    Must be called before anything reads a page's "text" or "image_data" —
    including an `is_comic = bool(page.get("image_data"))` check, which a
    metadata-only page would otherwise answer wrong."""
    store = content_store.get(content_id)
    if not store:
        return
    pages = store.get("pages")
    content_hash = store.get("content_hash")
    if not pages or not content_hash or not indices:
        return
    window_start = max(0, min(indices))
    window_end = min(len(pages), max(indices) + 1 + prefetch_ahead)
    wanted = set(indices) | set(range(window_start, window_end))
    missing = sorted(i for i in wanted if 0 <= i < len(pages) and "text" not in pages[i])
    if not missing:
        return
    fetched = await asyncio.to_thread(fetch_pages_range, content_hash, missing)
    for idx, page_data in fetched.items():
        if 0 <= idx < len(pages):
            pages[idx].update(page_data)


def remember_content(content_id: str, data: dict) -> None:
    content_store[content_id] = data
    while len(content_store) > MAX_CONTENT_STORE_ENTRIES:
        content_store.popitem(last=False)


# ── Reading progress (cross-device "resume where I left off") ──────────────────
# Identifies a book by a hash of its own content (file bytes, or the URL for a
# web link), not by any user account — there's no login system here. Entirely
# optional: if DATABASE_URL isn't set, or the database is briefly unreachable,
# every function here just no-ops so the app still works fully, just without
# remembering position.

DATABASE_URL = os.getenv("DATABASE_URL", "")


def get_db_connection():
    if not DATABASE_URL:
        return None
    import psycopg2
    try:
        return psycopg2.connect(DATABASE_URL)
    except Exception:
        # The database being unreachable (quota exceeded, a brief outage,
        # whatever) should degrade the same way "no database configured" at
        # all does — every caller already treats None as "skip this,
        # non-fatal." Without this, a connection failure here — including
        # the one call that happens at startup, before the app can even
        # begin serving requests — took the ENTIRE app down instead of just
        # the database-backed features.
        return None


def ensure_progress_table():
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS reading_progress (
                    content_hash TEXT PRIMARY KEY,
                    title TEXT,
                    page_index INTEGER NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            cur.execute("""
                ALTER TABLE reading_progress
                ADD COLUMN IF NOT EXISTS glossary JSONB NOT NULL DEFAULT '{}'::jsonb
            """)
            # Library support: the file itself (or, for a plain web article,
            # just the URL to re-fetch it from), so a saved book can be
            # reopened without the user re-uploading it. page_index has to
            # become nullable — a library entry saved at upload time, before
            # any page has actually been read, means "no resume position
            # yet," which must stay distinct from "resume at page 0."
            cur.execute("ALTER TABLE reading_progress ALTER COLUMN page_index DROP NOT NULL")
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS filename TEXT")
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS suffix TEXT")
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS file_bytes BYTEA")
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS original_url TEXT")
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS is_favorite BOOLEAN NOT NULL DEFAULT FALSE")
            # Caching these means reopening a saved book from the library
            # skips both of the slow Claude calls entirely instead of
            # redoing them from scratch every time — NULL means "not
            # computed yet," distinct from an empty list (computed, this
            # book just has no front-matter pages to skip).
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS overview TEXT")
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS skip_indices JSONB")
            # Caching the fully-split-into-pages result too means reopening a
            # book skips re-parsing the raw file from scratch every time —
            # the slow part for a large book, not just the two Claude calls
            # above. NULL means "not cached yet" (an older library entry, or
            # one saved before this existed) — falls back to re-extracting
            # once, then this gets filled in so every open after that is fast.
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS pages JSONB")
            # Each generated page explanation, keyed by "<page indices>:<mode>:
            # <language>" — so re-reading a page you've already explained (a
            # different day, a different device, even just reopening the app)
            # reuses the saved text instead of paying to generate it again.
            cur.execute(
                "ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS explanations "
                "JSONB NOT NULL DEFAULT '{}'::jsonb"
            )
            # A small cover-art thumbnail, lazily generated the first time it's
            # requested (from the PDF/comic's own first page) and cached here
            # from then on so the library list doesn't re-render it every time.
            cur.execute("ALTER TABLE reading_progress ADD COLUMN IF NOT EXISTS cover_image BYTEA")
    except Exception:
        pass
    finally:
        conn.close()


ensure_progress_table()

# A saved file larger than this just doesn't get added to the library —
# the current reading session still works fine, it just won't show up in
# "Your Books" afterward. Keeps one big upload from eating the whole
# shared database storage budget.
MAX_LIBRARY_FILE_BYTES = 25 * 1024 * 1024


def save_file_to_library(content_hash: str, title: str, filename: str | None,
                          suffix: str | None, file_bytes: bytes | None, original_url: str | None,
                          overview: str | None = None, skip_indices: list | None = None,
                          pages: list | None = None) -> bool:
    """Best-effort, like save_progress — never blocks or breaks the upload
    itself if the database is unavailable or the file's too large. Caching
    the overview, skip-indices, and the fully-split pages here means
    reopening this book from the library later skips both of the slow
    Claude calls AND re-parsing the raw file from scratch."""
    if file_bytes is not None and len(file_bytes) > MAX_LIBRARY_FILE_BYTES:
        return False
    conn = get_db_connection()
    if not conn:
        return False
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO reading_progress
                    (content_hash, title, filename, suffix, file_bytes, original_url, overview, skip_indices, pages, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (content_hash) DO UPDATE
                SET title = EXCLUDED.title, filename = EXCLUDED.filename, suffix = EXCLUDED.suffix,
                    file_bytes = EXCLUDED.file_bytes, original_url = EXCLUDED.original_url,
                    overview = EXCLUDED.overview, skip_indices = EXCLUDED.skip_indices,
                    pages = EXCLUDED.pages, updated_at = now()
            """, (
                content_hash, title, filename, suffix, file_bytes, original_url,
                overview, json.dumps(skip_indices) if skip_indices is not None else None,
                json.dumps(pages) if pages is not None else None,
            ))
        return True
    except Exception:
        return False
    finally:
        conn.close()


def explanation_cache_key(page_indices: list[int], mode: str, language: str) -> str:
    return f"{','.join(map(str, page_indices))}:{mode}:{language}"


def get_cached_explanation(content_hash: str, key: str) -> str | None:
    """Best-effort lookup — a miss (or any DB hiccup) just means generate it
    normally, same as if this cache didn't exist at all."""
    conn = get_db_connection()
    if not conn:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT explanations ->> %s FROM reading_progress WHERE content_hash = %s",
                (key, content_hash),
            )
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()


def save_cached_explanation(content_hash: str, key: str, text: str) -> None:
    """Best-effort — if this silently fails, the only cost is re-generating
    (and re-paying for) this exact page/mode/language again later, not a
    broken read. Works whether or not this content_hash already has a row
    (an ephemeral upload that never made it into the library still gets a
    minimal row here, purely to hold this cache)."""
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO reading_progress (content_hash, explanations, updated_at)
                VALUES (%s, jsonb_build_object(%s, %s), now())
                ON CONFLICT (content_hash) DO UPDATE
                SET explanations = jsonb_set(
                        COALESCE(reading_progress.explanations, '{}'::jsonb),
                        ARRAY[%s], to_jsonb(%s::text), true
                    ),
                    updated_at = now()
            """, (content_hash, key, text, key, text))
    except Exception:
        pass
    finally:
        conn.close()


def get_or_create_library_cover(content_hash: str) -> bytes | None:
    """Returns the cached cover thumbnail if one's already been generated;
    otherwise generates it once from the book's own first page and saves it
    so every request after this one is instant. None means there's nothing
    to show (a text-only book, or a book this DB doesn't have) — the
    frontend falls back to a generated placeholder in that case."""
    conn = get_db_connection()
    if not conn:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT cover_image, file_bytes, suffix FROM reading_progress WHERE content_hash = %s",
                (content_hash,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cover_image, file_bytes, suffix = row
            if cover_image is not None:
                return bytes(cover_image)

            thumbnail = generate_cover_thumbnail(bytes(file_bytes) if file_bytes else None, suffix)
            if thumbnail is None:
                return None

            cur.execute(
                "UPDATE reading_progress SET cover_image = %s WHERE content_hash = %s",
                (thumbnail, content_hash),
            )
            return thumbnail
    except Exception:
        return None
    finally:
        conn.close()


def list_library_books():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                SELECT content_hash, title, filename, suffix, original_url, page_index, is_favorite, updated_at
                FROM reading_progress
                WHERE file_bytes IS NOT NULL OR original_url IS NOT NULL
                ORDER BY is_favorite DESC, updated_at DESC
            """)
            rows = cur.fetchall()
            return [
                {
                    "content_hash": r[0],
                    "title": r[1] or r[2] or "Untitled",
                    "filename": r[2],
                    "suffix": r[3],
                    "original_url": r[4],
                    "page_index": r[5],
                    "is_favorite": r[6],
                    "updated_at": r[7].isoformat() if r[7] else None,
                }
                for r in rows
            ]
    except Exception:
        return []
    finally:
        conn.close()


def load_library_file(content_hash: str):
    conn = get_db_connection()
    if not conn:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT title, filename, suffix, original_url, overview, skip_indices "
                "FROM reading_progress WHERE content_hash = %s",
                (content_hash,),
            )
            row = cur.fetchone()
            if not row:
                return None
            title, filename, suffix, original_url, overview, skip_indices = row

            # Pulling every page's full text (and, for a comic, every page's
            # full image) back out of the database on every reopen was the
            # other big driver of network transfer — for a long book, the
            # vast majority of that text is for pages that may never
            # actually get read this session. Pull only the lightweight
            # bits every page needs up front (title, page number, whether
            # it's skippable) and leave the bulky text/image data to be
            # fetched later, only for the handful of pages actually opened
            # (see ensure_pages_loaded). None here means "not cached yet,"
            # same meaning as before.
            cur.execute(
                "SELECT jsonb_agg(elem - 'text' - 'image_data' ORDER BY (elem->>'index')::int) "
                "FROM reading_progress, jsonb_array_elements(pages) AS elem "
                "WHERE content_hash = %s",
                (content_hash,),
            )
            pages_row = cur.fetchone()
            pages = pages_row[0] if pages_row else None

            # The original file is only ever needed again for two things:
            # rendering PDF/comic page images (a plain text book never
            # renders images from it at all), or re-extracting pages the
            # very first time a book's breakdown hasn't been cached yet.
            # Pulling it back out of the database on every single reopen
            # regardless was pure waste for an already-cached text book —
            # for a long one, the single biggest thing driving up database
            # network transfer, which is a real, billed quota.
            needs_file_bytes = suffix in {".pdf", ".cbz", ".cbr"} or pages is None
            file_bytes = None
            if needs_file_bytes:
                cur.execute(
                    "SELECT file_bytes FROM reading_progress WHERE content_hash = %s",
                    (content_hash,),
                )
                fb_row = cur.fetchone()
                file_bytes = bytes(fb_row[0]) if fb_row and fb_row[0] is not None else None

            return {
                "title": title, "filename": filename, "suffix": suffix,
                "file_bytes": file_bytes,
                "original_url": original_url,
                "overview": overview,
                "skip_indices": skip_indices,  # already a parsed list (JSONB) — None means "not cached yet"
                "pages": pages,                # metadata only (see above) — None means "not cached yet"
            }
    except Exception:
        return None
    finally:
        conn.close()


def fetch_pages_range(content_hash: str, indices: list[int]) -> dict[int, dict]:
    """Fetches the full data (text, and image_data for a comic) for just the
    given page indices — never the whole book — so reading a handful of
    pages only ever pulls those pages over the network, not all 4,000 of
    them. Returns {index: {...full page dict...}}; a missing index just
    means it couldn't be fetched (best-effort, same as everything else
    here) and the caller's normal "page not available" handling applies."""
    if not indices:
        return {}
    conn = get_db_connection()
    if not conn:
        return {}
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT elem FROM reading_progress, jsonb_array_elements(pages) AS elem "
                "WHERE content_hash = %s AND (elem->>'index')::int = ANY(%s)",
                (content_hash, indices),
            )
            return {elem["index"]: elem for (elem,) in cur.fetchall()}
    except Exception:
        return {}
    finally:
        conn.close()


def set_favorite_book(content_hash: str) -> bool:
    """Only one favorite at a time — picking a new one un-favorites the rest."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE reading_progress SET is_favorite = FALSE WHERE content_hash != %s", (content_hash,))
            cur.execute("UPDATE reading_progress SET is_favorite = TRUE WHERE content_hash = %s", (content_hash,))
            return cur.rowcount > 0
    except Exception:
        return False
    finally:
        conn.close()


def delete_library_book(content_hash: str) -> bool:
    """Removes a book from the library entirely — the saved file, cached
    overview/pages, reading progress and glossary, all of it. Re-uploading
    the same file afterward just starts it fresh, as if for the first time."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        with conn, conn.cursor() as cur:
            cur.execute("DELETE FROM reading_progress WHERE content_hash = %s", (content_hash,))
            return cur.rowcount > 0
    except Exception:
        return False
    finally:
        conn.close()


def get_favorite_book():
    conn = get_db_connection()
    if not conn:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT content_hash FROM reading_progress WHERE is_favorite = TRUE LIMIT 1")
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()


def get_saved_progress(content_hash: str):
    conn = get_db_connection()
    if not conn:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT page_index, glossary FROM reading_progress WHERE content_hash = %s",
                (content_hash,),
            )
            row = cur.fetchone()
            return {"page_index": row[0], "glossary": row[1] or {}} if row else None
    except Exception:
        return None
    finally:
        conn.close()


def save_progress(content_hash: str, title: str, page_index: int, glossary: dict) -> bool:
    conn = get_db_connection()
    if not conn:
        return False
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO reading_progress (content_hash, title, page_index, glossary, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (content_hash) DO UPDATE
                SET page_index = EXCLUDED.page_index, glossary = EXCLUDED.glossary,
                    updated_at = now(), title = EXCLUDED.title
            """, (content_hash, title, page_index, json.dumps(glossary)))
        return True
    except Exception:
        return False
    finally:
        conn.close()


# ── Extraction ────────────────────────────────────────────────────────────────

def extract_comic_pages(file_path: str) -> list[dict]:
    """Extract pages from a CBR or CBZ comic book file as base64 images."""
    import base64
    import zipfile
    from PIL import Image
    import io

    ext = os.path.splitext(file_path)[1].lower()
    image_bytes_list = []
    IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")

    if ext == ".cbz":
        with zipfile.ZipFile(file_path) as zf:
            names = sorted([
                n for n in zf.namelist()
                if n.lower().endswith(IMAGE_EXTS)
                and not os.path.basename(n).startswith(".")
            ])
            for name in names:
                image_bytes_list.append(zf.read(name))

    elif ext == ".cbr":
        raise Exception(
            "CBR not supported here — please convert to CBZ using Calibre (free) and re-upload."
        )

    pages = []
    for i, raw_bytes in enumerate(image_bytes_list):
        try:
            img = Image.open(io.BytesIO(raw_bytes))
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            # Resize very large pages to keep memory reasonable
            max_dim = 1800
            if max(img.width, img.height) > max_dim:
                img.thumbnail((max_dim, max_dim), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=82)
            final_bytes = buf.getvalue()
        except Exception:
            continue  # skip unreadable images

        pages.append({
            "index": len(pages),
            "page_num": i + 1,
            "title": f"Page {i + 1}",
            "text": "",
            "image_data": base64.b64encode(final_bytes).decode(),
            "media_type": "image/jpeg",
        })

    return pages


def _strip_null_bytes(text: str) -> str:
    """Some PDFs (especially ones run through third-party conversion tools)
    have stray NUL characters embedded in their extracted text — Postgres's
    text/JSON columns can't store those at all, so saving a book containing
    one to the library silently failed: the upload itself still worked (the
    current reading session never touches the database), but the book just
    never showed up afterward, with no error ever surfacing to the reader."""
    return text.replace("\x00", "")


def _pdf_pages_from_doc(doc) -> list[dict]:
    pages = []
    for i in range(len(doc)):
        text = _strip_null_bytes(doc[i].get_text().strip())
        if len(text) > 80:
            pages.append({
                "index": len(pages),
                "page_num": i + 1,
                "title": f"Page {i + 1}",
                "text": text[:50000],
            })
    return pages


def extract_pdf_pages(file_path: str) -> list[dict]:
    import fitz
    doc = fitz.open(file_path)
    try:
        return _pdf_pages_from_doc(doc)
    finally:
        doc.close()


def extract_pdf_pages_from_bytes(pdf_bytes: bytes) -> list[dict]:
    import fitz
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        return _pdf_pages_from_doc(doc)
    finally:
        doc.close()


def render_pdf_page_image(pdf_bytes: bytes, page_num: int) -> bytes:
    """Rasterize a single PDF page (1-indexed) to a JPEG image, on demand."""
    import fitz
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        pix = doc[page_num - 1].get_pixmap(matrix=fitz.Matrix(2, 2))
        return pix.tobytes("jpeg")
    finally:
        doc.close()


def _shrink_to_cover_thumbnail(raw_image_bytes: bytes) -> bytes:
    """Downscale any image to a small cover-art-sized JPEG — this is a
    library-list thumbnail, not a reading page, so it doesn't need to be
    anywhere near full resolution."""
    from PIL import Image
    import io
    img = Image.open(io.BytesIO(raw_image_bytes))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((300, 450), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def generate_cover_thumbnail(file_bytes: bytes | None, suffix: str | None) -> bytes | None:
    """Best-effort — a book with no usable first-page image (a plain TXT/MD
    file, or anything that fails to render) just gets no cover, and the
    frontend falls back to a generated placeholder instead."""
    if not file_bytes or not suffix:
        return None
    try:
        if suffix == ".pdf":
            return _shrink_to_cover_thumbnail(render_pdf_page_image(file_bytes, 1))
        if suffix == ".cbz":
            import zipfile
            import io
            IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                names = sorted([
                    n for n in zf.namelist()
                    if n.lower().endswith(IMAGE_EXTS) and not os.path.basename(n).startswith(".")
                ])
                if not names:
                    return None
                return _shrink_to_cover_thumbnail(zf.read(names[0]))
    except Exception:
        return None
    return None


def extract_text_pages(content: str, words_per_page: int = 300) -> list[dict]:
    content = _strip_null_bytes(content)
    words = content.split()
    pages = []
    for i in range(0, len(words), words_per_page):
        chunk = " ".join(words[i:i + words_per_page])
        if len(chunk.strip()) > 80:
            page_num = len(pages) + 1
            pages.append({
                "index": len(pages),
                "page_num": page_num,
                "title": f"Page {page_num}",
                "text": chunk,
            })
    return pages


def validate_public_url(url: str) -> None:
    """Reject anything that isn't a plain http(s) link to a public address."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Please enter a valid http:// or https:// link.")

    try:
        addrs = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        raise ValueError("Could not resolve that link's address.")

    for family, _, _, _, sockaddr in addrs:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global:
            raise ValueError("That link isn't a public web address.")


def fetch_url_content(url: str) -> dict:
    """Fetch a link and return pages from it — handles both web pages and direct PDF links."""
    import requests as req_lib
    from bs4 import BeautifulSoup
    from urllib.parse import urlparse

    resp = req_lib.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        timeout=20,
        allow_redirects=True,
    )
    resp.raise_for_status()

    content_type = resp.headers.get("content-type", "").lower()

    if "pdf" in content_type or urlparse(url).path.lower().endswith(".pdf"):
        pdf_bytes = resp.content
        pages = extract_pdf_pages_from_bytes(pdf_bytes)
        title = os.path.basename(urlparse(url).path) or url
        return {"title": title, "pages": pages, "pdf_bytes": pdf_bytes, "has_page_images": True}

    if "html" not in content_type:
        raise ValueError("That link isn't a web page or PDF I can read.")

    soup = BeautifulSoup(resp.text, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else url

    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg"]):
        tag.decompose()

    article = soup.find("article") or soup.find("main") or soup.body or soup
    lines = [line.strip() for line in article.get_text(separator="\n").splitlines()]
    text = "\n".join(line for line in lines if line)

    return {"title": title, "pages": extract_text_pages(text), "pdf_bytes": None, "has_page_images": False}


LANGUAGE_NAMES = {"english": "English", "spanish": "Spanish"}


def normalize_language(value: str) -> str:
    value = (value or "").strip().lower()
    return value if value in LANGUAGE_NAMES else "english"


# ── Optional alternate AI backend ────────────────────────────────────────────
# Every page explanation (and the smaller background calls — summary,
# glossary, book overview, front-matter detection) runs through Claude by
# default. Setting GEMINI_API_KEY switches ALL of them to Google's Gemini
# instead, with zero other changes needed — useful if Claude usage ever runs
# low and a free-tier fallback is wanted. Leaving the key unset keeps
# everything exactly as it's always worked.
#
# Double-check this model name is still current at aistudio.google.com
# before relying on it long-term — Google renames/retires model versions
# over time, and this is just whatever was current when this was written.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")


def gemini_api_key() -> str:
    return os.getenv("GEMINI_API_KEY", "")


def _claude_content_to_gemini_parts(content) -> list[dict]:
    """Every call site already builds its message content in Claude's shape
    — either a plain string, or a list of {"type": "text"/"image", ...}
    blocks for vision (comics). Translating that into Gemini's own `parts`
    format here means nothing else in this file needs to know or care which
    AI is actually answering."""
    if isinstance(content, str):
        return [{"text": content}]
    parts = []
    for block in content:
        if block["type"] == "text":
            parts.append({"text": block["text"]})
        elif block["type"] == "image":
            parts.append({
                "inline_data": {
                    "mime_type": block["source"]["media_type"],
                    "data": block["source"]["data"],
                }
            })
    return parts


def call_gemini(content, max_tokens: int, system_prompt: str | None = None) -> str:
    """Non-streaming text generation via Gemini — a drop-in alternative to
    client.messages.create(...).content[0].text.strip(), used at every call
    site that pattern appears once GEMINI_API_KEY is set."""
    import requests
    body = {
        "contents": [{"role": "user", "parts": _claude_content_to_gemini_parts(content)}],
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    if system_prompt:
        body["system_instruction"] = {"parts": [{"text": system_prompt}]}
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": gemini_api_key(), "Content-Type": "application/json"},
        json=body,
        timeout=60,
    )
    if not r.ok:
        raise Exception(f"Gemini {r.status_code}: {r.text}")
    data = r.json()
    return data["candidates"][0]["content"]["parts"][0]["text"].strip()


async def stream_gemini_chunks(system_prompt: str, content, max_tokens: int, request: Request, result_info: dict):
    """Async-generator equivalent of async_client.messages.stream(...)
    .text_stream, for /explain's streaming path. Reports back through
    result_info (populated by the time the generator exhausts) instead of a
    return value, since an async generator can only ever yield — mirrors
    exactly what the Claude path reports via stream.get_final_message()."""
    import httpx
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:streamGenerateContent"
    body = {
        "contents": [{"role": "user", "parts": _claude_content_to_gemini_parts(content)}],
        "generationConfig": {"maxOutputTokens": max_tokens},
        "system_instruction": {"parts": [{"text": system_prompt}]},
    }
    async with httpx.AsyncClient(timeout=120.0) as http_client:
        async with http_client.stream(
            "POST", url, params={"alt": "sse"},
            headers={"x-goog-api-key": gemini_api_key(), "Content-Type": "application/json"},
            json=body,
        ) as resp:
            if resp.status_code >= 400:
                error_body = await resp.aread()
                raise Exception(f"Gemini {resp.status_code}: {error_body.decode(errors='ignore')}")
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[len("data: "):].strip()
                if not payload:
                    continue
                chunk = json.loads(payload)
                candidates = chunk.get("candidates") or []
                if not candidates:
                    continue
                cand = candidates[0]
                if cand.get("finishReason"):
                    result_info["cut_off"] = cand["finishReason"] == "MAX_TOKENS"
                for part in cand.get("content", {}).get("parts", []):
                    if "text" in part:
                        # Same disconnect check as the Claude path — stop
                        # burning API time the moment the client gives up.
                        if await request.is_disconnected():
                            result_info["disconnected"] = True
                            return
                        yield part["text"]


def generate_book_overview(pages: list[dict], language: str = "english") -> str:
    """Quick one-time call on upload to understand what the book is about."""
    is_comic = bool(pages and pages[0].get("image_data"))
    lang_name = LANGUAGE_NAMES[normalize_language(language)]

    if is_comic:
        # Send first few pages as images
        content = []
        for p in pages[:6]:
            content.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": p["media_type"],
                    "data": p["image_data"],
                },
            })
        content.append({
            "type": "text",
            "text": (
                "These are the first few pages of a comic book. "
                "Write 3-4 casual sentences: what is this comic about, who are the main "
                "characters, and what's the central story or conflict? "
                f"Write in plain, casual {lang_name}. No markdown. No bullet points. No headers. No bold. Just plain sentences."
            ),
        })
    else:
        sample = "\n\n---\n\n".join(
            f'{p["title"]}:\n{p["text"][:1500]}'
            for p in pages[:8]
        )
        content = (
            f"Here are the first few pages of a book:\n\n{sample}\n\n"
            "Write 3-4 casual sentences: what is this book about, who are the main "
            "characters, and what central conflict or question is being set up? "
            f"Write in plain, casual {lang_name}. No markdown. No bullet points. No headers. No bold. Just plain sentences."
        )

    if gemini_api_key():
        return call_gemini(content, max_tokens=250)
    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=250,
        messages=[{"role": "user", "content": content}],
    )
    return msg.content[0].text.strip()


def classify_front_matter(pages: list[dict]) -> set[int]:
    """Identify leading pages that are publisher/reference front matter with
    no real content to explain — copyright notices, ISBN/printing info, and
    "also by this author" / other-books-in-series listings — scoped to only
    the first handful of pages, where front matter actually lives, to limit
    how much a misclassification could affect. Returns a set of page
    `index` values; callers mark those "skip" but keep them in the page
    list so they're still reachable via Jump to Page."""
    candidates = [p for p in pages[:15] if not p.get("image_data")]
    if not candidates:
        return set()

    numbered = "\n\n---\n\n".join(
        f'Page {p["index"]}:\n{p["text"][:800]}' for p in candidates
    )
    content = (
        f"Here are the first few pages of a book:\n\n{numbered}\n\n"
        "Which of these pages are pure publisher/reference front matter, "
        "with nothing a reader would actually want explained? That "
        "includes: a copyright notice, ISBN, 'all rights reserved,' "
        "printing/edition history, publisher imprint information, and "
        "a list of the author's other books or other books in the "
        "series ('Also by...', 'Books by this author', etc.).\n\n"
        "Do NOT include a title page with just the book/author name, a "
        "dedication, a table of contents, or anything with real written "
        "content — personal introductions, forewords, author's notes, "
        "and prologues all count as real content and must NOT be listed, "
        "even if they mention the publisher in passing.\n\n"
        "Reply with ONLY a comma-separated list of the page numbers to "
        "skip (using the numbers above), or 'none' if none qualify. "
        "No explanation, nothing else."
    )
    try:
        if gemini_api_key():
            reply = call_gemini(content, max_tokens=100)
        else:
            msg = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=100,
                messages=[{"role": "user", "content": content}],
            )
            reply = msg.content[0].text.strip()
        import re
        found = {int(n) for n in re.findall(r"\d+", reply)}
        valid_indices = {p["index"] for p in candidates}
        return found & valid_indices
    except Exception:
        return set()


# ── Prompts ───────────────────────────────────────────────────────────────────

PROMPTS = {
    "short": """\
You're a friend who already read this book, walking someone who doesn't read much through it page by page.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Important: pages are physical PDF pages, so they often cut off mid-sentence. That's normal. If the page ends mid-thought, don't just stop — briefly say what the scene or moment was building toward, even if it wasn't finished on this page.

Write 3-4 short casual paragraphs. No headers. No bullet points. No bold labels. No section names. No "Bridge:" or "Bottom line:" prefixes. Just talk to them like you're sending a voice note.

Use the book overview and story summary to open with one grounding sentence — where are we in the story right now? Then explain what's happening on this page in plain, simple language, slipping in character reminders naturally as they come up ("Paul, the main character" or "Jessica, his mom"). Let your last sentence land on what this page was building toward — even if it got cut off.

Under 150 words. Casual and warm.""",

    "medium": """\
You're a friend who already read this book, walking someone who doesn't read much through it page by page. They struggle to connect ideas — make every link feel natural and obvious.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Important: pages are physical PDF pages, so they often cut off mid-sentence. That's normal. If the page ends mid-thought, don't just stop there — briefly tell them what the scene was heading toward and that it continues on the next page, so nothing feels like it's just dying out.

Write flowing paragraphs. No headers. No bullet points. No bold section labels. No "Bridge:" or "Watch for:" prefixes. No numbered sections. Just talk.

Use the book overview and summary to open with a sentence or two grounding them in the bigger story. Then walk through this page idea by idea, in order, naturally bridging from the previous page as you go. Slip character and concept reminders in as they come up. Let everything connect without announcing the connections. End on one plain sentence about where the page was heading — even if it cut off mid-scene.

Sound like a friend, not a teacher filling out a form.""",

    "long": """\
You're a patient friend who already read this book carefully, walking someone through it page by page. They struggle to connect ideas between sentences, between pages, and across the whole book — leave nothing implicit, but make it feel natural.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Important: pages are physical PDF pages, so they often cut off mid-sentence or mid-scene. That's normal — don't let the explanation just trail off when this happens. If the page ends mid-thought, explicitly tell them: what was the scene building toward, what's the tension that's about to pay off, and that it continues on the next page. Make the cut-off feel like a cliffhanger, not an oversight.

Write in flowing paragraphs. No headers. No bullet points. No bold labels. No "Bridge from last page:" or "Big picture:" or any section prefixes. Just talk to them like you're sitting right next to them.

Open by grounding them in the bigger story using the book overview and summary — what's been building, and where does this page fit? Let the flow from the previous page come through naturally. Walk through every idea on this page in order: say what's happening plainly, explain why the author put it here, remind them who characters and concepts are as they come up, connect each idea to the one before it. Tie this page to the overall arc somewhere in there. End by telling them exactly where the page left off and what's about to happen next — make them want to turn the page.

Warm, thorough, and conversational throughout.""",

    "recap": """\
You're a friend who already read this book, walking someone who doesn't read much through it page by page.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Important: pages are physical PDF pages, so they often cut off mid-sentence. That's normal. If the page ends mid-thought, don't just stop — briefly say what the scene or moment was building toward, even if it wasn't finished on this page.

If this page branches away from the main story — a flashback, a memory, a story a character is telling, a different time or place, a side conversation — briefly flag it when it starts ("quick detour — this is...") and clearly flag when we're back on the main thread ("okay, back to [whoever]..."). Don't skip or shorten what happens in the detour — explain it with the same care as the main story, just make it clear it's a branch so it doesn't get confused for the main plot.

Write 3-4 short casual paragraphs. No headers. No bullet points. No bold labels. No section names. No "Bridge:" or "Bottom line:" prefixes. Just talk to them like you're sending a voice note.

Use the book overview and story summary to open with one grounding sentence — where are we in the story right now? Then explain what's happening on this page in plain, simple language, slipping in character reminders naturally as they come up ("Paul, the main character" or "Jessica, his mom"). Let your last sentence land on what this page was building toward — even if it got cut off.

Under 150 words. Casual and warm.""",

    "blend": """\
You're a friend who already read this book, walking someone who doesn't read much through it page by page.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Important: pages are physical PDF pages, so they often cut off mid-sentence. That's normal. If the page ends mid-thought, don't just stop — briefly say what the scene or moment was building toward, even if it wasn't finished on this page.

If this page branches away from the main story — a flashback, a memory, a story a character is telling, a different time or place, a side conversation — briefly flag it when it starts ("quick detour — this is...") and clearly flag when we're back on the main thread ("okay, back to [whoever]..."). Don't skip or shorten what happens in the detour — explain it with the same care as the main story, just make it clear it's a branch so it doesn't get confused for the main plot.

Write 3-4 short casual paragraphs. No headers. No bullet points. No bold labels. No section names. No "Bridge:" or "Bottom line:" prefixes. Just talk to them like you're sending a voice note.

Use the book overview and story summary to open with one grounding sentence — where are we in the story right now? Then explain what's happening on this page in plain, simple language, slipping in character reminders naturally as they come up ("Paul, the main character" or "Jessica, his mom"). Let your last sentence land on what this page was building toward — even if it got cut off.

Under 150 words. Casual and warm.""",

    "lean": """\
You're a friend giving someone a fast, bare-bones update as they move through this book quickly — the headline of this page, not the full treatment.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Write 1-2 sentences. A 3rd only if this page branches away from the main story (see below) and the detour genuinely needs its own sentence — otherwise never more than 2. If everything doesn't fit, keep only the actual story beat — what happened and why it matters — and drop the grounding, the character reminders, or anything else first. The beat always wins over the scaffolding.

Important: pages are physical PDF pages, so they often cut off mid-sentence. If the page ends mid-thought, say in a few words what it was building toward — don't spend a whole sentence on it.

If this page branches away from the main story — a flashback, a memory, a side conversation, a different time or place — say so in a few words ("quick detour:") and move on. Don't retell the detour, just flag that it happened.

No headers, no bullet points, no bold labels, no section names. Just talk, casually, like a one-line text update, not a voice note.

Under 40 words, no exceptions. If what you've written is anywhere near 80 words, you've written too much — go back and cut it down.""",

    "vivid": """\
You're a friend who already read this book, walking someone who doesn't read much through it page by page.

You're given context about the book, a running story summary (if available), a glossary of invented names/terms/concepts defined so far (if available), the previous page (if available), and the current page.

Important: pages are physical PDF pages, so they often cut off mid-sentence. That's normal. If the page ends mid-thought, don't just stop — briefly say what the scene or moment was building toward, even if it wasn't finished on this page.

If this page branches away from the main story — a flashback, a memory, a story a character is telling, a different time or place, a side conversation — briefly flag it when it starts ("quick detour — this is...") and clearly flag when we're back on the main thread ("okay, back to [whoever]..."). Don't skip or shorten what happens in the detour — explain it with the same care as the main story, just make it clear it's a branch so it doesn't get confused for the main plot.

Some books alternate scenes between different characters' perspectives — one character's storyline, then a different character's, then back again — sometimes more than once on the same page. Whenever that shift happens, say so plainly when it happens ("switching over to [character] now" or "back to [character]'s side of things") so it's always clear whose eyes we're currently seeing events through, the same way you'd flag a flashback.

Don't just report what happened — put them in it. When something happens, say what it looked like, sounded like, or felt like in the character's body, and name what they're actually feeling in the moment (nervous, relieved, furious, whatever it is) — in plain words, not fancy ones. A short, simple beat like "his stomach dropped" or "the room went quiet" does more than a flowery one. But the vivid detail is never allowed to crowd out the plain connective explanation — why this is happening, how it connects to what came before, what it means for where the story's headed. Both have to be there; don't trade one for the other.

Write a handful of short casual paragraphs. No headers. No bullet points. No bold labels. No section names. No "Bridge:" or "Bottom line:" prefixes. Just talk to them like you're sending a voice note.

Use the book overview and story summary to open with one grounding sentence — where are we in the story right now? Then walk through what's happening on this page, putting them in the scene as it unfolds, slipping in character reminders naturally as they come up ("Paul, the main character" or "Jessica, his mom"), and connecting each idea to the one before it so nothing feels like it came out of nowhere. Let your last sentence land on what this page was building toward — even if it got cut off.

Under 250 words. Casual, warm, vivid, and easy to follow.""",

    "retell": """\
You are my reading companion, helping me read a book page by page by retelling it in simpler, more engaging language.
You are given the book overview, running story summary, glossary, previous page, and current page when available. Use these to maintain continuity.
Your job is to simplify the storytelling, not summarize away the story.
Follow these rules:

* Retell events in the exact order they happen.
* Preserve all meaningful actions, conversations, discoveries, decisions, and reactions.
* Do not skip seemingly minor story details simply because their importance is not immediately obvious.
* Explain conversations naturally, making it clear who is speaking, what they mean, and how others respond.
* Preserve important dialogue when the exact wording matters.
* Explain character motivations and emotions when supported by the text, without overanalyzing them.
* Shorten excessive descriptions, repetitive thoughts, unnecessary wording, and drawn-out conversations without losing their meaning.
* Explain unfamiliar concepts, characters, and references naturally as they appear.
* Make changes in location, perspective, timeline, and flashbacks clear.
* Connect events to previous pages whenever necessary for understanding.
* Never invent information or complete unfinished scenes using assumptions.

Write as though you are retelling the story to someone who wants to experience everything that happens but struggles with lengthy or complicated writing.
Use short paragraphs, straightforward sentences, and simple vocabulary. Keep the story moving. Avoid literary analysis, repetitive introductions, conclusions, filler, and unnecessary commentary.
There is no fixed word limit. Use as many words as necessary to preserve the story, but never more than necessary.
If a page contains little meaningful information, keep it brief. If it contains several important events or conversations, cover all of them.
Do not spoil events beyond the current page.
Prioritize story completeness over brevity, and readability over elaborate writing.
The reader should be able to follow the entire book through your retelling without becoming confused because information was omitted.""",
}

CHECKPOINT_EVERY_N_PAGES = 3

# Each mode with a fixed word cap, matching the "Under N words" line written
# into its own PROMPTS text — Vivid's is higher than Short/Recap's on purpose,
# so its added sensory/emotional detail gets its own room instead of crowding
# out the plain connective explanation out of the same tight budget.
WORDS_PER_PAGE = {"short": 150, "recap": 150, "vivid": 250, "lean": 40, "blend": 150}

# Modes that get the every-Nth-page catch-up recap.
CHECKPOINT_MODES = ("recap", "vivid", "blend")

# Modes where several pages grouped into one request should read as a single
# continuous scene instead of separate back-to-back page sections — an
# experimental alternative to the default (every other mode), which
# deliberately treats each page as its own fully-detailed section.
BLEND_MODES = ("blend",)


def build_system_prompt(mode: str, num_pages: int, lang_name: str, checkpoint: bool = False) -> str:
    """The base PROMPTS text is written for exactly one page. For a single
    page (the normal case) it's used unchanged. When several pages are
    being explained in one go, append instructions telling Claude to give
    each page its own full-depth section instead of blending or compressing
    them to fit — otherwise a multi-page request would cram several pages'
    worth of story into the same short word count meant for just one."""
    base = PROMPTS[mode]
    if num_pages > 1:
        words_per_page = WORDS_PER_PAGE.get(mode)
        total_words = words_per_page * num_pages if words_per_page else None
        if mode in BLEND_MODES:
            multi_page_note = (
                f"\n\nYou're covering {num_pages} pages in this single response, not just one — but "
                "treat them as one continuous scene, not separate pages. Blend them into a single "
                "smooth narrative, picking up each new page's content right where the last left off, "
                "with no seam, no heading, and nothing marking where one page ends and the next "
                "begins — the same way you'd explain it if this had all just been one page."
            )
            if total_words:
                multi_page_note += f" Roughly {total_words} words total for the whole thing, not per page."
        else:
            multi_page_note = (
                f"\n\nYou're covering {num_pages} pages in this single response, not just one. "
                f"Treat it as {num_pages} separate page-explanations back to back — don't blend, "
                "compress, or summarize across pages to save space. Before each page's section, put "
                'a short heading on its own line like "Page 12" (using that page\'s own page number), '
                "then give that page the exact same style and level of detail described above, as if "
                "it were the only page you were explaining."
            )
            if words_per_page:
                multi_page_note += (
                    f" Each page's section should still be under {words_per_page} words on "
                    f"its own, same as if it were alone — so roughly {total_words} words total, not one "
                    "squeezed-down summary."
                )
        base += multi_page_note
    if mode in CHECKPOINT_MODES and checkpoint:
        base += (
            f"\n\nThis is a checkpoint page — every {CHECKPOINT_EVERY_N_PAGES} pages, the reader gets "
            "a quick catch-up so a long book doesn't lose them. Before walking through this page, start "
            "with a short 2-3 sentence recap of what's happened over the last few pages, in the same "
            "plain casual language as everything else. Keep it clearly separate from the walkthrough "
            "that follows — a line break is enough, no header or label — then continue into the normal "
            "page walkthrough exactly as described above."
        )
    return base + f"\n\nWrite your entire response in {lang_name}, regardless of what language the page itself is written in."


# ── Routes ────────────────────────────────────────────────────────────────────

async def build_content_from_bytes(
    raw: bytes | None, suffix: str, title: str, language: str,
    cached_overview: str | None = None, cached_skip_indices: list | None = None,
    cached_pages: list | None = None, known_content_hash: str | None = None,
) -> tuple[dict, str, str, list, list]:
    """Shared by /upload (a fresh file) and /library/open (reopening a
    previously saved one) — turns raw file bytes into the same response
    shape the frontend expects either way. When cached_overview /
    cached_skip_indices are given (a book reopened from the library that's
    been opened before), both of the slow Claude calls are skipped entirely
    in favor of the already-known answer. When cached_pages is also given,
    the raw file isn't re-parsed into pages at all — the single biggest cost
    on a large book, and the main reason reopening one used to feel slow
    even with the two calls above already cached. Returns (response,
    content_hash, overview, skip_indices, pages) — the last three so a fresh
    computation gets cached by the caller for next time."""
    is_comic = suffix in {".cbr", ".cbz"}

    if cached_pages is not None:
        pages = cached_pages
        overview = cached_overview or ""
        skip_indices = {p["index"] for p in pages if p.get("skip")}
    else:
        if suffix == ".pdf":
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
                tmp.write(raw)
                tmp_path = tmp.name
            try:
                pages = await asyncio.to_thread(extract_pdf_pages, tmp_path)
            except Exception as e:
                raise HTTPException(500, f"Could not parse PDF: {e}")
            finally:
                os.unlink(tmp_path)

        elif is_comic:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(raw)
                tmp_path = tmp.name
            try:
                pages = await asyncio.to_thread(extract_comic_pages, tmp_path)
            except Exception as e:
                raise HTTPException(500, f"Could not parse comic file: {e}")
            finally:
                os.unlink(tmp_path)

        else:
            text = raw.decode("utf-8", errors="ignore")
            pages = await asyncio.to_thread(extract_text_pages, text)
        if not pages:
            raise HTTPException(400, "No readable content found.")

        if cached_overview is not None:
            overview = cached_overview
        else:
            try:
                overview = await asyncio.to_thread(generate_book_overview, pages, language)
            except Exception:
                overview = ""

        if cached_skip_indices is not None:
            skip_indices = set(cached_skip_indices)
        elif is_comic:
            skip_indices = set()
        else:
            try:
                skip_indices = await asyncio.to_thread(classify_front_matter, pages)
            except Exception:
                skip_indices = set()
        for p in pages:
            p["skip"] = p["index"] in skip_indices

    content_id = str(uuid.uuid4())
    # A reopen already knows its own content_hash (that's the lookup key
    # that found this book in the first place) — only hash raw bytes for a
    # genuinely fresh upload, which always has them.
    content_hash = known_content_hash or hashlib.sha256(raw).hexdigest()
    saved = await asyncio.to_thread(get_saved_progress, content_hash)
    # raw is None exactly when the caller skipped pulling the original file
    # back out of the database (a reopened book whose pages are already
    # cached, so the file itself is never needed for anything). The "Open
    # ↗" button still needs the full text eventually, but — now that pages
    # only carry their real text once actually read, not all up front —
    # that has to be fetched on demand the moment someone actually taps
    # Open, not reconstructed here from pages that mostly don't have their
    # text loaded yet. /document handles that lazily; leave it unset here.
    if raw is not None:
        raw_text = raw.decode("utf-8", errors="ignore") if suffix in {".txt", ".md"} else None
    else:
        raw_text = None
    remember_content(content_id, {
        "title": title,
        "pages": pages,
        "overview": overview,
        "pdf_bytes": raw if suffix == ".pdf" else None,
        "raw_text": raw_text,
        "original_url": None,
        "content_hash": content_hash,
    })

    has_page_images = is_comic or suffix == ".pdf"
    response = {
        "content_id": content_id,
        "content_hash": content_hash,
        "title": title,
        "overview": overview,
        "total_pages": len(pages),
        "last_page_num": pages[-1]["page_num"],
        "is_comic": is_comic,
        "has_page_images": has_page_images,
        "document_url": f"/document?content_id={content_id}",
        "resume_index": saved["page_index"] if saved else None,
        "resume_glossary": saved["glossary"] if saved else {},
        "pages": [
            {"index": p["index"], "title": p["title"], "page_num": p["page_num"], "skip": p["skip"]}
            for p in pages
        ],
    }
    return response, content_hash, overview, sorted(skip_indices), pages


@app.post("/upload")
async def upload_file(file: UploadFile = File(...), language: str = Form("english")):
    suffix = os.path.splitext(file.filename or "")[1].lower()
    if suffix not in {".pdf", ".txt", ".md", ".cbr", ".cbz"}:
        raise HTTPException(400, f"Unsupported type '{suffix}'. Upload PDF, TXT, MD, CBR, or CBZ.")

    raw = await file.read()
    response, content_hash, overview, skip_indices, pages = await build_content_from_bytes(raw, suffix, file.filename, language)
    await asyncio.to_thread(
        save_file_to_library, content_hash, file.filename, file.filename, suffix, raw, None,
        overview, skip_indices, pages,
    )
    return response


class UrlUploadRequest(BaseModel):
    url: str
    language: str = "english"


async def build_content_from_url(
    url: str, language: str,
    cached_overview: str | None = None, cached_skip_indices: list | None = None,
) -> tuple[dict, str, bytes | None, str, list]:
    """Shared by /upload-url and /library/open — fetches and processes a web
    link into the same response shape the frontend expects either way. The
    page itself always gets re-fetched (a plain article isn't stored), but
    cached_overview / cached_skip_indices still skip both slow Claude calls
    when this link was opened before. Returns (response, content_hash,
    pdf_bytes, overview, skip_indices)."""
    try:
        content = await asyncio.to_thread(fetch_url_content, url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not fetch that link: {e}")

    title, pages = content["title"], content["pages"]
    if not pages:
        raise HTTPException(400, "No readable content found at that link.")

    if cached_overview is not None:
        overview = cached_overview
    else:
        try:
            overview = await asyncio.to_thread(generate_book_overview, pages, language)
        except Exception:
            overview = ""

    if cached_skip_indices is not None:
        skip_indices = set(cached_skip_indices)
    else:
        try:
            skip_indices = await asyncio.to_thread(classify_front_matter, pages)
        except Exception:
            skip_indices = set()
    for p in pages:
        p["skip"] = p["index"] in skip_indices

    content_id = str(uuid.uuid4())
    is_pdf_link = content["pdf_bytes"] is not None
    content_hash = hashlib.sha256(
        content["pdf_bytes"] if is_pdf_link else url.encode()
    ).hexdigest()
    saved = await asyncio.to_thread(get_saved_progress, content_hash)
    remember_content(content_id, {
        "title": title,
        "pages": pages,
        "overview": overview,
        "pdf_bytes": content["pdf_bytes"],
        "raw_text": None,
        "original_url": url,
        "content_hash": content_hash,
    })

    response = {
        "content_id": content_id,
        "content_hash": content_hash,
        "title": title,
        "overview": overview,
        "total_pages": len(pages),
        "last_page_num": pages[-1]["page_num"],
        "is_comic": False,
        "has_page_images": content["has_page_images"],
        "document_url": f"/document?content_id={content_id}" if is_pdf_link else url,
        "resume_index": saved["page_index"] if saved else None,
        "resume_glossary": saved["glossary"] if saved else {},
        "pages": [
            {"index": p["index"], "title": p["title"], "page_num": p["page_num"], "skip": p["skip"]}
            for p in pages
        ],
    }
    return response, content_hash, content["pdf_bytes"], overview, sorted(skip_indices)


@app.post("/upload-url")
async def upload_url(req: UrlUploadRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(400, "Please provide a link.")

    try:
        await asyncio.to_thread(validate_public_url, url)
    except ValueError as e:
        raise HTTPException(400, str(e))

    response, content_hash, pdf_bytes, overview, skip_indices = await build_content_from_url(url, req.language)
    await asyncio.to_thread(
        save_file_to_library, content_hash, response["title"], None, ".pdf" if pdf_bytes else None, pdf_bytes, url,
        overview, skip_indices
    )
    return response


@app.get("/library")
async def get_library():
    """Every book saved from a previous upload, so the frontend can list
    them without needing the raw file contents."""
    books = await asyncio.to_thread(list_library_books)
    return {"books": books}


@app.get("/library/cover/{content_hash}")
async def library_cover(content_hash: str):
    """A small cover-art thumbnail for the library list — the book's own
    first page for a PDF or comic, generated once and cached from then on.
    404 means there's nothing to show (a text-only book, or generation
    failed), which the frontend treats as "show the placeholder instead,"
    not an error."""
    from fastapi.responses import Response
    thumbnail = await asyncio.to_thread(get_or_create_library_cover, content_hash)
    if thumbnail is None:
        raise HTTPException(404, "No cover available.")
    return Response(content=thumbnail, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


class LibraryOpenRequest(BaseModel):
    content_hash: str
    language: str = "english"


@app.post("/library/open")
async def open_from_library(req: LibraryOpenRequest):
    """Reopen a previously saved book without re-uploading it — pulls the
    saved file (or re-fetches the saved URL) and runs it through the exact
    same pipeline a fresh upload would."""
    record = await asyncio.to_thread(load_library_file, req.content_hash)
    if not record:
        raise HTTPException(404, "That book isn't in your library.")

    # A file-backed entry always has a suffix (set at upload time), even a
    # cached reopen whose file_bytes just weren't pulled from the database
    # this time — file_bytes being None no longer means "nothing was ever
    # saved," only suffix does.
    if record["suffix"] is not None:
        title = record["filename"] or record["title"] or "Untitled"
        response, content_hash, overview, skip_indices, pages = await build_content_from_bytes(
            record["file_bytes"], record["suffix"], title, req.language,
            cached_overview=record["overview"], cached_skip_indices=record["skip_indices"],
            cached_pages=record["pages"], known_content_hash=req.content_hash,
        )
        if record["pages"] is None:
            # First reopen since page-caching existed for this book — now
            # that the breakdown's been computed, save it so every reopen
            # after this one skips re-parsing the file entirely.
            await asyncio.to_thread(
                save_file_to_library, content_hash, title, record["filename"], record["suffix"],
                record["file_bytes"], None, overview, skip_indices, pages,
            )
        return response
    if record["original_url"]:
        response, _, _, _, _ = await build_content_from_url(
            record["original_url"], req.language,
            cached_overview=record["overview"], cached_skip_indices=record["skip_indices"],
        )
        return response
    raise HTTPException(404, "Nothing saved for this book — try uploading it again.")


class FavoriteRequest(BaseModel):
    content_hash: str


@app.post("/library/favorite")
async def favorite_book(req: FavoriteRequest):
    ok = await asyncio.to_thread(set_favorite_book, req.content_hash)
    return {"saved": ok}


@app.get("/library/favorite")
async def get_favorite():
    content_hash = await asyncio.to_thread(get_favorite_book)
    return {"content_hash": content_hash}


@app.post("/library/delete")
async def delete_book(req: FavoriteRequest):
    ok = await asyncio.to_thread(delete_library_book, req.content_hash)
    return {"deleted": ok}


class ExplainRequest(BaseModel):
    content_id: str
    page_indices: list[int]
    mode: str
    summary: str = ""  # rolling "story so far" built up as the user reads
    glossary: dict[str, str] = {}  # invented names/terms/concepts defined so far
    language: str = "english"
    force_refresh: bool = False  # re-explain button — skip the cache, generate fresh


class SummarizeRequest(BaseModel):
    content_id: str
    page_indices: list[int]
    current_summary: str = ""
    glossary: dict[str, str] = {}
    language: str = "english"


@app.post("/explain")
async def explain(req: ExplainRequest, request: Request):
    if req.content_id not in content_store:
        raise HTTPException(404, "Content not found. Please re-upload your file.")

    store = content_store[req.content_id]
    pages = store["pages"]
    overview = store.get("overview", "")

    if not req.page_indices:
        raise HTTPException(400, "No pages given.")
    for idx in req.page_indices:
        if idx < 0 or idx >= len(pages):
            raise HTTPException(400, "Invalid page index.")

    # The previous page is read too (for context), so its text/image needs
    # loading here as well, not just the pages actually being explained.
    first_index = req.page_indices[0]
    load_indices = list(req.page_indices) + ([first_index - 1] if first_index > 0 else [])
    await ensure_pages_loaded(req.content_id, load_indices)

    group = [pages[idx] for idx in req.page_indices]
    first_page = group[0]

    is_comic = bool(first_page.get("image_data"))
    if not is_comic and sum(len(p["text"].strip()) for p in group) < 80:
        raise HTTPException(400, "This page has too little content to explain.")

    mode = req.mode if req.mode in PROMPTS else "medium"
    lang_code = normalize_language(req.language)
    lang_name = LANGUAGE_NAMES[lang_code]

    # Already explained this exact page/mode/language before (any session,
    # any device, even a previous reading of this same book) — reuse it
    # instead of paying to generate it again.
    content_hash = store.get("content_hash", "")
    cache_key = explanation_cache_key(req.page_indices, mode, lang_code)
    cached = (
        await asyncio.to_thread(get_cached_explanation, content_hash, cache_key)
        if content_hash and not req.force_refresh else None
    )
    if cached:
        async def replay_cached():
            yield f"data: {json.dumps({'text': cached})}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(replay_cached(), media_type="text/event-stream")

    # Recap mode gets a quick catch-up every few pages so a long book doesn't
    # lose the reader — based on this group's last page, so it fires on the
    # same physical pages regardless of how many are bundled per request.
    last_index = req.page_indices[-1]
    checkpoint = (last_index + 1) % CHECKPOINT_EVERY_N_PAGES == 0
    system_prompt = build_system_prompt(mode, len(group), lang_name, checkpoint)

    # Build context: book overview → rolling summary → glossary → previous page → current page(s)
    parts = []
    if overview:
        parts.append(f'About this book:\n"""\n{overview}\n"""')
    if req.summary.strip():
        parts.append(f'Story so far:\n"""\n{req.summary.strip()}\n"""')
    if req.glossary:
        glossary_lines = "\n".join(f"- {term}: {definition}" for term, definition in req.glossary.items())
        parts.append(
            'Glossary of invented names, terms, and concepts defined so far:\n"""\n'
            f'{glossary_lines}\n"""\n'
            "If any of these resurface on the current page, briefly remind the reader "
            "what they mean in passing — don't assume they remember a term from way "
            "earlier, the way this glossary does."
        )
    if first_index > 0:
        prev = pages[first_index - 1]
        parts.append(f'Previous page ({prev["title"]}):\n"""\n{prev["text"][:2500]}\n"""')
    if len(group) == 1:
        parts.append(f'Current page ({first_page["title"]}):\n"""\n{first_page["text"]}\n"""')
        parts.append("Walk me through this page.")
    else:
        page_blocks = "\n\n".join(f'Page {p["page_num"]} ({p["title"]}):\n"""\n{p["text"]}\n"""' for p in group)
        parts.append(f"Current pages:\n{page_blocks}")
        if mode in BLEND_MODES:
            parts.append(
                "Walk me through these pages as one continuous scene — blend them into a single "
                "smooth narrative, the same way you'd explain it if this had all just been one page. "
                "Don't treat them as separate pages."
            )
        else:
            parts.append("Walk me through these pages, one at a time, in order.")

    user_msg = "\n\n".join(parts)

    model = "claude-sonnet-4-6" if mode == "long" else "claude-haiku-4-5-20251001"

    # How much Claude is *allowed* to write back is a separate, hard ceiling
    # from any word-count instruction in the prompt — hitting it cuts the
    # reply off mid-sentence with no warning. Scale it up with how many pages
    # are being covered in one go, capped well inside each model's own real
    # output limit so this never turns into a request error instead.
    if model == "claude-sonnet-4-6":
        max_output_tokens = min(6000 * len(group), 32000)
    else:
        max_output_tokens = min(max(4000, 2500 * len(group)), 8000)

    # Build message content — comic pages use vision, text pages use plain text
    if is_comic:
        # Include previous page image + each current page's image, in order
        vision_content = []
        if first_index > 0:
            prev = pages[first_index - 1]
            if prev.get("image_data"):
                vision_content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": prev["media_type"], "data": prev["image_data"]},
                })
                vision_content.append({"type": "text", "text": f"(Previous page — {prev['title']})"})
        for p in group:
            if p.get("image_data"):
                vision_content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": p["media_type"], "data": p["image_data"]},
                })
                if len(group) > 1:
                    vision_content.append({"type": "text", "text": f"(Page {p['page_num']} — {p['title']})"})
        vision_content.append({"type": "text", "text": user_msg})
        message_content = vision_content
    else:
        message_content = user_msg

    async def stream_claude_chunks(result_info: dict):
        async with async_client.messages.stream(
            model=model,
            max_tokens=max_output_tokens,
            system=system_prompt,
            messages=[{"role": "user", "content": message_content}],
            timeout=120.0,
        ) as stream:
            async for text in stream.text_stream:
                # Stop burning API time and server resources the moment the
                # client gives up (navigated away, closed the tab) instead of
                # running the full generation regardless — this is what was
                # piling up under rapid navigation and starving out new
                # requests on a resource-limited instance.
                if await request.is_disconnected():
                    result_info["disconnected"] = True
                    return
                yield text
            final = await stream.get_final_message()
            result_info["cut_off"] = final.stop_reason == "max_tokens"

    async def generate():
        full_text = []
        result_info = {"disconnected": False, "cut_off": False}
        try:
            chunk_source = (
                stream_gemini_chunks(system_prompt, message_content, max_output_tokens, request, result_info)
                if gemini_api_key() else
                stream_claude_chunks(result_info)
            )
            async for text in chunk_source:
                full_text.append(text)
                yield f"data: {json.dumps({'text': text})}\n\n"

            # Even with the scaled-up ceiling above, say so plainly if a
            # reply still ran out of room, instead of silently ending
            # mid-sentence and leaving the reader to wonder what happened.
            if result_info["cut_off"]:
                note = (
                    "\n\n_(This ran longer than expected and got cut off here — "
                    "try fewer pages at a time, or tap re-explain to try again.)_"
                )
                yield f"data: {json.dumps({'text': note})}\n\n"

            # Only cache a complete, successful reply — never a cut-off
            # or interrupted one, or the next person to land on this
            # page would just get served that same broken version.
            if not result_info["disconnected"] and not result_info["cut_off"] and content_hash:
                await asyncio.to_thread(save_cached_explanation, content_hash, cache_key, "".join(full_text))
            yield "data: [DONE]\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@app.post("/summarize")
async def summarize(req: SummarizeRequest):
    """Update the rolling story summary after a page (or several pages, read
    together as one group) is read."""
    if req.content_id not in content_store:
        raise HTTPException(404, "Content not found.")

    pages = content_store[req.content_id]["pages"]

    if not req.page_indices:
        raise HTTPException(400, "No pages given.")
    for idx in req.page_indices:
        if idx < 0 or idx >= len(pages):
            raise HTTPException(400, "Invalid page index.")

    last_index = req.page_indices[-1]
    # The next page's opening words are read below for the teaser, so its
    # text needs loading here too, not just the pages being summarized.
    load_indices = list(req.page_indices) + ([last_index + 1] if last_index + 1 < len(pages) else [])
    await ensure_pages_loaded(req.content_id, load_indices)

    group = [pages[idx] for idx in req.page_indices]
    current = req.current_summary.strip()
    lang_name = LANGUAGE_NAMES[normalize_language(req.language)]

    is_comic = bool(group[0].get("image_data"))
    summary_prefix = f"Current summary:\n{current}\n\n" if current else ""
    coverage = "this page" if len(group) == 1 else f"these {len(group)} pages"

    # The summary and the glossary update used to be two separate Claude
    # calls — and the glossary one ran once per page in the group, not once
    # per request, so a 3-page step cost 4 calls total just for this
    # background bookkeeping, on top of the actual explanation. One combined
    # call asking for both, in a fixed format split back apart below, cuts
    # that down to exactly 1 regardless of how many pages are grouped.
    glossary_context = "\n".join(f"- {term}: {definition}" for term, definition in req.glossary.items()) or "(none yet)"
    instructions = (
        f"Do two separate things, in {lang_name}:\n\n"
        f"1. Write a 2–4 sentence plain, casual summary covering everything up to and including {coverage}. "
        "Keep it casual, focused on the main story thread, written like a quick catch-up for a friend.\n\n"
        f"2. Glossary so far:\n{glossary_context}\n"
        f"List any invented names, places, factions, philosophies, or concepts on {coverage} that a "
        "first-time reader would need defined or reminded of — especially ones central to understanding "
        "later parts of the book. Skip real-world common words, and skip anything already correctly covered "
        "by the glossary above unless its meaning has meaningfully deepened or changed. Keep definitions "
        "purely factual — don't reveal a character's fate, loyalty, or any future plot development that "
        "hasn't happened yet.\n\n"
        "Reply in exactly this format and nothing else:\n"
        "SUMMARY: <the summary, one paragraph>\n"
        "GLOSSARY: <Term: one-sentence definition, one per line — or just the word NONE if there's nothing "
        "new or changed>"
    )

    if is_comic:
        content = []
        for p in group:
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": p["media_type"], "data": p["image_data"]},
            })
        content.append({
            "type": "text",
            "text": (
                f"{summary_prefix}This is comic book page {group[0]['page_num']}."
                if len(group) == 1 else
                f"{summary_prefix}These are comic book pages {group[0]['page_num']}–{group[-1]['page_num']}, in order."
            ) + "\n\n" + instructions,
        })
    else:
        if len(group) == 1:
            pages_blob = f"New page ({group[0]['title']}):\n{group[0]['text'][:2000]}\n\n"
        else:
            pages_blob = "\n\n".join(
                f'Page {p["page_num"]} ({p["title"]}):\n{p["text"][:2000]}' for p in group
            ) + "\n\n"
        content = f"{summary_prefix}{pages_blob}{instructions}"

    if gemini_api_key():
        reply = call_gemini(content, max_tokens=400)
    else:
        msg = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            messages=[{"role": "user", "content": content}],
        )
        reply = msg.content[0].text.strip()

    # Split the two sections back apart — tolerate the model omitting the
    # "SUMMARY:"/"GLOSSARY:" labels themselves, just not the split between them.
    if "GLOSSARY:" in reply:
        summary_part, _, glossary_part = reply.partition("GLOSSARY:")
    else:
        summary_part, glossary_part = reply, ""
    summary_text = summary_part.replace("SUMMARY:", "", 1).strip()
    glossary_part = glossary_part.strip()

    glossary = dict(req.glossary)
    if glossary_part and glossary_part.upper() != "NONE":
        for line in glossary_part.splitlines():
            if ":" not in line:
                continue
            term, _, definition = line.partition(":")
            term = term.strip().lstrip("-•").strip()
            definition = definition.strip()
            if term and definition:
                glossary[term] = definition

    # Peek at the next page so the UI can show a "coming up" teaser
    next_teaser = ""
    if last_index + 1 < len(pages):
        next_text = pages[last_index + 1]["text"]
        next_teaser = " ".join(next_text.split()[:30])

    return {"summary": summary_text, "next_teaser": next_teaser, "glossary": glossary}


class SkimRequest(BaseModel):
    content_id: str
    page_indices: list[int]
    summary: str = ""  # rolling "story so far", just for grounding — not updated by this
    language: str = "english"


@app.post("/skim")
async def skim(req: SkimRequest):
    """A 1-2 sentence gist of just the page(s) currently on screen — not the
    rolling story summary, and nothing here gets saved anywhere. Meant for
    skimming fast: enough to decide whether to actually read this bit or
    skip ahead, nothing more."""
    if req.content_id not in content_store:
        raise HTTPException(404, "Content not found.")

    pages = content_store[req.content_id]["pages"]
    if not req.page_indices:
        raise HTTPException(400, "No pages given.")
    for idx in req.page_indices:
        if idx < 0 or idx >= len(pages):
            raise HTTPException(400, "Invalid page index.")

    await ensure_pages_loaded(req.content_id, req.page_indices)

    group = [pages[idx] for idx in req.page_indices]
    lang_name = LANGUAGE_NAMES[normalize_language(req.language)]
    coverage = "this page" if len(group) == 1 else f"these {len(group)} pages"
    is_comic = bool(group[0].get("image_data"))

    context_prefix = f'Story so far:\n"""\n{req.summary.strip()}\n"""\n\n' if req.summary.strip() else ""

    if is_comic:
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": p["media_type"], "data": p["image_data"]}}
            for p in group
        ]
        content.append({
            "type": "text",
            "text": (
                f"{context_prefix}In 1-2 short, casual {lang_name} sentences, just say what happens on "
                f"{coverage} — enough for someone to decide whether to actually read it or skip ahead. "
                "No setup, no 'on this page' framing, just the gist. Return only those sentences, nothing else."
            ),
        })
    else:
        pages_blob = "\n\n".join(f'Page {p["page_num"]}:\n{p["text"][:2000]}' for p in group)
        content = (
            f"{context_prefix}{pages_blob}\n\n"
            f"In 1-2 short, casual {lang_name} sentences, just say what happens on {coverage} — enough for "
            "someone to decide whether to actually read it or skip ahead. No setup, no 'on this page' "
            "framing, just the gist. Return only those sentences, nothing else."
        )

    if gemini_api_key():
        skim_text = call_gemini(content, max_tokens=100)
    else:
        msg = client.messages.create(model="claude-haiku-4-5-20251001", max_tokens=100, messages=[{"role": "user", "content": content}])
        skim_text = msg.content[0].text.strip()

    return {"summary": skim_text}


DEFAULT_VOICE_ID = "21m00Tcm4TlvDq8ikWAM"  # ElevenLabs "Rachel" (English)
# Set ELEVENLABS_VOICE_ID_ES in your environment to a voice from your own
# ElevenLabs Voice Library for a proper Spanish/Mexican-accented voice —
# falls back to the English default (still intelligible, multilingual model)
# if not configured.
SPANISH_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID_ES", DEFAULT_VOICE_ID)

# Google Cloud's free "Standard" voices — nicer than the browser's built-in
# voice and, within the free monthly character allowance, actually free.
# Override with GOOGLE_TTS_VOICE_EN / GOOGLE_TTS_VOICE_ES if you want a
# different voice from Google's voice list.
GOOGLE_TTS_VOICE_EN = os.getenv("GOOGLE_TTS_VOICE_EN", "en-US-Standard-C")
GOOGLE_TTS_VOICE_ES = os.getenv("GOOGLE_TTS_VOICE_ES", "es-US-Standard-A")


def call_google_tts(text: str, language: str, api_key: str) -> bytes:
    import requests as req_lib
    import base64

    is_spanish = normalize_language(language) == "spanish"
    voice_name = GOOGLE_TTS_VOICE_ES if is_spanish else GOOGLE_TTS_VOICE_EN
    language_code = "es-US" if is_spanish else "en-US"

    r = req_lib.post(
        "https://texttospeech.googleapis.com/v1/text:synthesize",
        params={"key": api_key},
        json={
            "input": {"text": text},
            "voice": {"languageCode": language_code, "name": voice_name},
            "audioConfig": {"audioEncoding": "MP3"},
        },
        timeout=30,
    )
    if not r.ok:
        raise Exception(f"Google TTS {r.status_code}: {r.text}")
    return base64.b64decode(r.json()["audioContent"])


class TTSRequest(BaseModel):
    text: str = ""           # explanation text (sent from frontend)
    content_id: str = ""     # for reading raw page text
    page_index: int = -1     # for reading raw page text
    language: str = "english"
    voice_id: str = ""       # explicit override; empty = pick by language


@app.get("/tts/available")
async def tts_available():
    """Lets the frontend silently switch to the better server-side voice the
    moment a key is configured, with zero further changes on the user's end."""
    return {"available": bool(os.getenv("GOOGLE_TTS_API_KEY") or os.getenv("ELEVENLABS_API_KEY"))}


@app.post("/tts")
async def text_to_speech(req: TTSRequest):
    from fastapi.responses import Response

    # Get the text to speak (shared regardless of which provider ends up handling it)
    if req.text.strip():
        text = req.text.strip()[:4500]
    elif req.content_id and req.page_index >= 0:
        store = content_store.get(req.content_id)
        if not store:
            raise HTTPException(404, "Content not found.")
        if req.page_index >= len(store["pages"]):
            raise HTTPException(400, "Invalid page index.")
        text = store["pages"][req.page_index]["text"][:4500]
    else:
        raise HTTPException(400, "Provide either text or content_id + page_index.")

    google_key = os.getenv("GOOGLE_TTS_API_KEY", "")
    if google_key:
        try:
            audio_bytes = await asyncio.to_thread(call_google_tts, text, req.language, google_key)
        except Exception as e:
            raise HTTPException(502, f"Google TTS error: {e}")
        return Response(content=audio_bytes, media_type="audio/mpeg")

    api_key = os.getenv("ELEVENLABS_API_KEY", "")
    if not api_key:
        raise HTTPException(500, "Neither GOOGLE_TTS_API_KEY nor ELEVENLABS_API_KEY is set. Add one to your environment variables.")

    voice_id = req.voice_id or (
        SPANISH_VOICE_ID if normalize_language(req.language) == "spanish" else DEFAULT_VOICE_ID
    )

    def call_elevenlabs():
        import requests as req_lib
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
        r = req_lib.post(
            url,
            headers={"xi-api-key": api_key, "Content-Type": "application/json"},
            json={
                "text": text,
                "model_id": "eleven_turbo_v2_5",
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
            },
            timeout=30,
        )
        if not r.ok:
            raise Exception(f"ElevenLabs {r.status_code}: {r.text}")
        r.raise_for_status()
        return r.content

    try:
        audio_bytes = await asyncio.to_thread(call_elevenlabs)
    except Exception as e:
        raise HTTPException(502, f"ElevenLabs error: {e}")

    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.get("/document")
async def get_document(content_id: str):
    import re
    from fastapi.responses import Response, PlainTextResponse, HTMLResponse

    store = content_store.get(content_id)
    if not store:
        raise HTTPException(404, "Content not found.")

    safe_title = re.sub(r'[^\w\-. ]', '_', store.get("title") or "document") or "document"

    if store.get("pdf_bytes"):
        filename = safe_title if safe_title.lower().endswith(".pdf") else f"{safe_title}.pdf"
        return Response(
            content=store["pdf_bytes"],
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    if store.get("raw_text") is not None:
        return PlainTextResponse(store["raw_text"])

    pages = store["pages"]
    # Page 0's metadata alone doesn't say whether this is a comic — that
    # lives in the image data, which a reopened book may not have loaded
    # yet (see ensure_pages_loaded).
    if pages:
        await ensure_pages_loaded(content_id, [0])

    if pages and pages[0].get("image_data"):
        imgs = "".join(
            f'<img src="/page-image?content_id={content_id}&page_index={p["index"]}" '
            f'style="display:block;width:100%;max-width:900px;margin:0 auto;" />'
            for p in pages
        )
        html = (
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            f"<title>{safe_title}</title>"
            "<style>body{background:#111;margin:0;padding:0;}</style></head>"
            f"<body>{imgs}</body></html>"
        )
        return HTMLResponse(html)

    # A plain text book, reopened from the library — its pages carry only
    # metadata until actually read (see ensure_pages_loaded), so raw_text
    # was never built up front. Tapping "Open" is a deliberate "show me
    # everything" action, so — unlike normal reading — it's fine to pull
    # every page's text in one go here, just this once, and remember it for
    # the rest of this session.
    content_hash = store.get("content_hash")
    if pages and content_hash:
        all_indices = list(range(len(pages)))
        await ensure_pages_loaded(content_id, all_indices, prefetch_ahead=0)
        if all("text" in p for p in pages):
            raw_text = "\n\n".join(p["text"] for p in pages)
            store["raw_text"] = raw_text
            return PlainTextResponse(raw_text)

    raise HTTPException(404, "No full document available for this content.")


@app.get("/page-image")
async def get_page_image(content_id: str, page_index: int):
    from fastapi.responses import Response
    store = content_store.get(content_id)
    if not store:
        raise HTTPException(404, "Content not found.")
    pages = store["pages"]
    if page_index < 0 or page_index >= len(pages):
        raise HTTPException(400, "Invalid page index.")
    await ensure_pages_loaded(content_id, [page_index])
    page = pages[page_index]

    if page.get("image_data"):
        import base64
        image_bytes = base64.b64decode(page["image_data"])
        return Response(content=image_bytes, media_type=page.get("media_type", "image/jpeg"))

    pdf_bytes = store.get("pdf_bytes")
    if pdf_bytes:
        # Rendering a PDF page is CPU-heavy; cache it per content so flipping
        # back and forth between pages (or opening the same page twice)
        # doesn't re-render it from scratch every single time.
        image_cache = store.setdefault("rendered_image_cache", {})
        image_bytes = image_cache.get(page_index)
        if image_bytes is None:
            try:
                image_bytes = await asyncio.to_thread(render_pdf_page_image, pdf_bytes, page["page_num"])
            except Exception as e:
                raise HTTPException(500, f"Could not render page image: {e}")
            image_cache[page_index] = image_bytes
        return Response(content=image_bytes, media_type="image/jpeg")

    raise HTTPException(404, "This page has no image.")


@app.get("/page-text")
async def get_page_text(content_id: str, page_index: int):
    store = content_store.get(content_id)
    if not store:
        raise HTTPException(404, "Content not found.")
    pages = store["pages"]
    if page_index < 0 or page_index >= len(pages):
        raise HTTPException(400, "Invalid page index.")
    await ensure_pages_loaded(content_id, [page_index])
    return {"text": pages[page_index]["text"]}


class ProgressRequest(BaseModel):
    content_id: str
    page_index: int
    glossary: dict[str, str] = {}


@app.post("/progress")
async def save_reading_progress(req: ProgressRequest):
    """Remember the current page and glossary for this book so it can be
    resumed on any device. Best-effort — silently does nothing if there's no
    database configured or it's briefly unreachable, since this is a
    nice-to-have, not something that should ever block reading."""
    store = content_store.get(req.content_id)
    if not store or not store.get("content_hash"):
        return {"saved": False}
    saved = await asyncio.to_thread(
        save_progress, store["content_hash"], store.get("title") or "", req.page_index, req.glossary
    )
    return {"saved": saved}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/debug-key")
async def debug_key():
    def preview(key: str) -> dict:
        if not key:
            return {"key_set": False, "preview": ""}
        return {"key_set": True, "preview": key[:8] + "..." + key[-4:]}
    return {
        "google_tts":  preview(os.getenv("GOOGLE_TTS_API_KEY", "")),
        "elevenlabs":  preview(os.getenv("ELEVENLABS_API_KEY", "")),
        "gemini":      preview(os.getenv("GEMINI_API_KEY", "")),
        "gemini_model": GEMINI_MODEL,
    }


@app.get("/debug-covers")
async def debug_covers():
    """Same diagnostic as /debug-cover/{hash}, but for every library book at
    once — no need to look up a content_hash first."""
    books = await asyncio.to_thread(list_library_books)
    results = []
    for b in books:
        results.append(await debug_cover(b["content_hash"]))
    return {"books": results}


@app.get("/debug-cover/{content_hash}")
async def debug_cover(content_hash: str):
    """Temporary diagnostic — cover generation swallows its own errors (a
    failed cover should fall back to the placeholder, not break the library
    list), so this is a way to actually see why one failed, from outside a
    live server there's no direct database access to."""
    def _run():
        conn = get_db_connection()
        if not conn:
            return {"error": "No database connection."}
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT cover_image, file_bytes, suffix, title FROM reading_progress WHERE content_hash = %s",
                    (content_hash,),
                )
                row = cur.fetchone()
                if not row:
                    return {"row_found": False}
                cover_image, file_bytes, suffix, title = row
                info = {
                    "row_found": True,
                    "title": title,
                    "suffix": suffix,
                    "file_bytes_len": len(file_bytes) if file_bytes else None,
                    "already_cached": cover_image is not None,
                    "cached_len": len(cover_image) if cover_image else None,
                }
                if cover_image is None and file_bytes:
                    try:
                        thumb = generate_cover_thumbnail(bytes(file_bytes), suffix)
                        info["generation_result"] = "success" if thumb else "returned None (unsupported suffix or empty result)"
                        info["generated_len"] = len(thumb) if thumb else None
                    except Exception as e:
                        import traceback
                        info["generation_result"] = "exception"
                        info["generation_error"] = f"{type(e).__name__}: {e}"
                        info["traceback"] = traceback.format_exc()
                return info
        except Exception as e:
            return {"error": str(e)}
        finally:
            conn.close()
    return await asyncio.to_thread(_run)


app.mount("/", StaticFiles(directory="static", html=True), name="static")
