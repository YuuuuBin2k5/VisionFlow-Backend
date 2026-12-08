"""One identity/permission boundary for both legacy Production route prefixes."""
import uuid

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.application.authorize_organization import AuthorizeOrganization
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import Permission
from app.infrastructure.database import get_session
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.routers.auth import require_identity
from production.tenant_scope import production_scope


def production_permission(path: str, method: str) -> Permission:
    if path.endswith(('/health', '/observability')):
        return Permission.CREDENTIAL_MANAGE
    if path.endswith('/reviews/dataset') or '/recommendations' in path:
        return Permission.PUBLISH_APPROVE
    if method in ('GET', 'HEAD'):
        return Permission.WORKFLOW_VIEW
    if path.endswith(('/review', '/editorial-assessment', '/technical-recheck')):
        return Permission.PUBLISH_APPROVE
    if path.endswith('/publish'):
        return Permission.PUBLISH_EXECUTE
    if method == 'DELETE' or path.endswith('/cancel'):
        return Permission.WORKFLOW_DELETE
    if path.endswith(('/runs', '/sources/upload', '/sources/ingest')):
        return Permission.WORKFLOW_CREATE
    return Permission.WORKFLOW_ADVANCE


async def require_production_access(
    request: Request,
    identity: VerifiedIdentity = Depends(require_identity),
    organization_id: uuid.UUID | None = Header(default=None, alias='X-Organization-ID'),
    session: Session = Depends(get_session),
):
    if organization_id is None:
        raise HTTPException(422, 'X-Organization-ID is required')
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, organization_id, production_permission(request.url.path, request.method), identity.email)
    except PermissionError as exc:
        raise HTTPException(403, 'Organization permission denied') from exc
    with production_scope(str(organization_id), identity.subject):
        request.state.production_actor = identity.subject
        params = request.path_params
        # Check before any handler side effects, including older handlers that
        # read snapshots directly instead of the common query handler.
        if 'run_id' in params:
            from production.production_controller import _handle_get_run
            try:
                _handle_get_run(params['run_id'])
            except ValueError:
                raise HTTPException(404, 'Run not found') from None
        if 'source_id' in params and '/sources/upload/' not in request.url.path:
            from production.repositories.source_repository import get_source_repository
            if not get_source_repository().get(params['source_id']):
                raise HTTPException(404, 'Source not found')
        if 'scene_id' in params:
            from production.repositories.source_repository import get_scene_repository
            if not get_scene_repository().get(params['scene_id']):
                raise HTTPException(404, 'Scene not found')
        yield
