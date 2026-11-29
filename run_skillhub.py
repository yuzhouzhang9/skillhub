"""Start the SkillHub site with its own state and catalog directories."""
import argparse
import os
from pathlib import Path

import uvicorn


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".skillhub"))
    parser.add_argument("--library", type=Path, default=Path(__file__).resolve().parent / "library")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18744)
    args = parser.parse_args()

    library = args.library.resolve()
    for name in ("catalog.json", "reference-skills.json"):
        if not (library / name).is_file():
            parser.error(f"missing catalog file: {library / name}")
    password_file = os.environ.get("SKILLHUB_PASSWORD_FILE")
    if password_file:
        os.environ["SKILLHUB_PASSWORD_FILE"] = str(Path(password_file).expanduser().resolve())
    os.environ["SKILLHUB_LIBRARY"] = str(library)
    os.environ.setdefault(
        "SKILLHUB_READ_AUTH",
        "password" if password_file or os.environ.get("CREDENTIALS_DIRECTORY") else "open",
    )
    args.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chdir(args.state)

    import serve

    uvicorn.run(serve.app, host=args.host, port=args.port, loop="asyncio", proxy_headers=False)


if __name__ == "__main__":
    main()
