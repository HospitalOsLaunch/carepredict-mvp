"""Local intake of synthetic origins and factual receipts, independent of the browser.

A publisher atomically renames its JSON to <sha256-of-bytes>.json under origins/ or
receipts/. Per-file acknowledgments contain no observations. Journal operations are
idempotent, including the case of a crash between SQLite commit and acknowledgment.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from sqlite3 import OperationalError
from typing import Literal

from hospitalos.operational.contract import Closed
from hospitalos.operational.dynamics_service import DynamicsRequest, assess_dynamics
from hospitalos.operational.observation_journal import ClockRegression, ObservationJournal, Receipt

LOG = logging.getLogger(__name__)
_DIGEST = re.compile(r"[a-f0-9]{64}")


class ObservationDelivery(Closed):
    episode_id: str
    receipt: Receipt


class ObservationFeed:
    def __init__(self, root: Path, journal: ObservationJournal):
        self.root = root
        self.journal = journal
        self.status_dir = root / "status" / journal.journal_id
        for lane in ("origins", "receipts"):
            (root / lane).mkdir(mode=0o700, parents=True, exist_ok=True)
            (self.status_dir / lane).mkdir(mode=0o700, parents=True, exist_ok=True)

    @staticmethod
    def _ack(path: Path, status: str, episode_id: str | None = None) -> None:
        # The visible marker must be complete even when two workers replay one delivery.
        body = json.dumps({"status": status, "episode_id": episode_id}).encode()
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write(body)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def _consume(
        self, lane: Literal["origins", "receipts"], path: Path, clock: Callable[[], datetime]
    ) -> None:
        marker = self.status_dir / lane / path.name
        if marker.exists():
            return
        raw = path.read_bytes()
        if not _DIGEST.fullmatch(path.stem):
            self._ack(marker, "invalid_filename")
            return
        mismatch = marker.with_suffix(".mismatch")
        if hashlib.sha256(raw).hexdigest() != path.stem:
            if not mismatch.exists():
                self._ack(mismatch, "invalid_content_address")
            return
        mismatch.unlink(missing_ok=True)
        try:
            if lane == "origins":
                request = DynamicsRequest.model_validate_json(raw)
                if request.hybrid.at > clock():
                    return
                result = assess_dynamics(request)
                episode = self.journal.record(request, result, clock()).episode_id
            else:
                delivery = ObservationDelivery.model_validate_json(raw)
                receipt = delivery.receipt
                available = (
                    receipt.sample.available_at if receipt.kind == "event" else receipt.available_at
                )
                if available > clock():
                    return
                try:
                    self.journal.observe(delivery.episode_id, receipt, clock())
                except KeyError:
                    # Receipts can reach the inbox before their origin.
                    return
                episode = delivery.episode_id
        except ClockRegression:
            # Another transaction committed first. Reuse this delivery with a fresh clock.
            return
        except ValueError:
            # A corrected blob has a new address. Preserve a small reason without
            # copying raw payloads or Pydantic error details into the acknowledgment.
            self._ack(marker, "invalid_contract")
            return
        self._ack(marker, "recorded", episode)

    def scan(self, clock: Callable[[], datetime]) -> None:
        lanes: tuple[Literal["origins", "receipts"], ...] = ("origins", "receipts")
        for lane in lanes:
            for path in sorted((self.root / lane).glob("*.json")):
                try:
                    self._consume(lane, path, clock)
                except (OSError, OperationalError) as error:
                    LOG.warning("Observation intake retry (%s)", type(error).__name__)

    async def run(self, clock: Callable[[], datetime], stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.scan, clock)
            except (OSError, OperationalError) as error:
                LOG.warning("Observation intake temporarily unavailable (%s)", type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=5)
