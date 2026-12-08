"""Execution-local tenant context, restored explicitly for background runs."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID
import hashlib
import os
from pathlib import Path


@dataclass(frozen=True)
class ProductionScope:
    organization_id: str
    subject: str | None = None


_scope: ContextVar[ProductionScope | None] = ContextVar('production_scope', default=None)


def current_scope() -> ProductionScope | None:
    return _scope.get()


@contextmanager
def production_scope(organization_id: str, subject: str | None = None):
    value = ProductionScope(str(UUID(str(organization_id))), subject)
    token = _scope.set(value)
    try:
        yield value
    finally:
        _scope.reset(token)


def owns(organization_id: str | None) -> bool:
    scope = current_scope()
    return scope is None or organization_id == scope.organization_id


def scoped_fingerprint(value: str) -> str:
    scope = current_scope()
    if scope is None:
        return value
    prefix = value.split(':', 1)[0] if ':' in value else 'v1'
    return prefix + ':' + hashlib.sha256(f'{scope.organization_id}:{value}'.encode()).hexdigest()


def upload_root() -> Path:
    root = Path(os.getenv('VISIONFLOW_UPLOADS_DIR', '.uploaded_sources')).resolve()
    scope = current_scope()
    return root / scope.organization_id if scope else root


def actor(fallback='operator') -> str:
    scope = current_scope()
    return scope.subject if scope and scope.subject else fallback


def scoped_path(path: Path) -> Path:
    """Separate mutable library/feedback files, including singleton stores."""
    scope = current_scope()
    return path.parent / scope.organization_id / path.name if scope else path
