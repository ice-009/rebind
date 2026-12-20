"""EPUB validation: a cheap structural check that always runs, plus W3C epubcheck when available.

epubcheck is downloaded once into ~/.cache/rebind/epubcheck/ (override the jar with
REBIND_EPUBCHECK_JAR, disable with REBIND_NO_EPUBCHECK=1).
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from urllib.parse import unquote

import lxml.etree as etree

log = logging.getLogger(__name__)

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "rebind", "epubcheck")
FALLBACK_URL = "https://github.com/w3c/epubcheck/releases/download/v5.4.0/epubcheck-5.4.0.zip"
API_LATEST = "https://api.github.com/repos/w3c/epubcheck/releases/latest"
OPF_NS = "{http://www.idpf.org/2007/opf}"
CONTAINER_NS = "{urn:oasis:names:tc:opendocument:xmlns:container}"


# --------------------------------------------------------------------------- structural


def structural_check(epub_path: str) -> list[str]:
    """Fast checks: zip layout, mimetype, container, OPF, manifest files, XML well-formedness."""
    problems: list[str] = []
    try:
        zf = zipfile.ZipFile(epub_path)
    except (OSError, zipfile.BadZipFile) as e:
        return [f"FATAL: not a readable zip file: {e}"]
    with zf:
        infos = zf.infolist()
        names = set(zf.namelist())
        if not infos or infos[0].filename != "mimetype":
            problems.append("ERROR: 'mimetype' must be the first entry in the zip")
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            problems.append("ERROR: 'mimetype' must be stored uncompressed")
        elif zf.read("mimetype") != b"application/epub+zip":
            problems.append("ERROR: 'mimetype' content must be 'application/epub+zip'")
        if "META-INF/container.xml" not in names:
            return problems + ["FATAL: META-INF/container.xml missing"]
        try:
            container = etree.fromstring(zf.read("META-INF/container.xml"))
            rootfile = container.find(f".//{CONTAINER_NS}rootfile")
            opf_path = rootfile.get("full-path")
        except Exception as e:
            return problems + [f"FATAL: container.xml unreadable: {e}"]
        if opf_path not in names:
            return problems + [f"FATAL: package document {opf_path} missing"]
        try:
            opf = etree.fromstring(zf.read(opf_path))
        except etree.XMLSyntaxError as e:
            return problems + [f"FATAL: {opf_path} is not well-formed: {e}"]
        base = posixpath.dirname(opf_path)
        manifest = opf.find(f"{OPF_NS}manifest")
        ids = set()
        has_nav = False
        for item in (manifest if manifest is not None else []):
            if item.tag != f"{OPF_NS}item":
                continue
            ids.add(item.get("id"))
            href = unquote(item.get("href") or "")
            full = posixpath.normpath(posixpath.join(base, href)) if base else href
            if "nav" in (item.get("properties") or "").split():
                has_nav = True
            if full not in names:
                problems.append(f"ERROR: manifest item {href} is missing from the zip")
                continue
            mt = item.get("media-type") or ""
            if mt in ("application/xhtml+xml", "application/x-dtbncx+xml", "image/svg+xml"):
                try:
                    etree.fromstring(zf.read(full))
                except etree.XMLSyntaxError as e:
                    problems.append(f"ERROR: {full} is not well-formed XML: {e}")
        if not has_nav and opf.get("version", "").startswith("3"):
            problems.append("ERROR: no manifest item has properties=\"nav\"")
        spine = opf.find(f"{OPF_NS}spine")
        if spine is None or not len(spine):
            problems.append("ERROR: spine is empty")
        else:
            for ref in spine:
                if ref.get("idref") not in ids:
                    problems.append(f"ERROR: spine idref {ref.get('idref')} not in manifest")
    return problems


# --------------------------------------------------------------------------- epubcheck


def _find_cached_jar() -> str | None:
    env = os.environ.get("REBIND_EPUBCHECK_JAR")
    if env and os.path.isfile(env):
        return env
    if not os.path.isdir(CACHE_DIR):
        return None
    for root, _dirs, files in sorted(os.walk(CACHE_DIR)):
        if "epubcheck.jar" in files and os.path.isdir(os.path.join(root, "lib")):
            return os.path.join(root, "epubcheck.jar")
    return None


def _latest_url() -> str:
    try:
        req = urllib.request.Request(API_LATEST, headers={"Accept": "application/vnd.github+json",
                                                          "User-Agent": "rebind"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
        for a in data.get("assets", []):
            if a.get("name", "").endswith(".zip"):
                return a["browser_download_url"]
    except Exception as e:  # rate limited / offline
        log.info("epubcheck latest-release lookup failed: %s", e)
    return FALLBACK_URL


def ensure_epubcheck(download: bool = True) -> str | None:
    """Return the path of epubcheck.jar, downloading it once if needed. None if unavailable."""
    if os.environ.get("REBIND_NO_EPUBCHECK"):
        return None
    jar = _find_cached_jar()
    if jar or not download:
        return jar
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        url = _latest_url()
        tmpdir = tempfile.mkdtemp(dir=CACHE_DIR, prefix=".dl-")
        try:
            zpath = os.path.join(tmpdir, "epubcheck.zip")
            req = urllib.request.Request(url, headers={"User-Agent": "rebind"})
            with urllib.request.urlopen(req, timeout=120) as r, open(zpath, "wb") as f:
                shutil.copyfileobj(r, f)
            with zipfile.ZipFile(zpath) as z:
                for member in z.namelist():  # refuse path traversal
                    if member.startswith("/") or ".." in member.split("/"):
                        raise ValueError(f"unsafe path in epubcheck zip: {member}")
                z.extractall(tmpdir)
            os.unlink(zpath)
            for entry in os.listdir(tmpdir):
                src = os.path.join(tmpdir, entry)
                dst = os.path.join(CACHE_DIR, entry)
                if os.path.isdir(src) and not os.path.exists(dst):
                    os.replace(src, dst)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception as e:
        log.warning("could not download epubcheck: %s", e)
        return None
    return _find_cached_jar()


def run_epubcheck(epub_path: str, jar: str, timeout: int = 300) -> list[str] | None:
    """Run epubcheck; return ERROR/FATAL messages, or None if it could not run."""
    java = shutil.which("java")
    if not java:
        return None
    try:
        proc = subprocess.run([java, "-jar", jar, "--json", "-", epub_path],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("epubcheck failed to run: %s", e)
        return None
    out = proc.stdout
    try:
        data = json.loads(out[out.index("{"):])
    except (ValueError, json.JSONDecodeError):
        # Fall back to the plain-text format: "ERROR(RSC-005): file.epub/path(1,2): message"
        msgs = [ln.strip() for ln in (proc.stdout + proc.stderr).splitlines()
                if ln.startswith(("ERROR", "FATAL"))]
        return msgs if msgs or proc.returncode == 0 else None
    problems = []
    for msg in data.get("messages", []):
        sev = msg.get("severity")
        if sev not in ("ERROR", "FATAL"):
            continue
        locs = msg.get("locations") or [{}]
        loc = locs[0]
        where = loc.get("path", "")
        if loc.get("line", -1) > 0:
            where += f":{loc['line']}:{loc.get('column', 0)}"
        problems.append(f"{sev}({msg.get('ID')}) {where}: {msg.get('message')}".strip())
    return problems


def validate(epub_path: str) -> list[str]:
    """Return ERROR/FATAL problems ([] when valid). Never raises."""
    try:
        problems = structural_check(epub_path)
    except Exception as e:  # pragma: no cover
        problems = [f"FATAL: structural check crashed: {e}"]
    if any(p.startswith("FATAL") for p in problems):
        return problems
    try:
        jar = ensure_epubcheck()
        if jar:
            ec = run_epubcheck(epub_path, jar)
            if ec:
                problems += [p for p in ec if p not in problems]
    except Exception as e:  # pragma: no cover
        log.warning("epubcheck unavailable: %s", e)
    return problems
