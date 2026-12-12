"""Small, stateless FastAPI bridge to an authorized PolicyBoss API endpoint.

The PolicyBoss partner URL and request/auth contract must come from PolicyBoss.
This service deliberately does not scrape or bypass the public website or any
regional access restrictions.
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator


app = FastAPI(
    title="PolicyBoss RC to Insurance API",
    description=(
        "Authorized API bridge for looking up vehicle insurance by Indian RC "
        "registration number. Successful responses include the complete JSON "
        "body returned by the configured PolicyBoss endpoint."
    ),
    version="1.0.0",
)

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class PolicyBossSettings:
    endpoint: str
    api_key: str
    auth_header: str
    auth_scheme: str
    http_method: str
    request_field: str
    timeout_seconds: float


def _api_access_token() -> str:
    return os.getenv("API_ACCESS_TOKEN", "").strip()


def _load_policyboss_settings() -> PolicyBossSettings:
    endpoint = os.getenv("POLICYBOSS_API_URL", "").strip()
    api_key = os.getenv("POLICYBOSS_API_KEY", "").strip()
    auth_header = os.getenv("POLICYBOSS_AUTH_HEADER", "Authorization").strip()
    auth_scheme = os.getenv("POLICYBOSS_AUTH_SCHEME", "Bearer").strip()
    http_method = os.getenv("POLICYBOSS_HTTP_METHOD", "POST").strip().upper()
    request_field = os.getenv("POLICYBOSS_REQUEST_FIELD", "registration_number").strip()

    try:
        timeout_seconds = float(os.getenv("POLICYBOSS_TIMEOUT_SECONDS", "15"))
    except ValueError:
        raise _configuration_error() from None

    try:
        parsed = urlsplit(endpoint)
        parsed.port  # Validate an explicitly configured port before making a request.
    except ValueError:
        raise _configuration_error() from None

    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or http_method not in {"GET", "POST"}
        or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", auth_header)
        or (auth_scheme and not re.fullmatch(r"[A-Za-z][A-Za-z0-9._~-]*", auth_scheme))
        or "\r" in api_key
        or "\n" in api_key
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", request_field)
        or not 0 < timeout_seconds <= 60
    ):
        raise _configuration_error()

    return PolicyBossSettings(
        endpoint=endpoint,
        api_key=api_key,
        auth_header=auth_header,
        auth_scheme=auth_scheme,
        http_method=http_method,
        request_field=request_field,
        timeout_seconds=timeout_seconds,
    )


def _configuration_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "policyboss_not_configured",
            "message": "The authorized PolicyBoss API connection is not configured.",
        },
    )


def _require_api_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    expected = _api_access_token()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "api_auth_not_configured",
                "message": "The API access token is not configured.",
            },
        )

    supplied = credentials.credentials if credentials else ""
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
            detail={"code": "unauthorized", "message": "A valid bearer token is required."},
        )


class InsuranceLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registration_number: str = Field(
        description="Vehicle registration number from the RC, for example UP25AB1234.",
        min_length=4,
        max_length=24,
    )
    consent_confirmed: bool = Field(
        description="Confirm that you are authorized to request insurance details for this vehicle."
    )

    @field_validator("registration_number")
    @classmethod
    def normalize_registration_number(cls, value: str) -> str:
        normalized = re.sub(r"[\s-]+", "", value).upper()
        if not 4 <= len(normalized) <= 15 or not re.fullmatch(r"[A-Z0-9]+", normalized):
            raise ValueError("Enter a valid vehicle registration number.")
        return normalized


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    """Liveness check; does not expose provider configuration or credentials."""
    return {"status": "ok"}


def _create_upstream_client(settings: PolicyBossSettings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=settings.timeout_seconds,
        follow_redirects=False,
    )


def _upstream_headers(settings: PolicyBossSettings) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if settings.api_key:
        value = f"{settings.auth_scheme} {settings.api_key}".strip()
        headers[settings.auth_header] = value
    return headers


async def _policyboss_lookup(registration_number: str) -> Any:
    settings = _load_policyboss_settings()
    parameters = {settings.request_field: registration_number}

    try:
        async with _create_upstream_client(settings) as client:
            if settings.http_method == "GET":
                response = await client.get(
                    settings.endpoint,
                    params=parameters,
                    headers=_upstream_headers(settings),
                )
            else:
                response = await client.post(
                    settings.endpoint,
                    json=parameters,
                    headers=_upstream_headers(settings),
                )
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={
                "code": "policyboss_timeout",
                "message": "The PolicyBoss service did not respond in time.",
            },
        ) from None
    except httpx.HTTPError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "policyboss_connection_failed",
                "message": "Could not connect to the configured PolicyBoss service.",
            },
        ) from None

    if response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "policyboss_rate_limited",
                "message": "The PolicyBoss service is temporarily rate limiting requests.",
            },
        )
    if response.status_code in {status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN}:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "policyboss_auth_failed",
                "message": "The configured PolicyBoss credentials were rejected.",
            },
        )
    if not 200 <= response.status_code < 300:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "policyboss_request_failed",
                "message": "The PolicyBoss service could not complete the lookup.",
            },
        )

    try:
        return response.json()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "policyboss_invalid_response",
                "message": "The PolicyBoss service returned a non-JSON response.",
            },
        ) from None


@app.post(
    "/api/v1/rc/insurance",
    tags=["vehicle insurance"],
    summary="Look up insurance details by RC registration number",
    dependencies=[Depends(_require_api_token)],
)
async def lookup_insurance(payload: InsuranceLookupRequest) -> dict[str, Any]:
    if not payload.consent_confirmed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "authorization_confirmation_required",
                "message": "Confirm you are authorized to request this vehicle's insurance details.",
            },
        )

    provider_result = await _policyboss_lookup(payload.registration_number)
    return {
        "provider": "PolicyBoss",
        "registration_number": payload.registration_number,
        # Preserve the complete upstream JSON so provider fields are not dropped.
        "data": provider_result,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
