"""Per-operation provider choice and server-observed execution evidence.

No credentials, model content, prices or quality verdicts enter this trace.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from production.credential_resolver import get_provider_key

_trace = ContextVar('provider_execution_trace', default=None)


@contextmanager
def capture_provider_events():
    events = []
    token = _trace.set((events, Lock()))
    try:
        yield events
    finally:
        _trace.reset(token)


def record_provider_event(role, provider, *, outcome='RETURNED', reason=None):
    trace = _trace.get()
    if trace is None:
        return
    model = getattr(provider, 'model_name', None)
    if not isinstance(model, str):
        model = getattr(provider, 'model_id', None)
    event = {'role': role, 'provider': type(provider).__name__,
             'model_requested': model if isinstance(model, str) else None,
             'outcome': outcome, 'fallback_reason': reason}
    events, lock = trace
    with lock:
        for existing in events:
            if all(existing.get(key) == value for key, value in event.items()):
                existing['count'] += 1
                return
        events.append({**event, 'count': 1})


def active_gemini_key():
    # A new operation rechecks tenant status, rather than waiting for the cache
    # of a different web process to expire after disable/reorder.
    return get_provider_key('gemini', bypass_cache=True)


def gemini_model(role):
    from production.config_loader import config_loader
    routing = config_loader.model_routing
    route = {'story': 'story_planner', 'visual_verifier': 'asset_reranker'}.get(role, role)
    selected = routing.get('routes', {}).get(route, {}).get('model')
    key = 'vision_model' if role in {'scene_vision', 'visual_verifier', 'visual_planner'} else 'text_model'
    selected = selected or routing.get('gemini', {}).get(key, 'gemini-3.8-flash')
    if not isinstance(selected, str) or not selected.strip():
        raise ValueError('Gemini model configuration is invalid')
    return selected.strip()


def gemini_generation_config(role, model):
    from production.config_loader import config_loader
    routing = config_loader.model_routing
    route = {'story': 'story_planner', 'visual_verifier': 'asset_reranker'}.get(role, role)
    limit = routing.get('routes', {}).get(route, {}).get('max_output_tokens',
        routing.get('gemini', {}).get('max_output_tokens', 8192))
    if isinstance(limit, bool) or not isinstance(limit, int) or not 256 <= limit <= 32768:
        raise ValueError('Gemini output-token limit is invalid')
    options = {'response_mime_type': 'application/json', 'max_output_tokens': limit}
    if model == 'gemini-3.8-flash':
        options['thinking_config'] = {'thinking_level': 'low'}
    return options


def invoke_gemini(role, explicit_provider, cloud_factory, local_provider, method, **kwargs):
    provider = explicit_provider
    reason = None
    if provider is None:
        key = active_gemini_key()
        provider = cloud_factory(api_key=key, model_name=gemini_model(role)) if key else local_provider
        reason = None if key else 'CREDENTIAL_UNAVAILABLE'
    try:
        result = getattr(provider, method)(**kwargs)
    except Exception as error:
        from production.spend_policy import BudgetGateError
        cause, reason = error, 'PROVIDER_ERROR'
        while cause:
            if isinstance(cause, BudgetGateError):
                reason = cause.code
                break
            cause = cause.__cause__
        record_provider_event(role, provider, outcome='BLOCKED' if reason.startswith('BUDGET_') else 'FAILED', reason=reason)
        if provider is local_provider:
            raise
        result = getattr(local_provider, method)(**kwargs)
        record_provider_event(role, local_provider, reason=reason)
        return result
    record_provider_event(role, provider, reason=reason)
    return result


def create_gemini_client(key, *, timeout_ms=30_000):
    """Bound an SDK attempt; do not inherit ambient keys or automatic retries."""
    if not key:
        raise ValueError('GEMINI_API_KEY not configured')
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or not 1000 <= timeout_ms <= 30_000:
        raise ValueError('Gemini request timeout is invalid')
    from google import genai
    from google.genai import types
    from production.gemini_budget import BudgetedGeminiClient
    return BudgetedGeminiClient(genai.Client(api_key=key, enterprise=False, http_options=types.HttpOptions(
        timeout=timeout_ms, retry_options=types.HttpRetryOptions(attempts=1))))
