import re
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, HttpUrl

from app.contracts.enums import Channel, RightType, RuleStartEvent
from app.contracts.models import ContractModel, Rule, RuleAppliesTo
from app.rules.classifier import normalize

DEFAULT_RULES_DIR = Path(__file__).parent / "rules"


class Source(ContractModel):
    source_url: HttpUrl


class Contact(Source):
    value: str


class Terms(Source):
    fields: list[str]


class Product(Source):
    name: str
    months: int | None = Field(ge=1)
    qualifier: (
        Literal["model_dependent", "lifetime", "on_label", "minimum", "confirm_france"] | None
    ) = None
    match: list[str]


class CatalogueRule(Rule):
    manufacturer_id: str
    brand_aliases: list[str]
    families: list[str]
    claim_url: str | None


class Manufacturer(ContractModel):
    id: str
    brand: str
    version: str
    consulted_on: date
    aliases: list[str]
    families: list[str]
    products: list[Product]
    start_event: Literal["purchase_date", "ship_date"] = "purchase_date"
    proof: Terms | None
    exclusions: Terms | None
    extensions: list[Contact]
    portal: Contact | None
    form: Contact | None
    email: Contact | None
    phone: Contact | None

    def warranty_rules(self) -> Iterable[CatalogueRule]:
        for product in self.products:
            if product.months is None and product.qualifier not in {"on_label", "model_dependent"}:
                continue
            for model in product.match:
                yield CatalogueRule(
                    id=f"{self.id}-{label(model).replace(' ', '-')}",
                    version=self.version,
                    source_url=str(product.source_url),
                    consulted_on=self.consulted_on,
                    applies_to=RuleAppliesTo(brand=self.brand, model_glob=model),
                    right_type=RightType.MANUFACTURER_WARRANTY,
                    duration_months=product.months or 0,
                    start_event=RuleStartEvent(self.start_event),
                    proof_required=self.proof.fields if self.proof else [],
                    exclusions=self.exclusions.fields if self.exclusions else [],
                    channel=Channel.MANUAL,
                    requires_certificate=False,
                    manufacturer_id=self.id,
                    brand_aliases=[self.brand, *self.aliases],
                    families=self.families,
                    claim_url=self.portal.value if self.portal else None,
                )


def load_catalogue(directory: str | Path = DEFAULT_RULES_DIR) -> list[Manufacturer]:
    entries = []
    for path in sorted(Path(directory).glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if "catalogue" in data:
            entries.append(Manufacturer.model_validate(data["catalogue"]))
    return sorted(entries, key=lambda item: item.brand.casefold())


def label(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", normalize(value)))


def contains(value: str, term: str) -> bool:
    tokens = label(term)
    return bool(tokens) and f" {tokens} " in f" {label(value)} "


def unbranded(value: str, aliases: list[str]) -> str:
    cleaned = label(value)
    for brand in sorted(map(label, aliases), key=len, reverse=True):
        if cleaned.startswith(brand + " "):
            return cleaned[len(brand) + 1 :]
    return cleaned


UNKNOWN_BRANDS = {"", "inconnu", "unknown", "non renseigne"}


def match_catalogue(
    rules: list[Rule], brand: str, model: str, invoice_models: list[str]
) -> tuple[list[CatalogueRule], bool, str | None]:
    catalogue = [rule for rule in rules if isinstance(rule, CatalogueRule)]
    brands = {rule.manufacturer_id: rule for rule in catalogue}
    declared = {
        key for key, rule in brands.items() if label(brand) in map(label, rule.brand_aliases)
    }
    inferred = {
        key
        for key, rule in brands.items()
        if any(
            contains(value, token)
            for value in [model, *invoice_models]
            for token in rule.families
            + [r.applies_to.model_glob.rstrip("*") for r in catalogue if r.manufacturer_id == key]
        )
    }
    if not declared and label(brand) not in UNKNOWN_BRANDS:
        return [], bool(inferred), None
    candidates = declared or inferred
    if len(candidates) > 1 or inferred - candidates:
        return [], True, None
    if not candidates:
        return [], False, None
    selected = next(iter(candidates))
    matches = [
        rule
        for rule in catalogue
        if rule.manufacturer_id == selected
        and any(
            contains(value, rule.applies_to.model_glob.rstrip("*"))
            for value in [model, *invoice_models]
        )
    ]
    return matches, len(matches) > 1, brands[selected].applies_to.brand
