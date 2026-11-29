"""Render a read-only view of an authenticated SkillHub release."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from html import escape
from io import BytesIO
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
from urllib.parse import quote, unquote, urlencode, urlsplit
from zipfile import BadZipFile, ZipFile

from fastapi.responses import HTMLResponse, Response
from markdown_it import MarkdownIt
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_for_filename
from pygments.util import ClassNotFound

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 4 * MAX_FILE_BYTES
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
ARCHIVE_HASH = re.compile(r"[a-f0-9]{64}")
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")
FORMAT = HtmlFormatter(cssclass="source", linenos="inline")
SOURCE_STYLES = (
    FORMAT.get_style_defs(".repository .source")
    + "\n@media (prefers-color-scheme: dark) {\n"
    + HtmlFormatter(style="github-dark").get_style_defs(".repository .source")
    + "\n}\n"
)

# Paths from Lucide, https://lucide.dev (ISC license).
ICONS = {
    "archive": '<rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8M10 12h4"/>',
    "chevron": '<path d="m9 18 6-6-6-6"/>',
    "down": '<path d="m6 9 6 6 6-6"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4m4-3 5 5 5-5m-5 5V3"/>',
    "file": '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Zm-1 0v4a2 2 0 0 0 2 2h4"/>',
    "folder": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9l-.82-1.2A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
    "tag": '<path d="M12.6 2.6A2 2 0 0 0 11.2 2H4a2 2 0 0 0-2 2v7.2a2 2 0 0 0 .6 1.4l8.7 8.7a2.4 2.4 0 0 0 3.4 0l6.6-6.6a2.4 2.4 0 0 0 0-3.4Z"/><circle cx="7.5" cy="7.5" r=".5" fill="currentColor"/>',
}


def icon(name):
    return (
        '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        + ICONS[name] + "</svg>"
    )


def archive_path(library, digest):
    """Locate <digest>.zip in a folder or, in order, in any of several folders (curated library, uploads)."""
    if not ARCHIVE_HASH.fullmatch(digest or ""):
        return None
    for folder in library if isinstance(library, (list, tuple)) else (library,):
        path = folder / f"{digest}.zip"
        if path.is_file():
            return path
    return None


def repo_url(name, version, path="", view=None):
    base = f"/skills/{name}/files"
    if path:
        base += f"/{quote(path, safe='/')}"
    query = {"version": version}
    if view:
        query["view"] = view
    return f"{base}?{urlencode(query)}"


def link(url, label, attrs=""):
    return f'<a href="{escape(url)}"{attrs}>{label}</a>'


# Site navigation on the server-rendered pages, matching the SPA / home page nav (目录 · API · 上传).
SITE_NAV = (
    '<nav class="site-nav" aria-label="主导航">'
    '<a href="/catalog" class="site-nav-catalog">技能目录</a><a href="/api">API</a><a href="/upload">上传</a></nav>'
)


def reference_page(row):
    title = escape(row["title"])
    sections = []
    for section in row["sections"]:
        items = [f"<li>{escape(item)}</li>" for item in section["items"]]
        items.extend(
            f'<li>{link(source["url"], escape(source["label"]))}</li>'
            for source in section.get("links", ())
        )
        sections.append(f'<h2>{escape(section["heading"])}</h2><ul>{"".join(items)}</ul>')
    if row["links"]:
        items = "".join(
            f'<li>{link(source["url"], escape(source["label"]))}</li>' for source in row["links"]
        )
        sections.append(f"<h2>官方入口</h2><ul>{items}</ul>")
    return HTMLResponse(f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} · SkillHub</title>
  <link rel="stylesheet" href="/assets/skill-repository.css">
</head>
<body class="repository reference-page">
  <header class="site-header"><div class="page-width">
    <a class="brand" href="/">SkillHub</a>
    <span class="separator">{icon("chevron")}</span>
    <a href="/catalog" class="skill-link">技能目录</a>
    {SITE_NAV}
  </div></header>
  <main class="page-width">
    <div class="ref-hero">
      <h1>{title}</h1>
      <div class="ref-meta">
        <span class="ref-badge">技能介绍 · 原版安装包待补</span>
        <span class="ref-author">原作者 <b>{escape(row["author"])}</b></span>
      </div>
      <p class="ref-summary">{escape(row["summary"])}</p>
    </div>
    <div class="file-panel ref-card">
      <article class="markdown">
        {''.join(sections)}
      </article>
    </div>
  </main>
</body>
</html>""")


def archive_tree(archive, name):
    files = {}
    folders = defaultdict(dict, {"": {}})
    total = 0
    entries = archive.infolist()
    if len(entries) > 320:
        raise ValueError("Too many archive entries")
    for entry in entries:
        path = entry.filename.removesuffix("/") if entry.is_dir() else entry.filename
        parts = path.split("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (parts[0] != name or any(part in {"", ".", ".."} for part in parts)
                or entry.filename != entry.orig_filename or "\\" in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or len(parts) > 10):
            raise ValueError("Invalid archive path")
        if entry.is_dir():
            if kind not in {0, stat.S_IFDIR}:
                raise ValueError("Invalid directory")
            parents = parts[1:]
        else:
            if len(parts) < 2 or kind not in {0, stat.S_IFREG}:
                raise ValueError("Invalid archive file")
            total += entry.file_size
            if total > MAX_TOTAL_BYTES or entry.file_size > MAX_FILE_BYTES:
                raise ValueError("Archive exceeds the published size limit")
            relative = "/".join(parts[1:])
            if relative in files:
                raise ValueError("Duplicate archive file")
            files[relative] = entry
            parents = parts[1:-1]
        parent = ""
        for part in parents:
            folders[parent][part] = True
            parent = posixpath.join(parent, part)
            folders[parent]
        if not entry.is_dir():
            folders[parent][parts[-1]] = False
    if files.keys() & folders.keys() or "SKILL.md" not in files:
        raise ValueError("Invalid skill contents")
    return files, folders


def children(folders, path):
    return sorted(folders[path].items(), key=lambda item: (not item[1], item[0].casefold(), item[0]))


def browse_tree(name, version, folders, selected, current=""):
    rows = []
    for label, is_folder in children(folders, current):
        path = posixpath.join(current, label)
        if is_folder:
            opened = " open" if selected == path or selected.startswith(path + "/") else ""
            rows.append(
                f'<li><details{opened}><summary>{icon("chevron")}{icon("folder")}'
                f'<span>{escape(label)}</span></summary>'
                f'{browse_tree(name, version, folders, selected, path)}</details></li>'
            )
        else:
            active = ' aria-current="page"' if path == selected else ""
            label_html = f'{icon("file")}<span>{escape(label)}</span>'
            rows.append(f"<li>{link(repo_url(name, version, path), label_html, active)}</li>")
    return "<ul>" + "".join(rows) + "</ul>"


def byte_size(count):
    return f"{count:,} B" if count < 1024 else f"{count / 1024:,.1f} KB"


def folder_content(name, version, folders, files, current):
    rows = []
    for label, is_folder in children(folders, current):
        path = posixpath.join(current, label)
        picture = icon("folder" if is_folder else "file")
        label_html = f"{picture}<span>{escape(label)}</span>"
        size = "目录" if is_folder else byte_size(files[path].file_size)
        rows.append(f"<tr><td>{link(repo_url(name, version, path), label_html)}</td><td>{size}</td></tr>")
    return (
        '<table class="folder-list"><thead><tr><th scope="col">名称</th>'
        '<th scope="col">大小</th></tr></thead><tbody>'
        + ("".join(rows) or '<tr><td colspan="2">此目录为空</td></tr>')
        + "</tbody></table>"
    )


def render_markdown(content, name, version, path, files, folders):
    frontmatter = re.match(r"\A---\r?\n.*?\r?\n---[ \t]*\r?\n", content, re.S)
    if frontmatter:
        content = content[frontmatter.end():]
    env = {}
    blocks = MARKDOWN.parse(content, env)
    headings = {}
    for index, block in enumerate(blocks):
        if block.type == "heading_open":
            label = blocks[index + 1].content.lower()
            anchor = re.sub(r"\s+", "-", re.sub(r"[^\w\s-]", "", label).strip()) or "section"
            seen = headings.get(anchor, 0)
            headings[anchor] = seen + 1
            block.attrSet("id", f"{anchor}-{seen}" if seen else anchor)
        for token in block.children or ():
            if token.type not in {"link_open", "image"}:
                continue
            attr = "src" if token.type == "image" else "href"
            value = token.attrGet(attr)
            if not value:
                continue
            try:
                uri = urlsplit(value)
            except ValueError:
                continue
            if uri.scheme or uri.netloc or not uri.path or uri.path.startswith("/"):
                continue
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), unquote(uri.path)))
            if target == ".":
                target = ""
            if target in files or target in folders:
                href = repo_url(name, version, target, "raw" if attr == "src" else None)
                if uri.fragment:
                    href += f"#{uri.fragment}"
                token.attrSet(attr, href)
    return MARKDOWN.renderer.render(blocks, MARKDOWN.options, env)


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def text_content(data):
    try:
        return None if b"\0" in data else data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def render_source(content, path):
    try:
        lexer = get_lexer_for_filename(path, stripnl=False)
    except ClassNotFound:
        lexer = TextLexer(stripnl=False)
    return highlight(content, lexer, FORMAT)


def render_file(name, version, path, view, data, files, folders):
    label = escape(PurePosixPath(path).name)
    raw_url = repo_url(name, version, path, "raw")
    mime = image_type(data)
    content = text_content(data) if not mime else None
    is_markdown = content is not None and PurePosixPath(path).suffix.lower() == ".md"
    if view == "raw":
        headers = {}
        if not mime and content is None:
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(PurePosixPath(path).name, safe='')}"
        return Response(data, media_type=mime or ("text/plain" if content is not None else "application/octet-stream"), headers=headers)

    modes = ""
    action_label = "原图" if mime else "下载文件" if content is None else "原文"
    action_icon = "download" if content is None and not mime else "file"
    raw_link = link(raw_url, f'{icon(action_icon)}<span>{action_label}</span>', ' class="button button-quiet"')
    if is_markdown:
        preview = ' aria-current="page"' if view != "source" else ""
        source = ' aria-current="page"' if view == "source" else ""
        modes = (
            '<nav class="modes" aria-label="显示方式">'
            + link(repo_url(name, version, path), "预览", preview)
            + link(repo_url(name, version, path, "source"), "源码", source)
            + "</nav>"
        )
    if mime:
        image = f'<img src="{escape(raw_url)}" alt="{label}">'
        body = f'<div class="image-preview">{image}</div>'
    elif content is None:
        body = '<p class="empty-file">此文件可下载查看。</p>'
    elif is_markdown and view != "source":
        body = '<article class="markdown">' + render_markdown(content, name, version, path, files, folders) + "</article>"
    else:
        body = '<div class="source-scroll" tabindex="0" aria-label="源码">' + render_source(content, path) + "</div>"
    return (
        f'<section class="file-panel"><header class="file-header"><h2>{label}</h2>'
        f'<span class="file-size">{byte_size(len(data))}</span><div class="file-actions">{modes}{raw_link}</div>'
        f'</header>{body}</section>'
    )


def repository_page(name, title, version, path, sidebar, content, count, status=200):
    crumbs = [link(repo_url(name, version), escape(name))]
    if path:
        parts = path.split("/")
        crumbs.extend(link(repo_url(name, version, "/".join(parts[:index])), escape(part))
                      for index, part in enumerate(parts[:-1], 1))
        crumbs.append(f'<span aria-current="page">{escape(parts[-1])}</span>')
    crumb_html = f'<span class="separator">{icon("chevron")}</span>'.join(crumbs)
    download = f"/api/skills/{name}/download?{urlencode({'version': version})}"
    detail = f"/skills/{name}"
    return HTMLResponse(f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)} · 文件 · SkillHub</title>
  <link rel="stylesheet" href="/assets/skill-repository.css">
</head>
<body class="repository">
  <header class="site-header"><div class="page-width">
    <a class="brand" href="/">SkillHub</a>
    <span class="separator">{icon("chevron")}</span>
    {link(detail, escape(title), ' class="skill-link"')}
    {SITE_NAV}
  </div></header>
  <main class="page-width">
    <div class="repo-heading">
      <div><h1>{escape(title)}</h1><nav class="view-nav" aria-label="技能视图">
        {link(detail, "概览")}{link(repo_url(name, version), "文件", ' aria-current="page"')}
      </nav></div>
      <div class="repo-actions">
        <span class="button version-label">{icon("tag")}<span>{escape(version)}</span></span>
        {link(download, icon("download") + "<span>下载 ZIP</span>", ' class="button"')}
      </div>
    </div>
    <div class="repo-layout">
      <aside><details class="tree-panel" open>
        <summary><span>文件</span><span class="count">{count}</span>{icon("down")}</summary>
        <nav class="tree" aria-label="文件树">{sidebar}</nav>
      </details></aside>
      <div class="repo-content">
        <nav class="breadcrumbs" aria-label="文件路径">{crumb_html}</nav>
        {content}
      </div>
    </div>
  </main>
</body>
</html>""", status_code=status)


def browse_release(library, name, title, version, digest, path, view):
    package = archive_path(library, digest)
    if package is None:
        return Response(status_code=404)
    try:
        with package.open("rb") as stream:
            blob = stream.read(MAX_ARCHIVE_BYTES + 1)
        if len(blob) > MAX_ARCHIVE_BYTES or sha256(blob).hexdigest() != digest:
            raise ValueError("Invalid published archive")
        with ZipFile(BytesIO(blob)) as archive:
            files, folders = archive_tree(archive, name)
            if path in files:
                content = render_file(name, version, path, view, archive.read(files[path]), files, folders)
                if isinstance(content, Response):
                    return content
            elif view == "raw":
                return Response(status_code=404)
            elif path in folders:
                content = folder_content(name, version, folders, files, path)
                if not path:
                    data = archive.read(files["SKILL.md"])
                    content += render_file(name, version, "SKILL.md", "preview", data, files, folders)
            else:
                content = '<p class="missing-file">此版本没有这个文件或目录。</p>'
            status = 200 if path in files or path in folders else 404
            sidebar = browse_tree(name, version, folders, path)
            return repository_page(name, title, version, path, sidebar, content, len(files), status)
    except (BadZipFile, OSError, RuntimeError, ValueError):
        return HTMLResponse("此版本的文件暂时无法读取。", status_code=503)
