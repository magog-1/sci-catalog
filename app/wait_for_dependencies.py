import logging
import time

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.elasticsearch_client import get_elasticsearch_client
from app.logging_config import configure_logging
from app.services.health import check_elasticsearch, check_postgresql

logger = logging.getLogger(__name__)


def dependencies_available(engine: Engine) -> bool:
    is_available = True
    try:
        with engine.connect() as connection:
            check_postgresql(connection)
    except Exception as exc:
        is_available = False
        logger.warning("PostgreSQL is unavailable: %s", type(exc).__name__)

    try:
        check_elasticsearch(get_elasticsearch_client())
    except Exception as exc:
        is_available = False
        logger.warning("Elasticsearch is unavailable: %s", type(exc).__name__)

    return is_available


def main() -> int:
    settings = get_settings()
    configure_logging(settings.app.log_level)
    engine = create_engine(
        settings.database.sqlalchemy_url,
        poolclass=NullPool,
        connect_args={
            "connect_timeout": settings.database.connect_timeout_seconds
        },
    )

    attempts = settings.app.dependency_wait_attempts
    for attempt in range(1, attempts + 1):
        if dependencies_available(engine):
            logger.info("PostgreSQL and Elasticsearch are available")
            return 0
        logger.warning("Dependency wait attempt %d/%d", attempt, attempts)
        if attempt < attempts:
            time.sleep(settings.app.dependency_wait_delay_seconds)

    logger.error("Dependencies did not become available after %d attempts", attempts)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
