"""Continuously relay committed outbox events; intended for a Render worker."""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from redis import Redis
from sqlalchemy.orm import Session

SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

from app.application.publish_outbox import PublishOutbox
from app.infrastructure.database import get_engine
from app.infrastructure.outbox_repository import SqlAlchemyOutboxRepository
from app.infrastructure.redis_stream_publisher import RedisStreamEventPublisher, RedisStreamSettings

logger = logging.getLogger(__name__)

def main() -> None:
    settings = RedisStreamSettings.from_env()
    engine = get_engine()
    backoff_secs = 2.0

    with Redis.from_url(settings.url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5) as client:
        publisher = RedisStreamEventPublisher(client, settings.stream)
        while True:
            try:
                with Session(engine) as session:
                    count = PublishOutbox(SqlAlchemyOutboxRepository(session), publisher).execute(limit=50)
                    session.commit()
            except Exception as exc:
                logger.warning("Outbox relay pass failed (%s)", type(exc).__name__)
                time.sleep(5.0)
                backoff_secs = 3.0
                continue

            if count:
                logger.info("Relayed %d outbox event(s)", count)
                backoff_secs = 1.0
                time.sleep(0.1)
            else:
                time.sleep(backoff_secs)
                backoff_secs = min(backoff_secs * 1.5, 12.0)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
