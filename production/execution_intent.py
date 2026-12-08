"""Persisted execution scope; recovery must not expand an operator command."""
import hashlib
import json

from production.contracts import ProductionExecutionIntent, ProductionRunStatus, StageStatus
from production.tenant_scope import current_scope


def _ordered(stages):
    from production.orchestrator import ORDERED_STAGES
    selected = set(stages)
    if not selected or selected.difference(ORDERED_STAGES):
        raise ValueError('EXECUTION_SCOPE_INVALID')
    return [name for name in ORDERED_STAGES if name in selected]


def _fingerprint(run, stages):
    data = {'organization_id': run.organization_id, 'revision': run.review_revision,
            'request': run.request.model_dump(mode='json'), 'stages': stages}
    if set(stages).issubset({'render_handoff', 'final_qc'}):
        data['editor_plan'] = run.editor_plan.model_dump(mode='json') if run.editor_plan else None
        if 'render_handoff' not in stages:
            data['artifact'] = run.render_artifact.model_dump(mode='json') if run.render_artifact else None
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def bind_execution_intent(run, stages=None):
    from production.orchestrator import ORDERED_STAGES
    selected = _ordered(ORDERED_STAGES if stages is None else stages)
    scope = current_scope()
    run.execution_intent = ProductionExecutionIntent(revision=run.review_revision, stages=selected,
        input_sha256=_fingerprint(run, selected), actor_id=scope.subject if scope else None)
    return selected


def execution_stages(run):
    intent = run.execution_intent
    if intent is None:
        raise ValueError('EXECUTION_SCOPE_MISSING: Use an explicit render or retry command for this legacy run')
    stages = _ordered(intent.stages)
    if (stages != intent.stages or intent.revision != run.review_revision
            or intent.input_sha256 != _fingerprint(run, stages)):
        raise ValueError('EXECUTION_SCOPE_CHANGED: Reload and issue a command for the current revision')
    return stages


def validate_resume(run):
    stages = execution_stages(run)
    if run.status in {ProductionRunStatus.CANCELLED, ProductionRunStatus.APPROVED}:
        return stages
    by_name = {stage.stage_name: stage for stage in run.stages}
    for name in stages:
        stage = by_name.get(name)
        if stage is None:
            raise ValueError(f'EXECUTION_CHECKPOINT_MISSING: {name}')
        if stage.status == StageStatus.FAILED:
            raise ValueError(f'CHECKPOINT_FAILED_USE_RETRY: {name}')
        if stage.status == StageStatus.RUNNING and name not in {'render_handoff', 'final_qc', 'input_normalization'}:
            raise ValueError(f'EXECUTION_OUTCOME_UNRESOLVED: Reconcile {name} before retrying provider work')
    return stages
