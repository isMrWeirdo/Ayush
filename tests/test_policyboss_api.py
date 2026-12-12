import json
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import api


API_TOKEN = "client-test-secret"
BASE_ENV = {
    "API_ACCESS_TOKEN": API_TOKEN,
    "POLICYBOSS_API_URL": "https://policyboss.example/api/vehicle/insurance",
    "POLICYBOSS_API_KEY": "provider-test-secret",
    "POLICYBOSS_AUTH_HEADER": "X-API-Key",
    "POLICYBOSS_AUTH_SCHEME": "",
    "POLICYBOSS_HTTP_METHOD": "POST",
    "POLICYBOSS_REQUEST_FIELD": "vehicle_no",
    "POLICYBOSS_TIMEOUT_SECONDS": "5",
}


class PolicyBossApiTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, BASE_ENV, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(api.app)

    def _authorized(self):
        return {"Authorization": f"Bearer {API_TOKEN}"}

    def _mock_client(self, handler):
        def factory(settings):
            return httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                timeout=settings.timeout_seconds,
                follow_redirects=False,
            )

        return patch.object(api, "_create_upstream_client", side_effect=factory)

    def test_main_module_exports_the_asgi_app(self):
        import main

        self.assertIs(main.app, api.app)

    def test_health_is_public_and_does_not_expose_provider_settings(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertNotIn("policyboss", response.text.lower())

    def test_lookup_requires_a_valid_client_bearer_token(self):
        payload = {"registration_number": "UP25AB1234", "consent_confirmed": True}
        self.assertEqual(self.client.post("/api/v1/rc/insurance", json=payload).status_code, 401)
        response = self.client.post(
            "/api/v1/rc/insurance",
            json=payload,
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "unauthorized")

    def test_lookup_forwards_normalized_rc_and_preserves_full_provider_json(self):
        provider_data = {
            "vehicle": {"registration": "UP25AB1234", "class": "Motor Car"},
            "insurance": {"company": "Example Insurer", "policy_number": "POL-123"},
            "additional_provider_field": {"untouched": True},
        }

        def handler(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), BASE_ENV["POLICYBOSS_API_URL"])
            self.assertEqual(request.headers["X-API-Key"], "provider-test-secret")
            self.assertEqual(json.loads(request.content), {"vehicle_no": "UP25AB1234"})
            return httpx.Response(200, json=provider_data)

        with self._mock_client(handler):
            response = self.client.post(
                "/api/v1/rc/insurance",
                json={"registration_number": " up 25-ab 1234 ", "consent_confirmed": True},
                headers=self._authorized(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "provider": "PolicyBoss",
                "registration_number": "UP25AB1234",
                "data": provider_data,
            },
        )

    def test_get_contract_uses_the_configured_rc_query_parameter(self):
        os.environ["POLICYBOSS_HTTP_METHOD"] = "GET"
        os.environ["POLICYBOSS_REQUEST_FIELD"] = "registrationNo"

        def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["registrationNo"], "DL1CAB1234")
            self.assertEqual(request.headers["X-API-Key"], "provider-test-secret")
            return httpx.Response(200, json={"insurance": {"status": "active"}})

        with self._mock_client(handler):
            response = self.client.post(
                "/api/v1/rc/insurance",
                json={"registration_number": "DL 1C AB 1234", "consent_confirmed": True},
                headers=self._authorized(),
            )
        self.assertEqual(response.status_code, 200)

    def test_missing_provider_endpoint_fails_closed(self):
        os.environ["POLICYBOSS_API_URL"] = ""
        response = self.client.post(
            "/api/v1/rc/insurance",
            json={"registration_number": "UP25AB1234", "consent_confirmed": True},
            headers=self._authorized(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "policyboss_not_configured")

    def test_missing_client_token_configuration_fails_closed(self):
        os.environ["API_ACCESS_TOKEN"] = ""
        response = self.client.post(
            "/api/v1/rc/insurance",
            json={"registration_number": "UP25AB1234", "consent_confirmed": True},
            headers=self._authorized(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "api_auth_not_configured")

    def test_explicit_authorization_confirmation_is_required(self):
        def handler(_request):
            self.fail("Provider should not be called without confirmation")

        with self._mock_client(handler):
            response = self.client.post(
                "/api/v1/rc/insurance",
                json={"registration_number": "UP25AB1234", "consent_confirmed": False},
                headers=self._authorized(),
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "authorization_confirmation_required")

    def test_invalid_registration_number_is_rejected(self):
        response = self.client.post(
            "/api/v1/rc/insurance",
            json={"registration_number": "UP-??-123", "consent_confirmed": True},
            headers=self._authorized(),
        )
        self.assertEqual(response.status_code, 422)

    def test_upstream_errors_are_sanitized(self):
        def handler(_request):
            return httpx.Response(500, text="private upstream diagnostic")

        with self._mock_client(handler):
            response = self.client.post(
                "/api/v1/rc/insurance",
                json={"registration_number": "UP25AB1234", "consent_confirmed": True},
                headers=self._authorized(),
            )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "policyboss_request_failed")
        self.assertNotIn("private upstream diagnostic", response.text)
        self.assertNotIn("provider-test-secret", response.text)

    def test_upstream_timeout_is_reported_as_gateway_timeout(self):
        def handler(request):
            raise httpx.ReadTimeout("private timeout info", request=request)

        with self._mock_client(handler):
            response = self.client.post(
                "/api/v1/rc/insurance",
                json={"registration_number": "UP25AB1234", "consent_confirmed": True},
                headers=self._authorized(),
            )
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json()["detail"]["code"], "policyboss_timeout")
        self.assertNotIn("private timeout info", response.text)


if __name__ == "__main__":
    unittest.main()
