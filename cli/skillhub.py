#!/usr/bin/env python3
"""SkillHub CLI — browse, install and publish skills (protocol skillhub/1).

Single file, Python >= 3.8, standard library only. Download it from <SkillHub>/cli/skillhub.py.

Configuration (environment variables, or the global flags in brackets):
  SKILLHUB_URL       server URL (default http://127.0.0.1:18744)            [--url]
  SKILLHUB_TOKEN     publisher token (Bearer); required for upload, also
                     accepted for reads                                       [--token]
  SKILLHUB_USER      reader user for Basic auth (default reader)
  SKILLHUB_PASSWORD  reader password (only if the site requires one; prompted on a terminal after a 401)
  SKILLHUB_CA        CA bundle / server certificate for TLS verification     [--cacert]
  SKILLHUB_INSECURE  1 = skip TLS verification (self-signed certificate)          [--insecure]

Examples:
  python3 skillhub.py list --tag 部署
  python3 skillhub.py info my-skill
  python3 skillhub.py install my-skill --target claude
  python3 skillhub.py install my-skill@1.0.7 --dir ./skills --force
  SKILLHUB_TOKEN=shp_... python3 skillhub.py upload ./my-skill --tags 工具,部署
"""
import argparse
import base64
import fnmatch
import getpass
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import ssl
import stat
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

__version__ = "1.0.0"
PROTOCOL = "skillhub/1"
DEFAULT_URL = "http://127.0.0.1:18744"
DEFAULT_USER = "reader"
TARGETS = {
    "agents": os.path.join("~", ".agent", "skills"),
    "claude": os.path.join("~", ".claude", "skills"),
    "codex": os.path.join("~", ".codex", "skills"),
}
SOURCES = ("curated", "community", "reference")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SKIP_NAMES = {".git", "__pycache__", ".DS_Store", "node_modules"}
# Never packaged by `upload <dir>`: hidden files/folders (unless --include-hidden) and likely secrets (always).
SECRET_PATTERNS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa*",
                   "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
                   ".aws", ".ssh", ".gnupg", ".docker", ".kube", "credentials.json", "*.tfstate")
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 2000
# Client-side extraction guards (the server enforces 32 MiB / 2000 entries on upload).
MAX_EXTRACT_BYTES = 256 * 1024 * 1024
MAX_EXTRACT_ENTRIES = 10000
CHUNK = 64 * 1024


class CliError(Exception):
    """A user-facing failure: printed as "错误：<message>" with a non-zero exit code."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.message, self.code = message, code


def truthy(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "y"}


# ---------------------------------------------------------------- HTTP client

class Client:
    def __init__(self, url, token=None, user=None, password=None, cacert=None, insecure=False):
        url = (url or DEFAULT_URL).strip().rstrip("/")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise CliError(f"SKILLHUB_URL 不合法：{url}（应形如 https://host:port）", 2)
        self.base = url
        self.token = (token or "").strip() or None
        self.user = user or DEFAULT_USER
        self.password = password
        context = None
        if parsed.scheme == "https":
            if cacert and not os.path.isfile(os.path.expanduser(cacert)):
                raise CliError(f"找不到 CA 证书文件：{cacert}", 2)
            context = ssl.create_default_context(cafile=os.path.expanduser(cacert) if cacert else None)
            if insecure:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
        handlers = [urllib.request.HTTPSHandler(context=context)] if context else []
        if is_loopback(parsed.hostname):
            handlers.append(urllib.request.ProxyHandler({}))  # never send loopback traffic to a proxy
        self.opener = urllib.request.build_opener(*handlers)

    # -- auth
    def auth_header(self, write=False):
        if self.token:
            return "Bearer " + self.token
        if write:
            if sys.stdin.isatty():
                self.token = prompt_secret("发布令牌（SKILLHUB_TOKEN，输入不回显）：").strip()
            if not self.token:
                raise CliError("上传需要发布令牌：设置环境变量 SKILLHUB_TOKEN 或使用 --token（联系管理员获取）")
            return "Bearer " + self.token
        if self.password is None:
            return None  # try anonymously first; the site may allow password-free reads (intranet)
        raw = f"{self.user}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    # -- requests
    def url(self, path, params=None):
        query = urllib.parse.urlencode(params or [], doseq=True)
        return self.base + path + ("?" + query if query else "")

    def open(self, path, params=None, data=None, headers=None, write=False, timeout=60):
        try:
            return self._open(path, params, data, headers, write, timeout)
        except AnonymousRejected:
            # The site requires the reader password: ask once (terminal only), then retry.
            if not sys.stdin.isatty():
                raise CliError("此站点需要浏览密码：设置 SKILLHUB_PASSWORD 和 SKILLHUB_USER，或设置 SKILLHUB_TOKEN") from None
            self.password = prompt_secret(f"SkillHub 密码（用户 {self.user}，输入不回显）：")
            return self._open(path, params, data, headers, write, timeout)

    def _open(self, path, params, data, headers, write, timeout):
        request = urllib.request.Request(self.url(path, params), data=data, method="POST" if data is not None else "GET")
        auth = self.auth_header(write)
        if auth:
            request.add_header("Authorization", auth)
        request.add_header("User-Agent", f"skillhub-cli/{__version__} python/{sys.version_info[0]}.{sys.version_info[1]}")
        request.add_header("Accept", "application/json, */*")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            return self.opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code == 401 and not auth:
                raise AnonymousRejected() from None
            raise api_failure(error, "bearer" if self.token else "basic") from None
        except urllib.error.URLError as error:
            raise network_failure(error.reason, self.base) from None
        except ssl.SSLError as error:
            raise network_failure(error, self.base) from None
        except OSError as error:  # timeouts, resets
            raise network_failure(error, self.base) from None

    def get_json(self, path, params=None):
        with self.open(path, params) as response:
            return decode_json(read_all(response))

    def get_bytes(self, path, params=None):
        with self.open(path, params) as response:
            return read_all(response)


class AnonymousRejected(Exception):
    """An anonymous read got 401: the site requires the reader password."""


def prompt_secret(prompt):
    try:
        return getpass.getpass(prompt)
    except EOFError:
        raise CliError("未输入凭据（可设置 SKILLHUB_PASSWORD 或 SKILLHUB_TOKEN 环境变量）") from None


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def read_all(response):
    try:
        return response.read()
    except OSError as error:
        raise CliError(f"读取服务器响应失败：{error}") from None


def decode_json(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CliError("服务器返回的不是 JSON（SKILLHUB_URL 是否指向 SkillHub？）") from None


def api_failure(error, scheme="basic"):
    status = error.code
    try:
        body = error.read()
    except OSError:
        body = b""
    message = code = None
    try:
        payload = json.loads(body.decode("utf-8"))
        message, code = payload["error"]["message"], payload["error"].get("code")
    except (ValueError, UnicodeDecodeError, KeyError, TypeError, AttributeError):
        pass
    if not message:
        message = {
            401: "认证失败：请检查 SKILLHUB_PASSWORD 或 SKILLHUB_TOKEN",
            403: "没有权限",
            404: "未找到（SKILLHUB_URL 是否正确？）",
            405: "服务器不支持该操作",
            413: "上传内容过大",
        }.get(status, f"服务器错误（HTTP {status}）")
    if status == 401:
        message = ("发布令牌无效或已吊销（检查 SKILLHUB_TOKEN / --token，或联系管理员重新获取）" if scheme == "bearer"
                   else "认证失败：浏览密码错误（检查 SKILLHUB_PASSWORD / SKILLHUB_USER）")
    suffix = f"HTTP {status}" + (f", {code}" if code else "")
    return CliError(f"{message}（{suffix}）")


def network_failure(reason, base):
    if isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason):
        return CliError(
            f"TLS 证书校验失败（{base} 使用自签名证书）。可用 --cacert/SKILLHUB_CA 指定服务器证书，"
            "或用 --insecure / SKILLHUB_INSECURE=1 跳过校验")
    return CliError(f"无法连接 {base}：{reason}")


# ---------------------------------------------------------------- output helpers

# Server-supplied text must not drive the terminal: C0/C1 controls (ESC, BEL, CSI ...) and bidi overrides
# are shown escaped (\x1b, \u202e); newlines and tabs are kept.
UNSAFE_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def safe(text):
    text = str(text)
    return UNSAFE_CHARS.sub(lambda m: "\\x%02x" % ord(m.group()) if ord(m.group()) < 0x100 else "\\u%04x" % ord(m.group()), text)


def out(text=""):
    sys.stdout.write(safe(text) + "\n")


def print_json(payload):
    out(json.dumps(payload, ensure_ascii=False, indent=2))


def width(text):
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 0 if unicodedata.combining(char) else 1 for char in text)


def clip(text, limit):
    if width(text) <= limit:
        return text
    result, used = "", 0
    for char in text:
        size = width(char)
        if used + size > limit - 1:
            break
        result, used = result + char, used + size
    return result + "…"


def pad(text, size):
    return text + " " * max(0, size - width(text))


def human_size(size):
    if size is None:
        return "-"
    for unit in ("B", "KiB", "MiB"):
        if size < 1024 or unit == "MiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return str(size)


def table(rows, headers):
    columns = list(zip(*([headers] + rows))) if rows else [[h] for h in headers]
    widths = [max(width(safe(cell)) for cell in column) for column in columns]
    if sys.stdout.isatty():
        total = shutil.get_terminal_size((120, 20)).columns
        fixed = sum(widths[:-1]) + 2 * (len(widths) - 1)
        widths[-1] = max(10, min(widths[-1], total - fixed - 1))
    lines = []
    for row in [headers] + rows:
        cells = [safe(cell) for cell in row]
        cells[-1] = clip(cells[-1], widths[-1])
        lines.append("  ".join(pad(cell, widths[i]) if i < len(cells) - 1 else cell for i, cell in enumerate(cells)))
    return "\n".join(lines)


def skill_path(name):
    return "/api/v1/skills/" + urllib.parse.quote(name, safe="")


def check_name(name):
    if not NAME_RE.match(name):
        raise CliError(f"技能名不合法：{name}（只能使用小写字母、数字和连字符）", 2)


# ---------------------------------------------------------------- commands

def cmd_list(client, args):
    params = []
    if args.query:
        params.append(("q", args.query))
    for tag in args.tag or []:
        params.append(("tag", tag))
    if args.source:
        params.append(("source", args.source))
    payload = client.get_json("/api/v1/skills", params)
    if args.json:
        print_json(payload)
        return 0
    skills = payload.get("skills", [])
    if not skills:
        out("没有匹配的技能")
        return 0
    rows = [[s["name"], s.get("version") or "-", s.get("source") or "-", s.get("title") or ""] for s in skills]
    out(table(rows, ["NAME", "VERSION", "SOURCE", "TITLE"]))
    out(f"\n共 {payload.get('total', len(skills))} 个技能。详情：skillhub.py info <name>；安装：skillhub.py install <name>")
    return 0


def cmd_info(client, args):
    check_name(args.name)
    skill = client.get_json(skill_path(args.name))
    if args.json:
        print_json(skill)
        return 0
    base = client.base
    urls = skill.get("urls") or {}
    out(f"{skill['name']}  {skill.get('title') or ''}")
    out(f"  来源      {skill.get('source')}" + (f"（分组：{skill['group']}）" if skill.get("group") else ""))
    out(f"  当前版本  {skill.get('version') or '-（暂无安装包，仅有技能介绍）'}")
    if skill.get("sha256"):
        out(f"  sha256    {skill['sha256']}")
        out(f"  大小      {human_size(skill.get('size'))}")
    if skill.get("uploader"):
        out(f"  发布者    {skill['uploader']}")
    out(f"  更新时间  {skill.get('updated_at') or '-'}")
    if skill.get("tags"):
        out(f"  标签      {', '.join(skill['tags'])}")
    out(f"  页面      {base}{urls.get('page', '/skills/' + skill['name'])}")
    if skill.get("summary"):
        out("")
        out("  " + skill["summary"])
    front = skill.get("frontmatter")
    if front and front.get("description") and front.get("description") != skill.get("summary"):
        out("")
        out("  SKILL.md description: " + front["description"])
    versions = skill.get("versions") or []
    if versions:
        out("")
        out("  版本：")
        rows = [[v["version"], v.get("kind") or "-", v.get("uploader") or "-", v.get("uploaded_at") or "-",
                 human_size(v.get("size")), (v.get("sha256") or "")[:12]] for v in versions]
        out("    " + table(rows, ["VERSION", "KIND", "UPLOADER", "UPLOADED_AT", "SIZE", "SHA256"]).replace("\n", "\n    "))
        out("")
        out(f"  安装：python3 skillhub.py install {skill['name']}  （指定版本：{skill['name']}@<version>）")
    return 0


def cmd_readme(client, args):
    check_name(args.name)
    params = [("version", args.version)] if args.version else None
    raw = client.get_bytes(skill_path(args.name) + "/readme", params)
    stream = getattr(sys.stdout, "buffer", None)
    if sys.stdout.isatty():  # a terminal gets the text with control sequences escaped; pipes get the exact bytes
        text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
        out(text[:-1] if text.endswith("\n") else text)
    elif stream is not None:
        sys.stdout.flush()
        stream.write(raw if raw.endswith(b"\n") else raw + b"\n")
        stream.flush()
    else:
        out(raw.decode("utf-8", "replace"))
    return 0


def parse_spec(spec):
    name, _, version = spec.partition("@")
    check_name(name)
    if "@" in spec and not SEMVER_RE.match(version):
        raise CliError(f"版本号不合法：{version}（应为 x.y.z）", 2)
    return name, version or None


def cmd_install(client, args):
    name, version = parse_spec(args.spec)
    root = os.path.abspath(os.path.expanduser(args.dir if args.dir else TARGETS[args.target or "agents"]))
    dest = os.path.join(root, name)
    if os.path.lexists(dest) and not args.force:
        raise CliError(f"目标已存在：{dest}（使用 --force 覆盖）")

    skill = client.get_json(skill_path(name))
    if not skill.get("version"):
        raise CliError(f"技能 {name} 暂无安装包（仅有技能介绍），无法安装")
    version = version or skill["version"]
    known = {v["version"]: v for v in skill.get("versions") or []}
    if version not in known:
        available = "、".join(known) or "无"
        raise CliError(f"技能 {name} 没有版本 {version}（可用版本：{available}）")
    expected = known[version].get("sha256")
    if not expected:
        raise CliError(f"服务器未提供 {name}@{version} 的 sha256，无法校验")

    try:
        os.makedirs(root, exist_ok=True)
    except OSError as error:
        raise CliError(f"无法创建目录 {root}：{error}") from None
    staging = tempfile.mkdtemp(prefix=f".skillhub-{name}-", dir=root)
    try:
        package = os.path.join(staging, f"{name}-{version}.zip")
        digest, header_digest, header_version = download(client, name, version, package)
        if digest != expected or (header_digest and header_digest != expected):
            raise CliError(f"sha256 校验失败：期望 {expected}，实际 {digest}（下载内容与目录不一致，已中止）")
        if header_version and header_version != version:
            raise CliError(f"服务器返回的版本 {header_version} 与请求的 {version} 不一致，已中止")
        extracted = os.path.join(staging, "tree")
        os.mkdir(extracted)
        count = safe_extract(package, name, extracted)
        replace_tree(os.path.join(extracted, name), dest, os.path.join(staging, "previous"), args.force)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    out(f"已安装 {name}@{version} → {dest}（{count} 个文件，sha256 校验通过）")
    return 0


def download(client, name, version, target):
    hasher = hashlib.sha256()
    with client.open(skill_path(name) + "/download", [("version", version)], timeout=120) as response, \
            open(target, "xb") as stream:
        total = 0
        while True:
            try:
                chunk = response.read(CHUNK)
            except OSError as error:
                raise CliError(f"下载中断：{error}") from None
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_EXTRACT_BYTES:
                raise CliError("安装包异常过大，已中止")
            hasher.update(chunk)
            stream.write(chunk)
        return hasher.hexdigest(), (response.headers.get("X-Skill-Sha256") or "").lower(), response.headers.get("X-Skill-Version")


def safe_extract(package, name, target):
    """Extract <name>/... from the zip into target, refusing traversal, links and special files."""
    try:
        archive = zipfile.ZipFile(package)
    except (zipfile.BadZipFile, OSError) as error:
        raise CliError(f"安装包不是合法的 zip：{error}") from None
    base = os.path.realpath(target)
    try:
        return extract_entries(archive, name, base)
    except OSError as error:
        raise CliError(f"解压失败：{error}，已中止") from None
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, ValueError) as error:
        raise CliError(f"安装包已损坏或使用了不支持的压缩方式：{error}，已中止") from None


def extract_entries(archive, name, base):
    seen, files, total = set(), 0, 0
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_EXTRACT_ENTRIES:
            raise CliError("安装包条目过多，已中止")
        for entry in entries:
            raw = entry.filename
            is_dir = raw.endswith("/")
            path = raw[:-1] if is_dir else raw
            parts = path.split("/")
            if ("\\" in raw or raw.startswith("/") or ":" in parts[0] or parts[0] != name
                    or any(part in {"", ".", ".."} for part in parts)
                    or any(ord(char) < 32 or ord(char) == 127 for char in raw)):
                raise CliError(f"安装包内路径不安全：{raw!r}，已中止")
            # Case-insensitive / Unicode-normalizing file systems (macOS, Windows) would merge such entries.
            key = unicodedata.normalize("NFC", path).casefold()
            if key in seen:
                raise CliError(f"安装包内存在重复条目（含仅大小写或 Unicode 形式不同的同名条目）：{path}，已中止")
            seen.add(key)
            mode = entry.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if kind not in {0, stat.S_IFDIR if is_dir else stat.S_IFREG}:
                raise CliError(f"安装包包含符号链接或特殊文件：{path}，已中止")
            if entry.flag_bits & 0x1:
                raise CliError(f"安装包包含加密条目：{path}，已中止")
            destination = os.path.join(base, *parts)
            if os.path.commonpath([base, os.path.realpath(os.path.dirname(destination))]) != base:
                raise CliError(f"安装包内路径越界：{raw!r}，已中止")
            if is_dir:
                os.makedirs(destination, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            with archive.open(entry) as source, open(destination, "xb") as sink:
                while True:
                    chunk = source.read(CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_EXTRACT_BYTES:
                        raise CliError("安装包解压后过大，已中止")
                    sink.write(chunk)
            os.chmod(destination, 0o755 if mode & 0o111 else 0o644)
            files += 1
    if not os.path.isfile(os.path.join(base, name, "SKILL.md")):
        raise CliError(f"安装包缺少 {name}/SKILL.md，已中止")
    return files


def replace_tree(new, dest, backup, force):
    """Move new into dest; an existing dest (dir, file or symlink) is moved aside first and restored on failure."""
    if os.path.lexists(dest):
        if not force:
            raise CliError(f"目标已存在：{dest}（使用 --force 覆盖）")
        os.rename(dest, backup)
        try:
            os.rename(new, dest)
        except OSError as error:
            os.rename(backup, dest)
            raise CliError(f"无法写入 {dest}：{error}") from None
    else:
        try:
            os.rename(new, dest)
        except OSError as error:
            raise CliError(f"无法写入 {dest}：{error}") from None


def skip_reason(filename, include_hidden):
    """Why a file/folder name is left out of an uploaded package (None = packaged)."""
    if filename in SKIP_NAMES:
        return "skip"
    if any(fnmatch.fnmatch(filename.lower(), pattern) for pattern in SECRET_PATTERNS):
        return "secret"
    if filename.startswith(".") and not include_hidden:
        return "hidden"
    return None


def build_zip(directory, include_hidden=False):
    """Zip a skill directory with its own name as the single root; returns (name, bytes, files, skipped).

    Leaves out .git/__pycache__/.DS_Store/node_modules, likely secrets (.env, *.pem, id_rsa, .aws, ...)
    and, unless include_hidden, every other hidden file or folder."""
    directory = os.path.abspath(os.path.expanduser(directory))
    name = os.path.basename(directory)
    if not NAME_RE.match(name):
        raise CliError(f"目录名即技能名，必须只含小写字母、数字和连字符：{name}")
    if not os.path.isfile(os.path.join(directory, "SKILL.md")):
        raise CliError(f"{directory} 下缺少 SKILL.md")
    buffer = io.BytesIO()
    packed, skipped = [], []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
        for current, folders, filenames in os.walk(directory):
            kept = []
            for folder in sorted(folders):
                reason = skip_reason(folder, include_hidden)
                relative = os.path.relpath(os.path.join(current, folder), directory).replace(os.sep, "/") + "/"
                if reason:
                    if reason != "skip":
                        skipped.append((relative, reason))
                    continue
                if os.path.islink(os.path.join(current, folder)):
                    raise CliError(f"不支持符号链接：{os.path.join(current, folder)}")
                kept.append(folder)
            folders[:] = kept
            for filename in sorted(filenames):
                reason = skip_reason(filename, include_hidden)
                if reason:
                    if reason != "skip":
                        skipped.append((os.path.relpath(os.path.join(current, filename), directory).replace(os.sep, "/"), reason))
                    continue
                full = os.path.join(current, filename)
                if os.path.islink(full):
                    raise CliError(f"不支持符号链接：{full}")
                if not os.path.isfile(full):
                    raise CliError(f"不支持的特殊文件：{full}")
                relative = os.path.relpath(full, directory).replace(os.sep, "/")
                archive.write(full, name + "/" + relative)
                packed.append(relative)
                if len(packed) > MAX_ENTRIES:
                    raise CliError(f"文件数超过 {MAX_ENTRIES} 个")
    return name, buffer.getvalue(), packed, skipped


def multipart(fields, file_field, filename, blob):
    boundary = "----skillhub" + uuid.uuid4().hex
    body = io.BytesIO()
    for key, value in fields:
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        body.write(value.encode("utf-8") + b"\r\n")
    body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
               "Content-Type: application/zip\r\n\r\n".encode("utf-8"))
    body.write(blob + b"\r\n")
    body.write(f"--{boundary}--\r\n".encode("ascii"))
    return body.getvalue(), "multipart/form-data; boundary=" + boundary


def cmd_upload(client, args):
    path = os.path.expanduser(args.path)
    if args.version and not SEMVER_RE.match(args.version):
        raise CliError(f"版本号不合法：{args.version}（应为 x.y.z）", 2)
    if not args.dry_run:
        client.auth_header(write=True)  # fail (or prompt) for the token before doing any work
    if os.path.isdir(path):
        name, blob, files, skipped = build_zip(path, args.include_hidden)
        if args.json and args.dry_run:
            print_json({"name": name, "size": len(blob), "files": files,
                        "skipped": [{"path": item, "reason": reason} for item, reason in skipped]})
            return 0
        if not args.json or args.dry_run:
            labels = {"secret": "疑似密钥/凭据", "hidden": "隐藏文件，--include-hidden 可包含"}
            lines = [f"将上传 {name}/ 中的 {len(files)} 个文件（{human_size(len(blob))}）："]
            lines += [f"  {name}/{item}" for item in files]
            if skipped:
                lines.append(f"已跳过 {len(skipped)} 项：")
                lines += [f"  {item}（{labels[reason]}）" for item, reason in skipped]
            sys.stderr.write(safe("\n".join(lines)) + "\n")
        filename = name + ".zip"
    elif os.path.isfile(path):
        if not zipfile.is_zipfile(path):
            raise CliError(f"{path} 不是 zip 文件（PATH 应为含 SKILL.md 的技能目录或 .zip）")
        with open(path, "rb") as stream:
            blob = stream.read()
        filename = os.path.basename(path)
    else:
        raise CliError(f"找不到 {path}")
    if len(blob) > MAX_ARCHIVE_BYTES:
        raise CliError(f"压缩包 {human_size(len(blob))} 超过上限 {MAX_ARCHIVE_BYTES // 1024 // 1024} MiB")
    if args.dry_run:
        if os.path.isfile(path):
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                names = archive.namelist()
            if args.json:
                print_json({"size": len(blob), "files": names})
            else:
                sys.stderr.write(safe("\n".join([f"将上传 {filename}（{len(names)} 个条目，{human_size(len(blob))}）："]
                                                 + [f"  {item}" for item in names])) + "\n")
        sys.stderr.write("--dry-run：未上传。\n")
        return 0
    fields = [(key, value) for key, value in (("version", args.version), ("title", args.title),
                                              ("summary", args.summary), ("tags", args.tags)) if value is not None]
    body, content_type = multipart(fields, "file", filename, blob)
    with client.open("/api/v1/skills", data=body, headers={"Content-Type": content_type}, write=True, timeout=180) as response:
        payload = decode_json(read_all(response))
    if args.json:
        print_json(payload)
        return 0
    release, skill = payload.get("release") or {}, payload.get("skill") or {}
    urls = skill.get("urls") or {}
    out(f"已发布 {release.get('name')}@{release.get('version')}（{release.get('kind')}，发布者 {release.get('uploader')}）")
    out(f"  sha256  {release.get('sha256')}")
    out(f"  页面    {client.base}{urls.get('page', '/skills/' + str(release.get('name')))}")
    out(f"  安装    python3 skillhub.py install {release.get('name')}")
    return 0


def cmd_whoami(client, args):
    payload = client.get_json("/api/v1/whoami")
    if args.json:
        print_json(payload)
    elif "publisher" in payload:
        out(f"发布者：{payload['publisher']}（可上传）")
    else:
        if payload.get("anonymous"):
            out("匿名访问（只读；站点当前免密，上传需设置 SKILLHUB_TOKEN）")
        else:
            out(f"浏览用户：{payload.get('reader')}（只读）")
    return 0


def cmd_version(_client, args):
    if args.json:
        print_json({"cli": __version__, "protocol": PROTOCOL, "python": sys.version.split()[0]})
    else:
        out(f"skillhub-cli {__version__}（协议 {PROTOCOL}，Python {sys.version.split()[0]}）")
    return 0


# ---------------------------------------------------------------- argument parsing

def global_options(defaults):
    """Global flags, accepted both before and after the subcommand."""
    parser = argparse.ArgumentParser(add_help=False)
    value = (lambda v: v) if defaults else (lambda v: argparse.SUPPRESS)
    group = parser.add_argument_group("全局选项")
    group.add_argument("--url", default=value(None), help=f"服务器地址（SKILLHUB_URL，默认 {DEFAULT_URL}）")
    group.add_argument("--token", default=value(None), help="发布令牌（SKILLHUB_TOKEN）；建议用环境变量，避免留在 shell 历史")
    group.add_argument("--insecure", action="store_true", default=value(False), help="跳过 TLS 证书校验（SKILLHUB_INSECURE=1）")
    group.add_argument("--cacert", default=value(None), help="CA 证书 / 服务器证书文件（SKILLHUB_CA）")
    group.add_argument("--json", action="store_true", default=value(False), help="输出原始 JSON")
    return parser


def build_parser():
    top = global_options(True)
    sub_common = global_options(False)
    parser = argparse.ArgumentParser(
        prog="skillhub.py", parents=[top],
        description=f"SkillHub 命令行（协议 {PROTOCOL}）：浏览、安装、发布技能。",
        epilog="环境变量：SKILLHUB_URL SKILLHUB_TOKEN SKILLHUB_USER SKILLHUB_PASSWORD SKILLHUB_CA SKILLHUB_INSECURE")
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    p = commands.add_parser("list", parents=[sub_common], help="列出技能")
    p.add_argument("-q", "--query", metavar="TEXT", help="按名称/标题/简介搜索（不区分大小写）")
    p.add_argument("--tag", action="append", metavar="T", help="按标签筛选，可重复（同时满足）")
    p.add_argument("--source", choices=SOURCES, help="按来源筛选")
    p.set_defaults(func=cmd_list)

    p = commands.add_parser("info", parents=[sub_common], help="查看技能详情与版本")
    p.add_argument("name")
    p.set_defaults(func=cmd_info)

    p = commands.add_parser("readme", parents=[sub_common], help="输出技能的 SKILL.md")
    p.add_argument("name")
    p.add_argument("--version", metavar="V", help="指定版本（默认当前版本）")
    p.set_defaults(func=cmd_readme)

    p = commands.add_parser("install", parents=[sub_common], help="下载、校验并安装技能")
    p.add_argument("spec", metavar="NAME[@VERSION]")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--dir", metavar="DIR", help="安装到 DIR/<name>")
    where.add_argument("--target", choices=sorted(TARGETS),
                       help="agents → ~/.agent/skills（默认）, claude → ~/.claude/skills, codex → ~/.codex/skills")
    p.add_argument("--force", action="store_true", help="覆盖已存在的同名目录")
    p.set_defaults(func=cmd_install)

    p = commands.add_parser("upload", parents=[sub_common], help="发布技能（需要发布令牌）")
    p.add_argument("path", metavar="PATH", help="含 SKILL.md 的技能目录（目录名即技能名）或 .zip")
    p.add_argument("--version", metavar="V", help="版本号 x.y.z（默认在当前版本上加 1 个补丁号，新技能为 1.0.0）")
    p.add_argument("--title", metavar="T", help="标题（默认沿用现有标题，或 SKILL.md 的 name）")
    p.add_argument("--summary", metavar="S", help="简介（默认沿用现有简介，或 SKILL.md 的 description）")
    p.add_argument("--tags", metavar="a,b", help="标签，逗号分隔（最多 12 个，每个不超过 24 字）")
    p.add_argument("--include-hidden", action="store_true",
                   help="打包目录时包含隐藏文件（默认跳过；.env、*.pem、id_rsa、.aws 等疑似密钥始终跳过）")
    p.add_argument("--dry-run", action="store_true", help="只列出将要上传的文件，不上传（无需令牌）")
    p.set_defaults(func=cmd_upload)

    p = commands.add_parser("whoami", parents=[sub_common], help="显示当前认证身份")
    p.set_defaults(func=cmd_whoami)

    p = commands.add_parser("version", parents=[sub_common], help="显示 CLI 版本")
    p.set_defaults(func=cmd_version)
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    try:
        if args.command == "version":
            return cmd_version(None, args)
        client = Client(
            url=args.url or os.environ.get("SKILLHUB_URL") or DEFAULT_URL,
            token=args.token or os.environ.get("SKILLHUB_TOKEN"),
            user=os.environ.get("SKILLHUB_USER") or DEFAULT_USER,
            password=os.environ.get("SKILLHUB_PASSWORD") or None,
            cacert=args.cacert or os.environ.get("SKILLHUB_CA"),
            insecure=args.insecure or truthy(os.environ.get("SKILLHUB_INSECURE")),
        )
        return args.func(client, args)
    except CliError as error:
        sys.stderr.write(safe(f"错误：{error.message}") + "\n")
        return error.code
    except KeyboardInterrupt:
        sys.stderr.write("\n已取消\n")
        return 130
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
