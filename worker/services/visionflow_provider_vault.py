"""Legacy non-LLM provider hydration for the isolated render worker.

Text providers resolve credentials at their scoped, budgeted boundary instead.
"""

from __future__ import annotations

import os
from typing import Protocol


class ProviderCredentialGateway(Protocol):
    def resolve_provider_credentials(self, provider: str, *, trace_id: str | None = None) -> list[dict]: ...


def hydrate_provider_environment(gateway: ProviderCredentialGateway) -> None:
    """Prefer Vault values while preserving legacy env fallback during migration."""
    mappings = {
        "fal": "FAL_KEY",
        "together": "TOGETHER_API_KEY",
        "deepinfra": "DEEPINFRA_TOKEN",
        "huggingface": "HF_TOKEN",
        "segmind": "SEGMIND_API_KEY",
        "replicate": "REPLICATE_API_TOKEN",
        "pexels": "PEXELS_API_KEY",
        "pixabay": "PIXABAY_API_KEY",
        "coverr": "COVERR_API_KEY",
    }
    for provider, env_name in mappings.items():
        try:
            records = gateway.resolve_provider_credentials(provider)
            secrets = [str(record["secret"]).strip() for record in records if str(record.get("secret", "")).strip()]
            if not secrets:
                continue
            os.environ[env_name] = secrets[0]
        except Exception as err:
            import logging
            logging.warning(f"Could not resolve Vault provider credentials for {provider}: {err}. Preserving existing environment variable fallback.")
