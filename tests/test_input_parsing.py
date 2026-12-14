import json

import pytest

from app_review_insights.errors import InputDataError
from app_review_insights.input_parsing import import_reviews, parse_app_store_url


def test_parse_us_app_store_url():
    parsed = parse_app_store_url(
        "https://apps.apple.com/us/app/workout-for-women-home-gym/id839285684"
    )

    assert parsed.app_id == "839285684"
    assert parsed.country == "us"
    assert parsed.slug == "workout-for-women-home-gym"


def test_parse_app_store_url_accepts_any_region():
    parsed = parse_app_store_url("https://apps.apple.com/gb/app/todoist-to-do-list/id572688855")
    assert parsed.country == "gb"
    assert parsed.app_id == "572688855"


def test_import_json_normalizes_aliases():
    payload = json.dumps(
        [
            {
                "id": "r-1",
                "content": "The trial price is unclear.",
                "rating": 2,
                "date": "2026-08-01T10:00:00Z",
                "version": "8.5.0",
            }
        ]
    ).encode()

    reviews = import_reviews(payload, "reviews.json", app_id="imported-app")

    assert reviews[0].review_id == "r-1"
    assert reviews[0].content_original == "The trial price is unclear."
    assert reviews[0].app_version == "8.5.0"
    assert reviews[0].source == "import:json"


def test_import_default_ids_are_app_scoped():
    payload = json.dumps(
        [
            {"content": "no id one", "rating": 3, "date": "2026-08-01T10:00:00Z"},
            {"content": "no id two", "rating": 4, "date": "2026-08-01T10:00:00Z"},
        ]
    ).encode()
    reviews = import_reviews(payload, "reviews.json", app_id="app-x")
    assert reviews[0].review_id == "import-app-x-1"
    assert reviews[1].review_id == "import-app-x-2"


def test_import_csv_accepts_documented_columns():
    payload = (
        b"review_id,content,rating,published_at,title\n"
        b"r-2,Workout timer freezes,1,2026-08-02T10:00:00Z,Timer bug\n"
    )

    reviews = import_reviews(payload, "reviews.csv", app_id="imported-app")

    assert reviews[0].title == "Timer bug"
    assert reviews[0].source == "import:csv"


def test_import_csv_accepts_chinese_export_columns():
    payload = (
        "评论 ID,评分,App 版本,发布时间,语言,评论原文,数据来源\n"
        "r-zh-1,1,8.5.0,2026-08-13T21:59:17Z,en,"
        "Paywall blocks workouts,Apple RSS（美国区）\n"
    ).encode("utf-8-sig")

    reviews = import_reviews(payload, "评论.csv", app_id="imported-app")

    assert reviews[0].review_id == "r-zh-1"
    assert reviews[0].content_original == "Paywall blocks workouts"
    assert reviews[0].app_version == "8.5.0"
    assert reviews[0].language == "en"


def test_import_rejects_unsupported_file_type():
    with pytest.raises(InputDataError, match="仅支持"):
        import_reviews(b"content", "reviews.txt", app_id="imported-app")


def test_import_reports_missing_content_with_row_number():
    payload = json.dumps([{"id": "r-1", "rating": 2, "date": "2026-08-01T10:00:00Z"}]).encode()

    with pytest.raises(InputDataError, match="第 1 条评论缺少 content"):
        import_reviews(payload, "reviews.json", app_id="imported-app")


def test_import_rejects_fractional_rating_instead_of_truncating_it():
    payload = json.dumps(
        [
            {
                "content": "Rating should remain trustworthy.",
                "rating": 1.5,
                "date": "2026-08-01T10:00:00Z",
            }
        ]
    ).encode()

    with pytest.raises(InputDataError, match="rating"):
        import_reviews(payload, "reviews.json", app_id="imported-app")


def test_import_csv_handles_numeric_versions_blank_ids_and_na_literals():
    payload = (
        b"review_id,content,rating,published_at,app_version,author\n"
        b"1,None,2,2026-08-01T10:00:00Z,2.1,123\n"
        b",N/A works ok,4,2026-08-01T10:00:00Z,1.0,user2\n"
    )

    reviews = import_reviews(payload, "reviews.csv", app_id="appx")

    assert reviews[0].review_id == "1"
    assert reviews[0].content_original == "None"
    assert reviews[0].app_version == "2.1"
    assert reviews[0].author == "123"
    assert reviews[1].review_id == "import-appx-2"
    assert reviews[1].content_original == "N/A works ok"


def test_import_csv_rejects_empty_file():
    with pytest.raises(InputDataError, match="CSV"):
        import_reviews(b"", "empty.csv", app_id="appx")
