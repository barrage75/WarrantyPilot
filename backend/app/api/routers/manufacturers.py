from fastapi import APIRouter

from app.rules.catalogue import Manufacturer, load_catalogue

router = APIRouter(prefix="/manufacturers", tags=["manufacturers"])


@router.get("")
def catalogue() -> list[Manufacturer]:
    return load_catalogue()
