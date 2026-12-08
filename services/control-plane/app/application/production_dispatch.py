"""Execute one persisted Production dispatch through the shared stage executor."""

import asyncio
import logging
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.infrastructure.production_workflow_repository import (
    ProductionDispatchClaim,
    SqlAlchemyProductionWorkflowRepository,
)
from production.contracts import ProductionRun, StageStatus
from production.execution_intent import validate_resume
from production.orchestrator import orchestrator
from production.tenant_scope import production_scope

logger = logging.getLogger(__name__)


class ClaimedProductionRun:
    """Stage executor storage scoped to one leased attempt."""

    def __init__(self, session_factory: Callable[[], Session], claim: ProductionDispatchClaim, lease_seconds: int):
        self._session_factory = session_factory
        self._claim = claim
        self._lease_seconds = lease_seconds
        self._snapshot = claim.snapshot.model_copy(deep=True)

    def get(self, run_id: str) -> ProductionRun | None:
        return self._snapshot.model_copy(deep=True) if run_id == self._snapshot.id else None

    def update(self, snapshot: ProductionRun, *, finished: bool = False) -> None:
        with self._session_factory() as session:
            SqlAlchemyProductionWorkflowRepository(session).checkpoint(
                self._claim, snapshot, lease_seconds=self._lease_seconds, finished=finished,
            )
            session.commit()
        self._snapshot = snapshot.model_copy(deep=True)

    def update_stage_result(self, snapshot: ProductionRun, stage_name: str, revision: int, attempt_id: str) -> None:
        current = next(stage for stage in self._snapshot.stages if stage.stage_name == stage_name)
        if (self._snapshot.review_revision != revision or current.attempt_id != attempt_id
                or current.status != StageStatus.RUNNING):
            raise ValueError("STALE_STAGE_RESULT")
        self.update(snapshot)

    async def keep_lease(self) -> None:
        while True:
            await asyncio.sleep(self._lease_seconds / 3)
            self.update(self._snapshot)

    def enqueue_render(self, snapshot: ProductionRun):
        from production.remote_render import enqueue_remote_render

        with self._session_factory() as session:
            repo = SqlAlchemyProductionWorkflowRepository(session)
            return enqueue_remote_render(
                snapshot, session=session,
                authorize_dispatch=lambda db, run: repo.authorize_render_handoff(self._claim, run),
            )


def remote_dispatch_configured(session: Session) -> bool:
    from app.infrastructure.render_job_repository import ConfigurationError, get_render_job_repository
    from production.remote_render import remote_render_enabled

    if not remote_render_enabled():
        return False
    try:
        get_render_job_repository(session)
    except ConfigurationError:
        return False
    return True


async def execute_next_production_dispatch(session_factory: Callable[[], Session], *, lease_seconds: int = 180) -> bool:
    """Claim one run, then release the SQL transaction before running stages."""
    with session_factory() as session:
        claim = SqlAlchemyProductionWorkflowRepository(session).claim(
            lease_seconds=lease_seconds, allow_remote_render=remote_dispatch_configured(session),
        )
        session.commit()
    if claim is None:
        return False
    snapshot = claim.snapshot
    selected = validate_resume(snapshot)
    repository = ClaimedProductionRun(session_factory, claim, lease_seconds)
    with production_scope(snapshot.organization_id, snapshot.execution_intent.actor_id):
        pipeline = asyncio.create_task(orchestrator._execute_pipeline_scoped(
            snapshot.id, selected_stages=selected, repository=repository, remote_handoff=repository.enqueue_render,
        ))
        heartbeat = asyncio.create_task(repository.keep_lease())
        try:
            await asyncio.wait((pipeline, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if heartbeat.done():
                heartbeat.result()
            await pipeline
            repository.update(repository.get(snapshot.id), finished=True)
        finally:
            for task in (heartbeat, pipeline):
                if not task.done():
                    task.cancel()
            await asyncio.gather(heartbeat, pipeline, return_exceptions=True)
    return True


async def run_production_dispatcher() -> None:
    from app.infrastructure.database import get_engine

    while True:
        try:
            if await execute_next_production_dispatch(lambda: Session(get_engine())):
                continue
        except Exception:
            logger.exception("Production dispatch did not finish")
        await asyncio.sleep(3)
