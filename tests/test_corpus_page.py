"""语料库管理页面冒烟测试。"""

from pathlib import Path

from streamlit.testing.v1 import AppTest

PAGE = Path(__file__).resolve().parents[1] / "pages" / "4_语料库管理.py"


def test_corpus_page_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.sqlite3"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    app = AppTest.from_file(
        str(PAGE), default_timeout=30
    )  # 30s：15s 在负载高时会假红（曾导致一次全量误报）
    app.run()
    assert not app.exception


def test_corpus_page_searches_chinese_and_punctuation_without_fts_syntax_error(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime

    from app_review_insights.models import Review
    from app_review_insights.storage.agent_repository import AgentRepository

    db_path = tmp_path / "agent.sqlite3"
    repo = AgentRepository(db_path)
    repo.upsert_corpus(
        Review(
            review_id="c1",
            app_id="app with space",
            content_original="订阅太贵了，C++ 引擎也很卡",
            rating=1,
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
            source="fixture",
        )
    )

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("AGENT_DB_PATH", str(db_path))
    app = AppTest.from_file(str(PAGE), default_timeout=30)
    app = app.run(timeout=30)
    app = app.text_input(key="corpus-q").set_value("订阅").run(timeout=30)
    assert not app.exception
    assert any("找到 1 条" in m.value for m in app.markdown)

    app = app.text_input(key="corpus-q").set_value("c++").run(timeout=30)
    assert not app.exception
    assert not app.error
