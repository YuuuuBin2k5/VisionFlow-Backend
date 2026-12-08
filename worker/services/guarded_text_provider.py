"""Bridge legacy text operations to the existing, scoped Production boundary.

Legacy queue payloads and process environment cannot establish organization or
execution authority. Their callers must migrate before this bridge can run.
"""


class WorkerProviderGateError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def generate_guarded_text(prompt: str, role: str) -> tuple[str, str]:
    try:
        from production.tenant_scope import current_scope
        from production.gemini_budget import current_provider_execution
        from production import provider_routing
        from production.spend_policy import BudgetGateError
    except ImportError:
        raise WorkerProviderGateError('WORKER_PROVIDER_RUNTIME_REQUIRED') from None
    scope, execution = current_scope(), current_provider_execution()
    if not scope or not scope.subject:
        raise WorkerProviderGateError('WORKER_PROVIDER_ORGANIZATION_REQUIRED')
    if (not execution or any(not isinstance(execution.get(key), str) or not execution[key].strip()
            for key in ('run_id', 'stage', 'attempt_id')) or isinstance(execution.get('revision'), bool)
            or not isinstance(execution.get('revision'), int) or execution['revision'] < 1):
        raise WorkerProviderGateError('WORKER_PROVIDER_EXECUTION_REQUIRED')
    key = provider_routing.active_gemini_key()
    if not key:
        raise WorkerProviderGateError('WORKER_PROVIDER_CREDENTIAL_REQUIRED')
    model = provider_routing.gemini_model(role)
    client = None
    try:
        client = provider_routing.create_gemini_client(key)
        response = client.models.generate_content(model=model, contents=prompt,
            config=provider_routing.gemini_generation_config(role, model))
        text = getattr(response, 'text', None)
        if not isinstance(text, str) or not text.strip():
            raise WorkerProviderGateError('WORKER_PROVIDER_RESPONSE_EMPTY')
        return text, model
    except (BudgetGateError, WorkerProviderGateError):
        raise
    except Exception:
        # The budget boundary has retained a post-dispatch hold if applicable.
        # Never surface SDK bodies/URLs or try another key/provider here.
        raise WorkerProviderGateError('WORKER_PROVIDER_OUTCOME_UNRESOLVED') from None
    finally:
        try:
            if client is not None:
                client.close()
        except Exception:
            pass
