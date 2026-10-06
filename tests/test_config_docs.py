"""配置文档与 `Settings` 的三处同步性。

项目自己的规矩是：新增配置必须同步 `config.py` / `.env.example` / `README.md` 配置表。
此前没有测试守着这条规矩，于是 `MODEL_PROVIDER` 在代码与 `.env.example` 里都存在了很久，
README 配置表里却始终没有——而配置表是用户唯一的发现入口，想换端点的人看不到这个开关。

这里落一条机器可比对的不变式：`Settings` 的每个字段（按其 env alias）都必须在配置表里出现。
"""

from __future__ import annotations

import re
from pathlib import Path

from app_review_insights.config import Settings

ROOT = Path(__file__).parents[1]

#: README 的配置表用 `| \`VAR\` | 默认值 | 含义 |` 的行式；表内有些行把多个变量写在
#: 同一个单元格里（如 `MODEL_NAME` / `MODEL_BASE_URL`），所以按行扫变量名而不是按单元格。
_VAR_TOKEN = re.compile(r"`([A-Z][A-Z0-9_]+)`")
#: `.env.example` 是 `VAR=值` 的行式，没有反引号。
_ENV_ASSIGNMENT = re.compile(r"^([A-Z][A-Z0-9_]*)=", re.MULTILINE)


def _env_aliases() -> set[str]:
    return {
        str(field.alias)
        for field in Settings.model_fields.values()
        if isinstance(field.alias, str) and field.alias
    }


def _documented_in_readme(path: Path) -> set[str]:
    return set(_VAR_TOKEN.findall(path.read_text(encoding="utf-8")))


def _documented_in_env_example(path: Path) -> set[str]:
    return set(_ENV_ASSIGNMENT.findall(path.read_text(encoding="utf-8")))


def test_readme_config_table_documents_every_setting():
    aliases = _env_aliases()
    documented = _documented_in_readme(ROOT / "README.md")

    missing = sorted(aliases - documented)
    assert not missing, (
        f"这些配置在 Settings 里有、README 里没有：{missing}。"
        f"配置表是用户唯一的发现入口——新增配置必须同步 config.py / .env.example / README 三处。"
    )


def test_env_example_documents_every_setting():
    aliases = _env_aliases()
    documented = _documented_in_env_example(ROOT / ".env.example")

    missing = sorted(aliases - documented)
    assert not missing, f"这些配置在 Settings 里有、.env.example 里没有：{missing}"
