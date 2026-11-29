# SkillHub

[English](README.md) · [简体中文](README.zh.md)

**SkillHub is a self-hosted library for visually exploring AI skills.** It presents the catalog, `SKILL.md` instructions, and package files in a web interface so teams can discover skills, understand their purpose, and choose a version.

## Features

- Browse and search the skill catalog
- Read skill instructions and explore package files
- Inspect versions and download skill packages
- Publish skills through the web interface or CLI
- Install skills for Codex, Claude Code, or a custom directory

## Quick start

Python 3.11 or newer is required.

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python run_skillhub.py
```

Open <http://127.0.0.1:18744/> to explore the home page and catalog.

Import the example skill to try the catalog:

```sh
python import_skills.py --library local-library ./examples/my-skill
python run_skillhub.py --library local-library
```

## Publishing skills

After startup, create a publisher token and upload through `/upload` or the CLI:

```sh
python3.11 skillhub_admin.py --state .skillhub token create alice
python3.11 cli/skillhub.py upload ./path/to/my-skill --dry-run
python3.11 cli/skillhub.py upload ./path/to/my-skill
```

Visit the site's `/api` page for API, authentication, and CLI documentation.

## Self-hosting

The service listens on `127.0.0.1:18744` by default. Use an HTTPS reverse proxy for external access. Browsing and downloads are anonymous by default; set `SKILLHUB_PASSWORD_FILE` to enable a reader password. Publishing always requires a publisher token.

Runtime data is stored in `.skillhub/`; the catalog directory is selected with `--library`.

## License

[MIT License](LICENSE)
