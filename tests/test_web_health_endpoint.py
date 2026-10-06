"""web 健康端点的一次性启动语义。

只准起一次是必须的——Streamlit 每次交互都会重跑整个脚本，否则会起一堆服务器。
但"只准起一次"不等于"失败一次就永远放弃"：

踩过的坑：标志位曾经在 `try` **之前**置位。于是 `WEB_HEALTH_PORT`（默认 9101）被占用、
或绑定失败一次之后，该进程内每一次重跑都会在开头静默 `return`，连那条 warning 都不再有——
排查者只能看到最早的一条日志，"端点其实没有"这件事完全没了痕迹。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app_review_insights.config import Settings
from app_review_insights.storage.repository import RunRepository
from app_review_insights.ui import main as ui_main


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        DATABASE_PATH=str(tmp_path / "runs.sqlite3"),
        AGENT_DB_PATH=str(tmp_path / "agent.sqlite3"),
    )


@pytest.fixture
def repository(tmp_path):
    return RunRepository(Path(tmp_path / "runs.sqlite3"))


@pytest.fixture(autouse=True)
def reset_flag(monkeypatch):
    """每个用例都从"没起过"开始，并保证不污染同进程内的其它用例。"""
    monkeypatch.setattr(ui_main, "_health_server_started", False)


def test_health_server_starts_once_on_success(settings, repository, monkeypatch):
    calls = []
    monkeypatch.setattr(
        ui_main, "start_health_server", lambda state, *, host, port: calls.append((host, port))
    )

    ui_main._ensure_health_server(settings, repository)
    ui_main._ensure_health_server(settings, repository)

    assert len(calls) == 1, "成功启动之后不得重复起服务器"


def test_health_server_retries_after_a_failed_start(settings, repository, monkeypatch):
    """启动失败必须留下**可以重试**的状态——占用端口的进程退出后应当能自愈。"""
    attempts = []

    def _boom(state, *, host, port):
        attempts.append((host, port))
        raise OSError("端口被占用")

    monkeypatch.setattr(ui_main, "start_health_server", _boom)

    ui_main._ensure_health_server(settings, repository)
    assert len(attempts) == 1

    # 第二次调用（Streamlit 的下一次重跑）必须再试一次，而不是被标志位挡住。
    ui_main._ensure_health_server(settings, repository)
    assert len(attempts) == 2, "上一次启动失败后，下一次重跑应当重试而不是静默放弃"


def test_health_server_marks_started_only_after_success(settings, repository, monkeypatch):
    def _boom(state, *, host, port):
        raise OSError("x")

    monkeypatch.setattr(ui_main, "start_health_server", _boom)
    ui_main._ensure_health_server(settings, repository)
    assert ui_main._health_server_started is False, "启动失败不得把标志位置真"

    monkeypatch.setattr(ui_main, "start_health_server", lambda state, *, host, port: None)
    ui_main._ensure_health_server(settings, repository)
    assert ui_main._health_server_started is True, "启动成功后必须置真，避免重复起服务器"
