"""Bird Tagger: upload a picture, get bird tag suggestions from Claude, save the ones you pick."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import detector, imaging

log = logging.getLogger("bird-tagger")
logging.basicConfig(level=logging.INFO)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
IMAGES = DATA_DIR / "images"
IMAGES.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,40}$")

app = FastAPI(title="Bird Tagger")


# ---------------------------------------------------------------- storage helpers


def _dir(image_id: str) -> Path:
    if not ID_RE.match(image_id):
        raise HTTPException(404, "Image not found")
    d = IMAGES / image_id
    if not (d / "meta.json").exists():
        raise HTTPException(404, "Image not found")
    return d


def _meta(d: Path) -> dict:
    return json.loads((d / "meta.json").read_text())


def _save_meta(d: Path, meta: dict) -> None:
    tmp = d / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=2))
    tmp.replace(d / "meta.json")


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
    return {
        "id": image_id,
        "name": meta["original_name"],
        "uploaded": meta["uploaded"],
        "preview_url": f"/api/images/{image_id}/preview",
        "download_url": f"/api/images/{image_id}/file",
        "sidecar_url": f"/api/images/{image_id}/sidecar" if sidecar.exists() else None,
        "tags_embedded": imaging.embeds_tags(original),
        "analysis": meta.get("analysis"),
        "analysis_error": meta.get("analysis_error"),
        "tags": imaging.read_tags(original),
    }


async def _analyze(image_id: str, d: Path, meta: dict) -> None:
    try:
        meta["analysis"] = await run_in_threadpool(
            detector.detect_birds, (d / "preview.jpg").read_bytes()
        )
        meta.pop("analysis_error", None)
    except detector.DetectionError as e:
        meta["analysis_error"] = str(e)
    except Exception:
        log.exception("analysis failed for %s", image_id)
        meta["analysis_error"] = "Something went wrong while analysing the picture."
    _save_meta(d, meta)


# ---------------------------------------------------------------- API


@app.post("/api/images")
async def upload(file: UploadFile):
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
        preview = await run_in_threadpool(imaging.make_preview, dest)
    except imaging.NotAnImage as e:
        log.info("rejected %s: %s", name, e)
        _rmtree(d)
        raise HTTPException(415, "That file doesn't look like an image I can read.")
    (d / "preview.jpg").write_bytes(preview)

    meta = {"file": name, "original_name": file.filename or name, "uploaded": time.time()}
    _save_meta(d, meta)
    await _analyze(image_id, d, meta)
    return _public(image_id, d, meta)


@app.post("/api/images/{image_id}/analyze")
async def reanalyze(image_id: str):
    d = _dir(image_id)
    meta = _meta(d)
    await _analyze(image_id, d, meta)
    return _public(image_id, d, meta)


@app.get("/api/images")
def recent(limit: int = 24):
    items = []
    for d in IMAGES.iterdir():
        if (d / "meta.json").exists():
            m = _meta(d)
            items.append({"id": d.name, "name": m["original_name"], "uploaded": m["uploaded"],
                          "preview_url": f"/api/images/{d.name}/preview"})
    items.sort(key=lambda x: x["uploaded"], reverse=True)
    return items[: max(1, min(limit, 200))]


@app.get("/api/images/{image_id}")
def get_image(image_id: str):
    d = _dir(image_id)
    return _public(image_id, d, _meta(d))


class TagsIn(BaseModel):
    tags: list[str] = Field(max_length=200)


@app.put("/api/images/{image_id}/tags")
async def set_tags(image_id: str, body: TagsIn):
    d = _dir(image_id)
    meta = _meta(d)
    clean: list[str] = []
    for t in body.tags:
        t = " ".join(t.split())[:64]
        if t and t.lower() not in {c.lower() for c in clean}:
            clean.append(t)
    try:
        written = await run_in_threadpool(imaging.write_tags, d / meta["file"], clean)
    except RuntimeError as e:
        log.warning("tag write failed for %s: %s", image_id, e)
        raise HTTPException(500, "Couldn't write tags into this file.")
    result = _public(image_id, d, meta)
    result["written"] = written
    return result


@app.get("/api/images/{image_id}/preview")
def preview(image_id: str):
    return FileResponse(_dir(image_id) / "preview.jpg", media_type="image/jpeg")


@app.get("/api/images/{image_id}/file")
def original(image_id: str):
    d = _dir(image_id)
    meta = _meta(d)
    return FileResponse(d / meta["file"], filename=meta["file"])


@app.get("/api/images/{image_id}/sidecar")
def sidecar(image_id: str):
    d = _dir(image_id)
    path = imaging.sidecar_path(d / _meta(d)["file"])
    if not path.exists():
        raise HTTPException(404, "No sidecar for this image")
    return FileResponse(path, filename=path.name, media_type="application/rdf+xml")


@app.get("/healthz")
def healthz():
    return {"ok": True}


def _rmtree(d: Path) -> None:
    for p in d.iterdir():
        p.unlink()
    d.rmdir()


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
