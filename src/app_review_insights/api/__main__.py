"""`python -m app_review_insights.api`：起 HTTP 服务。

绑定地址默认 127.0.0.1 —— 一个能提交分析（要花钱）的服务不该默认监听所有网卡。
容器里要对外时必须显式给 `ARI_API_HOST=0.0.0.0`。
"""

from __future__ import annotations

import os

import uvicorn

from app_review_insights.api import create_app
from app_review_insights.config import load_settings
from app_review_insights.logging_setup import configure_logging
from app_review_insights.tracing import configure_tracing


def main() -> None:
    settings = load_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    configure_tracing(endpoint=settings.otel_exporter_otlp_endpoint)
    uvicorn.run(
        create_app(settings=settings),
        host=os.environ.get("ARI_API_HOST", settings.ari_api_host),
        port=int(os.environ.get("ARI_API_PORT", str(settings.ari_api_port))),
        log_level=os.environ.get("ARI_API_LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
