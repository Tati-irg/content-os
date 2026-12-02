#!/usr/bin/env python3
"""Per-channel, receipt-verified publication worker for Core v2."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

try:
    from core_v2 import CoreV2
except ModuleNotFoundError:
    from .core_v2 import CoreV2


@dataclass(frozen=True)
class Receipt:
    external_id: str
    public_url: str | None = None
    verified: bool = True


Adapter = Callable[[dict, str], Receipt]


class PublisherV2:
    def __init__(self, core: CoreV2, adapters: dict[str, Adapter]):
        self.core, self.adapters = core, adapters

    def run_due(self, at: str | None = None, limit: int = 20) -> list[dict]:
        """Attempt only due non-successful channels and preserve exact receipts."""
        self.core.recover_expired_channels(at)
        results = []
        for due in self.core.due_channels(at, limit):
            publication_id, channel = due["publication_id"], due["channel"]
            adapter = self.adapters.get(channel)
            if not adapter:
                results.append(self.core.finish_unconfigured_channel(publication_id, channel))
                continue
            claim = self.core.claim_channel(publication_id, channel)
            if claim is None:
                continue
            try:
                receipt = adapter(claim.payload, claim.item_id)
                if not receipt.external_id or not receipt.verified:
                    raise ValueError("publisher returned an unverified receipt")
                state = self.core.finish_channel(
                    publication_id, channel, True, receipt.external_id, receipt.public_url
                )
            except Exception as exc:
                state = self.core.finish_channel(
                    publication_id, channel, False, error=str(exc), retryable=True
                )
            results.append(state)
        return results
