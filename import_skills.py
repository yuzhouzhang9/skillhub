"""Build a SkillHub catalog from local skill directories or ZIP files."""
import argparse
import hashlib
import json
from pathlib import Path

from cli.skillhub import CliError, build_zip
import registry
from skillhub_admin import locked


def import_skills(library, inputs):
    packages = {}
    for path in inputs:
        if path.is_dir() and not path.is_symlink():
            _, blob, _, skipped = build_zip(path)
            for filename, reason in skipped:
                print(f"Skipped {path / filename} ({reason})")
        elif path.is_file() and path.suffix.lower() == ".zip" and not path.is_symlink():
            with path.open("rb") as file:
                blob = file.read(registry.MAX_ARCHIVE_BYTES + 1)
        else:
            raise ValueError(f"Expected a skill directory or ZIP file: {path}")
        package = registry.validate_package(blob)
        name = package["name"]
        if name in packages:
            raise ValueError(f"Duplicate input skill: {name}")
        packages[name] = package

    library.mkdir(parents=True, exist_ok=True)
    catalog_path = library / "catalog.json"
    references_path = library / "reference-skills.json"
    with locked(library / ".catalog.lock"):
        catalog = json.loads(catalog_path.read_text(encoding="utf-8")) if catalog_path.exists() else []
        existing = {row["id"]: row for row in catalog}
        archives = {}
        for name, package in packages.items():
            blob = package["blob"]
            digest = hashlib.sha256(blob).hexdigest()
            if name in existing and existing[name].get("package_sha256") != digest:
                raise ValueError(f"{name} already exists. Use SkillHub upload to publish a new version.")
            if name not in existing:
                catalog.append({
                    "id": name,
                    "title": name,
                    "summary": package["description"][:registry.MAX_SUMMARY_CHARS],
                    "tags": [],
                    "version": "1.0.0",
                    "package_sha256": digest,
                })
            archives[digest] = blob
        for digest, blob in archives.items():
            archive = library / f"{digest}.zip"
            if not archive.is_file() or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                registry.write_atomic(archive, blob)
        if not references_path.exists():
            registry.write_atomic(references_path, b"[]\n")
        registry.write_atomic(catalog_path, (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    for name in packages:
        print(f"Ready: {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, default=Path("local-library"))
    parser.add_argument("inputs", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        import_skills(args.library, args.inputs)
    except (CliError, registry.ApiError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
