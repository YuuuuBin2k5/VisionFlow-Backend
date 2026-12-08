"""Gemini SDK boundary: reserve first, preserve unknown outcomes, never invoice."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import os
from uuid import uuid4

from production.spend_policy import BudgetGateError
from production.tenant_scope import current_scope

_execution = ContextVar('provider_budget_execution', default=None)


def gemini_execution_enabled():
    """Deployment kill switch; never substitutes tenant approval or budget."""
    return os.getenv('VISIONFLOW_ENABLE_LIVE_GEMINI') == '1'


def current_provider_execution():
    """Read a copy of the server-bound receipt context, never ambient env IDs."""
    value = _execution.get()
    return dict(value) if value is not None else None


@contextmanager
def provider_budget_execution(run_id, revision, stage, attempt_id, *, logical_call_id=None):
    execution = {'run_id': run_id, 'revision': revision, 'stage': stage, 'attempt_id': attempt_id}
    if logical_call_id is not None:
        # Only a trusted execution owner may bind a durable logical call ID.
        # It must survive replay; do not derive it from user input or model.
        if (not isinstance(logical_call_id, str) or not logical_call_id.isascii()
                or not 1 <= len(logical_call_id) <= 128 or not logical_call_id.strip()):
            raise BudgetGateError('BUDGET_LOGICAL_CALL_ID_INVALID')
        execution['logical_call_id'] = logical_call_id
    token = _execution.set(execution)
    try:
        yield
    finally:
        _execution.reset(token)


@contextmanager
def budget_repository():
    from sqlalchemy.orm import Session
    from app.infrastructure.database import get_engine
    from app.infrastructure.spend_repository import PostgresSpendRepository
    try:
        with Session(get_engine(), expire_on_commit=False) as db:
            yield PostgresSpendRepository(db)
    except BudgetGateError:
        raise
    except Exception:
        raise BudgetGateError('BUDGET_STORAGE_UNAVAILABLE') from None


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class BudgetedGeminiClient:
    """Deliberately expose only the SDK methods integrated with this guard."""
    def __init__(self, client):
        self._client = client
        scope = current_scope()
        self._organization_id = scope.organization_id if scope else None
        self.models = _Models(client.models, self._organization_id)

    def close(self):
        self._client.close()


class _Models:
    def __init__(self, models, organization_id):
        self._models, self._organization_id = models, organization_id

    def generate_content(self, *, model, contents, config=None):
        return self._call('generate_content', model, contents, config)

    def embed_content(self, *, model, contents, config=None):
        return self._call('embed_content', model, contents, config)

    def _call(self, operation, model, contents, config):
        if not gemini_execution_enabled():
            raise BudgetGateError('BUDGET_LIVE_EXECUTION_DISABLED')
        scope = current_scope()
        if not scope or scope.organization_id != self._organization_id:
            raise BudgetGateError('BUDGET_ORGANIZATION_REQUIRED')
        org = scope.organization_id
        with budget_repository() as repo:
            _, allowance = repo.allowance(org, model, operation)
        options = config.model_dump(exclude_none=True) if hasattr(config, 'model_dump') else dict(config or {})
        allowed = {'response_mime_type', 'max_output_tokens', 'thinking_config'} if operation == 'generate_content' else {'output_dimensionality'}
        if set(options).difference(allowed):
            raise BudgetGateError('BUDGET_REQUEST_UNSUPPORTED')
        if operation == 'generate_content':
            maximum = options.get('max_output_tokens')
            if not _integer(maximum) or not 0 < maximum <= allowance.max_output_tokens:
                raise BudgetGateError('BUDGET_OUTPUT_LIMIT_REQUIRED')
        items = contents if isinstance(contents, list) else [contents]
        if not items or len(items) > 65:
            raise BudgetGateError('BUDGET_INPUT_LIMIT')
        size = 0
        from PIL.Image import Image
        for item in items:
            if isinstance(item, str):
                size += len(item.encode('utf-8'))
            elif isinstance(item, Image) and 0 < item.width * item.height <= 16_000_000:
                size += len(item.tobytes())
            else:
                raise BudgetGateError('BUDGET_REQUEST_UNSUPPORTED')
            if size > allowance.max_request_bytes:
                raise BudgetGateError('BUDGET_INPUT_LIMIT')
        prepared = [item.copy() if isinstance(item, Image) else item for item in items]
        sent = prepared[0] if isinstance(contents, str) else prepared
        try:
            return self._dispatch(org, operation, model, sent, options, allowance, size)
        finally:
            for item in prepared:
                if isinstance(item, Image):
                    item.close()

    def _dispatch(self, org, operation, model, contents, config, allowance, size):
        maximum = config.get('max_output_tokens')
        execution = dict(_execution.get() or {})
        logical_call_id = execution.get('logical_call_id')
        call_key = (
            sha256(f'visionflow:provider-logical-call:v1:{logical_call_id}'.encode('ascii')).hexdigest()
            if logical_call_id is not None else uuid4().hex
        )
        with budget_repository() as repo:
            record = repo.reserve(org, model, operation, call_key, execution)
        # Re-read the allowance actually reserved, because policy may have
        # changed while local request validation ran.
        from production.spend_policy import ModelSpendAllowance
        allowance = ModelSpendAllowance.model_validate_json(__import__('json').dumps(record.allowance_snapshot))
        try:
            if size > allowance.max_request_bytes or (operation == 'generate_content' and maximum > allowance.max_output_tokens):
                raise BudgetGateError('BUDGET_POLICY_CHANGED')
            counted = self._models.count_tokens(model=model, contents=contents).total_tokens
            if not _integer(counted) or counted > allowance.max_input_tokens:
                raise BudgetGateError('BUDGET_INPUT_LIMIT')
        except Exception as error:
            with budget_repository() as repo:
                repo.transition(org, record.id, 'release', reason='GENERATION_NOT_DISPATCHED')
            if isinstance(error, BudgetGateError):
                raise
            raise BudgetGateError('BUDGET_PREFLIGHT_UNAVAILABLE') from None
        with budget_repository() as repo:
            repo.transition(org, record.id, 'dispatch')
        try:
            response = getattr(self._models, operation)(model=model, contents=contents, config=config)
        except BaseException:
            with budget_repository() as repo:
                repo.transition(org, record.id, 'unknown', reason='PROVIDER_OUTCOME_UNRESOLVED')
            raise
        usage = getattr(response, 'usage_metadata', None)
        names = ('prompt_token_count', 'candidates_token_count', 'thoughts_token_count', 'total_token_count')
        counts = {key: getattr(usage, key, None) for key in names}
        prompt, output, thoughts, total = (counts[key] for key in names)
        if _integer(prompt) and _integer(output) and _integer(total) and thoughts is None:
            thoughts = total - prompt - output
            counts['thoughts_token_count'] = thoughts
        reported = getattr(response, 'model_version', None)
        model_matches = not isinstance(reported, str) or reported == model or reported.startswith(model + '-')
        valid = (model_matches and all(_integer(value) for value in (prompt, output, thoughts, total))
                 and total == prompt + output + thoughts
                 and not getattr(usage, 'tool_use_prompt_token_count', None))
        with budget_repository() as repo:
            if not valid:
                repo.transition(org, record.id, 'unknown', reason='USAGE_NOT_RECORDED' if model_matches else 'MODEL_REPORTED_CHANGED', usage=counts if all(_integer(v) for v in counts.values()) else None)
            else:
                repo.transition(org, record.id, 'settle', estimate=allowance.estimate(prompt, output + thoughts), usage=counts)
        return response
