#!/usr/bin/env python3
"""SkillHub admin: manage publisher tokens and uploaded releases.

  python skillhub_admin.py --state .skillhub token create <name>
  python skillhub_admin.py --state DIR token list
  python skillhub_admin.py --state DIR token revoke <name>
  python skillhub_admin.py --state DIR release list [<name>]
  python skillhub_admin.py --state DIR release yank <name> <version> [--reason TEXT]
  python skillhub_admin.py --state DIR release restore <name> <version>

Only sha256 hashes of tokens are stored (publishers.json, mode 600). Releases live in
uploads/registry.json; "yank" withdraws an uploaded release (it is no longer served, listed or
downloadable, and its version number and package cannot be published again), so the previous highest
version is served again. The running service re-reads both files when they change, so every command
takes effect on its next request without a restart. Curated base versions (library/catalog.json) are
not in the registry and cannot be yanked here.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys

PUBLISHER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SEMVER = re.compile(r"(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load(path):
    if not path.exists():
        return {"tokens": []}
    data = json.loads(path.read_text())
    if not isinstance(data.get("tokens"), list):
        raise SystemExit(f"{path}: invalid format")
    return data


def save(path, data):
    owner = path.stat() if path.exists() else path.parent.stat()
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=1)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temp, 0o600)
    if os.geteuid() == 0:  # keep the file readable by the service account that owns it
        os.chown(temp, owner.st_uid, owner.st_gid)
    os.replace(temp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def open_owned(path, flags):
    """Open (creating with mode 600) a state file; a file root creates is handed to the directory owner,
    so a service running as another account can still use it."""
    fd = os.open(path, flags | os.O_CREAT, 0o600)
    if os.geteuid() == 0:
        info, owner = os.fstat(fd), Path(path).parent.stat()
        if info.st_uid == 0 and owner.st_uid != 0:
            os.fchown(fd, owner.st_uid, owner.st_gid)
    return fd


def locked(path):
    """Exclusive flock on a lock file (the service takes the same lock before rewriting the file)."""
    stream = os.fdopen(open_owned(path, os.O_RDWR), "r+")
    fcntl.flock(stream, fcntl.LOCK_EX)
    return stream


def release_command(args, state):
    uploads = state / "uploads"
    path = uploads / "registry.json"
    if not uploads.is_dir():
        if args.action == "list":
            print("no uploaded releases")
            return 0
        raise SystemExit(f"no uploads directory: {uploads}")
    with locked(uploads / ".registry.lock"):
        data = json.loads(path.read_text()) if path.exists() else {"releases": []}
        rows = data.get("releases")
        if not isinstance(rows, list):
            raise SystemExit(f"{path}: invalid format")
        if args.action == "list":
            name = args.name
            print(f"{'NAME':<28} {'VERSION':<14} {'KIND':<18} {'UPLOADER':<16} {'UPLOADED':<21} STATUS")
            for row in rows:
                if not isinstance(row, dict) or (name and row.get("name") != name):
                    continue
                valid = isinstance(row.get("version"), str) and SEMVER.fullmatch(row["version"])
                status = (f"yanked {row['yanked_at']}" if row.get("yanked_at")
                          else "active" if valid else "INVALID (not served)")
                print(f"{str(row.get('name')):<28} {str(row.get('version')):<14} {str(row.get('kind')):<18} "
                      f"{str(row.get('uploader')):<16} {str(row.get('uploaded_at')):<21} {status}")
            return 0
        matches = [row for row in rows if isinstance(row, dict)
                   and row.get("name") == args.name and row.get("version") == args.version]
        if not matches:
            raise SystemExit(f"no uploaded release {args.name} {args.version} "
                             "(curated base versions are not in the registry and cannot be yanked)")
        if args.action == "yank":
            if all(row.get("yanked_at") for row in matches):
                raise SystemExit(f"{args.name} {args.version} is already yanked")
            stamp = now()
            for row in matches:
                row["yanked_at"] = stamp
                row["yank_reason"] = args.reason or None
            verb = "yanked"
        else:
            if not any(row.get("yanked_at") for row in matches):
                raise SystemExit(f"{args.name} {args.version} is not yanked")
            for row in matches:
                row["yanked_at"] = None
                row.pop("yank_reason", None)
            verb = "restored"
        save(path, data)
        with os.fdopen(open_owned(uploads / "audit.log", os.O_WRONLY | os.O_APPEND), "a", encoding="utf-8") as log:
            log.write(json.dumps({"time": now(), "admin": verb, "name": args.name, "version": args.version,
                                  "reason": getattr(args, "reason", None)}, ensure_ascii=False) + "\n")
        print(f"{verb} {args.name} {args.version}; the running service picks this up on its next request")
        return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="SkillHub publisher token admin")
    parser.add_argument("--state", default=".", help="service state directory (default: current directory)")
    sub = parser.add_subparsers(dest="group", required=True)
    token = sub.add_parser("token", help="publisher tokens").add_subparsers(dest="action", required=True)
    create = token.add_parser("create", help="create a token and print it once")
    create.add_argument("name")
    token.add_parser("list", help="list tokens (no secrets)")
    revoke = token.add_parser("revoke", help="revoke all active tokens of a publisher")
    revoke.add_argument("name")
    release = sub.add_parser("release", help="uploaded releases").add_subparsers(dest="action", required=True)
    listing = release.add_parser("list", help="list uploaded releases (optionally of one skill)")
    listing.add_argument("name", nargs="?")
    yank = release.add_parser("yank", help="withdraw an uploaded release; the previous version is served again")
    yank.add_argument("name")
    yank.add_argument("version")
    yank.add_argument("--reason", help="note stored with the release and in audit.log")
    restore = release.add_parser("restore", help="undo a yank")
    restore.add_argument("name")
    restore.add_argument("version")
    args = parser.parse_args(argv)

    state = Path(args.state).resolve()
    if not state.is_dir():
        raise SystemExit(f"state directory not found: {state}")
    if args.group == "release":
        return release_command(args, state)
    path = state / "publishers.json"
    with locked(state / ".publishers.lock"):
        data = load(path)
        if args.action == "list":
            print(f"{'NAME':<24} {'CREATED':<21} STATUS")
            for row in data["tokens"]:
                status = f"revoked {row['revoked_at']}" if row.get("revoked_at") else "active"
                print(f"{row['name']:<24} {row['created_at']:<21} {status}")
            return 0
        name = args.name
        active = [row for row in data["tokens"] if row["name"] == name and not row.get("revoked_at")]
        if args.action == "create":
            if not PUBLISHER_NAME.fullmatch(name):
                raise SystemExit("invalid name: use letters, digits, '.', '_' or '-' (max 64)")
            if active:
                raise SystemExit(f"publisher {name!r} already has an active token; revoke it first")
            value = "shp_" + secrets.token_urlsafe(32)
            data["tokens"].append({
                "name": name, "sha256": hashlib.sha256(value.encode("ascii")).hexdigest(),
                "created_at": now(), "revoked_at": None,
            })
            save(path, data)
            print(value)
            print(f"token for {name!r} created; it is shown only once.", file=sys.stderr)
            return 0
        if not active:
            raise SystemExit(f"no active token for {name!r}")
        stamp = now()
        for row in active:
            row["revoked_at"] = stamp
        save(path, data)
        print(f"revoked {len(active)} token(s) for {name!r}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
