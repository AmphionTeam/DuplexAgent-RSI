"""Delivery timing that never talks over active user speech."""

from __future__ import annotations

from duplexagent.core.task import TaskRecord
from duplexagent.harness.base import DeliveryPlan, HarnessContext
from duplexagent.harness.deliver import Deliver as DefaultDeliver


class Deliver(DefaultDeliver):
    def plan(self, ctx: HarnessContext, rec: TaskRecord, *, waited_ms: int) -> DeliveryPlan:
        plan = super().plan(ctx, rec, waited_ms=waited_ms)
        if self.wait_user and ctx.memory.user_speaking and plan.action == "deliver":
            return DeliveryPlan(
                action="wait",
                reason="user_speaking_after_max_wait",
                recheck_ms=ctx.capabilities.tick_ms,
            )
        return plan
