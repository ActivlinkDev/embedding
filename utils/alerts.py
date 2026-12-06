"""Tell the operator when something that cost a customer money did not finish.

A failed webhook step is recorded in `Webhook_Failures` (one document per event, with how many
times it failed) and logged with an `[ALERT]` prefix that log-based alerting can match. When
OPS_ALERT_EMAIL and BREVO_API_KEY are set, the first failure of each event is also emailed.

Details must identify the event, never the customer: ids, event type and the error only.
"""
import os
import sys
from datetime import datetime, timezone

from utils.mongo import require_client

_failures = require_client()["Activlink"]["Webhook_Failures"]


async def raise_alert(source: str, event_id: str, event_type: str, errors: list[str]) -> None:
    now = datetime.now(timezone.utc)
    first = True
    try:
        result = _failures.update_one(
            {"source": source, "event_id": event_id},
            {"$setOnInsert": {"first_failed_at": now, "event_type": event_type, "resolved": False},
             "$set": {"last_failed_at": now, "last_errors": errors},
             "$inc": {"failures": 1}},
            upsert=True,
        )
        first = result.upserted_id is not None
    except Exception as exc:  # noqa: BLE001 — the log line below still goes out
        print(f"[ALERT] could not record webhook failure: {exc}", file=sys.stderr)

    print(f"[ALERT] {source} event {event_id} ({event_type}) failed: {'; '.join(errors)}",
          file=sys.stderr)

    to = os.getenv("OPS_ALERT_EMAIL")
    if not (first and to and os.getenv("BREVO_API_KEY")):
        return
    try:
        from routers.comms.brevo_client import BrevoEmailClient

        body = "<br>".join(errors)
        await BrevoEmailClient(max_retries=1).send(
            [to],
            f"[Activlink] {source} {event_type} failed",
            f"<p>Event <code>{event_id}</code> ({event_type}) failed and will be retried by "
            f"{source}.</p><p>{body}</p>",
        )
    except Exception as exc:  # noqa: BLE001 — never let the alert mask the original failure
        print(f"[ALERT] could not email alert: {exc}", file=sys.stderr)
