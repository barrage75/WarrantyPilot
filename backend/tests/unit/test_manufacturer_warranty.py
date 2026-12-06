from datetime import UTC, date, datetime
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from app.core.manufacturer_warranty import (
    DELL_TOKEN_URL,
    DELL_WARRANTY_URL,
    LENOVO_WARRANTY_URL,
    Availability,
    Capability,
    DellAdapter,
    LenovoAdapter,
    ManufacturerWarranty,
    Observation,
    ObservationStatus,
    ProviderError,
    warranty_view,
)

TODAY = date(2026, 6, 1)


def test_dell_oauth_cache_and_v5_entitlement_dates():
    now = 10.0
    requests = []
    assets = [
        ("ACT1234", "2027-08-19T04:59:59.999Z"),
        ("EXP1234", "2025-08-19T04:59:59.999Z"),
        ("BAD1234", None),
    ]

    def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "POST":
            assert str(request.url) == DELL_TOKEN_URL
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["client_credentials"],
                "client_id": ["test-id"],
                "client_secret": ["test-secret"],
            }
            return httpx.Response(200, json={"access_token": "token", "expires_in": 60})
        assert str(request.url).partition("?")[0] == DELL_WARRANTY_URL
        assert request.headers["Authorization"] == "Bearer token"
        serial, end = assets.pop(0)
        assert request.url.params.multi_items() == [("servicetags", serial)]
        return httpx.Response(
            200,
            json=[
                {
                    "serviceTag": serial,
                    "invalid": end is None,
                    "duplicated": False,
                    "entitlements": [
                        {
                            "startDate": "2024-08-18T05:00:00Z",
                            "endDate": end,
                            "entitlementType": "INITIAL",
                            "serviceLevelCode": "ND",
                        }
                    ]
                    if end
                    else None,
                }
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        adapter = DellAdapter("test-id", "test-secret", client, lambda: now)
        assert adapter.lookup("ACT1234", TODAY) == ("covered", date(2027, 8, 19))
        assert adapter.lookup("EXP1234", TODAY) == ("expired", date(2025, 8, 19))
        now = 70
        assert adapter.lookup("BAD1234", TODAY) == ("not_found", None)
    assert requests == ["POST", "GET", "GET", "POST", "GET"]


@pytest.mark.parametrize(
    ("http_status", "error_code", "retry_after"),
    [(401, "provider_unauthorized", None), (429, "provider_rate_limited", 43)],
)
def test_dell_does_not_retry_and_discards_token_on_unauthorized(
    http_status, error_code, retry_after
):
    requests = []

    def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "x", "expires_in": 60})
        return httpx.Response(http_status, headers={"Retry-After": "43"})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        adapter = DellAdapter("test-id", "test-secret", client)
        for _ in range(2):
            with pytest.raises(ProviderError) as error:
                adapter.lookup("ABC1234", TODAY)
            assert (error.value.code, error.value.retry_after) == (error_code, retry_after)
    assert requests == (["POST", "GET"] * 2 if http_status == 401 else ["POST", "GET", "GET"])


@pytest.mark.parametrize(
    ("payload", "outcome"),
    [
        (
            {
                "Serial": "PF1234",
                "InWarranty": True,
                "Purchased": "2025-01-01",
                "Warranty": [{"ID": "W", "Start": "2025-01-01", "End": "2027-01-01"}],
                "Contract": [
                    {
                        "Contract": "C",
                        "Status": "Active",
                        "Start": "2026-03-01",
                        "End": "2028-01-02",
                    }
                ],
            },
            ("covered", date(2028, 1, 2)),
        ),
        ({"ErrorCode": 100, "Message": "Warranty data is not found"}, ("not_found", None)),
        ({"ErrorCode": "101", "Message": "Please specify SN.MT"}, ("ambiguous", None)),
    ],
)
def test_lenovo_documented_fields_and_errors(payload, outcome):
    calls = []

    def transport(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert str(request.url).partition("?")[0] == LENOVO_WARRANTY_URL
        assert request.url.params.multi_items() == [("Serial", "PF1234.21DL")]
        assert request.headers["ClientID"] == "lenovo-token"
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert LenovoAdapter("lenovo-token", client).lookup("PF1234.21DL", TODAY) == outcome
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "provider_unauthorized"),
        (403, "provider_unauthorized"),
        (429, "provider_rate_limited"),
        (503, "provider_error"),
        (200, "provider_response_invalid"),
        (None, "provider_unreachable"),
    ],
)
def test_lenovo_provider_failure_is_not_a_success(status, error):
    def transport(request: httpx.Request) -> httpx.Response:
        if status is None:
            raise httpx.ConnectError("Failed to connect", request=request)
        return httpx.Response(status, content=b"<html>Not a warranty response</html>")

    with (
        httpx.Client(transport=httpx.MockTransport(transport)) as client,
        pytest.raises(ProviderError, match=error),
    ):
        LenovoAdapter("lenovo-token", client).lookup("PF1234", TODAY)


def test_registry_distinguishes_supported_configured_unavailable_and_unknown(app_settings):
    settings = app_settings.model_copy(
        update={
            "dell_warranty_client_id": SecretStr("only-id"),
            "lenovo_warranty_client_id": SecretStr("   "),
        }
    )
    with httpx.Client() as client:
        registry = ManufacturerWarranty(settings, client)
        assert registry.registration("Dell Technologies").capability(
            "ABC1234"
        ).missing_variables == ("WP_DELL_WARRANTY_CLIENT_SECRET",)
        assert registry.registration("Lenovo").capability("PF1234").status == "not_configured"
        for brand, url in [
            ("HP", "https://support.hp.com/us-en/check-warranty"),
            ("Apple", "https://checkcoverage.apple.com/"),
        ]:
            registration = registry.registration(brand)
            assert registration.adapter is None
            capability = registration.capability("serial")
            assert capability.status == "unavailable"
            assert capability.reason and capability.prerequisites
            assert capability.manual_url == url
        assert registry.registration("unknown") is None


@pytest.mark.parametrize(
    ("manufacturer", "local", "comparison", "delta"),
    [
        (TODAY, TODAY, "match", 0),
        (date(2026, 6, 4), TODAY, "mismatch", 3),
        (TODAY, None, "local_missing", None),
        (None, TODAY, "manufacturer_missing", None),
    ],
)
def test_comparison_never_invents_an_end_date(manufacturer, local, comparison, delta):
    capability = Capability(status=Availability.AVAILABLE)
    result = Observation(
        status=ObservationStatus.COVERED, warranty_end=manufacturer, checked_at=datetime.now(UTC)
    )
    view = warranty_view(capability, result, local)
    assert (view.comparison, view.local_warranty_end, view.days_delta) == (comparison, local, delta)
