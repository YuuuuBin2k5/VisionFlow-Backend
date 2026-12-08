"""Deprecated process-wide LLM credential bootstrap.

Legacy jobs do not establish tenant/execution authority through environment
variables. Text calls now resolve scoped credentials at the guarded boundary;
this compatibility entrypoint cannot hydrate or patch global service instances.
"""
from worker.services.guarded_text_provider import WorkerProviderGateError


def bootstrap_credentials_from_vault() -> None:
    raise WorkerProviderGateError('WORKER_PROVIDER_EXECUTION_REQUIRED')
