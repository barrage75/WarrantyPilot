from app.contracts.enums import ActionResultStatus, Channel, RealityBadge
from app.contracts.models import Action, ActionResult


class ManualAdapter:
    channel = Channel.MANUAL
    badge = RealityBadge.REPRODUCTION

    def __init__(self, *, production: bool = False) -> None:
        if production:
            self.badge = RealityBadge.REAL

    async def execute(self, action: Action) -> ActionResult:
        return ActionResult(
            action_id=action.id,
            status=ActionResultStatus.SUCCESS,
            proof=(
                '{"manual_takeover_required":true}'
                if self.badge == RealityBadge.REAL
                else "prise en main humaine requise"
            ),
            badge=self.badge,
        )
