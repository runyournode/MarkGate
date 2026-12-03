import logging
from enum import Enum
from typing import Callable, Coroutine

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from config.loader import Version, VERSION_CONFIGS
from config.settings import settings

logger = logging.getLogger("markgate")

_bearer = HTTPBearer(auto_error=False)


def _check_bearer(version: Enum, auth: HTTPAuthorizationCredentials | None) -> str:
    """Check that the client's Bearer token matches the expected key for this version.

    Shared by verify_api_key (base routes, `version` comes from the path param) and
    make_alias_api_key_verifier (alias routes, `version` is fixed at route-registration time —
    there's no `{version}` path segment to read it from, see alias_routes.build_router()).
    """
    api_key = auth.credentials if auth else None
    expected_key = VERSION_CONFIGS[version].authorized_api_key
    if not api_key or api_key != expected_key:
        masked_key = (api_key[:4] + "***") if api_key else "None"
        logger.warning(
            f"AUTH | Unauthorized access for {version.value} | Key: {masked_key}"
        )
        raise HTTPException(
            status_code=403,
            detail=f"Unauthorized access for version {version.value}. Key provided: {masked_key}",
        )
    return api_key


async def verify_api_key(
    version: Version,
    auth: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    """Check that the client's Bearer token matches the expected key for this version."""
    return _check_bearer(version, auth)


def make_alias_api_key_verifier(
    # Enum, not Version: called with ResolvedAlias.version (config/loader.py), which is
    # deliberately typed against the plain Enum base — see its docstring.
    version: Enum,
) -> Callable[..., Coroutine[None, None, str]]:
    """Build a Depends()-compatible verifier for a route alias, whose Version is fixed at
    registration time rather than read from a `{version}` path param. Same check, same expected
    key as the parent Version — an alias never gets its own API key."""

    async def _verify(
        auth: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> str:
        return _check_bearer(version, auth)

    return _verify


def _check_dedicated_bearer(
    auth: HTTPAuthorizationCredentials | None, expected_key: str, scope: str
) -> str:
    """Check the client's Bearer token against a key that isn't tied to a Version. Fails closed
    (always rejects) when `expected_key` is unset."""
    api_key = auth.credentials if auth else None
    if not api_key or not expected_key or api_key != expected_key:
        masked_key = (api_key[:4] + "***") if api_key else "None"
        logger.warning(f"AUTH | Unauthorized access for {scope} | Key: {masked_key}")
        raise HTTPException(
            status_code=403,
            detail=f"Unauthorized access for {scope}. Key provided: {masked_key}",
        )
    return api_key


async def verify_api_key_auto(
    auth: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    """Check the client's Bearer token for /auto/* routes.

    Per-version keys (_check_bearer) don't apply here: the version isn't known until after the
    file has been inspected, so there's no single expected key to check against ahead of time.
    Uses a dedicated CLIENT_API_KEY_AUTO instead — fails closed (always rejects) if it's unset,
    same as leaving a backend's authorized_api_key blank would.
    """
    return _check_dedicated_bearer(auth, settings.client_api_key_auto, "/auto/*")


async def verify_api_key_images(
    auth: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    """Check the client's Bearer token for POST /images against CLIENT_API_KEY_IMAGES (images
    are looked up by document hash, not through a Version). Fails closed if it's unset."""
    return _check_dedicated_bearer(auth, settings.client_api_key_images, "/images")


async def verify_api_key_admin(
    auth: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    """Check the client's Bearer token for /admin/* routes against CLIENT_API_KEY_ADMIN. Fails
    closed if it's unset."""
    return _check_dedicated_bearer(auth, settings.client_api_key_admin, "/admin/*")
