"""Server-side product event log (2026-12-03 audit, batch 2).

Records the moments that aren't otherwise stored anywhere, so funnel and
paywall decisions can be made from data: signups (by method), free-tier cap
hits, upgrade-page views, checkout started/completed, cancellations, failed
payments, import failures. Prints/filaments are NOT logged here; their own
rows already carry created_at + created_via.

track() writes in its OWN session and never raises: analytics must never break
a request.
"""
import logging
from typing import Optional

logger = logging.getLogger(__name__)


def track(user_id: Optional[int], event: str, **props) -> None:
    try:
        from models import SessionLocal, UserEvent
        db = SessionLocal()
        try:
            db.add(UserEvent(user_id=user_id, event=event[:40], props=props or None))
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.exception("event track failed event=%s user_id=%s", event, user_id)
