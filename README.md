# PolicyBoss RC-to-insurance API

A small, stateless FastAPI bridge for looking up vehicle insurance using an Indian vehicle registration number from its RC. A successful response returns the **entire JSON response** from the configured PolicyBoss endpoint under `data`; this API does not filter provider fields or save lookup results.

## Important: official PolicyBoss access is required

This repository does not contain PolicyBoss partner credentials or an official API contract, so its endpoint, authentication method, request field, and response shape have deliberately **not** been guessed. Obtain the approved endpoint and integration details from PolicyBoss, then set them in the environment below. Until configured, lookups return `503 policyboss_not_configured`.

This bridge calls only the endpoint you configure. It does not scrape the consumer website, bypass a CAPTCHA, proxy around regional restrictions, or store RC numbers/results. If PolicyBoss restricts its service by geography, deploy only in a region PolicyBoss explicitly authorizes.

## Run locally

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with the values supplied by PolicyBoss. Generate a long, random `API_ACCESS_TOKEN` for clients of this API; do not reuse the PolicyBoss credential. Then start the service:

```bash
uvicorn main:app --env-file .env --host 0.0.0.0 --port "${PORT:-8000}"
```

For a hosted web service, set the build command to `pip install -r requirements.txt` and the start command to `uvicorn main:app --host 0.0.0.0 --port $PORT`. The included `Procfile` provides that command on platforms that read it. Interactive API docs are at `/docs`; liveness is `GET /health`.

## Configuration

| Variable | Purpose |
| --- | --- |
| `API_ACCESS_TOKEN` | Required bearer token for callers of this API. If unset, lookup requests fail closed. |
| `POLICYBOSS_API_URL` | Full HTTPS URL of the approved PolicyBoss API endpoint (not the consumer website homepage). |
| `POLICYBOSS_API_KEY` | Optional PolicyBoss credential, if required by its official contract. |
| `POLICYBOSS_AUTH_HEADER` | Header name for that credential; defaults to `Authorization`. |
| `POLICYBOSS_AUTH_SCHEME` | Prefix for the credential; defaults to `Bearer`. Set empty if the provider expects the raw key. |
| `POLICYBOSS_HTTP_METHOD` | `POST` (default) or `GET`, as required by the official contract. |
| `POLICYBOSS_REQUEST_FIELD` | Name of the field/query parameter for the RC number; defaults to `registration_number`. |
| `POLICYBOSS_TIMEOUT_SECONDS` | Upstream timeout from 1 to 60 seconds; defaults to `15`. |

The bridge sends only the registration number, using the configured request field. If PolicyBoss requires a more complex payload, use its official documentation to extend the adapter rather than guessing the contract.

## API

`POST /api/v1/rc/insurance`

Headers:

```http
Authorization: Bearer <API_ACCESS_TOKEN>
Content-Type: application/json
```

Request:

```json
{
  "registration_number": "UP 25 AB 1234",
  "consent_confirmed": true
}
```

The registration is normalized to uppercase with spaces and hyphens removed before it is sent upstream. The caller must confirm they are authorized to request details for the vehicle.

Successful response:

```json
{
  "provider": "PolicyBoss",
  "registration_number": "UP25AB1234",
  "data": {
    "...": "The complete JSON returned by PolicyBoss is preserved here"
  }
}
```

Errors use a stable `detail.code` and a sanitized message. Upstream error bodies and credentials are not returned to callers.
