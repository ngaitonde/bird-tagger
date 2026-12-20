"""Bird Tagger: open a picture (upload, web link or Nextcloud), get bird tag suggestions
from Claude, and save the ones you pick into the image's standard keyword fields."""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from . import detector, imaging, remote
from .ebird import EBird
from .sessions import COOKIE, INSECURE, MAX_AGE, SessionStore

log = logging.getLogger("bird-tagger")
logging.basicConfig(level=logging.INFO)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
IMAGES = DATA_DIR / "images"
COLLECTIONS = DATA_DIR / "collections"
for p in (IMAGES, COLLECTIONS):
    p.mkdir(parents=True, exist_ok=True)
# Signing in to Nextcloud (Login Flow v2) and opening links (web images, Nextcloud files, folders
# and share links) are switched off for now: set NEXTCLOUD_LOGIN=1 to turn them back on.
NEXTCLOUD_LOGIN = os.environ.get("NEXTCLOUD_LOGIN") == "1"
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,40}$")
REMOTE_KINDS = {"nextcloud", "share", "share-legacy"}  # cached copies of files living elsewhere

sessions = SessionStore(DATA_DIR / "sessions.json")
ebird = EBird(DATA_DIR)
ebird.start()
app = FastAPI(title="Bird Tagger")

if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
    log.warning(
        "ANTHROPIC_API_KEY is not set: bird detection will fail. Put ANTHROPIC_API_KEY=... "
        "in a .env file next to docker-compose.yml and restart."
    )


# ---------------------------------------------------------------- session + CSRF


@app.middleware("http")
async def session_middleware(request: Request, call_next):
    # Refuse state-changing requests sent by other websites.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        hosts = {request.headers.get("host"), *(request.headers.get("x-forwarded-host") or "").split(",")}
        if origin and urlsplit(origin).netloc not in {h.strip() for h in hosts if h}:
            return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
    sid = request.cookies.get(COOKIE, "")
    new = len(sid) < 32
    if new:
        sid = sessions.new_id()
    request.state.sid = sid
    response = await call_next(request)
    if new:
        response.set_cookie(COOKIE, sid, max_age=MAX_AGE, path="/", httponly=True,
                            secure=not INSECURE, samesite="lax")
    return response


def _sid(request: Request) -> str:
    return request.state.sid


# ---------------------------------------------------------------- storage helpers


def _meta(d: Path) -> dict:
    return json.loads((d / "meta.json").read_text())


def _save_meta(d: Path, meta: dict) -> None:
    tmp = d / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=2))
    tmp.replace(d / "meta.json")


def _visible(meta: dict, sid: str) -> bool:
    # Pictures belong only to the browser session that added them. Pictures with no
    # owner (uploads made before sessions existed) are visible to no one.
    owner = meta.get("owner")
    return isinstance(owner, str) and bool(sid) and secrets.compare_digest(owner, sid)


def _dir(image_id: str, sid: str) -> Path:
    if not ID_RE.match(image_id):
        raise HTTPException(404, "Image not found")
    d = IMAGES / image_id
    if not (d / "meta.json").exists() or not _visible(_meta(d), sid):
        raise HTTPException(404, "Image not found")
    return d


def _safe_name(name: str) -> str:
    name = Path(name or "image").name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    stem = re.sub(r"[^\w.\- ]+", "_", stem).strip(" .") or "image"
    ext = re.sub(r"[^\w]+", "", ext).lower()[:10]
    if ext == "xmp":  # would collide with the sidecar
        ext = "xmp_"
    return f"{stem[:100]}.{ext}" if ext else stem[:100]


def _public(image_id: str, d: Path, meta: dict) -> dict:
    original = d / meta["file"]
    sidecar = imaging.sidecar_path(original)
    src = meta.get("remote")
    analysis = _analysis(meta)
    tags = imaging.read_tags(original)
    names = tags + [t["tag"] for b in (analysis or {}).get("birds", []) for t in b.get("tags", [])]
    return {
        "id": image_id,
        "name": meta["original_name"],
        "uploaded": meta["uploaded"],
        "preview_url": f"/api/images/{image_id}/preview",
        "full_url": f"/api/images/{image_id}/full",
        "download_url": f"/api/images/{image_id}/file",
        "sidecar_url": f"/api/images/{image_id}/sidecar" if sidecar.exists() else None,
        "tags_embedded": imaging.embeds_tags(original),
        "analysis": analysis,
        "analysis_error": meta.get("analysis_error"),
        "tags": tags,
        "ebird": ebird.links(names),  # {tag: eBird species page}
        "counts": imaging.parse_counts(imaging.read_caption(original)),
        "source": {
            "kind": src["kind"],
            "host": urlsplit(src["url"]).netloc,
            "writable": src["kind"] in REMOTE_KINDS and src.get("writable", False),
        } if src else {"kind": "upload", "writable": False},
    }


def _preview_size(d: Path, meta: dict) -> tuple[int, int]:
    if "preview_size" not in meta:
        with Image.open(d / "preview.jpg") as img:
            meta["preview_size"] = list(img.size)
    return tuple(meta["preview_size"])


def _analysis(meta: dict) -> dict | None:
    a = meta.get("analysis")
    if a and "birds" not in a:  # made before bounding boxes existed
        tags = a.get("tags", [])
        a = {"summary": a.get("summary", ""), "outdated": True,
             "birds": [{"id": 1, "label": "", "box": None, "tags": tags}] if tags else []}
    for b in (a or {}).get("birds", []):
        b.setdefault("count", 1)
    return a


async def _analyze(image_id: str, d: Path, meta: dict) -> None:
    try:
        width, height = _preview_size(d, meta)
        meta["analysis"] = await run_in_threadpool(
            detector.detect_birds, (d / "preview.jpg").read_bytes(), width, height
        )
        meta.pop("analysis_error", None)
    except detector.DetectionError as e:
        meta["analysis_error"] = str(e)
    except Exception:
        log.exception("analysis failed for %s", image_id)
        meta["analysis_error"] = "Something went wrong while analysing the picture."
    _save_meta(d, meta)


def _make_preview(d: Path, name: str) -> None:
    try:
        preview = imaging.make_preview(d / name)
    except imaging.NotAnImage as e:
        log.info("rejected %s: %s", name, e)
        raise HTTPException(415, "That file doesn't look like an image I can read.")
    (d / "preview.jpg").write_bytes(preview)
    with Image.open(d / "preview.jpg") as img:
        return list(img.size)


# ---------------------------------------------------------------- uploads


@app.post("/api/images")
async def upload(request: Request, file: UploadFile):
    image_id = secrets.token_urlsafe(12)
    d = IMAGES / image_id
    d.mkdir()
    name = _safe_name(file.filename or "image")
    dest = d / name
    size = 0
    with dest.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD:
                out.close()
                _rmtree(d)
                raise HTTPException(413, f"File is larger than {MAX_UPLOAD // 1024 // 1024} MB")
            out.write(chunk)
    if size == 0:
        _rmtree(d)
        raise HTTPException(400, "The file is empty")
    try:
        preview_size = await run_in_threadpool(_make_preview, d, name)
    except HTTPException:
        _rmtree(d)
        raise
    meta = {"file": name, "original_name": file.filename or name, "uploaded": time.time(),
            "owner": _sid(request), "preview_size": preview_size}
    _save_meta(d, meta)
    await _analyze(image_id, d, meta)
    return _public(image_id, d, meta)


# ---------------------------------------------------------------- Nextcloud sign-in


def _conn(sid: str) -> dict | None:
    return sessions.nextcloud(sid) if NEXTCLOUD_LOGIN else None


def _require_login_enabled():
    if not NEXTCLOUD_LOGIN:
        raise HTTPException(404, "Nextcloud sign-in is switched off")


def _require_links_enabled():
    if not NEXTCLOUD_LOGIN:
        raise HTTPException(404, "Opening links is switched off")


def _nc_status(sid: str) -> dict:
    s = sessions.get(sid)
    conn, pending = s.get("nextcloud"), s.get("nc_pending")
    if pending and pending["expires"] < time.time():
        pending = None
    if not NEXTCLOUD_LOGIN:
        return {"enabled": False, "connected": False, "server": "", "user": None, "pending": False}
    return {
        "enabled": True,
        "connected": bool(conn),
        "server": conn["server"] if conn else (s.get("nc_server") or ""),
        "user": conn["login"] if conn else None,
        "pending": bool(pending),
    }


@app.get("/api/nextcloud")
def nextcloud_status(request: Request):
    return _nc_status(_sid(request))


class LoginIn(BaseModel):
    server: str = Field(max_length=500)


@app.post("/api/nextcloud/login")
async def nextcloud_login(request: Request, body: LoginIn):
    _require_login_enabled()
    sid = _sid(request)
    try:
        server = remote.normalize_server(body.server)
        flow = await run_in_threadpool(remote.login_start, server)
    except remote.RemoteError as e:
        raise HTTPException(400, str(e))
    sessions.update(sid, nc_server=server, nc_pending={
        "server": server, "token": flow["token"], "endpoint": flow["endpoint"],
        "expires": time.time() + 20 * 60})
    return {"login_url": flow["login_url"]}


@app.post("/api/nextcloud/poll")
async def nextcloud_poll(request: Request):
    _require_login_enabled()
    sid = _sid(request)
    pending = sessions.get(sid).get("nc_pending")
    if pending and pending["expires"] >= time.time():
        try:
            result = await run_in_threadpool(remote.login_poll, pending["server"],
                                             pending["endpoint"], pending["token"])
        except remote.RemoteError as e:
            sessions.update(sid, nc_pending=None)
            raise HTTPException(400, str(e))
        if result:
            sessions.update(sid, nextcloud=result, nc_pending=None, nc_server=result["server"])
            log.info("session connected to Nextcloud %s", urlsplit(result["server"]).netloc)
    return _nc_status(sid)


@app.delete("/api/nextcloud")
async def nextcloud_logout(request: Request):
    sid = _sid(request)
    conn = sessions.nextcloud(sid)  # works even while sign-in is switched off, to clean up
    if conn:
        try:
            await run_in_threadpool(remote.revoke, conn)  # removes the app password in Nextcloud
        except remote.RemoteError:
            log.info("couldn't revoke app password; removing it locally anyway")
    sessions.update(sid, nextcloud=None, nc_pending=None)
    # Drop the cached copies of this session's Nextcloud files.
    for d in IMAGES.iterdir():
        try:
            m = _meta(d)
        except (OSError, ValueError):
            continue
        if m.get("owner") == sid and (m.get("remote") or {}).get("kind") in REMOTE_KINDS:
            _rmtree(d)
    return _nc_status(sid)


# ---------------------------------------------------------------- opening URLs


class OpenIn(BaseModel):
    url: str = Field(max_length=4000)


def _collection_path(cid: str) -> Path:
    if not ID_RE.match(cid):
        raise HTTPException(404, "Not found")
    return COLLECTIONS / f"{cid}.json"


def _load_collection(cid: str, sid: str) -> dict:
    path = _collection_path(cid)
    if not path.exists():
        raise HTTPException(404, "This folder link has expired. Open it again.")
    col = json.loads(path.read_text())
    if col["owner"] != sid:
        raise HTTPException(404, "Not found")
    return col


def _collection_public(cid: str, col: dict) -> dict:
    return {"id": cid, "type": col["type"], "name": col["name"], "url": col["url"],
            "count": len(col["items"]), "truncated": col.get("truncated", False),
            "items": [{"name": it["name"]} for it in col["items"]]}


@app.post("/api/open")
async def open_url(request: Request, body: OpenIn):
    _require_links_enabled()
    sid = _sid(request)
    try:
        result = await run_in_threadpool(remote.open_url, body.url, _conn(sid))
    except remote.RemoteError as e:
        raise HTTPException(400, str(e))
    cid = secrets.token_urlsafe(12)
    col = {"owner": sid, "url": body.url.strip(), "created": time.time(), "type": result["type"],
           "name": result.get("name") or result["items"][0]["name"], "items": result["items"],
           "truncated": result.get("truncated", False)}
    _collection_path(cid).write_text(json.dumps(col))
    return _collection_public(cid, col)


@app.get("/api/collections/{cid}")
def get_collection(request: Request, cid: str):
    _require_links_enabled()
    return _collection_public(cid, _load_collection(cid, _sid(request)))


_import_locks: dict[str, threading.Lock] = {}
_import_locks_guard = threading.Lock()


def _cache_id(sid: str, url: str) -> str:
    return "r" + hashlib.sha256(f"{sid}\n{url}".encode()).hexdigest()[:30]


def _local_name(item: dict, hint: str | None, content_type: str) -> str:
    """A file name with the right extension: exiftool and the decoders go by it."""
    for candidate in (item["name"], hint or ""):
        if "." in candidate and candidate.rsplit(".", 1)[1].lower() in remote.IMAGE_EXTENSIONS:
            return _safe_name(candidate)
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) if content_type else None
    return _safe_name((hint or item["name"]) + (ext or ""))


def _import(sid: str, item: dict) -> tuple[str, Path, dict]:
    """Download a remote picture into the local cache (once per version) and preview it."""
    image_id = _cache_id(sid, item["url"])
    with _import_locks_guard:
        lock = _import_locks.setdefault(image_id, threading.Lock())
    with lock:
        d = IMAGES / image_id
        if (d / "meta.json").exists():
            meta = _meta(d)
            # Versions we know this copy matches: what was downloaded, plus each version
            # our own tag saves created (the folder listing may predate those saves).
            known = set(meta["remote"].get("known_etags", [])) | {meta["remote"].get("etag")}
            if item["kind"] == "url" or (item.get("etag") and item["etag"] in known):
                return image_id, d, meta
        conn = _conn(sid)
        with tempfile.TemporaryDirectory(dir=IMAGES) as tmp:
            tmp = Path(tmp)
            try:
                dl = remote.download(item, conn, tmp / "download")
            except remote.RemoteError as e:
                raise HTTPException(400, str(e))
            name = _local_name(item, dl["filename"], dl["content_type"])
            (tmp / "download").rename(tmp / name)
            if not imaging.embeds_tags(tmp / name) and item["kind"] in REMOTE_KINDS:
                remote.download_sidecar(item, conn, imaging.sidecar_path(tmp / name))
            preview_size = _make_preview(tmp, name)
            meta = {"file": name, "original_name": dl["filename"] or item["name"], "uploaded": time.time(),
                    "owner": sid, "preview_size": preview_size,
                    "remote": {**item, "etag": dl["etag"] or item.get("etag", ""),
                               "known_etags": [e for e in {dl["etag"], item.get("etag", "")} if e]}}
            _save_meta(tmp, meta)
            if d.exists():
                shutil.rmtree(d)
            tmp.rename(d)
            tmp.mkdir()  # so TemporaryDirectory's cleanup finds something to remove
        return image_id, d, meta


@app.post("/api/collections/{cid}/items/{index}")
async def open_item(request: Request, cid: str, index: int):
    _require_links_enabled()
    sid = _sid(request)
    col = _load_collection(cid, sid)
    if not 0 <= index < len(col["items"]):
        raise HTTPException(404, "No such picture in this folder")
    image_id, d, meta = await run_in_threadpool(_import, sid, col["items"][index])
    return _public(image_id, d, meta)


# ---------------------------------------------------------------- pictures


@app.post("/api/images/{image_id}/analyze")
async def reanalyze(request: Request, image_id: str):
    d = _dir(image_id, _sid(request))
    meta = _meta(d)
    await _analyze(image_id, d, meta)
    return _public(image_id, d, meta)


def _in_recent(meta: dict) -> bool:
    return (meta.get("remote") or {}).get("kind") not in REMOTE_KINDS


@app.get("/api/images")
def recent(request: Request, limit: int = 24):
    sid = _sid(request)
    items = []
    for d in IMAGES.iterdir():
        try:
            m = _meta(d)
        except (OSError, ValueError):
            continue
        if _visible(m, sid) and _in_recent(m):
            items.append({"id": d.name, "name": m["original_name"], "uploaded": m["uploaded"],
                          "preview_url": f"/api/images/{d.name}/preview"})
    items.sort(key=lambda x: x["uploaded"], reverse=True)
    return items[: max(1, min(limit, 200))]


@app.get("/api/images/{image_id}")
def get_image(request: Request, image_id: str):
    d = _dir(image_id, _sid(request))
    return _public(image_id, d, _meta(d))


class TagsIn(BaseModel):
    tags: list[str] = Field(max_length=200)
    # Bird counts for some of the tags, e.g. {"Wood Sandpiper": 10}; kept in the caption.
    counts: dict[str, int] | None = Field(default=None, max_length=200)


def _caption_for(path: Path, tags: list[str], counts: dict[str, int] | None) -> str | None:
    """The new caption: earlier counts updated with `counts`, kept only for tags still
    on the image. None when the caption doesn't need to change."""
    old = imaging.read_caption(path)
    merged = {k.lower(): (k, n) for k, n in imaging.parse_counts(old).items()}
    for k, n in (counts or {}).items():
        k = " ".join(k.split())[:64]
        if k:
            merged[k.lower()] = (k, min(max(int(n), 1), 9999))
    wanted = {t.lower(): t for t in tags}
    # A single bird needs no count: only groups go in the caption.
    final = {wanted[key]: n for key, (_, n) in merged.items() if key in wanted and n > 1}
    new = imaging.caption_with_counts(old, final)
    return None if new == old.strip() else new


def _save_tags(sid: str, d: Path, meta: dict, tags: list[str], counts: dict[str, int] | None = None) -> dict:
    """Write tags into the local copy; for Nextcloud files, save the result back there."""
    local = d / meta["file"]
    caption = _caption_for(local, tags, counts)
    src = meta.get("remote")
    if not src or src["kind"] not in REMOTE_KINDS:
        return {**imaging.write_tags(local, tags, caption), "saved_to": "local"}
    if not src.get("writable"):
        result = imaging.write_tags(local, tags, caption)
        return {**result, "saved_to": "local",
                "note": "This picture is read-only in Nextcloud, so the tags were saved to a copy here. "
                        "Use “Download tagged image” to get it."}

    conn = _conn(sid)
    with tempfile.TemporaryDirectory(dir=d) as tmp:
        work = Path(tmp) / meta["file"]
        shutil.copy2(local, work)
        side_local = imaging.sidecar_path(local)
        if side_local.exists():
            shutil.copy2(side_local, imaging.sidecar_path(work))
        result = imaging.write_tags(work, tags, caption)
        if result["location"] == "embedded":
            try:
                new_etag = remote.upload(src, conn, work, etag=src.get("etag"))
            except remote.RemoteError as e:
                if e.conflict:  # make the next open download the newer version
                    src["etag"], src["known_etags"] = "", []
                    meta["remote"] = src
                    _save_meta(d, meta)
                raise
            shutil.move(work, local)
            src["etag"] = new_etag or src.get("etag", "")
            src["known_etags"] = list({*src.get("known_etags", []), src["etag"]})
        else:
            remote.upload(src, conn, imaging.sidecar_path(work), url=remote.sidecar_url(src))
            shutil.move(imaging.sidecar_path(work), side_local)
    meta["remote"] = src
    _save_meta(d, meta)
    return {**result, "saved_to": "nextcloud"}


@app.put("/api/images/{image_id}/tags")
async def set_tags(request: Request, image_id: str, body: TagsIn):
    sid = _sid(request)
    d = _dir(image_id, sid)
    meta = _meta(d)
    clean: list[str] = []
    for t in body.tags:
        t = " ".join(t.split())[:64]
        if t and t.lower() not in {c.lower() for c in clean}:
            clean.append(t)
    try:
        written = await run_in_threadpool(_save_tags, sid, d, meta, clean, body.counts)
    except remote.RemoteError as e:
        raise HTTPException(409, {"message": str(e), "reload": e.conflict})
    except RuntimeError as e:
        log.warning("tag write failed for %s: %s", image_id, e)
        raise HTTPException(500, "Couldn't write tags into this file.")
    result = _public(image_id, d, _meta(d))
    result["written"] = written
    return result


@app.get("/api/images/{image_id}/preview")
def preview(request: Request, image_id: str):
    return FileResponse(_dir(image_id, _sid(request)) / "preview.jpg", media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=60"})


def _full_view(d: Path, meta: dict) -> Path:
    path = d / "full.jpg"
    if not path.exists():
        data = imaging.make_preview(d / meta["file"], full=True)
        tmp = d / "full.jpg.tmp"
        tmp.write_bytes(data)
        tmp.replace(path)
    return path


@app.get("/api/images/{image_id}/full")
async def full_view(request: Request, image_id: str):
    """Full-resolution JPEG for zooming in (made on first request, then kept)."""
    d = _dir(image_id, _sid(request))
    try:
        path = await run_in_threadpool(_full_view, d, _meta(d))
    except imaging.NotAnImage:
        raise HTTPException(415, "Couldn't make a full-size view of this picture")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/images/{image_id}/file")
def original(request: Request, image_id: str):
    d = _dir(image_id, _sid(request))
    meta = _meta(d)
    return FileResponse(d / meta["file"], filename=_tagged_name(meta["file"]))


def _tagged_name(name: str) -> str:
    """Download name: photo.jpg -> photo_tagged.jpg."""
    p = Path(name)
    return f"{p.stem}_tagged{p.suffix}"


@app.get("/api/images/{image_id}/sidecar")
def sidecar(request: Request, image_id: str):
    d = _dir(image_id, _sid(request))
    path = imaging.sidecar_path(d / _meta(d)["file"])
    if not path.exists():
        raise HTTPException(404, "No sidecar for this image")
    return FileResponse(path, filename=_tagged_name(path.name), media_type="application/rdf+xml")


@app.delete("/api/images/{image_id}")
def delete_image(request: Request, image_id: str):
    d = _dir(image_id, _sid(request))
    shutil.rmtree(d)
    return {"deleted": [image_id]}


@app.delete("/api/images")
def delete_all(request: Request):
    """Delete everything in this browser's "Recent uploads" list."""
    sid = _sid(request)
    deleted = []
    for d in IMAGES.iterdir():
        try:
            m = _meta(d)
        except (OSError, ValueError):
            continue
        if _visible(m, sid) and _in_recent(m):
            shutil.rmtree(d)
            deleted.append(d.name)
    return {"deleted": deleted}


@app.get("/healthz")
def healthz():
    return {"ok": True}


def _rmtree(d: Path) -> None:
    shutil.rmtree(d, ignore_errors=True)


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
