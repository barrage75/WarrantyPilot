from pathlib import Path

import yaml

from app.contracts.models import Rule
from app.rules.catalogue import DEFAULT_RULES_DIR as DEFAULT_RULES_DIR
from app.rules.catalogue import load_catalogue


def load_rules(directory: Path | str) -> list[Rule]:
    rules: list[Rule] = []
    seen: set[str] = set()
    for path in sorted(Path(directory).glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for item in data["rules"]:
            rule = Rule.model_validate({key: value for key, value in item.items() if key != "<<"})
            rules.append(rule)
    rules.extend(rule for item in load_catalogue(directory) for rule in item.warranty_rules())
    for rule in rules:
        if rule.id in seen:
            raise ValueError(f"Identifiant de règle dupliqué : {rule.id}")
        seen.add(rule.id)
    return rules
