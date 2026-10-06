"""Manual execution ownership and application boundary."""

from src.coordinator.intent import Intent
from src.coordinator.orchestrator import Orchestrator
from src.coordinator.result import IntentResult
from src.coordinator.timing import TimingCollector


class OneFillService:
    def __init__(self, orchestrator: Orchestrator):
        self._orchestrator = orchestrator

    async def submit(
        self, intent: Intent, *, dry_run: bool = False, timing: TimingCollector | None = None
    ) -> IntentResult:
        intent.owner = "strategy.onefill"
        intent.task_id = "onefill"
        return await self._orchestrator.submit(intent, dry_run=dry_run, timing=timing)
