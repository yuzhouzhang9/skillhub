"""Serve a private SkillHub catalog: curated release packages plus token-authenticated uploads (protocol skillhub/1)."""
from contextlib import asynccontextmanager
import base64
import ctypes
from datetime import datetime
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import socket

import uvicorn
from fastapi import Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from skillhub_selfhost import __file__ as upstream
from skillhub_selfhost.auth.models import User
from skillhub_selfhost.config import Config
from skillhub_selfhost.db import init_db, close_db
from skillhub_selfhost.main import create_app
from skillhub_selfhost.skills.models import DownloadLog, Skill, SkillVersion
from skillhub_selfhost.skills.service import get_skill_detail, search_skills, upload_skill
from tortoise.expressions import F

import registry as hub
from repository import SOURCE_STYLES, VERSION, archive_path, browse_release, reference_page

BASE = Path(__file__).resolve().parent
LIBRARY = Path(os.environ.get("SKILLHUB_LIBRARY", BASE / "library")).resolve()
WEB = BASE / "web"
CLI = BASE / "cli" / "skillhub.py"
STATE = Path.cwd()
DIST = Path(upstream).parent / "dist"
CATALOG_ROWS = json.loads((LIBRARY / "catalog.json").read_text())
CATALOG = {row["id"]: row for row in CATALOG_ROWS if not row.get("merged_into")}
MERGED = {row["id"]: row["merged_into"] for row in CATALOG_ROWS if row.get("merged_into")}
REFERENCE_SKILLS = {
    row["id"]: row for row in json.loads((LIBRARY / "reference-skills.json").read_text())
    if row["id"] not in CATALOG and row["id"] not in MERGED
}
WITHDRAWN = {name: frozenset(row.get("withdrawn_package_sha256", ())) for name, row in CATALOG.items()}
USERNAME = os.environ.get("SKILLHUB_USER", "reader")
AUTHOR = "workspace"
OPEN_READ = os.environ.get("SKILLHUB_READ_AUTH", "password").strip().lower() == "open"
credential_file = os.environ.get("SKILLHUB_PASSWORD_FILE")
if not credential_file and os.environ.get("CREDENTIALS_DIRECTORY"):
    credential_file = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "skillhub-reader-password"
SECRET = Path(credential_file).read_bytes().strip() if credential_file else b""
if not OPEN_READ and not SECRET:
    raise ValueError("Set SKILLHUB_PASSWORD_FILE for password-protected reads")
if not re.fullmatch(r"[A-Za-z0-9_.-]+", USERNAME):
    raise ValueError("SKILLHUB_USER must contain only ASCII letters, digits, dots, underscores or hyphens")
EXPECTED = b"Basic " + base64.b64encode(USERNAME.encode("ascii") + b":" + SECRET) if SECRET else None
REGISTRY = hub.Registry(STATE)
PUBLISHERS = hub.Publishers(STATE / "publishers.json")
ARCHIVES = (LIBRARY, REGISTRY.uploads)
EFFECTIVE = {}
FRONTMATTER_CACHE = {}
app = create_app()


def refresh_effective():
    global EFFECTIVE
    EFFECTIVE = hub.build_effective(CATALOG, MERGED, REFERENCE_SKILLS, REGISTRY.releases, LIBRARY, REGISTRY)


refresh_effective()


def packaged(name):
    entry = EFFECTIVE.get(name)
    return entry if entry is not None and entry["package"] is not None else None


def reference_entry(name):
    entry = EFFECTIVE.get(name)
    return entry if entry is not None and entry["source"] == "reference" else None


def reference_catalog_item(row):
    published_at = datetime.fromisoformat(row["published_at"])
    return {
        "name": row["id"],
        "display_name": row["title"],
        "description": row["summary"] + " 原版安装包待补。",
        "author": {"username": AUTHOR, "status": "active"},
        "original_author": row["author"],
        "source_url": None,
        "latest_version": "",
        "tags": [*row["tags"], "技能介绍"],
        "download_count": 0,
        "created_at": published_at,
        "updated_at": published_at,
    }


def overlay(item, entry):
    """Apply the effective (possibly uploaded) release metadata to an upstream DB payload.

    Community skills are stored under the shared `workspace` DB author; show their publisher instead."""
    item = {**item, "display_name": entry["title"], "description": entry["summary"],
            "tags": hub.spa_tags(entry), "latest_version": entry["version"]}
    if entry["source"] == "community" and entry["uploader"]:
        item["author"] = {"username": entry["uploader"], "status": "active"}
    return item


async def list_published_skills(
    q: str | None = None,
    tag: list[str] | None = Query(None),
    author: str | None = None,
    sort: str = "downloads",
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
):
    items, _ = await search_skills(sort=sort, size=max(await Skill.all().count(), 1))
    term = (q or "").casefold()
    published = []
    for item in items:
        entry = packaged(item["name"])
        if entry is None:
            continue
        item = overlay(item, entry)
        if author and item["author"]["username"] != author:
            continue
        if tag and any(value not in item["tags"] for value in tag):
            continue
        if any(term in item[field].casefold() for field in ("name", "display_name", "description")):
            published.append(item)
    for name in REFERENCE_SKILLS:
        if reference_entry(name) is None:
            continue
        item = reference_catalog_item(REFERENCE_SKILLS[name])
        if author and author not in {item["author"]["username"], item["original_author"]}:
            continue
        if tag and any(value not in item["tags"] for value in tag):
            continue
        if any(term in item[field].casefold() for field in ("name", "display_name", "description")):
            published.append(item)
    if sort == "newest":
        published.sort(key=lambda item: item["created_at"], reverse=True)
    start = (page - 1) * size
    return {"items": published[start:start + size], "total": len(published), "page": page, "size": size}


# Match the filtered list before the upstream router's list endpoint.
app.router.routes.insert(0, APIRoute("/api/skills/", list_published_skills, methods=["GET"]))


async def drop_version(record, author, cfg):
    folder = cfg.skills_dir / author.username / record.skill.name / record.version
    if VERSION.fullmatch(record.version) and folder.is_dir():
        shutil.rmtree(folder)
    await record.delete()


async def ensure_db_version(name, entry, blob, author, cfg, strict):
    """Make sure the served release of `name` is registered in the upstream DB (release_notes = sha256)."""
    current = await SkillVersion.filter(skill__name=name, version=entry["version"]).prefetch_related("skill").first()
    if current is not None:
        if current.release_notes == entry["sha256"]:
            return
        if strict:
            raise ValueError(f"Version {entry['version']} has a different package for {name}")
        await drop_version(current, author, cfg)
    await upload_skill(blob, entry["title"], entry["summary"], hub.spa_tags(entry),
                       entry["version"], author, cfg.skills_dir, release_notes=entry["sha256"])


async def prune_db(author, cfg, names=None):
    """Keep exactly the served version of every effective skill; drop merged ids and stale versions."""
    query = SkillVersion.filter(skill__author_id=author.id)
    if names is not None:
        query = query.filter(skill__name__in=list(names))
    for record in await query.prefetch_related("skill"):
        name = record.skill.name
        entry = packaged(name)
        if name in MERGED or (entry is not None and record.version != entry["version"]):
            await drop_version(record, author, cfg)


def served_releases():
    return {name: (entry["version"], entry["sha256"]) for name, entry in EFFECTIVE.items() if entry["package"] is not None}


async def apply_registry_change():
    """Pick up registry.json changes made outside this process (skillhub_admin.py release yank/restore).

    The caller holds REGISTRY.lock. Re-reads the file, rebuilds the effective catalog and re-registers the
    newly served release in the upstream DB for every skill whose served release changed."""
    before = served_releases()
    if not REGISTRY.reload():
        return
    refresh_effective()
    after = served_releases()
    names = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    author, cfg = getattr(app.state, "hub_author", None), getattr(app.state, "hub_cfg", None)
    if not names or author is None:
        return
    print("registry: reloaded; served release changed for", ", ".join(names), flush=True)
    for name in names:
        entry = packaged(name)
        try:
            if entry is not None:
                blob = await run_in_threadpool(entry["package"].read_bytes)
                if hashlib.sha256(blob).hexdigest() != entry["sha256"]:
                    print("registry: package digest mismatch for", name, entry["version"], flush=True)
                    continue
                await ensure_db_version(name, entry, blob, author, cfg, strict=False)
            await prune_db(author, cfg, {name})
        except Exception as error:  # keep serving; the next restart repairs the DB from the registry
            print("registry: cannot sync", name, repr(error), flush=True)


async def sync_registry():
    if REGISTRY.changed():
        async with REGISTRY.lock:
            if REGISTRY.changed():
                await apply_registry_change()


@asynccontextmanager
async def lifespan(_app):
    cfg = Config()
    await init_db(cfg.db_url)
    try:
        author, _ = await User.get_or_create(username=AUTHOR, defaults={"password_hash": "disabled", "status": "active"})
        for name, row in CATALOG.items():
            digest = row["package_sha256"]
            if not VERSION.fullmatch(row["version"]) or archive_path(LIBRARY, digest) is None or digest in WITHDRAWN[name]:
                raise ValueError("Invalid current release for " + name)
        for name, entry in EFFECTIVE.items():
            if entry["package"] is None:
                continue
            blob = entry["package"].read_bytes()
            if hashlib.sha256(blob).hexdigest() != entry["sha256"]:
                raise ValueError("Invalid package digest for " + name)
            # Curated base versions must match exactly; uploaded versions may repair a stale DB row.
            await ensure_db_version(name, entry, blob, author, cfg, strict=entry["kind"] == "curated")
        await prune_db(author, cfg)
        app.state.hub_author, app.state.hub_cfg = author, cfg
        yield
    finally:
        await close_db()


app.router.lifespan_context = lifespan
repository_styles = (BASE / "repository.css").read_text() + "\n" + (BASE / "spa.css").read_text() + "\n" + SOURCE_STYLES
repository_entry = (BASE / "repository-entry.js").read_text()
home_styles = (BASE / "home.css").read_text()
home_script = (BASE / "home.js").read_text()
home_page = (BASE / "home.html").read_text()
shell_template = (DIST / "index.html").read_text().replace(
    "</head>",
    '<style>a[href="/login"],a[href="/register"]{display:none}</style>'
    '<link rel="stylesheet" href="/assets/skill-repository.css">'
    '<script type="module" src="/assets/skill-repository-entry.js"></script></head>',
).replace("<body>", '<body data-reference-skills="{references}">', 1)
script_url = re.search(r'<script[^>]* src="([^"]+)"', shell_template)[1]
script = (DIST / script_url.lstrip("/")).read_text()
if OPEN_READ:
    script = script.replace("curl -sSL -o /tmp/skill.zip", "curl -fsSL -o /tmp/skill.zip")
else:
    script = (
        script
        .replace("curl -sSL -o /tmp/skill.zip", f"curl -fsSL -u {USERNAME} -o /tmp/skill.zip")
        .replace("Invoke-WebRequest -Uri", f"Invoke-WebRequest -Credential (Get-Credential {USERNAME}) -Uri")
    )
listing_route = 'path:"/",element:y.jsx(DC,{})'
if script.count(listing_route) != 1:
    raise ValueError("Cannot locate the SkillHub catalog route")
script = script.replace(listing_route, 'path:"/catalog",element:y.jsx(DC,{})', 1)
details = re.compile(r"/api/skills/([a-z0-9-]+)(?:/(readme|download))?")
repository_route = re.compile(r"/skills?/([a-z0-9-]+)/files(?:/(.*))?")
skill_route = re.compile(r"/skills?/([a-z0-9-]+)(?:/files(?:/.*)?)?/?")
v1_skill_route = re.compile(r"/api/v1/skills/([a-z0-9-]+)(?:/(readme|download))?")
web_asset_route = re.compile(r"/assets/skillhub-web/([A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*)")
WEB_TYPES = {
    ".js": "application/javascript", ".mjs": "application/javascript", ".css": "text/css",
    ".html": "text/html", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
    ".jpg": "image/jpeg", ".webp": "image/webp", ".ico": "image/x-icon", ".txt": "text/plain",
    ".woff2": "font/woff2", ".py": "text/x-python",
}
CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
DISCOVERY = {
    "protocol": hub.PROTOCOL,
    "name": "SkillHub",
    "endpoints": {
        "discovery": "/api/v1",
        "skills": "/api/v1/skills",
        "skill": "/api/v1/skills/{name}",
        "readme": "/api/v1/skills/{name}/readme",
        "download": "/api/v1/skills/{name}/download",
        "upload": "/api/v1/skills",
        "whoami": "/api/v1/whoami",
    },
    "auth": {"read": ["none", "basic", "bearer"] if OPEN_READ else ["basic", "bearer"], "write": ["bearer"]},
    "limits": {
        "max_request_bytes": hub.MAX_BODY_BYTES, "max_archive_bytes": hub.MAX_ARCHIVE_BYTES,
        "max_entries": hub.MAX_ENTRIES, "max_uncompressed_bytes": hub.MAX_UNCOMPRESSED_BYTES,
        "max_tags": hub.MAX_TAGS, "max_tag_chars": hub.MAX_TAG_CHARS,
    },
    "cli": "/cli/skillhub.py",
    "docs": "/api",
}


def shell():
    references = ",".join(name for name in REFERENCE_SKILLS if reference_entry(name) is not None)
    return shell_template.replace("{references}", references, 1)


def is_api_path(path):
    return path == "/api/v1" or path.startswith("/api/v1/") or path == "/.well-known/skillhub.json"


def api_error(status, code, message, headers=None):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def unauthorized(path, message="需要认证。浏览请使用 Basic，上传请使用发布令牌（Bearer）。"):
    # In open-read mode only Bearer tokens are ever required, so never trigger the browser's Basic login prompt.
    challenge = 'Bearer realm="SkillHub"' if OPEN_READ else 'Basic realm="SkillHub", charset="UTF-8"'
    headers = {"WWW-Authenticate": challenge, "Cache-Control": "no-store"}
    if is_api_path(path):
        return api_error(401, "unauthorized", message, headers)
    return Response(status_code=401, headers=headers)


def authenticate(request):
    """Return a reader, publisher or anonymous identity when access is allowed."""
    provided = request.headers.get("authorization", "")
    if provided[:7].lower() == "bearer ":
        publisher = PUBLISHERS.verify(provided[7:].strip())
        return ("publisher", publisher) if publisher else None
    try:
        raw = provided.encode("latin1")
    except UnicodeEncodeError:
        return None
    if EXPECTED is not None and hmac.compare_digest(EXPECTED, raw):
        return ("reader", USERNAME)
    # Open-read mode: anything that is not a Bearer token (no header, stale/wrong Basic from a browser cache) reads anonymously.
    return ("anonymous", None) if OPEN_READ else None


def static_text(path, media_type):
    try:
        return Response(path.read_bytes(), media_type=media_type)
    except (FileNotFoundError, IsADirectoryError):
        return Response(status_code=404)


def web_asset(filename):
    target = (WEB / filename).resolve()
    media_type = WEB_TYPES.get(target.suffix.lower())
    if media_type is None or target.parent != WEB.resolve() or not target.is_file():
        return Response(status_code=404)
    return Response(target.read_bytes(), media_type=media_type)


def skill_package(entry, version):
    """(version row, package path) for a version of a packaged skill, or None."""
    for item in entry["versions"]:
        if item["version"] == version and item["package"] is not None:
            return item
    return None


def spa_versions(entry, db_versions):
    """SPA detail "历史版本": the served DB row plus every older published version (newest first)."""
    rows = []
    for item in entry["versions"]:
        row = next((row for row in db_versions
                    if row["version"] == item["version"] and row["release_notes"] == item["sha256"]), None)
        if row is None and item["package"] is not None:
            row = {"version": item["version"], "release_notes": item["sha256"], "file_size": item["size"],
                   "created_at": item["uploaded_at"] or item["updated_at"]}
        if row is not None:
            rows.append(row)
    return rows


def frontmatter(entry):
    digest = entry["sha256"]
    if digest not in FRONTMATTER_CACHE:
        try:
            meta = hub.parse_frontmatter(hub.read_skill_md(entry["package"], entry["name"], digest)) or {}
            FRONTMATTER_CACHE[digest] = {key: None if meta.get(key) is None else str(meta[key]) for key in ("name", "description")}
        except (OSError, KeyError, ValueError):
            return None
    return FRONTMATTER_CACHE[digest]


async def count_download(name, version, digest):
    record = await SkillVersion.filter(skill__name=name, version=version, release_notes=digest).first()
    if record is not None:
        await Skill.filter(id=record.skill_id).update(download_count=F("download_count") + 1)
        await DownloadLog.create(skill_id=record.skill_id, version=record.version)


async def api_v1(request, path, auth):
    path = path.rstrip("/") or "/"
    params = request.query_params
    if path in {"/api/v1", "/.well-known/skillhub.json"}:
        return JSONResponse(DISCOVERY)
    if path == "/api/v1/whoami":
        if auth[0] == "publisher":
            return JSONResponse({"publisher": auth[1]})
        return JSONResponse({"reader": USERNAME} if auth[0] == "reader" else {"anonymous": True})
    if path == "/api/v1/skills":
        term = (params.get("q") or "").casefold()
        tags = [value.casefold() for value in params.getlist("tag") if value]
        source = params.get("source")
        if source and source not in hub.SOURCES:
            return api_error(400, "invalid_source", "source 只能是 curated、community 或 reference")
        rows = []
        for entry in hub.ordered(EFFECTIVE.values()):
            if source and entry["source"] != source:
                continue
            labels = {label.casefold() for label in (entry["group"], *entry["tags"])}
            if any(value not in labels for value in tags):
                continue
            if term and not any(term in entry[field].casefold() for field in ("name", "title", "summary")):
                continue
            rows.append(hub.summary(entry))
        return JSONResponse({"protocol": hub.PROTOCOL, "total": len(rows), "skills": rows})
    match = v1_skill_route.fullmatch(path)
    if not match:
        return api_error(404, "not_found", "接口不存在")
    name, action = match.groups()
    if name in MERGED:
        return api_error(404, "merged_skill", f"技能 {name} 已合并到 {MERGED[name]}")
    entry = EFFECTIVE.get(name)
    if entry is None:
        return api_error(404, "skill_not_found", f"技能 {name} 不存在")
    if action is None:
        body = hub.summary(entry)
        body["versions"] = hub.version_rows(entry)
        body["frontmatter"] = await run_in_threadpool(frontmatter, entry) if entry["package"] is not None else None
        return JSONResponse(body)
    if entry["package"] is None:
        return api_error(404, "no_package", f"技能 {name} 暂无安装包（仅有技能介绍）")
    version = params.get("version") or entry["version"]
    if not hub.SEMVER.fullmatch(version):
        return api_error(400, "invalid_version", "版本号必须是 x.y.z 格式（如 1.2.3）")
    item = skill_package(entry, version)
    if item is None:
        return api_error(404, "version_not_found", f"技能 {name} 没有版本 {version}")
    if action == "readme":
        try:
            text = await run_in_threadpool(hub.read_skill_md, item["package"], name, item["sha256"])
        except (OSError, KeyError, ValueError):
            return api_error(503, "package_unreadable", "安装包暂时无法读取")
        return Response(text, media_type="text/markdown; charset=utf-8")
    if request.method == "GET" and version == entry["version"]:
        await count_download(name, version, item["sha256"])
    return FileResponse(
        item["package"], media_type="application/zip", filename=f"{name}-{version}.zip",
        headers={"X-Skill-Name": name, "X-Skill-Version": version, "X-Skill-Sha256": item["sha256"]},
    )


async def read_upload(request):
    """Read the multipart body within the size limits; return (fields, blob)."""
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise hub.ApiError(400, "invalid_content_type", "请使用 multipart/form-data 上传（字段 file）")
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdigit():
            raise hub.ApiError(400, "invalid_length", "Content-Length 不合法")
        if int(length) > hub.MAX_BODY_BYTES:
            raise hub.ApiError(413, "request_too_large", f"请求体不能超过 {hub.MAX_BODY_BYTES // 1024 // 1024} MiB")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > hub.MAX_BODY_BYTES:
            raise hub.ApiError(413, "request_too_large", f"请求体不能超过 {hub.MAX_BODY_BYTES // 1024 // 1024} MiB")
        chunks.append(chunk)
    request._body = b"".join(chunks)
    try:
        form = await request.form(max_files=1, max_fields=16)
    except Exception:
        raise hub.ApiError(400, "invalid_form", "无法解析上传表单") from None
    try:
        upload = form.get("file")
        if upload is None or isinstance(upload, str):
            raise hub.ApiError(400, "missing_file", "缺少 file 字段（zip 压缩包）")
        blob = await upload.read(hub.MAX_ARCHIVE_BYTES + 1)
        fields = {key: form.get(key) for key in ("version", "title", "summary", "tags") if isinstance(form.get(key), str)}
    finally:
        await form.close()
    return fields, blob


async def api_upload(request, publisher):
    audit = {"uploader": publisher, "name": None, "version": None, "sha256": None}
    try:
        fields, received = await read_upload(request)
        audit["received_sha256"] = hashlib.sha256(received).hexdigest()
        audit["received_size"] = len(received)
        info = await run_in_threadpool(hub.validate_package, received)
        # Store, hash and serve the canonical re-pack of the validated contents, not the uploaded bytes.
        blob = info["blob"]
        audit["sha256"] = digest = hashlib.sha256(blob).hexdigest()
        audit["size"] = len(blob)
        name = audit["name"] = info["name"]
        requested = (fields.get("version") or "").strip()
        audit["version"] = requested or None
        if requested and not hub.upload_version_ok(requested):
            raise hub.ApiError(400, "invalid_version", "版本号必须是 x.y.z 格式，每段为 0–999999 的整数（如 1.2.3）")
        title = hub.clean_text(fields["title"], hub.MAX_TITLE_CHARS, "title") if fields.get("title", "").strip() else None
        summary = hub.clean_text(fields["summary"], hub.MAX_SUMMARY_CHARS, "summary") if fields.get("summary", "").strip() else None
        tags = hub.parse_tags(fields["tags"]) if "tags" in fields else None
        async with REGISTRY.lock:
            fd = await run_in_threadpool(REGISTRY.acquire)
            try:
                if REGISTRY.changed():
                    await apply_registry_change()
                if REGISTRY.error:
                    raise hub.ApiError(503, "registry_unavailable", "发布记录暂时无法读取，请联系管理员")
                release = await publish(request, publisher, name, digest, blob, info, requested, title, summary, tags, audit)
            finally:
                REGISTRY.release(fd)
        REGISTRY.audit(**audit, result="accepted")
        return JSONResponse({"skill": hub.summary(EFFECTIVE[name]), "release": release}, status_code=201)
    except hub.ApiError as error:
        REGISTRY.audit(**audit, result="rejected", error=error.code, message=error.message)
        return api_error(error.status, error.code, error.message)
    except Exception as error:
        REGISTRY.audit(**audit, result="error", error=type(error).__name__)
        print("upload failed:", repr(error), flush=True)
        return api_error(500, "internal_error", "服务器内部错误，上传未完成")


async def publish(request, publisher, name, digest, blob, info, requested, title, summary, tags, audit):
    """Register a validated package as a new release. Caller holds REGISTRY.lock and the registry file lock."""
    if name in MERGED:
        raise hub.ApiError(409, "merged_skill", f"{name} 已合并到 {MERGED[name]}，不能再上传")
    current = EFFECTIVE.get(name)
    served = current["version"] if current is not None and current["package"] is not None else None
    history = [row for row in REGISTRY.releases if row["name"] == name]
    # Every version ever used for this name, withdrawn ones included, stays reserved.
    taken = {row["version"] for row in history} | ({CATALOG[name]["version"]} if name in CATALOG else set())
    if requested:
        version = requested
    else:
        version = hub.bump_patch(served) if served else "1.0.0"
        while version in taken:
            version = hub.bump_patch(version)
    audit["version"] = version
    if not hub.upload_version_ok(version):
        raise hub.ApiError(409, "version_overflow", f"自动递增得到的版本 {version} 超出范围（每段最大 999999），请显式指定更大的 minor 或 major 版本")
    if served and hub.semver_key(version) <= hub.semver_key(served):
        raise hub.ApiError(409, "version_conflict", f"版本 {version} 必须大于当前版本 {served}")
    if version in taken:
        raise hub.ApiError(409, "version_conflict", f"版本 {version} 已经发布过（可能已被撤回），请换一个版本号")
    if any(row["sha256"] == digest and row.get("yanked_at") for row in history) or digest in WITHDRAWN.get(name, ()):
        raise hub.ApiError(409, "withdrawn_package", "该安装包已被撤回，不能重新发布")
    if current is not None and any(item["sha256"] == digest for item in current["versions"]):
        raise hub.ApiError(409, "duplicate_package", "相同内容的安装包已发布过")
    kind = "curated-update" if name in CATALOG else "reference-package" if name in REFERENCE_SKILLS else "community"
    release = {
        "name": name, "version": version, "sha256": digest, "size": len(blob), "uploader": publisher,
        "uploaded_at": hub.utc_now(),
        "title": title or (current["title"] if current else hub.clean_text(name, hub.MAX_TITLE_CHARS, "title")),
        "summary": summary or (current["summary"] if current else hub.clean_text(info["description"][:hub.MAX_SUMMARY_CHARS], hub.MAX_SUMMARY_CHARS, "summary")),
        "tags": tags if tags is not None else (list(current["tags"]) if current else []),
        "kind": kind,
    }
    await run_in_threadpool(REGISTRY.store_package, digest, blob)
    releases = [*REGISTRY.releases, release]
    candidate = hub.build_effective(CATALOG, MERGED, REFERENCE_SKILLS, releases, LIBRARY, REGISTRY)[name]
    author, cfg = request.app.state.hub_author, request.app.state.hub_cfg
    try:
        try:
            await ensure_db_version(name, candidate, blob, author, cfg, strict=False)
        except ValueError as error:  # upstream refusal, e.g. the name belongs to another DB author
            raise hub.ApiError(409, "registration_conflict", f"无法登记该技能：{error}") from None
        await run_in_threadpool(REGISTRY.save, releases)
    except Exception:
        record = await SkillVersion.filter(skill__name=name, version=version, release_notes=digest).prefetch_related("skill").first()
        if record is not None:
            await drop_version(record, author, cfg)
        raise
    refresh_effective()
    await prune_db(author, cfg, {name})
    return release


@app.middleware("http")
async def private_catalog(request, downstream):
    path = request.url.path
    auth = authenticate(request)
    if auth is None:
        return unauthorized(path)
    await sync_registry()
    response = await route(request, downstream, path, auth)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = CSP
    return response


async def route(request, downstream, path, auth):
    if request.method not in {"GET", "HEAD"}:
        if request.method == "POST" and path.rstrip("/") == "/api/v1/skills":
            if auth[0] != "publisher":
                return unauthorized(path, "上传需要发布令牌：Authorization: Bearer <token>（联系管理员获取）")
            return await api_upload(request, auth[1])
        allow = "GET, HEAD, POST" if path.rstrip("/") == "/api/v1/skills" else "GET, HEAD"
        if is_api_path(path):
            return api_error(405, "method_not_allowed", "不支持的请求方法", {"Allow": allow})
        return Response(status_code=405, headers={"Allow": allow})
    if is_api_path(path):
        return await api_v1(request, path, auth)
    version = request.query_params.get("version")
    match = details.fullmatch(path)
    repository_match = repository_route.fullmatch(path)
    skill_match = skill_route.fullmatch(path)
    entry = packaged(skill_match[1]) if skill_match else None
    if skill_match and (name := skill_match[1]) in MERGED:
        if version is not None:
            return Response(status_code=404)
        response = RedirectResponse(f"/skills/{MERGED[name]}/files/references/{name}.md")
    elif entry is not None and version is not None and skill_package(entry, version) is None:
        return Response(status_code=404)
    elif skill_match and reference_entry(name) and not repository_match:
        response = reference_page(REFERENCE_SKILLS[name])
    elif repository_match:
        name, member = repository_match.groups()
        view = request.query_params.get("view", "preview")
        if entry is None or view not in {"preview", "source", "raw"}:
            return Response(status_code=404)
        # Any published version can be browsed (?version=, default: the served one).
        item = skill_package(entry, version or entry["version"])
        response = await run_in_threadpool(
            browse_release, ARCHIVES, name, entry["title"], item["version"], item["sha256"], member or "", view,
        )
    elif match:
        name, action = match.groups()
        entry = packaged(name)
        if reference_entry(name) and action is None and version is None:
            detail = reference_catalog_item(REFERENCE_SKILLS[name])
            response = JSONResponse(jsonable_encoder({**detail, "versions": []}))
        elif entry is None or (version is not None and skill_package(entry, version) is None):
            return Response(status_code=404)
        elif action is None:
            detail = await get_skill_detail(name)
            if detail is None:
                return Response(status_code=404)
            detail = overlay(detail, entry)
            del detail["latest_version"]
            detail["versions"] = spa_versions(entry, detail["versions"])
            response = JSONResponse(jsonable_encoder(detail))
        else:
            item = skill_package(entry, version or entry["version"])
            package = archive_path(ARCHIVES, item["sha256"])
            if package is None:
                return Response(status_code=404)
            if action == "readme":
                response = await run_in_threadpool(
                    browse_release, ARCHIVES, name, entry["title"], item["version"], item["sha256"], "SKILL.md", "raw",
                )
            elif item["version"] == entry["version"]:
                record = await SkillVersion.get(
                    skill__name=name, version=entry["version"], release_notes=entry["sha256"],
                )
                await Skill.filter(id=record.skill_id).update(download_count=F("download_count")+1)
                await DownloadLog.create(skill_id=record.skill_id, version=record.version)
                response = FileResponse(package, media_type="application/zip", filename=f"{name}-{record.version}.zip")
            else:  # older published versions stay downloadable (not counted), like /api/v1
                response = FileResponse(package, media_type="application/zip", filename=f"{name}-{item['version']}.zip")
    elif path == script_url:
        response = Response(script, media_type="application/javascript")
    elif path == "/assets/skill-repository.css":
        response = Response(repository_styles, media_type="text/css")
    elif path == "/assets/skill-repository-entry.js":
        response = Response(repository_entry, media_type="application/javascript")
    elif path == "/":
        response = HTMLResponse(home_page)
    elif path in {"/catalog", "/my"} or re.fullmatch(r"/skills?/[^/]+|/users?/[^/]+|/author/[^/]+", path):
        response = HTMLResponse(shell())
    elif path == "/assets/skillhub-home.css":
        response = Response(home_styles, media_type="text/css")
    elif path == "/assets/skillhub-home.js":
        response = Response(home_script, media_type="application/javascript")
    elif path == "/cli/skillhub.py":
        response = await run_in_threadpool(static_text, CLI, "text/x-python")
    elif path in {"/api", "/api/"}:
        response = await run_in_threadpool(static_text, WEB / "api.html", "text/html")
    elif path in {"/upload", "/upload/"}:
        response = await run_in_threadpool(static_text, WEB / "upload.html", "text/html")
    elif path.startswith("/assets/skillhub-web/"):
        asset = web_asset_route.fullmatch(path)
        response = await run_in_threadpool(web_asset, asset[1]) if asset else Response(status_code=404)
    elif path.startswith("/assets/") or path in {"/api/config", "/api/config/logo", "/api/skills/", "/favicon.ico"}:
        response = await downstream(request)
    else:
        return Response(status_code=404)
    return response


def disable_outbound_connections():
    # libseccomp applies this deny rule to the worker and all threads it creates.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    ctx = lib.seccomp_init(0x7fff0000)
    if not ctx:
        raise RuntimeError("Cannot initialize network policy")
    try:
        syscall = lib.seccomp_syscall_resolve_name(b"connect")
        if syscall < 0 or lib.seccomp_rule_add(ctx, 0x50000 | errno.EPERM, syscall, 0) or lib.seccomp_load(ctx):
            raise RuntimeError("Cannot apply network policy")
    finally:
        lib.seccomp_release(ctx)
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 9)) != errno.EPERM:
            raise RuntimeError("Outbound connection policy failed")


if __name__ == "__main__":
    disable_outbound_connections()
    uvicorn.run(app, host="127.0.0.1", port=18744, loop="asyncio", access_log=False, proxy_headers=False)
