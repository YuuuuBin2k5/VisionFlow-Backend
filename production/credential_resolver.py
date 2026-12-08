"""
Unified Credential Resolver for VisionFlow Auto Production.

Resolves active provider credentials (Gemini, Pexels, Groq, etc.) with priority:
1. Active record in Database `provider_credentials` table (decrypted via Fernet/ProviderCredentialCipher).
2. Environment variables fallback (GEMINI_API_KEYS, GEMINI_API_KEY, PEXELS_API_KEY, etc.).

Features:
- In-memory caching with 30s TTL to prevent DB query storming across multi-scene rendering.
- Graceful degradation: never crashes if DB is unreachable or key decryption fails.
- Hot-reload: picking up new credentials added on Web Console (/credential_vault) automatically.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import time
import threading
from typing import Any, Dict, List, Optional, Tuple
import uuid

logger = logging.getLogger("visionflow.production.credential_resolver")

# In-memory cache: provider -> (expiry_timestamp, list_of_decrypted_keys)
_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_CACHE_TTL_SECONDS = 30.0
_CACHE_LOCK = threading.RLock()
_CACHE_VERSION = 0

def _build_fernet_ciphers() -> list[Any]:
    """Use only the configured encryption boundary; never a public default key."""
    try:
        from app.core.credential_cipher import ProviderCredentialCipher
        return [ProviderCredentialCipher.from_env()._fernet]
    except ImportError:
        # Standalone worker: same derivation/validation as ProviderCredentialCipher.
        from cryptography.fernet import Fernet
        raw = os.getenv("VISIONFLOW_CREDENTIAL_ENCRYPTION_KEY", "").strip()
        if not raw:
            return []
        try:
            material = base64.urlsafe_b64decode(raw + "===")
            if len(material) < 32:
                return []
            return [Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))]
        except (ValueError, TypeError):
            return []
    except Exception:
        return []


def _organization_scope(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("A valid organization UUID is required for credential resolution") from exc


def _decrypt_ciphertext(ciphertext: str, ciphers: list[Any]) -> Optional[str]:
    """Attempts decryption across all available ciphers."""
    if not ciphertext or not ciphers:
        return None
    for cipher in ciphers:
        try:
            return cipher.decrypt(ciphertext.encode("ascii")).decode("utf-8").strip()
        except Exception:
            continue
    return None


def _resolve_from_db(provider: str, organization_id: Optional[str] = None) -> List[str]:
    """Queries active credentials from PostgreSQL provider_credentials table."""
    organization_id = _organization_scope(organization_id)
    if not organization_id:
        return []
    if os.getenv("VISIONFLOW_USE_DEV_REPOSITORIES") == "1":
        return []

    ciphers = _build_fernet_ciphers()
    if not ciphers:
        return []

    keys: List[str] = []

    # 1. Primary path: Use SQLAlchemy engine (guaranteed to work across Tailscale/proxy setups)
    try:
        from app.infrastructure.database import get_engine
        from sqlalchemy import text
        engine = get_engine()
        with engine.connect() as conn:
            provider_list = [provider.lower()]
            if provider.lower() == "gemini":
                provider_list.append("google")

            stmt = text(
                "SELECT secret_ciphertext FROM provider_credentials "
                "WHERE provider = ANY(:providers) AND status = 'active' AND organization_id = :org_id "
                "ORDER BY priority ASC, created_at ASC"
            )
            rows = conn.execute(stmt, {"providers": provider_list, "org_id": organization_id}).fetchall()

            for r in rows:
                ct = r[0]
                decrypted = _decrypt_ciphertext(ct, ciphers)
                if decrypted and decrypted not in keys:
                    keys.append(decrypted)
        if keys:
            return keys
    except Exception as sqla_err:
        logger.debug("Credential lookup via SQLAlchemy failed: %s", type(sqla_err).__name__)

    # 2. Secondary fallback: direct psycopg connection if raw db_url is provided
    db_url = os.getenv("DIRECT_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        return keys

    conn = None
    try:
        conn_str = db_url.replace("postgresql+psycopg://", "postgresql://")
        try:
            import psycopg2
            conn = psycopg2.connect(conn_str, connect_timeout=5)
        except ImportError:
            import psycopg
            conn = psycopg.connect(conn_str, connect_timeout=5)

        with conn.cursor() as cur:
            providers = [provider.lower()]
            if provider.lower() == "gemini":
                providers.append("google")
            cur.execute(
                "SELECT secret_ciphertext FROM provider_credentials "
                "WHERE provider = ANY(%s) AND status = 'active' AND organization_id = %s "
                "ORDER BY priority ASC, created_at ASC",
                (providers, organization_id),
            )

            rows = cur.fetchall()
            for r in rows:
                ct = r[0]
                decrypted = _decrypt_ciphertext(ct, ciphers)
                if decrypted and decrypted not in keys:
                    keys.append(decrypted)
    except Exception as exc:
        logger.debug("Credential lookup via direct DB failed: %s", type(exc).__name__)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    return keys


def _resolve_from_env(provider: str) -> List[str]:
    """Fallback resolution from environment variables."""
    keys: List[str] = []
    prov = provider.lower()

    if prov == "gemini":
        raw_multi = os.getenv("GEMINI_API_KEYS", "")
        if raw_multi:
            for k in raw_multi.replace('"', '').split(","):
                k_clean = k.strip()
                if k_clean and k_clean not in keys:
                    keys.append(k_clean)
        single = os.getenv("GEMINI_API_KEY", "").strip()
        if single and single not in keys:
            keys.insert(0, single)
    elif prov == "pexels":
        val = os.getenv("PEXELS_API_KEY", "").strip()
        if val:
            keys.append(val)
    elif prov == 'pixabay':
        value = os.getenv('PIXABAY_API_KEY', '').strip()
        if value:
            keys.append(value)
    elif prov == "groq":
        val = os.getenv("GROQ_API_KEY", "").strip()
        if val:
            keys.append(val)
    elif prov == "openrouter":
        val = os.getenv("OPENROUTER_API_KEY", "").strip()
        if val:
            keys.append(val)
    elif prov == "fal":
        val = (os.getenv("FAL_KEY") or os.getenv("FAL_API_KEY") or "").strip()
        if val:
            keys.append(val)

    return keys


def get_provider_keys(
    provider: str,
    organization_id: Optional[str] = None,
    bypass_cache: bool = False,
) -> List[str]:
    """
    Returns active credentials for the given provider:
    1. Active records from Database provider_credentials table (priority 1)
    2. Unscoped local/service calls use environment keys only. Scoped tenant
       calls never fall back to deployment credentials or another organization.
    """
    from production.tenant_scope import current_scope
    scope = current_scope()
    if scope:
        if organization_id is not None and _organization_scope(organization_id) != scope.organization_id:
            raise ValueError("Credential organization differs from execution scope")
        organization_id = scope.organization_id
    organization_id = _organization_scope(organization_id)
    cache_key = f"{provider.lower()}:{organization_id or 'environment'}"
    now = time.time()

    with _CACHE_LOCK:
        version = _CACHE_VERSION
        if not bypass_cache and cache_key in _CACHE:
            expiry, cached_keys = _CACHE[cache_key]
            if now < expiry:
                return list(cached_keys)

    # 1. DB Vault keys (ưu tiên hàng đầu từ database)
    db_keys = _resolve_from_db(provider, organization_id)
    if db_keys:
        with _CACHE_LOCK:
            if version == _CACHE_VERSION:
                _CACHE[cache_key] = (now + _CACHE_TTL_SECONDS, db_keys)
        return list(db_keys)

    # 2. Env keys (chỉ fallback nếu database hoàn toàn không có key)
    env_keys = _resolve_from_env(provider) if organization_id is None else []
    with _CACHE_LOCK:
        if version == _CACHE_VERSION:
            _CACHE[cache_key] = (now + _CACHE_TTL_SECONDS, env_keys)
    return list(env_keys)


def get_provider_key(
    provider: str,
    organization_id: Optional[str] = None,
    bypass_cache: bool = False,
) -> Optional[str]:
    """Returns the primary active key for the given provider (highest priority)."""
    keys = get_provider_keys(provider, organization_id, bypass_cache=bypass_cache)
    return keys[0] if keys else None


def get_gemini_api_key(organization_id: Optional[str] = None) -> Optional[str]:
    """Convenience helper for primary Gemini API key."""
    return get_provider_key("gemini", organization_id)


def get_gemini_api_keys(organization_id: Optional[str] = None) -> List[str]:
    """Convenience helper for all active Gemini API keys (for model failover)."""
    return get_provider_keys("gemini", organization_id)


def get_pexels_api_key(organization_id: Optional[str] = None) -> Optional[str]:
    """Convenience helper for primary Pexels API key."""
    return get_provider_key("pexels", organization_id)


def require_provider_key(
    provider: str,
    feature_name: str,
    organization_id: Optional[str] = None,
) -> str:
    """
    Returns an active key for the provider, or raises MissingProviderCredentialError if none exists.
    """
    key = get_provider_key(provider, organization_id)
    if not key:
        try:
            from app.core.credential_exceptions import MissingProviderCredentialError
            raise MissingProviderCredentialError(provider=provider, feature_name=feature_name)
        except ImportError:
            raise ValueError(f"Thiếu API Key cho nhà cung cấp {provider} (Tính năng: {feature_name})")
    return key


def clear_credential_cache(provider: Optional[str] = None, organization_id: Optional[str] = None) -> None:
    """Manually invalidates the in-memory credential cache."""
    global _CACHE_VERSION
    with _CACHE_LOCK:
        _CACHE_VERSION += 1
        if provider is None and organization_id is None:
            _CACHE.clear()
            return
        org = _organization_scope(organization_id)
        if org is None:
            raise ValueError('Organization required for targeted invalidation')
        aliases = {'gemini', 'google'} if provider in {'gemini', 'google'} else {provider}
        for key in list(_CACHE):
            cached_provider, cached_org = key.split(':', 1)
            if cached_org == org and (provider is None or cached_provider in aliases):
                del _CACHE[key]


class ScopedProviderCredential:
    """Long-lived adapters resolve the current job's credential at use time.

    An explicitly supplied/local key is retained for unscoped tooling only. It
    must never become a fallback for a tenant missing a vault credential.
    """
    credential_provider = "gemini"

    @property
    def api_key(self) -> Optional[str]:
        from production.tenant_scope import current_scope
        scope = current_scope()
        organization = getattr(self, 'organization_id', None)
        if scope or organization:
            return get_provider_key(self.credential_provider, organization)
        return getattr(self, '_configured_api_key', None) or get_provider_key(self.credential_provider)

    @api_key.setter
    def api_key(self, value: Optional[str]) -> None:
        self._configured_api_key = value
