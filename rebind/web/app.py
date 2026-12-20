"""Rebind web app: upload a PDF/EPUB, review what was found, build and download the EPUB."""

from __future__ import annotations

import asyncio
import io
import json
import os
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from rebind.env import load_env
from rebind.ai.client import credentials_available, describe_provider
from rebind.models import BuildOptions, FRONT_MATTER, BACK_MATTER
from rebind.web.editing import SECTION_KINDS, AnalysisEdit, EditError, apply_edit
from rebind.web.jobs import ACTIVE, Job, JobStore
from rebind.web.preview import first_paragraph, image_url_factory, render_section
from rebind.web.serial import epub_filename

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
DEFAULT_ROOT = os.path.join("~", ".cache", "rebind", "jobs")
MAX_UPLOAD = 200 * 1024 * 1024
MAX_COVER = 20 * 1024 * 1024
CHUNK = 1024 * 1024
TERMINAL = {"review", "done", "error"}
PREVIEW_CSP = ("default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
               "font-src 'self' data:; sandbox")


def _truthy(value: str | bool | None, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _sniff_image(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def create_app(workroot: str | None = None) -> FastAPI:
    load_env()
    root = workroot or os.environ.get("REBIND_WORKROOT") or DEFAULT_ROOT

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        app.state.store.shutdown()

    app = FastAPI(title="Rebind", version="0.1.0", lifespan=lifespan)
    store = JobStore(root)
    app.state.store = store

    # ------------------------------------------------------------------ helpers

    def job_or_404(job_id: str) -> Job:
        job = store.get(job_id)
        if job is None:
            raise HTTPException(404, "No such job (it may have expired)")
        return job

    def analysis_or_409(job: Job):
        if job.status in ("queued", "analyzing"):
            raise HTTPException(409, "The book is still being analysed")
        analysis = store.analysis(job.id)
        if analysis is None:
            raise HTTPException(409, job.error or "No analysis for this job")
        return analysis

    def analysis_payload(job: Job) -> dict:
        a = analysis_or_409(job)
        drops = set(a.structure.drop_blocks)
        sections = []
        for i, s in enumerate(a.structure.sections):
            start, end = max(s.start_block, 0), min(s.end_block, len(a.raw.blocks) - 1)
            kept = [b for b in range(start, end + 1) if b not in drops]
            words = sum(len(a.raw.blocks[b].text.split()) for b in kept
                        if a.raw.blocks[b].kind == "text")
            sections.append({
                "index": i, "kind": s.kind, "label": s.label, "title": s.title,
                "level": s.level, "start_block": s.start_block, "end_block": s.end_block,
                "block_count": len(kept), "word_count": words,
                "preview": first_paragraph(a.raw, s, drops),
                "dropped": bool(job.dropped[i]) if i < len(job.dropped) else False,
                "subheadings": len(s.subheadings),
            })
        meta = a.metadata.model_dump(mode="json")
        has_cover = bool(a.metadata.cover_path and os.path.isfile(a.metadata.cover_path))
        return {
            "job_id": job.id,
            "status": job.status,
            "source": {"format": a.raw.source_format, "name": a.raw.source_name,
                       "blocks": len(a.raw.blocks), "embedded_title": a.raw.embedded_title,
                       "embedded_authors": a.raw.embedded_authors},
            "metadata": meta,
            "cover_url": (f"/api/jobs/{job.id}/cover?v={job.cover_version}"
                          if has_cover else None),
            "candidates": [{
                "index": i,
                "metadata": c.metadata.model_dump(mode="json"),
                "cover_url": c.cover_url,
                "score": c.score,
            } for i, c in enumerate(a.candidates)],
            "sections": sections,
            "structure": {"method": a.structure.method, "notes": a.structure.notes,
                          "drop_block_count": len(drops)},
            "warnings": a.raw.warnings,
            "kinds": SECTION_KINDS,
            "front_matter": sorted(FRONT_MATTER),
            "back_matter": sorted(BACK_MATTER),
            "build_options": job.build_options,
        }

    # ------------------------------------------------------------------ API

    @app.get("/api/config")
    def config():
        return {"ai_available": credentials_available(), "ai_provider": describe_provider(),
                "max_upload_mb": MAX_UPLOAD // (1024 * 1024)}

    @app.post("/api/jobs", status_code=201)
    async def create_job(file: UploadFile = File(...), use_ai: str | None = Form(None),
                         online: str | None = Form(None)):
        name = os.path.basename(file.filename or "").strip() or "book"
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".pdf", ".epub"):
            raise HTTPException(415, "Please upload a .pdf or .epub file")
        job = store.create(name, use_ai=_truthy(use_ai), online=_truthy(online))
        dest, size = store.input_path(job), 0
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            with open(dest, "wb") as fh:
                while chunk := await file.read(CHUNK):
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "That file is larger than 200 MB")
                    fh.write(chunk)
            if size == 0:
                raise HTTPException(400, "The uploaded file is empty")
            with open(dest, "rb") as fh:
                head = fh.read(8)
            if ext == ".pdf" and not head.startswith(b"%PDF"):
                raise HTTPException(415, "That does not look like a PDF file")
            if ext == ".epub" and not head.startswith(b"PK"):
                raise HTTPException(415, "That does not look like an EPUB file")
        except HTTPException:
            store.discard(job.id)
            raise
        store.start_analysis(job)
        return {"job_id": job.id}

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str):
        job_or_404(job_id)
        return store.snapshot(job_id)

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str, request: Request):
        job_or_404(job_id)

        async def stream():
            version = -1
            snap = store.snapshot(job_id)
            while snap is not None:
                if snap["version"] != version:
                    version = snap["version"]
                    yield f"event: status\ndata: {json.dumps(snap)}\n\n"
                    if snap["status"] in TERMINAL:
                        return
                if await request.is_disconnected():
                    return
                snap = await asyncio.to_thread(store.wait_for_change, job_id, version, 10.0)
                if snap is not None and snap["version"] == version:
                    yield ": keep-alive\n\n"
            yield "event: gone\ndata: {}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    @app.get("/api/jobs/{job_id}/analysis")
    def get_analysis(job_id: str):
        return analysis_payload(job_or_404(job_id))

    @app.put("/api/jobs/{job_id}/analysis")
    def put_analysis(job_id: str, edit: AnalysisEdit):
        job = job_or_404(job_id)
        if job.status in ACTIVE:
            raise HTTPException(409, f"Cannot edit while the job is {job.status}")
        analysis = analysis_or_409(job)
        working = type(analysis)(raw=analysis.raw,
                                 structure=analysis.structure.model_copy(deep=True),
                                 metadata=analysis.metadata.model_copy(deep=True),
                                 candidates=analysis.candidates)
        old_cover = working.metadata.cover_path
        try:
            dropped = apply_edit(working, edit, list(job.dropped), store.workdir(job.id))
        except (EditError, ValidationError) as exc:
            raise HTTPException(422, str(exc)) from None
        job.dropped = dropped
        if working.metadata.cover_path != old_cover:
            job.cover_version += 1
        if job.status in ("done", "error"):
            job.status, job.error = "review", None  # the old download is now out of date
        store.save(job, working)
        return analysis_payload(job)

    @app.post("/api/jobs/{job_id}/cover")
    async def upload_cover(job_id: str, file: UploadFile = File(...)):
        job = job_or_404(job_id)
        if job.status in ACTIVE:
            raise HTTPException(409, f"Cannot change the cover while the job is {job.status}")
        analysis = analysis_or_409(job)
        data = await file.read(MAX_COVER + 1)
        if len(data) > MAX_COVER:
            raise HTTPException(413, "Cover images must be under 20 MB")
        kind = _sniff_image(data[:16])
        if kind is None:
            raise HTTPException(415, "Use a JPEG, PNG, WebP or GIF image")
        job.cover_version += 1
        dest = os.path.join(store.workdir(job.id), f"cover-user-{job.cover_version}.jpg")
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as img:
                img.load()
                if img.width < 200 or img.height < 200:
                    raise HTTPException(422, "That image is too small for a cover "
                                             "(at least 200×200 px; 1600×2560 is ideal)")
                if kind in ("jpg", "png") and img.mode in ("RGB", "L", "RGBA", "P"):
                    dest = dest[:-3] + kind
                    with open(dest, "wb") as fh:
                        fh.write(data)
                else:
                    img.convert("RGB").save(dest, "JPEG", quality=92)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(415, "Could not read that image") from None
        analysis.metadata = analysis.metadata.model_copy(
            update={"cover_path": dest, "cover_source": "user"})
        if job.status in ("done", "error"):
            job.status, job.error = "review", None
        store.save(job, analysis)
        return {"cover_url": f"/api/jobs/{job.id}/cover?v={job.cover_version}"}

    @app.get("/api/jobs/{job_id}/cover")
    def get_cover(job_id: str):
        job = job_or_404(job_id)
        analysis = analysis_or_409(job)
        path = analysis.metadata.cover_path
        if not path or not os.path.isfile(path):
            raise HTTPException(404, "This book has no cover yet")
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.get("/api/jobs/{job_id}/images/{key}")
    def get_image(job_id: str, key: str):
        analysis = analysis_or_409(job_or_404(job_id))
        path = analysis.raw.images.get(key)
        if not path or not os.path.isfile(path):
            raise HTTPException(404, "No such image")
        return FileResponse(path, headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/jobs/{job_id}/preview/{n}", response_class=HTMLResponse)
    def preview(job_id: str, n: int, theme: str = "classic", drop_caps: str = "1",
                justify: str = "1"):
        job = job_or_404(job_id)
        analysis = analysis_or_409(job)
        sections = analysis.structure.sections
        if not 0 <= n < len(sections):
            raise HTTPException(404, "No such section")
        page = render_section(
            analysis.raw, sections[n], set(analysis.structure.drop_blocks),
            image_url=image_url_factory(job.id), theme=theme,
            drop_caps=_truthy(drop_caps), justify=_truthy(justify),
            dropped=bool(job.dropped[n]) if n < len(job.dropped) else False)
        return HTMLResponse(page, headers={"Content-Security-Policy": PREVIEW_CSP,
                                           "Cache-Control": "no-store"})

    @app.post("/api/jobs/{job_id}/build", status_code=202)
    async def build(job_id: str, request: Request):
        job = job_or_404(job_id)
        if job.status in ACTIVE:
            raise HTTPException(409, f"The job is already {job.status}")
        analysis_or_409(job)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(422, "Expected a JSON object of build options")
        fields = BuildOptions.model_fields
        try:
            options = BuildOptions.model_validate({k: v for k, v in body.items() if k in fields})
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from None
        store.start_build(job, options)
        return store.snapshot(job_id)

    @app.get("/api/jobs/{job_id}/download")
    def download(job_id: str):
        job = job_or_404(job_id)
        path = store.output_path(job)
        if job.status != "done" or not path:
            raise HTTPException(409, "The EPUB has not been built yet")
        analysis = store.analysis(job.id)
        name = epub_filename(analysis.metadata) if analysis else os.path.basename(path)
        ascii_name = name.encode("ascii", "ignore").decode().replace('"', "'") or "book.epub"
        disposition = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}'
        return FileResponse(path, media_type="application/epub+zip",
                            headers={"Content-Disposition": disposition})

    @app.delete("/api/jobs/{job_id}", status_code=204)
    def delete_job(job_id: str):
        job = job_or_404(job_id)
        if job.status in ACTIVE:
            raise HTTPException(409, f"The job is {job.status}; try again when it finishes")
        store.discard(job_id)

    # ------------------------------------------------------------------ SPA

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"),
                            headers={"Cache-Control": "no-cache"})

    @app.middleware("http")
    async def revalidate_static(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"  # always revalidate (ETag) after upgrades
        return response

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
