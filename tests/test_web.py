"""Web app tests against a fake pipeline (the real stages are not needed)."""

from __future__ import annotations

import io
import json
import os
import re
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from rebind import pipeline
from rebind.models import (
    Block, BookMetadata, BookStructure, BuildOptions, MetadataCandidate, RawBook, Section,
)
from rebind.pipeline import Analysis

PDF_BYTES = b"%PDF-1.4\n% fake\n"


def png_bytes(w=300, h=450) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (120, 30, 40)).save(buf, "PNG")
    return buf.getvalue()


def fake_analysis(workdir: str) -> Analysis:
    texts = [
        "OceanofPDF.com",                       # 0 junk
        "CHAPTER 1", "The Boy Who Lived",       # 1, 2 headings
        "Mr and Mrs Dursley, of number four, Privet Drive, were proud to say that they "
        "were perfectly normal, thank you very much.",  # 3
        "They were the last people you'd expect to be involved in anything strange.",  # 4
        "CHAPTER 2", "The Vanishing Glass",     # 5, 6
        "Nearly ten years had passed since the Dursleys had woken up.",  # 7
        "CHAPTER 3", "The Letters from No One",  # 8, 9
        "The escape of the Brazilian boa constrictor earned Harry his longest-ever punishment.",
    ]
    blocks = [Block(id=i, text=t) for i, t in enumerate(texts)]
    raw = RawBook(source_format="pdf", source_name="hp1.pdf", blocks=blocks,
                  embedded_title="Microsoft Word - hp1.doc", warnings=["page 3 had no text"])
    structure = BookStructure(
        sections=[
            Section(kind="chapter", label="Chapter 1", title="The Boy Who Lived",
                    start_block=1, end_block=4, heading_blocks=[1, 2]),
            Section(kind="chapter", label="Chapter 2", title="The Vanishing Glass",
                    start_block=5, end_block=7, heading_blocks=[5, 6]),
            Section(kind="chapter", label="Chapter 3", title="The Letters from No One",
                    start_block=8, end_block=10, heading_blocks=[8, 9]),
        ],
        drop_blocks=[0], method="heuristic", notes=["Found 3 chapters"],
    )
    cover = os.path.join(workdir, "cover.png")
    with open(cover, "wb") as fh:
        fh.write(png_bytes())
    meta = BookMetadata(title="Harry Potter and the Philosopher's Stone", authors=["J. K. Rowling"],
                        publisher="Bloomsbury", published_date="1997", cover_path=cover,
                        cover_source="openlibrary", source="openlibrary", confidence=0.9)
    alt = MetadataCandidate(
        metadata=BookMetadata(title="Harry Potter and the Sorcerer's Stone",
                              authors=["J. K. Rowling"], publisher="Scholastic",
                              published_date="1998", source="googlebooks"),
        cover_url=None, score=0.7)
    return Analysis(raw, structure, meta, [alt])


@pytest.fixture
def fake_pipeline(monkeypatch):
    calls = {}

    def analyze(path, workdir, *, use_ai=True, online=True, progress=None, source_name=None):
        calls["analyze"] = dict(path=path, use_ai=use_ai, online=online, source_name=source_name)
        assert os.path.isfile(path)
        for stage in ("ingest", "structure", "metadata"):
            progress(stage, 0.0, f"{stage} start")
            progress(stage, 1.0, f"{stage} done")
        return fake_analysis(workdir)

    def build(analysis, out_path, options=None, progress=None):
        calls["build"] = dict(analysis=analysis, out_path=out_path, options=options)
        progress("build", 0.5, "Building EPUB")
        with zipfile.ZipFile(out_path, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
        return out_path, ["fake: one warning"]

    monkeypatch.setattr(pipeline, "analyze", analyze)
    monkeypatch.setattr(pipeline, "build", build)
    return calls


@pytest.fixture
def client(tmp_path, fake_pipeline):
    from rebind.web.app import create_app

    app = create_app(str(tmp_path / "jobs"))
    with TestClient(app) as c:
        c.calls = fake_pipeline
        c.root = tmp_path / "jobs"
        yield c


def wait_status(client, job_id, wanted, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = client.get(f"/api/jobs/{job_id}").json()
        if snap["status"] in wanted:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"job stuck in {snap['status']}: {snap}")


def upload(client, name="hp1.pdf", data=PDF_BYTES, **opts):
    form = {k: str(v).lower() for k, v in opts.items()}
    return client.post("/api/jobs", files={"file": (name, data, "application/pdf")}, data=form)


def make_job(client, **opts):
    r = upload(client, **opts)
    assert r.status_code == 201, r.text
    job_id = r.json()["job_id"]
    wait_status(client, job_id, {"review"})
    return job_id


# --------------------------------------------------------------------------- tests


def test_index_and_static(client):
    r = client.get("/")
    assert r.status_code == 200 and "Rebind" in r.text
    for path in ("/static/app.js", "/static/style.css", "/static/js/review.js"):
        assert client.get(path).status_code == 200, path
    assert "ai_available" in client.get("/api/config").json()
    # regression: long candidate titles widened the panel (horizontal scroll on phones)
    css = client.get("/static/style.css").text
    assert re.search(r"\.chips \{[^}]*grid-template-columns: minmax\(0, 1fr\)", css)


def test_rejects_bad_uploads(client):
    assert upload(client, name="notes.txt", data=b"hello").status_code == 415
    assert upload(client, name="fake.pdf", data=b"not a pdf").status_code == 415
    assert upload(client, name="empty.pdf", data=b"").status_code == 400
    assert os.listdir(client.root) == []  # failed uploads leave nothing behind


def test_full_flow(client):
    r = upload(client, use_ai=False, online=True)
    assert r.status_code == 201
    job_id = r.json()["job_id"]
    snap = wait_status(client, job_id, {"review"})
    assert client.calls["analyze"]["use_ai"] is False
    assert client.calls["analyze"]["online"] is True
    # the upload is stored under a fixed name; the original name travels as source_name
    assert client.calls["analyze"]["source_name"] == "hp1.pdf"
    assert os.path.basename(client.calls["analyze"]["path"]) == "input.pdf"
    assert snap["progress"]["fraction"] == 1.0

    # SSE stream ends once the job is at review
    with client.stream("GET", f"/api/jobs/{job_id}/events") as resp:
        body = "".join(resp.iter_text())
    assert "event: status" in body and '"status": "review"' in body

    a = client.get(f"/api/jobs/{job_id}/analysis").json()
    assert a["metadata"]["title"].startswith("Harry Potter")
    assert a["cover_url"].startswith(f"/api/jobs/{job_id}/cover")
    assert len(a["sections"]) == 3
    s0 = a["sections"][0]
    assert s0["preview"].startswith("Mr and Mrs Dursley")
    assert s0["block_count"] == 4 and s0["label"] == "Chapter 1"
    assert a["warnings"] == ["page 3 had no text"]
    assert a["structure"]["method"] == "heuristic"
    assert "chapter" in a["kinds"] and "cover" not in a["kinds"]
    assert a["candidates"][0]["metadata"]["publisher"] == "Scholastic"

    # cover is served
    r = client.get(a["cover_url"])
    assert r.status_code == 200 and r.content.startswith(b"\x89PNG")

    # preview renders section text, skips heading blocks and junk
    r = client.get(f"/api/jobs/{job_id}/preview/0?theme=modern")
    assert r.status_code == 200
    assert "Privet Drive" in r.text and "OceanofPDF" not in r.text
    assert "CHAPTER 1" not in r.text and "The Boy Who Lived" in r.text
    assert "sandbox" in r.headers["content-security-policy"]
    assert client.get(f"/api/jobs/{job_id}/preview/9").status_code == 404

    # edit: metadata + rename, re-kind, re-level, merge 2 into 1, toggle drop on 3
    edit = {
        "metadata": {"title": "Philosopher's Stone", "authors": "J. K. Rowling, Someone Else",
                     "series": "Harry Potter", "series_index": "1", "isbn": "978-0-7475-3269-9",
                     "subtitle": ""},
        "sections": [
            {"src": [0, 1], "kind": "chapter", "title": "The Boy Who Lived (merged)",
             "label": "Chapter 1", "level": 1},
            {"src": [2], "kind": "epilogue", "title": "Letters", "label": "", "level": 2,
             "drop": True},
        ],
    }
    r = client.put(f"/api/jobs/{job_id}/analysis", json=edit)
    assert r.status_code == 200, r.text
    a = r.json()
    m = a["metadata"]
    assert m["title"] == "Philosopher's Stone" and m["authors"] == ["J. K. Rowling", "Someone Else"]
    assert m["series"] == "Harry Potter" and m["series_index"] == 1.0
    assert m["isbn"] == "9780747532699" and m["subtitle"] is None and m["source"] == "user"
    assert [s["title"] for s in a["sections"]] == ["The Boy Who Lived (merged)", "Letters"]
    merged, last = a["sections"]
    assert (merged["start_block"], merged["end_block"]) == (1, 7)
    assert last["kind"] == "epilogue" and last["level"] == 2 and last["label"] is None
    assert last["dropped"] is True and merged["dropped"] is False
    # the merged-in chapter's heading now shows up as a subheading in the preview
    r = client.get(f"/api/jobs/{job_id}/preview/0")
    assert "<h2>CHAPTER 2</h2>" in r.text and "Nearly ten years" in r.text

    # edits survive a restart (state is on disk)
    from rebind.web.app import create_app
    with TestClient(create_app(str(client.root))) as c2:
        a2 = c2.get(f"/api/jobs/{job_id}/analysis").json()
        assert a2["metadata"]["title"] == "Philosopher's Stone"
        assert a2["sections"][1]["dropped"] is True

    # build
    r = client.post(f"/api/jobs/{job_id}/build",
                    json={"theme": "minimal", "drop_caps": False, "justify": True,
                          "include_toc_page": False, "bogus": 1})
    assert r.status_code == 202, r.text
    snap = wait_status(client, job_id, {"done", "error"})
    assert snap["status"] == "done", snap
    assert snap["problems"] == ["fake: one warning"]
    built = client.calls["build"]
    assert built["options"] == BuildOptions(theme="minimal", drop_caps=False, justify=True,
                                            include_toc_page=False)
    # dropped section is not built; its blocks are dropped
    assert [s.title for s in built["analysis"].structure.sections] == ["The Boy Who Lived (merged)"]
    assert {8, 9, 10} <= set(built["analysis"].structure.drop_blocks)

    r = client.get(f"/api/jobs/{job_id}/download")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/epub+zip"
    cd = r.headers["content-disposition"]
    assert 'filename="J. K. Rowling & Someone Else - Philosopher\'s Stone.epub"' in cd
    assert "filename*=UTF-8''J.%20K.%20Rowling" in cd
    assert r.content.startswith(b"PK")

    # editing after a build sends the job back to review (download is stale)
    r = client.put(f"/api/jobs/{job_id}/analysis", json={"metadata": {"language": "en-GB"}})
    assert r.status_code == 200
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "review"
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 409


def test_candidate_and_cover_upload(client):
    job_id = make_job(client)
    r = client.put(f"/api/jobs/{job_id}/analysis", json={"candidate": 0})
    assert r.status_code == 200
    m = r.json()["metadata"]
    assert m["title"] == "Harry Potter and the Sorcerer's Stone" and m["publisher"] == "Scholastic"
    assert m["cover_path"]  # kept the previous cover since the candidate had none
    assert client.put(f"/api/jobs/{job_id}/analysis", json={"candidate": 5}).status_code == 422

    r = client.post(f"/api/jobs/{job_id}/cover",
                    files={"file": ("c.png", png_bytes(), "image/png")})
    assert r.status_code == 200, r.text
    url = r.json()["cover_url"]
    a = client.get(f"/api/jobs/{job_id}/analysis").json()
    assert a["metadata"]["cover_source"] == "user" and a["cover_url"] == url
    assert client.get(url).status_code == 200

    bad = client.post(f"/api/jobs/{job_id}/cover", files={"file": ("x.png", b"nope", "image/png")})
    assert bad.status_code == 415
    tiny = client.post(f"/api/jobs/{job_id}/cover",
                       files={"file": ("t.png", png_bytes(20, 30), "image/png")})
    assert tiny.status_code == 422


def test_edit_validation(client):
    job_id = make_job(client)
    url = f"/api/jobs/{job_id}/analysis"
    assert client.put(url, json={"metadata": {"title": "  "}}).status_code == 422
    assert client.put(url, json={"metadata": {"isbn": "123"}}).status_code == 422
    # out of order / repeated / unknown sections
    sec = {"kind": "chapter", "title": "x"}
    assert client.put(url, json={"sections": [{"src": [1], **sec}, {"src": [0], **sec}]}).status_code == 422
    assert client.put(url, json={"sections": [{"src": [0, 0], **sec}]}).status_code == 422
    assert client.put(url, json={"sections": [{"src": [7], **sec}]}).status_code == 422
    assert client.put(url, json={"sections": [{"src": [0], "kind": "nonsense", "title": "x"}]}).status_code == 422
    assert client.put(url, json={"sections": []}).status_code == 422
    assert client.put(url, json={"sections": [{"src": [0], "drop": True, **sec}]}).status_code == 422
    # nothing changed after the failures
    a = client.get(url).json()
    assert len(a["sections"]) == 3 and a["metadata"]["title"].startswith("Harry Potter")

    # deleting a section drops its blocks
    r = client.put(url, json={"sections": [{"src": [0], **sec}, {"src": [2], **sec}]})
    assert r.status_code == 200
    a = r.json()
    assert len(a["sections"]) == 2 and a["structure"]["drop_block_count"] == 1 + 3


def test_analysis_error_and_missing_job(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("could not read this PDF")

    monkeypatch.setattr(pipeline, "analyze", boom)
    job_id = upload(client).json()["job_id"]
    snap = wait_status(client, job_id, {"error"})
    assert "could not read this PDF" in snap["error"]
    assert client.get(f"/api/jobs/{job_id}/analysis").status_code == 409
    assert client.get("/api/jobs/doesnotexist").status_code == 404
    assert client.post("/api/jobs/doesnotexist/build", json={}).status_code == 404


def test_cleanup_old_jobs(tmp_path, fake_pipeline):
    from rebind.web.app import create_app

    root = tmp_path / "jobs"
    old = root / "oldjob"
    old.mkdir(parents=True)
    (old / "job.json").write_text(json.dumps({"id": "oldjob", "filename": "a.pdf", "created": 0}))
    past = time.time() - 25 * 3600
    os.utime(old / "job.json", (past, past))
    fresh = root / "freshjob"
    fresh.mkdir()
    (fresh / "job.json").write_text(json.dumps(
        {"id": "freshjob", "filename": "b.pdf", "created": time.time(), "status": "analyzing"}))
    with TestClient(create_app(str(root))) as c:
        assert not old.exists() and fresh.exists()
        snap = c.get("/api/jobs/freshjob").json()
        assert snap["status"] == "error"  # interrupted by the restart, no analysis to resume


def test_create_app_default_root(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    from rebind.web.app import create_app

    create_app()
    assert (tmp_path / ".cache" / "rebind" / "jobs").is_dir()


def test_preview_drop_cap_only_on_prose_like_the_builder():
    from rebind.models import Block, RawBook, Section
    from rebind.web.preview import render_section

    long = "It was a long and quiet evening " * 8
    raw = RawBook(source_format="epub", source_name="x.epub", blocks=[
        Block(id=0, text="THIS BOOK"), Block(id=1, text=long),
        Block(id=2, text=long), Block(id=3, text="Short opening line."),
    ])
    url = lambda key: key  # noqa: E731

    def first_p(kind, start, end):
        page = render_section(raw, Section(kind=kind, title="T", start_block=start,
                                           end_block=end), set(), image_url=url)
        return page.split("</header>", 1)[1].split(">", 1)[0]

    assert first_p("titlepage", 0, 1) == '<p class="first"'
    assert first_p("chapter", 2, 2) == '<p class="first cap"'
    assert first_p("chapter", 3, 3) == '<p class="first"'  # too short for a drop cap
