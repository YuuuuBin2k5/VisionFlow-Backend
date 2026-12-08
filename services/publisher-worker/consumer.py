"""Redis Streams consumer for committed VisionFlow PUBLISHING transitions."""
from __future__ import annotations

import json
import logging
import os
import socket
import time
import argparse

from redis import Redis
from redis.exceptions import ResponseError

from main import PublicationLeaseActive, execute_publication_attempt, record_publication_attempt_failure


logger = logging.getLogger(__name__)
STREAM = os.getenv("VISIONFLOW_EVENTS_STREAM", "visionflow.workflow-events.v1")
GROUP = os.getenv("VISIONFLOW_PUBLISHER_CONSUMER_GROUP", "visionflow-publisher-v1")
CONSUMER = os.getenv("VISIONFLOW_PUBLISHER_CONSUMER_NAME", socket.gethostname())
DLQ = os.getenv("VISIONFLOW_PUBLISHER_DLQ_STREAM", "visionflow.publisher-dlq.v1")
MAX_ATTEMPTS = int(os.getenv("VISIONFLOW_PUBLISHER_MAX_ATTEMPTS", "5"))
CLAIM_IDLE_MS = int(os.getenv("VISIONFLOW_PUBLISHER_CLAIM_IDLE_MS", "60000"))


def _redis() -> Redis:
    url = (os.getenv("REDIS_URL") or "").strip()
    if not url:
        raise ValueError("REDIS_URL is required")
    return Redis.from_url(url, decode_responses=True)


def main(*, once: bool = False) -> None:
    client = _redis()
    try:
        client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise

    reclaim_cursor = "0-0"
    while True:
        reclaim_cursor, reclaimed, *_ = client.xautoclaim(
            STREAM, GROUP, CONSUMER, CLAIM_IDLE_MS, reclaim_cursor, count=10,
        )
        for event_id, fields in reclaimed:
            _process(client, event_id, fields)
        messages = client.xreadgroup(GROUP, CONSUMER, {STREAM: ">"}, count=10, block=2000)
        for _, events in messages:
            for event_id, fields in events:
                _process(client, event_id, fields)
        if once:
            return


def _handle(fields: dict[str, str]) -> None:
    if fields.get("event_type") != "visionflow.publication_attempt.requested.v1":
        return
    execute_publication_attempt(*_attempt_target(fields))


def _attempt_target(fields: dict[str, str]) -> tuple[str, str]:
    payload = json.loads(fields.get("payload", "{}"))
    if isinstance(payload, dict):
        attempt_id, organization_id = payload.get("publication_attempt_id"), payload.get("organization_id")
        if isinstance(attempt_id, str) and isinstance(organization_id, str):
            return attempt_id, organization_id
    raise ValueError("Publication attempt event has no tenant-scoped identifiers")


def _process(client: Redis, event_id: str, fields: dict[str, str]) -> None:
    attempts_key = f"visionflow:publisher:attempts:{STREAM}:{GROUP}:{event_id}"
    try:
        _handle(fields)
    except PublicationLeaseActive:
        return
    except Exception as exc:
        attempts = int(client.incr(attempts_key))
        client.expire(attempts_key, 86_400)
        if attempts >= MAX_ATTEMPTS:
            try:
                target = _attempt_target(fields)
            except ValueError:
                target = None
            if target:
                try:
                    record_publication_attempt_failure(*target, type(exc).__name__.upper())
                except Exception as failure:
                    logger.warning("Publication event %s still pending after receipt error (%s)", event_id, type(failure).__name__)
                    return  # Keep the Redis entry pending until Control Plane accepts the outcome.
            with client.pipeline() as transaction:
                transaction.xadd(DLQ, {"source_stream": STREAM, "source_event_id": event_id, "attempts": str(attempts),
                                      "error_type": type(exc).__name__, "event": json.dumps(fields, sort_keys=True)})
                transaction.xack(STREAM, GROUP, event_id)
                transaction.delete(attempts_key)
                transaction.execute()
            logger.error("Publication event %s moved to the dead-letter stream (%s)", event_id, type(exc).__name__)
        else:
            time.sleep(min(attempts, 5))
        return
    client.xack(STREAM, GROUP, event_id)
    client.delete(attempts_key)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Consume VisionFlow publishing events")
    parser.add_argument("--once", action="store_true", help="Run one bounded pass for GitHub Actions")
    arguments = parser.parse_args()
    main(once=arguments.once)
