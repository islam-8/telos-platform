"""AI service: hosts the decision engine."""

from __future__ import annotations

from telos.ai.engine import AiEngine
from telos.services.base import Ctx, Service


class AiService(Service):
    name = "ai"

    def __init__(self, ctx: Ctx) -> None:
        super().__init__(ctx)
        self.engine = AiEngine(ctx.cfg, ctx.bus, ctx.state)

    def tick(self, now: float) -> None:
        self.engine.tick(now)
