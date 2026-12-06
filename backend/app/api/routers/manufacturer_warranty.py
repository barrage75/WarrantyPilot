from datetime import UTC, datetime
from typing import NoReturn, cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies import get_app_settings
from app.core.db import begin_read_transaction
from app.core.manufacturer_warranty import (
    Availability,
    Capability,
    ManufacturerWarranty,
    Observation,
    ProviderError,
    RateLimited,
    WarrantyView,
    extend_provider_limit,
    load_observation,
    reserve_lookup,
    store_observation,
    warranty_view,
)
from app.core.tables import equipment
from app.core.warranty import inventory_verdict, rules_engine, stored_inventory

router = APIRouter(prefix="/equipment", tags=["equipment"])


def _services(request: Request) -> tuple[sessionmaker[Session], ManufacturerWarranty]:
    if not get_app_settings(request).is_production:
        raise HTTPException(
            status_code=404, detail="Manufacturer checks are unavailable in demo mode"
        )
    return (
        cast("sessionmaker[Session]", request.app.state.session_factory),
        cast(ManufacturerWarranty, request.app.state.manufacturer_warranty),
    )


def _rate_limited(code: str, seconds: int) -> NoReturn:
    raise HTTPException(
        status_code=429,
        detail={
            "code": code,
            "message": f"Warranty checks are rate limited. Try again in {seconds} seconds.",
            "retry_after": seconds,
        },
        headers={"Retry-After": str(seconds)},
    )


@router.get("/{equipment_id}/manufacturer-warranty")
def get_manufacturer_warranty(request: Request, equipment_id: UUID) -> WarrantyView:
    sessions, service = _services(request)
    with sessions() as session:
        begin_read_transaction(session)
        items, facts, rights = stored_inventory(session, equipment_id)
        if not items:
            raise HTTPException(status_code=404, detail="Equipment not found")
        item = items[0]
        serial = item.serial.strip()
        registration = service.registration(item.brand)
        capability = (
            registration.capability(serial)
            if registration
            else Capability(status=Availability.UNSUPPORTED)
        )
        last = (
            load_observation(session, str(equipment_id), registration.provider, serial)
            if registration
            else None
        )
        _, dates = inventory_verdict(
            rules_engine(request.app, session),
            item,
            facts.get(item.id, []),
            request.app.state.services.get("rules", []),
            rights,
        )
    return warranty_view(capability, last, dates.get("warranty_end"))


@router.post(
    "/{equipment_id}/manufacturer-warranty",
    responses={
        409: {"description": "Manufacturer verification unavailable for this equipment"},
        429: {"description": "Rate limit; see the Retry-After header"},
        502: {"description": "Manufacturer request failed"},
    },
)
def check_manufacturer_warranty(request: Request, equipment_id: UUID) -> WarrantyView:
    sessions, service = _services(request)
    key = str(equipment_id)
    try:
        with sessions.begin() as session:
            item = session.execute(
                select(equipment.c.brand, equipment.c.serial).where(equipment.c.id == key)
            ).one_or_none()
            if item is None:
                raise HTTPException(status_code=404, detail="Equipment not found")
            serial = item.serial.strip()
            registration = service.registration(item.brand)
            if registration is None:
                raise HTTPException(status_code=409, detail={"code": Availability.UNSUPPORTED})
            capability = registration.capability(serial)
            if capability.status != Availability.AVAILABLE or registration.adapter is None:
                raise HTTPException(status_code=409, detail={"code": capability.status})
            attempt_at = datetime.now(UTC).timestamp()
            reserve_lookup(session, key, registration.provider, attempt_at)
    except RateLimited as error:
        _rate_limited("rate_limited", error.retry_after)
    try:
        status, end = registration.adapter.lookup(serial, get_app_settings(request).today)
    except ProviderError as error:
        if error.retry_after is not None:
            with sessions.begin() as session:
                extend_provider_limit(
                    session,
                    registration.provider,
                    datetime.now(UTC).timestamp() + error.retry_after,
                )
            _rate_limited(error.code, error.retry_after)
        raise HTTPException(
            status_code=502,
            detail={"code": error.code, "message": "Manufacturer verification failed."},
        ) from None
    with sessions.begin() as session:
        store_observation(
            session,
            key,
            registration.provider,
            serial,
            attempt_at,
            Observation(status=status, warranty_end=end, checked_at=datetime.now(UTC)),
        )
    return get_manufacturer_warranty(request, equipment_id)
