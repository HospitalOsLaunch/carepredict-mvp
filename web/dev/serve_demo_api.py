"""Serve the real hybrid API with a fictional shadow-mode unit, for the cockpit.

    PYTHONPATH=src:. python web/dev/serve_demo_api.py            # frozen clock (stable demo)
    PYTHONPATH=src:. python web/dev/serve_demo_api.py --ageing   # time runs: confirmations go stale

Loopback only. Uses services/api/hybrid_app.create_app unchanged; no execution endpoint.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import timedelta
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parent))

from demo_unit import AT, live_batch, live_policy  # noqa: E402

from hospitalos.hybrid.live_models import LivePolicy, ObservationBatch  # noqa: E402
from hospitalos.hybrid.live_store import LiveStore  # noqa: E402
from services.api.hybrid_app import create_app  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ageing", action="store_true", help="let the clock run from 08:30")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--synthetic-site-demo", action="store_true")
    parser.add_argument("--site")
    parser.add_argument("--site-root", type=Path)
    args = parser.parse_args()
    if (args.site is None) != (args.site_root is None) or (args.site and args.journal):
        parser.error("Use --site and --site-root together, without --journal")
    policy = live_policy()
    batch = live_batch()
    if args.site is not None:
        policy = LivePolicy.model_validate({**policy.model_dump(), "hospital_id": args.site})
        batch = ObservationBatch.model_validate(
            {
                **batch.model_dump(),
                "hospital_id": args.site,
                "events": [
                    {**event.model_dump(), "hospital_id": args.site} for event in batch.events
                ],
            }
        )
    store = LiveStore(policy)
    store.ingest(batch, AT)
    started = time.monotonic()

    def clock():  # type: ignore[no-untyped-def]
        elapsed = time.monotonic() - started if args.ageing else 0
        return AT + timedelta(seconds=30 + elapsed)

    app = (
        create_app(
            store, clock, site_root=args.site_root, synthetic_site_demo=args.synthetic_site_demo
        )
        if args.site_root
        else create_app(
            store, clock, decision_database=args.journal or Path.home() / ".hospitalos-demo.sqlite"
        )
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
