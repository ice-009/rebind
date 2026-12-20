"""Job bookkeeping for the web app: one directory per uploaded book, state mirrored to disk.

    <root>/<job_id>/
        job.json        status, progress, options, drop toggles, build result
        input.pdf|epub  the upload
        analysis.json   the (edited) Analysis, so a restart can pick up where the user was
        work/           scratch space for the pipeline (images, covers, ...)
        <Author - Title>.epub
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

from rebind import pipeline
from rebind.models import BuildOptions
from rebind.pipeline import Analysis
from rebind.web.editing import effective_structure
from rebind.web.serial import epub_filename, load_analysis, save_analysis

log = logging.getLogger(__name__)

MAX_AGE_SECONDS = 24 * 3600
ACTIVE = {"queued", "analyzing", "building"}

STAGE_LABELS = {
    "ingest": "Reading",
    "structure": "Finding chapters",
    "metadata": "Finding official title & cover",
    "build": "Building",
}


@dataclass
class Job:
    id: str
    filename: str
    created: float
    use_ai: bool = True
    online: bool = True
    status: str = "queued"  # queued / analyzing / review / building / done / error
    stage: str | None = None
    fraction: float = 0.0
    message: str = ""
    error: str | None = None
    dropped: list[bool] = field(default_factory=list)
    build_options: dict | None = None
    output: str | None = None  # file name inside the job dir
    problems: list[str] = field(default_factory=list)
    cover_version: int = 0
    version: int = 0  # bumped on every change; drives the SSE stream

    def public(self) -> dict:
        return {
            "id": self.id,
            "filename": self.filename,
            "created": self.created,
            "status": self.status,
            "progress": {
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage or "", self.stage),
                "fraction": round(self.fraction, 3),
                "message": self.message,
            },
            "error": self.error,
            "options": {"use_ai": self.use_ai, "online": self.online},
            "build_options": self.build_options,
            "problems": self.problems,
            "download": f"/api/jobs/{self.id}/download" if self.status == "done" else None,
            "output_name": self.output if self.status == "done" else None,
            "version": self.version,
        }


class JobStore:
    def __init__(self, root: str, workers: int = 2):
        self.root = os.path.abspath(os.path.expanduser(root))
        os.makedirs(self.root, exist_ok=True)
        self._jobs: dict[str, Job] = {}
        self._analyses: dict[str, Analysis] = {}
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rebind-job")
        self.cleanup()
        self._load_existing()

    # ------------------------------------------------------------------ paths

    def dir(self, job_id: str) -> str:
        return os.path.join(self.root, job_id)

    def workdir(self, job_id: str) -> str:
        return os.path.join(self.dir(job_id), "work")

    def _analysis_path(self, job_id: str) -> str:
        return os.path.join(self.dir(job_id), "analysis.json")

    # ------------------------------------------------------------------ persistence

    def cleanup(self, max_age: float = MAX_AGE_SECONDS) -> int:
        """Delete job directories older than max_age (by job.json mtime). Returns count."""
        now, removed = time.time(), 0
        for name in os.listdir(self.root):
            path = os.path.join(self.root, name)
            if not os.path.isdir(path):
                continue
            meta = os.path.join(path, "job.json")
            stamp = os.path.getmtime(meta if os.path.exists(meta) else path)
            if now - stamp > max_age:
                shutil.rmtree(path, ignore_errors=True)
                self._jobs.pop(name, None)
                self._analyses.pop(name, None)
                removed += 1
        return removed

    def _load_existing(self) -> None:
        for name in os.listdir(self.root):
            meta = os.path.join(self.root, name, "job.json")
            if not os.path.isfile(meta):
                continue
            try:
                with open(meta, encoding="utf-8") as fh:
                    data = json.load(fh)
                job = Job(**{k: v for k, v in data.items() if k in Job.__dataclass_fields__})
            except Exception as exc:
                log.warning("skipping unreadable job %s: %s", name, exc)
                continue
            if job.status in ACTIVE:  # the server stopped mid-way
                has_analysis = os.path.exists(self._analysis_path(job.id))
                job.status = "review" if has_analysis else "error"
                job.error = None if has_analysis else "Interrupted by a server restart; upload again."
                job.stage, job.fraction, job.message = None, 0.0, ""
            self._jobs[job.id] = job
            self._persist(job)

    def _persist(self, job: Job) -> None:
        path = os.path.join(self.dir(job.id), "job.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(asdict(job), fh)
        os.replace(tmp, path)

    def _touch(self, job: Job, persist: bool = True) -> None:
        job.version += 1
        if persist:
            self._persist(job)
        self._cond.notify_all()

    # ------------------------------------------------------------------ access

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def snapshot(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.public() if job else None

    def wait_for_change(self, job_id: str, version: int, timeout: float) -> dict | None:
        with self._cond:
            self._cond.wait_for(
                lambda: (j := self._jobs.get(job_id)) is None or j.version != version,
                timeout=timeout)
            job = self._jobs.get(job_id)
            return job.public() if job else None

    def analysis(self, job_id: str) -> Analysis | None:
        with self._lock:
            if job_id not in self._analyses:
                path = self._analysis_path(job_id)
                if not os.path.exists(path):
                    return None
                self._analyses[job_id] = load_analysis(path)
            return self._analyses[job_id]

    def save(self, job: Job, analysis: Analysis | None = None) -> None:
        with self._lock:
            if analysis is not None:
                save_analysis(analysis, self._analysis_path(job.id))
                self._analyses[job.id] = analysis
            self._touch(job)

    # ------------------------------------------------------------------ work

    def create(self, filename: str, *, use_ai: bool, online: bool) -> Job:
        job = Job(id=uuid.uuid4().hex[:16], filename=filename, created=time.time(),
                  use_ai=use_ai, online=online, message="Waiting to start")
        os.makedirs(self.workdir(job.id), exist_ok=True)
        with self._lock:
            self._jobs[job.id] = job
            self._persist(job)
        return job

    def discard(self, job_id: str) -> None:
        with self._lock:
            self._jobs.pop(job_id, None)
            self._analyses.pop(job_id, None)
            self._cond.notify_all()
        shutil.rmtree(self.dir(job_id), ignore_errors=True)

    def input_path(self, job: Job) -> str:
        # Keep the original file name: ingest reports it as RawBook.source_name.
        stem, ext = os.path.splitext(os.path.basename(job.filename))
        stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", stem).strip(" .") or "book"
        return os.path.join(self.dir(job.id), "source", stem[:120] + ext.lower())

    def _progress(self, job: Job):
        last = [0.0]

        def report(stage: str, frac: float, msg: str) -> None:
            with self._lock:
                job.stage, job.fraction, job.message = stage, max(0.0, min(1.0, frac)), msg
                now = time.monotonic()
                persist = now - last[0] > 2  # in-memory updates are enough for live progress
                if persist:
                    last[0] = now
                self._touch(job, persist=persist)
        return report

    def start_analysis(self, job: Job) -> None:
        self._pool.submit(self._run_analysis, job)

    def _run_analysis(self, job: Job) -> None:
        with self._lock:
            job.status, job.message = "analyzing", "Starting"
            self._touch(job)
        try:
            analysis = pipeline.analyze(self.input_path(job), self.workdir(job.id),
                                        use_ai=job.use_ai, online=job.online,
                                        progress=self._progress(job))
        except Exception as exc:
            log.exception("analysis failed for job %s", job.id)
            with self._lock:
                job.status, job.error = "error", _describe(exc)
                self._touch(job)
            return
        with self._lock:
            job.status, job.message, job.fraction = "review", "Ready for review", 1.0
            job.dropped = [False] * len(analysis.structure.sections)
            self.save(job, analysis)

    def start_build(self, job: Job, options: BuildOptions) -> None:
        with self._lock:
            job.status, job.error, job.problems = "building", None, []
            job.stage, job.fraction, job.message = "build", 0.0, "Queued for building"
            job.build_options = options.model_dump()
            self._touch(job)
        self._pool.submit(self._run_build, job, options)

    def _run_build(self, job: Job, options: BuildOptions) -> None:
        try:
            analysis = self.analysis(job.id)
            if analysis is None:
                raise RuntimeError("The analysis for this job is missing")
            built = Analysis(raw=analysis.raw,
                             structure=effective_structure(analysis.structure, job.dropped),
                             metadata=analysis.metadata, candidates=analysis.candidates)
            name = epub_filename(analysis.metadata)
            if job.output and job.output != name:
                try:
                    os.remove(os.path.join(self.dir(job.id), job.output))
                except OSError:
                    pass
            out, problems = pipeline.build(built, os.path.join(self.dir(job.id), name),
                                           options, progress=self._progress(job))
        except Exception as exc:
            log.exception("build failed for job %s", job.id)
            with self._lock:
                job.status, job.error = "error", _describe(exc)
                self._touch(job)
            return
        with self._lock:
            job.status, job.output, job.problems = "done", os.path.basename(out), list(problems)
            job.fraction, job.message = 1.0, "Your book is ready"
            self._touch(job)

    def output_path(self, job: Job) -> str | None:
        if not job.output:
            return None
        path = os.path.join(self.dir(job.id), job.output)
        return path if os.path.isfile(path) else None

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def _describe(exc: Exception) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
