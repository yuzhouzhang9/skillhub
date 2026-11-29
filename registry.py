"""SkillHub protocol v1 (skillhub/1): upload registry, publisher tokens and the effective catalog.

Everything here is storage/validation logic without web or DB dependencies; serve.py wires it up.
State lives in the service working directory (the "state dir"):
  uploads/<sha256>.zip      uploaded packages (content addressed, never inside library/)
  uploads/registry.json     accepted releases
  uploads/audit.log         one JSON line per upload attempt
  publishers.json           publisher token hashes (mode 600)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import struct
import threading
import unicodedata
import zlib
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import yaml

PROTOCOL = "skillhub/1"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# Any stored release version (also the ?version= query format).
SEMVER = re.compile(r"(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})")
# Versions accepted for new uploads (requested or auto-bumped): each part 0..999999, so a release can
# never be pinned at a value that later fails SEMVER, and there is always room for a higher version.
UPLOAD_SEMVER = re.compile(r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})")
DIGEST = re.compile(r"[a-f0-9]{64}")
TOKEN = re.compile(r"shp_[A-Za-z0-9_-]{43}")
PUBLISHER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)

MAX_BODY_BYTES = 9 * 1024 * 1024
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024  # == repository.MAX_ARCHIVE_BYTES
MAX_ENTRIES = 2000
MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_SKILL_MD_BYTES = 512 * 1024
MAX_TAGS = 12
MAX_TAG_CHARS = 24
MAX_TITLE_CHARS = 100
MAX_SUMMARY_CHARS = 1000
SOURCES = ("curated", "community", "reference")
KINDS = {"community", "curated-update", "reference-package"}
COMMUNITY_TAG = "社区"


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def semver_key(version):
    return tuple(int(part) for part in version.split("."))


def bump_patch(version):
    major, minor, patch = semver_key(version)
    return f"{major}.{minor}.{patch + 1}"


def upload_version_ok(version):
    """True when `version` may be published now (and therefore always loads again from registry.json)."""
    return bool(UPLOAD_SEMVER.fullmatch(version or "")) and bool(SEMVER.fullmatch(version))


def printable(value):
    """No control, format (bidi/zero-width), separator other than ' ', surrogate or private-use characters."""
    return all(char == " " or char.isprintable() for char in value)


def path_key(path):
    """Collision key for archive paths: case- and Unicode-normalization-insensitive (macOS/Windows file systems)."""
    return unicodedata.normalize("NFC", path).casefold()


def write_atomic(path: Path, data: bytes, mode=0o600):
    """Write to a temp file in the same directory, fsync, rename, fsync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def parse_frontmatter(text):
    match = FRONTMATTER.match(text.lstrip("﻿"))
    if not match:
        return None
    try:
        data = yaml.safe_load(match[1])
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def clean_text(value, limit, field):
    value = " ".join(str(value).split())
    if not printable(value):
        raise ApiError(400, "invalid_field", f"{field} 含有非法字符")
    if len(value) > limit:
        raise ApiError(400, "invalid_field", f"{field} 不能超过 {limit} 个字符")
    return value


def parse_tags(raw):
    raw = raw.strip()
    if raw.startswith("["):
        try:
            values = json.loads(raw)
        except ValueError:
            raise ApiError(400, "invalid_tags", "tags 不是合法的 JSON 数组") from None
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ApiError(400, "invalid_tags", "tags 必须是字符串数组")
    else:
        values = re.split(r"[,，]", raw)
    tags = []
    for value in values:
        value = " ".join(value.split())
        if not value or value in tags:
            continue
        if len(value) > MAX_TAG_CHARS or not printable(value):
            raise ApiError(400, "invalid_tags", f"标签「{value[:30]}」不合法（每个标签不超过 {MAX_TAG_CHARS} 个字符）")
        tags.append(value)
    if len(tags) > MAX_TAGS:
        raise ApiError(400, "invalid_tags", f"标签最多 {MAX_TAGS} 个")
    return tags


def _invalid(message="压缩包已损坏或条目大小与内容不一致"):
    return ApiError(422, "invalid_zip", message)


def inflate_member(blob, archive, info):
    """Inflate one member from its raw stream, refusing any size, CRC or stream-end mismatch.

    zipfile itself truncates output at the declared file_size and checks the CRC of that prefix only, while
    unzip/ditto write the whole stream; so the declared sizes are verified against the actual stream here.
    """
    try:
        archive.open(info).close()  # validates the local header (signature, name, flags)
    except (BadZipFile, NotImplementedError, OSError, RuntimeError, ValueError, EOFError):
        raise _invalid() from None
    offset = info.header_offset
    header = blob[offset:offset + 30]
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise _invalid()
    name_length, extra_length = struct.unpack("<HH", header[26:30])
    start = offset + 30 + name_length + extra_length
    raw = blob[start:start + info.compress_size]
    if len(raw) != info.compress_size:
        raise _invalid()
    if info.compress_type == ZIP_STORED:
        data = raw
    else:
        inflater = zlib.decompressobj(-zlib.MAX_WBITS)
        try:
            data = inflater.decompress(raw, info.file_size + 1)
        except zlib.error:
            raise _invalid() from None
        if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
            raise _invalid()
    if len(data) != info.file_size or zlib.crc32(data) != info.CRC:
        raise _invalid()
    return data


def validate_package(blob: bytes):
    """Validate an uploaded skill zip and re-pack it canonically.

    Returns {"name", "description", "blob"} where blob is the canonical archive that gets stored, hashed and
    served (regular files and folders only, DEFLATE, normalized modes), so every consumer (server, file
    browser, unzip, ditto, CLI) sees exactly the validated contents. Raises ApiError.
    """
    if len(blob) > MAX_ARCHIVE_BYTES:
        raise ApiError(413, "archive_too_large", f"压缩包不能超过 {MAX_ARCHIVE_BYTES // 1024 // 1024} MiB")
    if not blob:
        raise ApiError(400, "missing_file", "上传的文件为空")
    try:
        archive = ZipFile(BytesIO(blob))
    except (BadZipFile, ValueError, OSError, NotImplementedError):
        raise ApiError(422, "invalid_zip", "文件不是合法的 zip 压缩包") from None
    with archive:
        entries = archive.infolist()
        if not entries:
            raise ApiError(422, "invalid_zip", "压缩包为空")
        if len(entries) > MAX_ENTRIES:
            raise ApiError(422, "too_many_entries", f"压缩包条目不能超过 {MAX_ENTRIES} 个")
        roots, seen, files, folders = set(), set(), set(), set()
        total = 0
        for entry in entries:
            raw = entry.filename
            if (entry.filename != entry.orig_filename or "\\" in raw or raw.startswith("/") or not printable(raw)):
                raise ApiError(422, "invalid_path", f"压缩包内路径不合法：{raw[:200]!r}")
            path = raw[:-1] if entry.is_dir() else raw
            parts = path.split("/")
            if any(part in {"", ".", ".."} for part in parts):
                raise ApiError(422, "invalid_path", f"压缩包内路径不合法：{raw[:200]!r}")
            key = path_key(path)
            if key in seen:
                raise ApiError(422, "duplicate_entry", f"压缩包内存在重复条目（含仅大小写或 Unicode 形式不同的同名条目）：{path[:200]}")
            seen.add(key)
            if entry.flag_bits & 0x1:
                raise ApiError(422, "encrypted_entry", "压缩包不能包含加密文件")
            if entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
                raise ApiError(422, "unsupported_compression", f"只支持 Stored / Deflate 压缩（{path[:200]} 使用了其他压缩方式）")
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if entry.is_dir():
                if kind not in {0, stat.S_IFDIR}:
                    raise ApiError(422, "invalid_entry", f"不支持的条目类型：{path[:200]}")
                folders.add(key)
            else:
                if kind not in {0, stat.S_IFREG}:
                    raise ApiError(422, "symlink_entry", f"压缩包不能包含符号链接或特殊文件：{path[:200]}")
                if len(parts) < 2:
                    raise ApiError(422, "invalid_layout", "压缩包根目录只能有一个以技能名命名的目录")
                files.add(key)
                total += entry.file_size
                if total > MAX_UNCOMPRESSED_BYTES:
                    raise ApiError(422, "too_large_uncompressed", f"解压后总大小不能超过 {MAX_UNCOMPRESSED_BYTES // 1024 // 1024} MiB")
                for index in range(1, len(parts)):
                    folders.add(path_key("/".join(parts[:index])))
            roots.add(parts[0])
        if len(roots) != 1:
            raise ApiError(422, "invalid_layout", "压缩包根目录只能有一个以技能名命名的目录")
        name = roots.pop()
        if not NAME.fullmatch(name):
            raise ApiError(422, "invalid_name", "技能名只能使用小写字母、数字和连字符，以字母或数字开头，最长 64 个字符")
        if files & folders:
            raise ApiError(422, "invalid_layout", "压缩包内文件与目录同名")
        skill_md = f"{name}/SKILL.md"
        if path_key(skill_md) not in files or skill_md not in archive.NameToInfo:
            raise ApiError(422, "missing_skill_md", f"缺少 {skill_md}")
        if archive.getinfo(skill_md).file_size > MAX_SKILL_MD_BYTES:
            raise ApiError(422, "invalid_skill_md", "SKILL.md 过大")
        canonical = BytesIO()
        text = None
        with ZipFile(canonical, "w") as writer:
            for entry in entries:
                year, *rest = entry.date_time
                date_time = (min(max(year, 1980), 2107), *rest)
                target = ZipInfo(entry.filename, date_time=date_time)
                target.create_system = 3
                if entry.is_dir():
                    target.external_attr = (stat.S_IFDIR | 0o755) << 16 | 0x10
                    writer.writestr(target, b"")
                    continue
                data = inflate_member(blob, archive, entry)
                if entry.filename == skill_md:
                    text = data
                mode = 0o755 if (entry.external_attr >> 16) & 0o111 else 0o644
                target.external_attr = (stat.S_IFREG | mode) << 16
                target.compress_type = ZIP_DEFLATED
                writer.writestr(target, data, compress_type=ZIP_DEFLATED, compresslevel=9)
                del data
        packed = canonical.getvalue()
    if len(packed) > MAX_ARCHIVE_BYTES:
        raise ApiError(413, "archive_too_large", f"重新打包后的压缩包超过 {MAX_ARCHIVE_BYTES // 1024 // 1024} MiB")
    try:
        text = text.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(422, "invalid_skill_md", "SKILL.md 必须是 UTF-8 文本") from None
    meta = parse_frontmatter(text)
    if meta is None:
        raise ApiError(422, "invalid_frontmatter", "SKILL.md 缺少 YAML frontmatter（--- 包围的 name/description）")
    if str(meta.get("name", "")).strip() != name:
        raise ApiError(422, "frontmatter_name_mismatch", f"SKILL.md frontmatter 的 name 必须等于目录名 {name}")
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ApiError(422, "missing_description", "SKILL.md frontmatter 必须包含非空的 description")
    description = " ".join(description.split())
    if not printable(description):
        raise ApiError(422, "invalid_description", "SKILL.md frontmatter 的 description 含有控制字符或不可见字符")
    return {"name": name, "description": description, "blob": packed}


def read_skill_md(package: Path, name: str, digest: str):
    """Read <name>/SKILL.md from a stored package after verifying its digest."""
    blob = package.read_bytes()
    if hashlib.sha256(blob).hexdigest() != digest:
        raise ValueError("Package digest mismatch")
    with ZipFile(BytesIO(blob)) as archive:
        info = archive.getinfo(f"{name}/SKILL.md")
        if info.file_size > MAX_SKILL_MD_BYTES:
            raise ValueError("SKILL.md too large")
        return archive.read(info).decode("utf-8")


class Publishers:
    """Publisher token hashes from publishers.json, re-read whenever the file changes."""

    def __init__(self, path: Path):
        self.path = path
        self._signature = None
        self._tokens = []

    def _refresh(self):
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self._signature, self._tokens = None, []
            return
        signature = (info.st_mtime_ns, info.st_ino, info.st_size)
        if signature == self._signature:
            return
        tokens = []
        try:
            for row in json.loads(self.path.read_text()).get("tokens", []):
                if row.get("revoked_at") is None and DIGEST.fullmatch(row.get("sha256", "")):
                    tokens.append((row["name"], bytes.fromhex(row["sha256"])))
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            tokens = []  # fail closed on a corrupt file
        self._signature, self._tokens = signature, tokens

    def verify(self, token: str):
        """Return the publisher name for a valid, unrevoked token, else None."""
        self._refresh()
        if not TOKEN.fullmatch(token):
            return None
        digest = hashlib.sha256(token.encode("ascii")).digest()
        found = None
        for name, stored in self._tokens:
            if hmac.compare_digest(stored, digest):
                found = name
        return found


def valid_release(row):
    return (isinstance(row, dict) and isinstance(row.get("name"), str) and NAME.fullmatch(row["name"])
            and isinstance(row.get("version"), str) and SEMVER.fullmatch(row["version"])
            and isinstance(row.get("sha256"), str) and DIGEST.fullmatch(row["sha256"])
            and row.get("kind") in KINDS and isinstance(row.get("yanked_at"), (str, type(None))))


class Registry:
    """uploads/registry.json: every accepted release, including withdrawn ("yanked") ones.

    The service and `skillhub_admin.py release ...` both rewrite the file under an exclusive flock on
    uploads/.registry.lock; the service re-reads it whenever it changes on disk, so a yank takes effect
    without a restart. Rows that fail validation are kept verbatim on rewrite (and reported), never dropped.
    """

    def __init__(self, state: Path):
        self.uploads = state / "uploads"
        self.path = self.uploads / "registry.json"
        self.audit_path = self.uploads / "audit.log"
        self.lock_path = self.uploads / ".registry.lock"
        self.lock = asyncio.Lock()
        self.releases, self.invalid, self.error = [], [], None
        self._signature = None
        self.reload(strict=True)

    def signature(self):
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return None
        return (info.st_mtime_ns, info.st_ino, info.st_size)

    def changed(self):
        return self.signature() != self._signature

    def reload(self, strict=False):
        """Re-read registry.json. A corrupt file keeps the previous state and sets .error (raises if strict)."""
        signature = self.signature()
        try:
            releases, invalid = [], []
            if signature is not None:
                rows = json.loads(self.path.read_text()).get("releases")
                if not isinstance(rows, list):
                    raise ValueError("registry.json: 'releases' must be a list")
                for row in rows:
                    if valid_release(row):
                        releases.append(row)
                    else:
                        invalid.append(row)
                        print("registry: invalid release kept but not served:",
                              json.dumps(row, ensure_ascii=False)[:300], flush=True)
        except (OSError, ValueError, AttributeError) as error:
            if strict:
                raise
            self._signature, self.error = signature, f"{type(error).__name__}: {error}"
            print("registry: cannot reload registry.json:", self.error, flush=True)
            return False
        self.releases, self.invalid, self.error, self._signature = releases, invalid, None, signature
        return True

    def acquire(self):
        """Take the cross-process registry lock (shared with skillhub_admin.py); returns the fd to release."""
        self.uploads.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return fd

    @staticmethod
    def release(fd):
        os.close(fd)  # closing the descriptor drops the flock

    def package(self, digest):
        path = self.uploads / f"{digest}.zip"
        return path if DIGEST.fullmatch(digest or "") and path.is_file() else None

    def store_package(self, digest, blob):
        path = self.uploads / f"{digest}.zip"
        if not path.is_file():
            write_atomic(path, blob)
        return path

    def save(self, releases):
        rows = [*releases, *self.invalid]
        data = json.dumps({"releases": rows}, ensure_ascii=False, indent=1).encode("utf-8") + b"\n"
        write_atomic(self.path, data)
        self.releases, self._signature = releases, self.signature()

    def audit(self, **fields):
        self.uploads.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps({"time": utc_now(), **fields}, ensure_ascii=False) + "\n"
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            stream.write(line)


def iso_mtime(path: Path):
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_effective(catalog, merged, references, releases, library: Path, registry: Registry):
    """name -> entry dict. Packaged entries carry "package" (Path) for the served release."""
    by_name = {}
    for release in releases:
        if release.get("yanked_at") or release["name"] in merged or registry.package(release["sha256"]) is None:
            continue
        by_name.setdefault(release["name"], []).append(release)
    effective = {}
    for name, row in catalog.items():
        package = library / f"{row['package_sha256']}.zip"
        base = {
            "version": row["version"], "sha256": row["package_sha256"],
            "size": package.stat().st_size if package.is_file() else None,
            "uploader": None, "uploaded_at": None, "kind": "curated",
            "title": row["title"], "summary": row["summary"], "tags": list(row.get("tags", ())),
            "package": package, "updated_at": iso_mtime(package) if package.is_file() else None,
        }
        effective[name] = packaged_entry(name, "curated", row.get("group_label") or "工作区", base, by_name.get(name, []), registry)
    for name, uploads in by_name.items():
        if name in catalog:
            continue
        effective[name] = packaged_entry(name, "community", COMMUNITY_TAG, None, uploads, registry)
    for name, row in references.items():
        if name in effective:
            continue
        effective[name] = {
            "name": name, "title": row["title"], "summary": row["summary"], "tags": list(row["tags"]),
            "group": "技能介绍", "source": "reference", "version": None, "sha256": None, "size": None,
            "uploader": None, "updated_at": datetime.fromisoformat(row["published_at"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "kind": None, "versions": [], "package": None, "author": row.get("author"),
        }
    return effective


def packaged_entry(name, source, group, base, uploads, registry):
    versions = [base] if base else []
    for release in uploads:
        versions.append({
            "version": release["version"], "sha256": release["sha256"], "size": release["size"],
            "uploader": release["uploader"], "uploaded_at": release["uploaded_at"], "kind": release["kind"],
            "title": release["title"], "summary": release["summary"], "tags": list(release.get("tags", ())),
            "package": registry.package(release["sha256"]), "updated_at": release["uploaded_at"],
        })
    versions.sort(key=lambda item: semver_key(item["version"]), reverse=True)
    served = versions[0]
    return {
        "name": name, "title": served["title"], "summary": served["summary"], "tags": served["tags"],
        "group": group, "source": source, "version": served["version"], "sha256": served["sha256"],
        "size": served["size"], "uploader": served["uploader"], "updated_at": served["updated_at"],
        "kind": served["kind"], "versions": versions, "package": served["package"],
    }


def summary(entry):
    name, packaged = entry["name"], entry["package"] is not None
    return {
        "name": name, "title": entry["title"], "summary": entry["summary"], "tags": list(entry["tags"]),
        "group": entry["group"], "source": entry["source"], "version": entry["version"],
        "sha256": entry["sha256"], "size": entry["size"], "uploader": entry["uploader"],
        "updated_at": entry["updated_at"],
        "urls": {
            "page": f"/skills/{name}",
            "files": f"/skills/{name}/files" if packaged else None,
            "download": f"/api/v1/skills/{name}/download" if packaged else None,
            "readme": f"/api/v1/skills/{name}/readme" if packaged else None,
            "api": f"/api/v1/skills/{name}",
        },
    }


def version_rows(entry):
    return [
        {key: item[key] for key in ("version", "sha256", "size", "uploader", "uploaded_at", "kind")}
        for item in entry["versions"]
    ]


def ordered(entries):
    """Curated first by title, then community by newest, then reference introductions by title."""
    by_title = lambda entry: (entry["title"].casefold(), entry["name"])
    curated = sorted((e for e in entries if e["source"] == "curated"), key=by_title)
    community = sorted((e for e in entries if e["source"] == "community"), key=lambda e: e["name"])
    community.sort(key=lambda e: e["updated_at"] or "", reverse=True)
    reference = sorted((e for e in entries if e["source"] == "reference"), key=by_title)
    return curated + community + reference


def spa_tags(entry):
    tags = [entry["group"], *entry["tags"]] if entry["source"] in {"curated", "community"} else list(entry["tags"])
    return list(dict.fromkeys(tags))
