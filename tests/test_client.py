from __future__ import annotations

import pytest
import respx
from httpx import Response

from netsuite_shim import (
    NetSuiteClient,
    NetSuiteConfig,
    TBAConfig,
)
from netsuite_shim.exceptions import (
    NotFoundError,
    ServerError,
    ValidationError,
)

BASE_URL = "https://123456.suitetalk.api.netsuite.com"


class TestNetSuiteConfig:
    def test_ignores_other_variables_in_env_file(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("SLACK_TOKEN=unrelated\nNETSUITE_TIMEOUT=12\n")
        monkeypatch.chdir(tmp_path)
        config = NetSuiteConfig(
            account_id="123456",
            tba=TBAConfig(
                consumer_key="ck", consumer_secret="cs", token_key="tk", token_secret="ts"
            ),
        )
        assert config.timeout == 12

    @pytest.mark.parametrize("kwargs", [{}, {"account_id": "1"}])
    def test_errors_do_not_print_other_variables_in_env_file(self, kwargs, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("SLACK_TOKEN=xyzzy\n")
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ValueError) as exc_info:
            NetSuiteConfig(**kwargs)
        assert "xyzzy" not in str(exc_info.value)
        assert "xyzzy" not in repr(exc_info.value)

    def test_requires_auth(self):
        with pytest.raises(ValueError, match="Exactly one"):
            NetSuiteConfig(account_id="123456")

    def test_rejects_both_auth(self):
        with pytest.raises(ValueError, match="Only one"):
            NetSuiteConfig(
                account_id="123456",
                tba=TBAConfig(
                    consumer_key="a",
                    consumer_secret="b",
                    token_key="c",
                    token_secret="d",
                ),
                oauth2={"client_id": "x", "certificate_id": "y", "private_key_path": "/tmp/k"},
            )

    def test_computed_base_url(self, tba_config: NetSuiteConfig):
        assert tba_config.computed_base_url == BASE_URL

    def test_computed_base_url_sandbox(self):
        config = NetSuiteConfig(
            account_id="123456_SB1",
            tba=TBAConfig(
                consumer_key="a",
                consumer_secret="b",
                token_key="c",
                token_secret="d",
            ),
        )
        assert config.computed_base_url == "https://123456-sb1.suitetalk.api.netsuite.com"

    def test_custom_base_url(self):
        config = NetSuiteConfig(
            account_id="123456",
            base_url="https://custom.example.com/",
            tba=TBAConfig(
                consumer_key="a",
                consumer_secret="b",
                token_key="c",
                token_secret="d",
            ),
        )
        assert config.computed_base_url == "https://custom.example.com"


class TestClientLifecycle:
    def test_context_manager(self, tba_config: NetSuiteConfig):
        with NetSuiteClient(tba_config) as client:
            assert client._sync_client is None  # lazy
        # after exit, if sync was used it would be closed

    def test_sub_apis_available(self, client: NetSuiteClient):
        assert hasattr(client, "rest")
        assert hasattr(client, "suiteql")
        assert hasattr(client, "metadata")


class TestRequestSync:
    def test_successful_get(self, client: NetSuiteClient):
        with respx.mock(base_url=BASE_URL) as mock:
            mock.get("/services/rest/record/v1/customer/42").mock(
                return_value=Response(200, json={"id": 42, "companyName": "Acme"})
            )
            result = client._request_sync("GET", "/services/rest/record/v1/customer/42")
            assert result["id"] == 42

    def test_204_returns_empty_dict(self, client: NetSuiteClient):
        with respx.mock(base_url=BASE_URL) as mock:
            mock.patch("/services/rest/record/v1/customer/42").mock(
                return_value=Response(204)
            )
            result = client._request_sync(
                "PATCH", "/services/rest/record/v1/customer/42", json={"name": "New"}
            )
            assert result == {}

    def test_400_raises_validation_error(self, client: NetSuiteClient):
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/services/rest/record/v1/customer").mock(
                return_value=Response(400, json={
                    "type": "error",
                    "title": "Invalid field",
                    "status": 400,
                    "o:errorCode": "INVALID_FLD",
                })
            )
            with pytest.raises(ValidationError) as exc_info:
                client._request_sync(
                    "POST", "/services/rest/record/v1/customer", json={"bad": "data"}
                )
            assert exc_info.value.error_code == "INVALID_FLD"

    def test_404_raises_not_found(self, client: NetSuiteClient):
        with respx.mock(base_url=BASE_URL) as mock:
            mock.get("/services/rest/record/v1/customer/999").mock(
                return_value=Response(404, json={
                    "type": "error",
                    "title": "Not found",
                    "status": 404,
                })
            )
            with pytest.raises(NotFoundError):
                client._request_sync("GET", "/services/rest/record/v1/customer/999")

    def test_500_retries_then_raises(self, tba_config: NetSuiteConfig):
        tba_config.max_retries = 1
        tba_config.retry_backoff_factor = 0.0  # no waiting in tests
        client = NetSuiteClient(tba_config)
        with respx.mock(base_url=BASE_URL) as mock:
            route = mock.get("/services/rest/record/v1/customer/1").mock(
                return_value=Response(500, json={
                    "type": "error",
                    "title": "Server error",
                    "status": 500,
                })
            )
            with pytest.raises(ServerError):
                client._request_sync("GET", "/services/rest/record/v1/customer/1")
            assert route.call_count == 2  # initial + 1 retry


class TestServerErrorRetry:
    """A 5xx may follow a write that was applied, so only reads are sent again."""

    @pytest.fixture
    def retry_client(self, tba_config: NetSuiteConfig) -> NetSuiteClient:
        tba_config.retry_backoff_factor = 0.0  # no waiting in tests
        return NetSuiteClient(tba_config)

    @pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
    async def test_write_is_not_resent(self, retry_client: NetSuiteClient, method: str):
        path = "/services/rest/record/v1/invoice"
        with respx.mock(base_url=BASE_URL) as mock:
            route = mock.route(method=method, path=path).mock(
                return_value=Response(504, text="<html>Gateway Timeout</html>")
            )
            with pytest.raises(ServerError) as exc_info:
                retry_client._request_sync(method, path)
            assert exc_info.value.status == 504
            assert route.call_count == 1
            with pytest.raises(ServerError):
                await retry_client._request_async(method, path)
            assert route.call_count == 2

    async def test_write_is_resent_after_429(self, retry_client: NetSuiteClient):
        with respx.mock(base_url=BASE_URL) as mock:
            route = mock.post("/services/rest/record/v1/invoice").mock(
                side_effect=[Response(429), Response(204)] * 2
            )
            retry_client.rest.create("invoice", {})
            await retry_client.rest.acreate("invoice", {})
            assert route.call_count == 4

    async def test_reads_are_resent(self, retry_client: NetSuiteClient):
        ok = Response(200, json={"items": []})
        with respx.mock(base_url=BASE_URL) as mock:
            get = mock.get("/services/rest/record/v1/invoice/1").mock(
                side_effect=[Response(504), ok] * 2
            )
            query = mock.post("/services/rest/query/v1/suiteql").mock(
                side_effect=[Response(504), ok] * 2
            )
            retry_client.rest.get("invoice", 1)
            await retry_client.rest.aget("invoice", 1)
            retry_client.suiteql.query("SELECT id FROM customer")
            await retry_client.suiteql.aquery("SELECT id FROM customer")
            assert get.call_count == 4
            assert query.call_count == 4
