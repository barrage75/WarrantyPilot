from datetime import date
from uuid import uuid4

import pytest

from app.contracts.enums import Channel, VerdictValue
from app.contracts.models import Equipment, Fact, Incident, Provenance
from app.core.warranty import evaluate_equipment
from app.rules import DEFAULT_RULES_DIR, DeterministicRulesEngine, load_rules

RULES = load_rules(DEFAULT_RULES_DIR)
ENGINE = DeterministicRulesEngine(date(2026, 12, 6), company_name=None)


@pytest.mark.parametrize(
    "maker,model,months,excluded,exclusion_result",
    [
        ("hp", "EliteBook 6 G1a A27CFEA#ABF", 12, "chute", "not_covered"),
        ("lenovo", "ThinkPad T14 Gen 5 21ML00FQFR", 36, "chute", "not_covered"),
        ("apple", "MacBook Pro M3", 12, "liquide", "not_covered"),
        ("microsoft", "Surface Laptop 13 Intel for Business", 12, "chute", "not_covered"),
        ("samsung", "Samsung Smart Signage LH43QMBTBGCXEN", 36, "chute", "not_covered"),
        ("logitech", "Logi MX Master 3S for Business", 24, "chute", "not_covered"),
        ("poly", "Poly Voyager Focus 2", 24, "liquide", "not_covered"),
        ("brother", "Brother HL-L5210DW", 24, "liquide", "not_covered"),
        ("epson", "Epson WorkForce Pro WF-C5890DWF", 12, "mauvaise utilisation", "not_covered"),
        ("meraki", "Cisco Meraki MR76", 12, "chute", "to_verify"),
        ("asus", "ASUS ExpertBook B1502CVA", 24, "chute", "not_covered"),
        ("acer", "Acer TravelMate P4", 24, "chute", "not_covered"),
        ("canon", "Canon PIXMA G650", 12, "chute", "not_covered"),
    ],
)
@pytest.mark.parametrize("case", ["covered", "expired", "excluded", "ambiguous", "leased"])
def test_manufacturer_reference_cases(maker, model, months, excluded, exclusion_result, case):
    equipment = Equipment(brand="", model=model, serial="ABC", category="hardware")
    document_id = uuid4()
    purchase = date(2021 if case == "expired" else 2026, 10, 20)

    def fact(name, value):
        return Fact(
            equipment_id=equipment.id,
            document_id=document_id,
            field=name,
            value=value,
            confidence=0.98,
            source="structured",
            provenance=Provenance(document_id=document_id, page=1, excerpt=f"{name}: {value}"),
        )

    facts = [
        fact("purchase_date", purchase.isoformat()),
        fact("serial_number", equipment.serial),
        fact("warranty_term_months", months),
    ]
    if maker == "meraki" and case != "ambiguous":
        facts.append(fact("ship_date", purchase.isoformat()))
    if case == "ambiguous":
        facts.append(fact("serial_number", "OTHER"))
    if case == "leased":
        facts.append(fact("lease_contract", True))
    incident = Incident(
        kind="failure",
        reporter_id=uuid4(),
        equipment_id=equipment.id,
        description=excluded if case == "excluded" else "Défaut matériel constaté",
        reported_via="chat",
    )
    result = ENGINE.evaluate(equipment, facts, incident, RULES, [])
    assert (
        result.value
        == {
            "covered": "covered",
            "expired": "not_covered",
            "excluded": exclusion_result,
            "ambiguous": "to_verify",
            "leased": "out_of_manufacturer",
        }[case]
    )
    assert result.channel == Channel.MANUAL
    if case == "covered":
        assert result.rule_id.startswith(maker + "-")
        assert result.target_url.startswith("https://")
    else:
        assert result.target_url is None
    if case == "expired":
        assert "1641" in result.explanation_fr
        assert "deux ans à compter de la découverte" in result.explanation_fr
        assert "garantie contractuelle du revendeur" in result.explanation_fr
        assert "consumer conformity warranty does not apply" in result.explanation_en
    if maker == "meraki" and case == "ambiguous":
        without_dispatch = [f for f in facts if f.value != "OTHER"]
        assert ENGINE.evaluate(equipment, without_dispatch, incident, RULES, []).value == (
            VerdictValue.TO_VERIFY
        )


@pytest.mark.parametrize(
    "model,brand", [("Portable EliteBook 840", "HP"), ("ThinkPad T14", "Lenovo")]
)
def test_recognizes_the_family_without_assigning_an_unverified_duration(model, brand):
    equipment = Equipment(brand="", model=model, serial="ABC", category="laptop")
    incident = Incident(
        kind="failure", reporter_id=uuid4(), description="Défaut matériel", reported_via="chat"
    )
    verdict = ENGINE.evaluate(equipment, [], incident, RULES, [])
    assert verdict.value == VerdictValue.TO_VERIFY
    assert f"{brand} identifié" in verdict.explanation_fr


@pytest.mark.parametrize(
    "label,serial,source,expected",
    [
        ("Portable Apple MacBook Pro M3 14 pouces", "ABC", "structured", VerdictValue.COVERED),
        ("Portable Lenovo ThinkPad M3", "ABC", "structured", VerdictValue.TO_VERIFY),
        ("Portable Apple MacBook Pro M3", "OTHER", "structured", VerdictValue.TO_VERIFY),
        ("Portable Apple MacBook Pro M3", "ABC", "inventory", VerdictValue.TO_VERIFY),
    ],
)
def test_matches_a_serial_linked_invoice_label_only(label, serial, source, expected):
    equipment = Equipment(brand="Apple", model="MacBook Pro M3", serial="ABC", category="laptop")
    document_id = uuid4()
    facts = [
        Fact(
            equipment_id=equipment.id,
            document_id=document_id,
            field=field,
            value=value,
            confidence=0.98,
            source=source if field == "purchase_date" else "structured",
            provenance=Provenance(document_id=document_id, page=1, excerpt=f"{field}: {value}"),
        )
        for field, value in [
            ("lines[0].model", label),
            ("lines[0].serial", serial),
            ("purchase_date", "2026-10-20"),
        ]
    ]
    incident = Incident(
        kind="failure", reporter_id=uuid4(), description="Défaut matériel", reported_via="chat"
    )
    assert evaluate_equipment(ENGINE, equipment, facts, incident, RULES, []).value == expected
