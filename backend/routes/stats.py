"""External growth-stats endpoint — pulled by other projects (Cam's growth
dashboard) to track PrintShelf alongside his other properties. Matches SS
Book Tracker's GET /api/metrics shape/auth exactly (X-Stats-Key header,
STATS_API_KEY env var, HMAC constant-time compare) so one dashboard can
poll every app the same way. No PII — counts and dates only.
"""
import hmac
import os
from collections import Counter, defaultdict
from urllib.parse import urlparse
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

import rate_limiter
from models import AffiliateClick, Filament, Print, User, UserEvent, get_db

router = APIRouter(tags=["stats"])

_STATS_KEY = os.environ.get("STATS_API_KEY", "")


def _check_stats_key(request: Request, x_stats_key: str = Header(default="")):
    # Rate-limit check runs before the key check so brute-force attempts
    # against the key still get throttled (mirrors SS Book Tracker's
    # /api/metrics — see that project's main.py for the same ordering).
    if not rate_limiter.check(rate_limiter.client_ip(request), "stats_api", max_attempts=60, window_secs=60):
        raise HTTPException(status_code=429, detail="Too many requests")
    if not _STATS_KEY or not hmac.compare_digest(x_stats_key, _STATS_KEY):
        raise HTTPException(status_code=403, detail="Forbidden")


def _compute_stats(db: Session, now: datetime) -> dict:
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    total_users = db.query(func.count(User.id)).scalar()
    new_this_week = db.query(func.count(User.id)).filter(User.created_at >= week_ago).scalar()
    new_this_month = db.query(func.count(User.id)).filter(User.created_at >= month_ago).scalar()
    verified_users = db.query(func.count(User.id)).filter(User.email_verified == True).scalar()  # noqa: E712
    paid_users = db.query(func.count(User.id)).filter(User.tier == "pro").scalar()

    active_this_week = (
        db.query(func.count(func.distinct(Print.user_id)))
        .filter(Print.created_at >= week_ago)
        .scalar()
    )
    prints_logged_this_week = db.query(func.count(Print.id)).filter(Print.created_at >= week_ago).scalar()
    # "Activated" = logged at least one print, ever (queued or printed — the
    # same bar used elsewhere in this project's own growth notes).
    activated_users = db.query(func.count(func.distinct(Print.user_id))).scalar()

    # Grouped in Python, not via a DB-side date-trunc function — same
    # portability call as the trending-sort query elsewhere in this app
    # (Postgres/SQLite date functions aren't guaranteed to agree).
    recent_signups = db.query(User.created_at).filter(User.created_at >= month_ago).all()
    per_day = defaultdict(int)
    for (created_at,) in recent_signups:
        per_day[created_at.date().isoformat()] += 1
    signups_per_day = [{"date": d, "count": c} for d, c in sorted(per_day.items())]

    # --- Affiliate clicks (monetized-link taps through the /buy redirector) ---
    # Real counts from the affiliate_clicks table. last7 vs prev7 give a trend;
    # byStore7d + a 14-day daily series feed the growth dashboard's detail view.
    two_week_ago = now - timedelta(days=14)
    clicks_total = db.query(func.count(AffiliateClick.id)).scalar() or 0
    clicks_7d = db.query(func.count(AffiliateClick.id)).filter(
        AffiliateClick.clicked_at >= week_ago
    ).scalar() or 0
    clicks_prev7 = db.query(func.count(AffiliateClick.id)).filter(
        AffiliateClick.clicked_at >= two_week_ago,
        AffiliateClick.clicked_at < week_ago,
    ).scalar() or 0
    clicks_30d = db.query(func.count(AffiliateClick.id)).filter(
        AffiliateClick.clicked_at >= month_ago
    ).scalar() or 0
    by_store_7d = (
        db.query(AffiliateClick.store, func.count(AffiliateClick.id).label("cnt"))
        .filter(AffiliateClick.clicked_at >= week_ago)
        .group_by(AffiliateClick.store)
        .order_by(func.count(AffiliateClick.id).desc())
        .all()
    )
    clicks_by_store_7d = [
        {"store": (s or "other"), "count": c} for s, c in by_store_7d
    ]
    # 14-day daily series (grouped in Python for Postgres/SQLite portability,
    # same call as signups_per_day above).
    recent_clicks = db.query(AffiliateClick.clicked_at).filter(
        AffiliateClick.clicked_at >= two_week_ago
    ).all()
    clicks_per_day_map = defaultdict(int)
    for (clicked_at,) in recent_clicks:
        clicks_per_day_map[clicked_at.date().isoformat()] += 1
    clicks_per_day = [
        {"date": d, "count": c} for d, c in sorted(clicks_per_day_map.items())
    ]

    return {
        "totalUsers": total_users,
        "newUsersThisWeek": new_this_week,
        "newUsersThisMonth": new_this_month,
        "activeUsersThisWeek": active_this_week,
        "printsLoggedThisWeek": prints_logged_this_week,
        "activatedUsers": activated_users,
        "verifiedUsers": verified_users,
        "paidUsers": paid_users,
        "usersByTier": {"free": total_users - paid_users, "pro": paid_users},
        "signupsPerDay": signups_per_day,
        "affiliateClicks": {
            "last7": clicks_7d,
            "prev7": clicks_prev7,
            "last30": clicks_30d,
            "total": clicks_total,
            "byStore7d": clicks_by_store_7d,
            "perDay": clicks_per_day,
        },
    }



# Owner/test accounts excluded from the "real user" metrics below. Default = the
# @PluggedIn3d owner account (id 1). Override with INTERNAL_USER_IDS="1,26,29".
def _internal_ids() -> set:
    raw = os.environ.get("INTERNAL_USER_IDS", "1")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()}


def _decision_metrics(db: Session, now: datetime) -> dict:
    """Batch-2 measurement (2026-12-03 audit): numbers that answer real
    questions — who is actually active, where signups come from, how far they
    get, what they hit, and how many Buy clicks are from people (not bots)."""
    internal = _internal_ids()
    d7, d30, d90 = now - timedelta(days=7), now - timedelta(days=30), now - timedelta(days=90)

    users = [u for u in db.query(User.id, User.created_at, User.last_seen_at, User.tier,
                                 User.stripe_subscription_id, User.utm_source, User.signup_referrer).all()
             if u.id not in internal]
    seen = [u.last_seen_at for u in users if u.last_seen_at]

    prints_by_user = Counter(uid for (uid,) in db.query(Print.user_id).all())
    fil_users = {uid for (uid,) in db.query(Filament.user_id).distinct().all()}

    def funnel(since):
        cohort = [u for u in users if u.created_at and u.created_at >= since]
        return {
            "signedUp": len(cohort),
            "loggedPrint": sum(1 for u in cohort if prints_by_user.get(u.id, 0) >= 1),
            "logged2Prints": sum(1 for u in cohort if prints_by_user.get(u.id, 0) >= 2),
            "addedFilament": sum(1 for u in cohort if u.id in fil_users),
            "cameBackAfterDay1": sum(1 for u in cohort if u.last_seen_at and u.created_at
                                     and u.last_seen_at - u.created_at > timedelta(days=1)),
        }

    def source(u):
        if u.utm_source:
            return u.utm_source
        host = (urlparse(u.signup_referrer or "").hostname or "").replace("www.", "")
        return host or "direct/unknown"

    events30 = db.query(UserEvent.event, UserEvent.props).filter(UserEvent.created_at >= d30).all()
    ev_counts = Counter(e for e, _ in events30)
    import_fail = Counter(((p or {}).get("host") or "?") for e, p in events30 if e == "import_failed")

    # Human Buy clicks only: rows written by click_log (they carry a user agent;
    # pre-2026-12-03 rows don't and were mostly crawlers).
    human = db.query(AffiliateClick.store, AffiliateClick.print_id, AffiliateClick.clicked_at).filter(
        AffiliateClick.user_agent.isnot(None), AffiliateClick.clicked_at >= d30).all()
    human7 = [h for h in human if h.clicked_at >= d7]
    top_prints = Counter(h.print_id for h in human if h.print_id).most_common(10)

    return {
        "internalUserIdsExcluded": sorted(internal),
        "realUsers": len(users),
        "payingUsers": sum(1 for u in users if u.tier == "pro" and u.stripe_subscription_id),
        "activeLastSeen": {
            "d7": sum(1 for t in seen if t >= d7),
            "d30": sum(1 for t in seen if t >= d30),
            "d90": sum(1 for t in seen if t >= d90),
            "note": "last_seen_at tracked from 2026-12-03; earlier activity isn't counted",
        },
        "funnel30d": funnel(d30),
        "funnel90d": funnel(d90),
        "signupSources30d": dict(Counter(source(u) for u in users if u.created_at and u.created_at >= d30).most_common()),
        "events30d": dict(ev_counts),
        "importFailures30d": dict(import_fail.most_common()),
        "humanClicks": {
            "last7": len(human7),
            "last30": len(human),
            "byStore30d": dict(Counter((h.store or "other") for h in human).most_common()),
            "topPrints30d": [{"printId": pid, "clicks": n} for pid, n in top_prints],
            "note": "bot-filtered; tracked from 2026-12-03",
        },
    }


@router.get("/api/metrics")
def get_metrics(db: Session = Depends(get_db), _=Depends(_check_stats_key)):
    now = datetime.utcnow()
    out = _compute_stats(db, now)
    out["decision"] = _decision_metrics(db, now)
    return out
