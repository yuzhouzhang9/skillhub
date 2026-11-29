# SkillHub

[English](README.md) · [简体中文](README.zh.md)

**SkillHub 是一个自托管的 AI 技能库，核心功能是可视化浏览 skills。** 它将技能目录、`SKILL.md` 说明和包内文件呈现在网页中，帮助团队发现技能、了解用途并选择版本。

## 功能

- 浏览和搜索技能目录
- 阅读技能说明，查看包内文件和目录
- 查看版本并下载技能包
- 通过网页或 CLI 发布技能
- 将技能安装到 Codex、Claude Code 或自定义目录

## 快速开始

需要 Python 3.11 或更新版本。

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python run_skillhub.py
```

打开 <http://127.0.0.1:18744/> 浏览首页和技能目录。

导入示例技能体验目录：

```sh
python import_skills.py --library local-library ./examples/my-skill
python run_skillhub.py --library local-library
```

## 发布技能

启动后创建发布者令牌，再通过 `/upload` 页面或 CLI 上传：

```sh
python3.11 skillhub_admin.py --state .skillhub token create alice
python3.11 cli/skillhub.py upload ./path/to/my-skill --dry-run
python3.11 cli/skillhub.py upload ./path/to/my-skill
```

访问站点的 `/api` 页面查看 API、认证和 CLI 说明。

## 自托管

服务默认监听 `127.0.0.1:18744`。对外提供访问时，通过 HTTPS 反向代理转发。浏览和下载默认允许匿名访问；设置 `SKILLHUB_PASSWORD_FILE` 可启用访问密码。上传始终需要发布者令牌。

运行数据保存在 `.skillhub/`，技能目录由 `--library` 指定。

## 许可证

[MIT License](LICENSE)
