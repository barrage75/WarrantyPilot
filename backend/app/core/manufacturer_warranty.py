from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from math import ceil, isfinite
from threading import Lock
from time import monotonic
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, SecretStr
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.settings import AppSettings
from app.core.tables import manufacturer_warranty_checks, manufacturer_warranty_limits

DELL_TOKEN_URL = "https://apigtwb2c.us.dell.com/auth/oauth/v2/token"
DELL_WARRANTY_URL = "https://apigtwb2c.us.dell.com/PROD/sbil/eapi/v5/asset-entitlements"
LENOVO_WARRANTY_URL = "https://supportapi.lenovo.com/v2.5/Warranty"
EQUIPMENT_COOLDOWN = 60
PROVIDER_COOLDOWN = 6


class Provider(StrEnum):
    DELL = "dell"
    LENOVO = "lenovo"
    HP = "hp"
    APPLE = "apple"


class Availability(StrEnum):
    AVAILABLE = "available"
    NOT_CONFIGURED = "not_configured"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"
    SERIAL_MISSING = "serial_missing"


class ObservationStatus(StrEnum):
    COVERED = "covered"
    EXPIRED = "expired"
    NOT_COVERED = "not_covered"
    UNKNOWN = "unknown"
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"


class Comparison(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    LOCAL_MISSING = "local_missing"
    MANUFACTURER_MISSING = "manufacturer_missing"


class Capability(BaseModel):
    status: Availability
    provider: Provider | None = None
    source: str | None = None
    manual_url: str | None = None
    missing_variables: tuple[str, ...] = ()
    reason: str | None = None
    prerequisites: str | None = None


class Observation(BaseModel):
    status: ObservationStatus
    warranty_end: date | None = None
    checked_at: datetime


class WarrantyView(BaseModel):
    capability: Capability
    last_result: Observation | None
    comparison: Comparison
    local_warranty_end: date | None
    days_delta: int | None


def warranty_view(
    capability: Capability, result: Observation | None, local_end: date | None
) -> WarrantyView:
    manufacturer_end = result.warranty_end if result else None
    delta = None
    if manufacturer_end is None:
        comparison = Comparison.MANUFACTURER_MISSING
    elif local_end is None:
        comparison = Comparison.LOCAL_MISSING
    else:
        delta = (manufacturer_end - local_end).days
        comparison = Comparison.MISMATCH if delta else Comparison.MATCH
    return WarrantyView(
        capability=capability,
        last_result=result,
        comparison=comparison,
        local_warranty_end=local_end,
        days_delta=delta,
    )


class ProviderError(Exception):
    def __init__(self, code: str, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Warranty checks are rate limited")
        self.retry_after = retry_after


def _retry_after(value: str) -> int:
    try:
        return max(1, int(value))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return max(1, ceil((parsed - datetime.now(UTC)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return EQUIPMENT_COOLDOWN


def _request(client: httpx.Client, method: str, url: str, **kwargs: Any) -> object:
    try:
        response = client.request(method, url, **kwargs)
    except httpx.RequestError:
        raise ProviderError("provider_unreachable") from None
    if response.status_code == 429:
        raise ProviderError(
            "provider_rate_limited", _retry_after(response.headers.get("Retry-After", ""))
        )
    if response.status_code in {401, 403}:
        raise ProviderError("provider_unauthorized")
    if not response.is_success:
        raise ProviderError("provider_error")
    try:
        return response.json()
    except ValueError:
        raise ProviderError("provider_response_invalid") from None


def _date(value: object) -> date:
    if isinstance(value, str):
        try:
            if len(value) == 10:
                return date.fromisoformat(value)
            return datetime.fromisoformat(value).date()
        except ValueError:
            pass
    raise ProviderError("provider_response_invalid")


def _periods(value: object, start_key: str, end_key: str) -> list[tuple[date, date]]:
    if not isinstance(value, list):
        raise ProviderError("provider_response_invalid")
    periods = []
    for item in value:
        if not isinstance(item, dict):
            raise ProviderError("provider_response_invalid")
        start, end = _date(item.get(start_key)), _date(item.get(end_key))
        if end < start:
            raise ProviderError("provider_response_invalid")
        periods.append((start, end))
    return periods


def _coverage(
    periods: list[tuple[date, date]], today: date, in_warranty: bool | None = None
) -> tuple[ObservationStatus, date | None]:
    active = max((end for start, end in periods if start <= today <= end), default=None)
    expired = max((end for _, end in periods if end < today), default=None)
    if in_warranty is True:
        return ObservationStatus.COVERED, active
    if in_warranty is False:
        if active is not None:
            return ObservationStatus.NOT_COVERED, None
        return (
            (ObservationStatus.EXPIRED, expired)
            if expired
            else (ObservationStatus.NOT_COVERED, None)
        )
    if active is not None:
        return ObservationStatus.COVERED, active
    if expired is not None:
        return ObservationStatus.EXPIRED, expired
    return (ObservationStatus.NOT_COVERED if periods else ObservationStatus.UNKNOWN), None


class Adapter(Protocol):
    def lookup(self, serial: str, today: date) -> tuple[ObservationStatus, date | None]: ...


class DellAdapter:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        client: httpx.Client,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._client = client
        self._clock = clock
        self._lock = Lock()
        self._token = ""
        self._expires = 0.0

    def _bearer(self) -> str:
        with self._lock:
            now = self._clock()
            if self._token and now < self._expires:
                return self._token
            payload = _request(
                self._client,
                "POST",
                DELL_TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
            if not isinstance(payload, dict):
                raise ProviderError("provider_response_invalid")
            token, lifetime = payload.get("access_token"), payload.get("expires_in")
            if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float, str)):
                raise ProviderError("provider_response_invalid")
            try:
                ttl = float(lifetime)
            except (TypeError, ValueError, OverflowError):
                raise ProviderError("provider_response_invalid") from None
            if (
                not isinstance(token, str)
                or not token
                or not token.isascii()
                or any(not char.isprintable() or char.isspace() for char in token)
                or not isfinite(ttl)
                or ttl <= 0
            ):
                raise ProviderError("provider_response_invalid")
            self._token = token
            self._expires = now + ttl
            return token

    def lookup(self, serial: str, today: date) -> tuple[ObservationStatus, date | None]:
        token = self._bearer()
        try:
            payload = _request(
                self._client,
                "GET",
                DELL_WARRANTY_URL,
                params={"servicetags": serial},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        except ProviderError as error:
            if error.code == "provider_unauthorized":
                with self._lock:
                    if self._token == token:
                        self._token = ""
            raise
        if payload == []:
            return ObservationStatus.NOT_FOUND, None
        if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
            raise ProviderError("provider_response_invalid")
        asset = payload[0]
        if str(asset.get("serviceTag", "")).casefold() != serial.casefold():
            raise ProviderError("provider_response_invalid")
        if asset.get("invalid") is True:
            return ObservationStatus.NOT_FOUND, None
        if asset.get("duplicated") is True:
            return ObservationStatus.AMBIGUOUS, None
        return _coverage(_periods(asset.get("entitlements"), "startDate", "endDate"), today)


class LenovoAdapter:
    def __init__(self, client_id: str, client: httpx.Client) -> None:
        self._client_id = client_id
        self._client = client

    def lookup(self, serial: str, today: date) -> tuple[ObservationStatus, date | None]:
        payload = _request(
            self._client,
            "GET",
            LENOVO_WARRANTY_URL,
            params={"Serial": serial},
            headers={"ClientID": self._client_id, "Accept": "application/json"},
        )
        if not isinstance(payload, dict):
            raise ProviderError("provider_response_invalid")
        code = payload.get("ErrorCode", payload.get("Code", payload.get("errorCode")))
        if str(code) == "100":
            return ObservationStatus.NOT_FOUND, None
        if str(code) == "101":
            return ObservationStatus.AMBIGUOUS, None
        returned_serial = str(payload.get("Serial", "")).casefold()
        if returned_serial not in {serial.casefold(), serial.partition(".")[0].casefold()}:
            raise ProviderError("provider_response_invalid")
        in_warranty = payload.get("InWarranty")
        if not isinstance(in_warranty, bool):
            raise ProviderError("provider_response_invalid")
        periods = _periods(payload.get("Warranty") or [], "Start", "End")
        periods.extend(_periods(payload.get("Contract") or [], "Start", "End"))
        return _coverage(periods, today, in_warranty)


@dataclass(frozen=True)
class Registration:
    provider: Provider
    source: str
    manual_url: str
    credentials: tuple[tuple[str, SecretStr | None], ...] = ()
    adapter: Adapter | None = None
    reason: str | None = None
    prerequisites: str | None = None

    def capability(self, serial: str) -> Capability:
        missing = tuple(key for key, value in self.credentials if not _secret(value))
        status = Availability.AVAILABLE
        reason = self.reason
        if reason:
            status = Availability.UNAVAILABLE
        elif missing:
            status = Availability.NOT_CONFIGURED
        elif not serial or "," in serial or any(ord(char) < 32 for char in serial):
            status = Availability.SERIAL_MISSING
        return Capability(
            status=status,
            provider=self.provider,
            source=self.source,
            manual_url=self.manual_url,
            missing_variables=missing,
            reason=reason,
            prerequisites=self.prerequisites,
        )


def _secret(value: SecretStr | None) -> str:
    return value.get_secret_value().strip() if value else ""


class ManufacturerWarranty:
    def __init__(self, settings: AppSettings, client: httpx.Client) -> None:
        dell_id = _secret(settings.dell_warranty_client_id)
        dell_secret = _secret(settings.dell_warranty_client_secret)
        lenovo_id = _secret(settings.lenovo_warranty_client_id)
        self.registrations = {
            Provider.DELL: Registration(
                Provider.DELL,
                "Dell TechDirect API v5",
                "https://www.dell.com/support/kbdoc/en-us/000132024/how-to-find-warranty-status-and-information-for-your-dell-product",
                (
                    ("WP_DELL_WARRANTY_CLIENT_ID", settings.dell_warranty_client_id),
                    ("WP_DELL_WARRANTY_CLIENT_SECRET", settings.dell_warranty_client_secret),
                ),
                DellAdapter(dell_id, dell_secret, client) if dell_id and dell_secret else None,
            ),
            Provider.LENOVO: Registration(
                Provider.LENOVO,
                "Lenovo eSupport WebAPI v2.5",
                "https://pcsupport.lenovo.com/us/en/warranty-lookup",
                (("WP_LENOVO_WARRANTY_CLIENT_ID", settings.lenovo_warranty_client_id),),
                LenovoAdapter(lenovo_id, client) if lenovo_id else None,
            ),
            Provider.HP: Registration(
                Provider.HP,
                "HP Product Warranty Check",
                "https://support.hp.com/us-en/check-warranty",
                reason="HP restricts API access, and the API contract is not public.",
                prerequisites=(
                    "Obtain HP Enterprise or Partner approval for this use "
                    "and the official API contract."
                ),
            ),
            Provider.APPLE: Registration(
                Provider.APPLE,
                "Apple Check Coverage",
                "https://checkcoverage.apple.com/",
                reason=(
                    "Apple forbids automated use of Check Coverage. "
                    "GSX is restricted to authorized accounts."
                ),
                prerequisites=(
                    "Obtain Apple authorization, a GSX account and certificate, "
                    "and the official API contract."
                ),
            ),
        }

    def registration(self, brand: str) -> Registration | None:
        name = brand.strip().casefold()
        aliases = {
            "dell technologies": "dell",
            "hewlett-packard": "hp",
            "hewlett packard": "hp",
            "apple inc.": "apple",
        }
        try:
            return self.registrations[Provider(aliases.get(name, name))]
        except ValueError:
            return None


def _ensure_row(session: Session, table: Any, key: Any, value: str, **values: object) -> None:
    if session.scalar(select(key).where(key == value)) is not None:
        return
    try:
        with session.begin_nested():
            session.execute(insert(table).values({key.key: value, **values}))
    except IntegrityError:
        if session.scalar(select(key).where(key == value)) is None:
            raise


def reserve_lookup(session: Session, equipment_id: str, provider: Provider, now: float) -> None:
    limits = manufacturer_warranty_limits
    checks = manufacturer_warranty_checks
    _ensure_row(session, limits, limits.c.provider, provider.value, next_allowed_at=0.0)
    ready = session.scalar(
        update(limits)
        .where(limits.c.provider == provider.value, limits.c.next_allowed_at <= now)
        .values(next_allowed_at=now + PROVIDER_COOLDOWN)
        .returning(limits.c.provider)
    )
    if ready is None:
        deadline: float = session.execute(
            select(limits.c.next_allowed_at).where(limits.c.provider == provider.value)
        ).scalar_one()
        last = session.scalar(
            select(checks.c.last_attempt_at).where(checks.c.equipment_id == equipment_id)
        )
        if last is not None:
            deadline = max(deadline, last + EQUIPMENT_COOLDOWN)
        raise RateLimited(max(1, ceil(deadline - now)))
    _ensure_row(
        session, checks, checks.c.equipment_id, equipment_id, last_attempt_at=-EQUIPMENT_COOLDOWN
    )
    allowed = session.scalar(
        update(checks)
        .where(
            checks.c.equipment_id == equipment_id,
            checks.c.last_attempt_at <= now - EQUIPMENT_COOLDOWN,
        )
        .values(last_attempt_at=now)
        .returning(checks.c.equipment_id)
    )
    if allowed is None:
        last = session.execute(
            select(checks.c.last_attempt_at).where(checks.c.equipment_id == equipment_id)
        ).scalar_one()
        raise RateLimited(max(1, ceil(last + EQUIPMENT_COOLDOWN - now)))


def extend_provider_limit(session: Session, provider: Provider, deadline: float) -> None:
    limits = manufacturer_warranty_limits
    session.execute(
        update(limits)
        .where(limits.c.provider == provider.value, limits.c.next_allowed_at < deadline)
        .values(next_allowed_at=deadline)
    )


def store_observation(
    session: Session,
    equipment_id: str,
    provider: Provider,
    serial: str,
    attempt_at: float,
    result: Observation,
) -> None:
    checks = manufacturer_warranty_checks
    session.execute(
        update(checks)
        .where(checks.c.equipment_id == equipment_id, checks.c.last_attempt_at == attempt_at)
        .values(provider=provider.value, serial=serial, result=result.model_dump(mode="json"))
    )


def load_observation(
    session: Session, equipment_id: str, provider: Provider, serial: str
) -> Observation | None:
    checks = manufacturer_warranty_checks
    data = session.scalar(
        select(checks.c.result).where(
            checks.c.equipment_id == equipment_id,
            checks.c.provider == provider.value,
            checks.c.serial == serial,
        )
    )
    return Observation.model_validate(data) if data is not None else None
