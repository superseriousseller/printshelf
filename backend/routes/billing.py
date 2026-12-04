"""Stripe billing — Checkout, Customer Portal, and webhook handler."""
import json
import logging
import os
from typing import Optional
from urllib.parse import quote

import httpx
import stripe
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from auth import filament_preview_enabled, get_current_user_web_optional, instruments_index_enabled
from events import track
from models import User, get_db

router = APIRouter(tags=["billing"])

_log = logging.getLogger(__name__)
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(_BACKEND_DIR, "templates"))
# Shared dashboard layout calls this; register on this instance (renders upgrade pages).
templates.env.globals["filament_preview_enabled"] = filament_preview_enabled
templates.env.globals["instruments_index_enabled"] = instruments_index_enabled

_APP_URL = os.environ.get("APP_URL", "https://printshelf.app")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_MONTHLY = os.environ.get("STRIPE_PRICE_MONTHLY", "")
STRIPE_PRICE_ANNUAL = os.environ.get("STRIPE_PRICE_ANNUAL", "")


# Stripe account is SHARED with other products (SS Book Tracker, GoodToSell).
# Every webhook / success-page action must prove the subscription is on one of
# PrintShelf's OWN prices before it touches a PrintShelf user (2026-12-03 audit).
_APP_TAG = "printshelf"


def _our_prices() -> set:
    return {p for p in (STRIPE_PRICE_MONTHLY, STRIPE_PRICE_ANNUAL) if p}


def _stripe_get(path: str, params: Optional[dict] = None) -> Optional[dict]:
    """GET a Stripe object as a plain dict (httpx, SDK-version-proof). None on any error."""
    key = os.environ.get("STRIPE_SECRET_KEY", "") or STRIPE_SECRET_KEY
    if not key:
        return None
    try:
        r = httpx.get(f"https://api.stripe.com/v1/{path}", auth=(key, ""), params=params, timeout=10.0)
        r.raise_for_status()
        return r.json()
    except Exception:
        _log.exception("stripe GET %s failed", path)
        return None


def _fetch_subscription(sub_id: str) -> Optional[dict]:
    return _stripe_get(f"subscriptions/{sub_id}") if sub_id else None


def _sub_price_ids(sub: Optional[dict]) -> set:
    items = ((sub or {}).get("items") or {}).get("data") or []
    return {((i.get("price") or {}).get("id")) for i in items} - {None}


def _sub_is_ours(sub: Optional[dict]) -> bool:
    ours = _our_prices()
    return bool(ours) and bool(_sub_price_ids(sub) & ours)


def _session_is_ours(session: dict) -> bool:
    """A checkout session belongs to PrintShelf only if its subscription is on our price.

    New sessions carry metadata.app=printshelf; a session tagged for another app is
    rejected without a lookup. Untagged (legacy or other-product) sessions are checked
    against the subscription's real price.
    """
    app = (session.get("metadata") or {}).get("app")
    if app and app != _APP_TAG:
        return False
    sub = session.get("subscription")
    if isinstance(sub, dict):
        return _sub_is_ours(sub)
    return _sub_is_ours(_fetch_subscription(sub or ""))


def cancel_user_subscription(user: User) -> None:
    """Best-effort: cancel the user's PrintShelf subscription (used on account delete).
    Only cancels a subscription that is verifiably on a PrintShelf price."""
    sub_id = getattr(user, "stripe_subscription_id", None)
    key = os.environ.get("STRIPE_SECRET_KEY", "") or STRIPE_SECRET_KEY
    if not sub_id or not key:
        return
    sub = _fetch_subscription(sub_id)
    if not _sub_is_ours(sub) or (sub or {}).get("status") in ("canceled", "incomplete_expired"):
        return
    try:
        httpx.delete(f"https://api.stripe.com/v1/subscriptions/{sub_id}", auth=(key, ""), timeout=10.0).raise_for_status()
        _log.info("canceled subscription %s on account delete user_id=%s", sub_id, user.id)
    except Exception:
        _log.exception("could not cancel subscription %s on account delete", sub_id)


def _stripe():
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Billing not configured.")
    stripe.api_key = STRIPE_SECRET_KEY
    return stripe


# ---- Upgrade page ----

@router.get("/dashboard/upgrade", response_class=HTMLResponse)
def upgrade_page(
    request: Request,
    cap_hit: Optional[str] = None,
    current_user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if current_user is None:
        return RedirectResponse("/login?next=/dashboard/upgrade", status_code=303)
    if (current_user.tier or "free") == "pro":
        return RedirectResponse("/dashboard/account#billing", status_code=303)
    track(current_user.id, "upgrade_viewed", cap_hit=(cap_hit == "1"))
    return templates.TemplateResponse(request, "dashboard/upgrade.html", {
        "current_user": current_user,
        "user": current_user,
        "monthly_price": "4.99",
        "annual_price": "39",
        "annual_monthly_equiv": "3.25",
        "cap_hit": cap_hit == "1",
    })


# ---- Checkout ----

@router.post("/dashboard/billing/checkout")
def create_checkout(
    request: Request,
    plan: str = Form(...),  # "monthly" or "annual"
    current_user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if current_user is None:
        return RedirectResponse("/login?next=/dashboard/upgrade", status_code=303)
    if (current_user.tier or "free") == "pro":
        return RedirectResponse("/dashboard/account#billing", status_code=303)
    s = _stripe()

    price_id = STRIPE_PRICE_MONTHLY if plan == "monthly" else STRIPE_PRICE_ANNUAL
    if not price_id:
        raise HTTPException(status_code=503, detail="Billing price not configured.")

    # Reuse existing Stripe customer if we have one
    customer_kwargs = {}
    if current_user.stripe_customer_id:
        customer_kwargs["customer"] = current_user.stripe_customer_id
    else:
        customer_kwargs["customer_email"] = current_user.email

    session = s.checkout.Session.create(
        mode="subscription",
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=f"{_APP_URL}/dashboard/billing/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{_APP_URL}/dashboard/upgrade",
        metadata={"user_id": str(current_user.id), "app": _APP_TAG},
        subscription_data={"metadata": {"user_id": str(current_user.id), "app": _APP_TAG}},
        **customer_kwargs,
    )
    track(current_user.id, "checkout_started", plan=plan)
    return RedirectResponse(session.url, status_code=303)


# ---- Success landing ----

@router.get("/dashboard/billing/success")
def billing_success(
    request: Request,
    session_id: str = "",
    current_user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Synchronous upgrade after Checkout (webhook delivery is unreliable on Railway).

    Only upgrades the LOGGED-IN user, only for a paid session that names them, and
    only when the subscription is on a PrintShelf price. Errors are logged, never shown.
    """
    if current_user is None:
        nxt = f"/dashboard/billing/success?session_id={session_id}" if session_id else "/dashboard/account"
        return RedirectResponse(f"/login?next={quote(nxt, safe='')}", status_code=303)
    _log.info("billing_success hit session_id=%r user=%s", session_id, current_user.id)
    problem = False

    cs = _stripe_get(f"checkout/sessions/{session_id}") if session_id else None
    if not cs:
        problem = True
    elif cs.get("status") == "complete" and cs.get("payment_status") == "paid":
        try:
            meta_user_id = int((cs.get("metadata") or {}).get("user_id") or 0)
        except ValueError:
            meta_user_id = 0
        if meta_user_id != current_user.id:
            _log.warning("billing_success session %s names user %s, logged in as %s", session_id, meta_user_id, current_user.id)
            problem = True
        elif not _session_is_ours(cs):
            _log.warning("billing_success session %s is not on a PrintShelf price", session_id)
            problem = True
        else:
            if current_user.tier != "pro" or current_user.stripe_subscription_id != cs.get("subscription"):
                current_user.tier = "pro"
                if cs.get("customer"):
                    current_user.stripe_customer_id = cs["customer"]
                if cs.get("subscription"):
                    current_user.stripe_subscription_id = cs["subscription"]
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                    _log.exception("billing_success commit failed user_id=%s", current_user.id)
                    problem = True
            if not problem:
                _log.info("billing_success upgraded user_id=%s session=%s", current_user.id, session_id)
                track(current_user.id, "checkout_completed", via="success_page", subscription=cs.get("subscription"))
                return RedirectResponse("/dashboard/account#billing", status_code=303)
    else:
        _log.warning("billing_success unexpected state status=%s payment_status=%s", cs.get("status"), cs.get("payment_status"))
        problem = True

    return templates.TemplateResponse(request, "dashboard/upgrade_success.html", {
        "current_user": current_user, "user": current_user, "upgrade_problem": problem,
    })


# ---- Customer Portal (manage / cancel) ----

@router.post("/dashboard/billing/portal")
def customer_portal(
    request: Request,
    current_user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if current_user is None:
        return RedirectResponse("/login", status_code=303)
    if not current_user.stripe_customer_id:
        return RedirectResponse("/dashboard/upgrade", status_code=303)
    s = _stripe()
    session = s.billing_portal.Session.create(
        customer=current_user.stripe_customer_id,
        return_url=f"{_APP_URL}/dashboard/account#billing",
    )
    return RedirectResponse(session.url, status_code=303)


# ---- Webhook ----

@router.post("/stripe/webhook")
async def stripe_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    payload = await request.body()
    stripe_signature = request.headers.get("stripe-signature")
    _log.info("stripe_webhook received payload_len=%d sig_present=%s", len(payload), bool(stripe_signature))
    if not STRIPE_WEBHOOK_SECRET:
        _log.error("stripe_webhook called but STRIPE_WEBHOOK_SECRET not set")
        raise HTTPException(status_code=503, detail="Webhook secret not configured.")
    s = _stripe()
    try:
        # construct_event is used ONLY to verify the signature (version-proof;
        # stripe.SignatureVerificationError is the top-level SDK exception, and
        # ValueError covers a malformed body).
        s.Webhook.construct_event(payload, stripe_signature, STRIPE_WEBHOOK_SECRET)
    except (stripe.SignatureVerificationError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    # Read the event from the RAW JSON as plain dicts — do NOT touch the parsed
    # StripeObject. In stripe-python 15.x a StripeObject routes attribute access
    # (incl. `.get`) through __getattr__ → KeyError → AttributeError, so calling
    # `event["data"]["object"].get(...)` raised an UNCAUGHT AttributeError and
    # EVERY real delivery returned 500 — Stripe flagged the endpoint for
    # disabling (2026-11-10). Plain dicts keep `.get()` working across SDK majors.
    try:
        event = json.loads(payload)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.")

    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}
    _log.info("stripe_webhook event=%s", etype)

    if etype == "checkout.session.completed":
        _handle_checkout_completed(obj, db)
    elif etype in ("customer.subscription.deleted", "customer.subscription.updated"):
        _handle_subscription_change(obj, db)
    elif etype == "invoice.payment_failed":
        _log.warning("stripe payment_failed customer=%s subscription=%s", obj.get("customer"), obj.get("subscription"))
        sub_id = obj.get("subscription") or ((obj.get("parent") or {}).get("subscription_details") or {}).get("subscription")
        if sub_id:
            u = db.query(User).filter(User.stripe_subscription_id == sub_id).first()
            if u is not None:
                track(u.id, "payment_failed", subscription=sub_id, attempt=obj.get("attempt_count"))

    return {"ok": True}


def _handle_checkout_completed(session, db: Session) -> None:
    if session.get("mode") not in (None, "subscription"):
        return
    try:
        user_id = int((session.get("metadata") or {}).get("user_id") or 0)
    except ValueError:
        return
    if not user_id:
        return
    if not _session_is_ours(session):
        _log.info("checkout.completed ignored: not a PrintShelf price (session=%s)", session.get("id"))
        return
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        return
    user.tier = "pro"
    user.stripe_customer_id = session.get("customer")
    user.stripe_subscription_id = session.get("subscription")
    try:
        db.commit()
    except Exception:
        # Never let a DB error (e.g. replayed event hitting the unique
        # stripe_customer_id) bubble to a 500 and make Stripe retry-storm.
        db.rollback()
        _log.exception("checkout commit failed user_id=%s (rolled back)", user_id)
        return
    _log.info("upgraded user_id=%s to pro via checkout", user_id)
    track(user_id, "checkout_completed", via="webhook", subscription=session.get("subscription"))


def _handle_subscription_change(subscription, db: Session) -> None:
    sub_id = subscription.get("id")
    if not _sub_is_ours(subscription):
        _log.info("subscription change ignored: not a PrintShelf price (sub=%s)", sub_id)
        return

    # Match the user by the subscription they actually hold; fall back to
    # customer id, then metadata (legacy rows that never stored the sub id).
    user = None
    if sub_id:
        user = db.query(User).filter(User.stripe_subscription_id == sub_id).first()
    customer_id = subscription.get("customer")
    if not user and customer_id:
        user = db.query(User).filter(User.stripe_customer_id == customer_id).first()
    if not user:
        try:
            uid = int((subscription.get("metadata") or {}).get("user_id") or 0)
        except ValueError:
            uid = 0
        if uid:
            user = db.query(User).filter(User.id == uid).first()
    if not user:
        return
    # A change to some OTHER (older) subscription must not flip the current one.
    if user.stripe_subscription_id and sub_id and user.stripe_subscription_id != sub_id:
        _log.info("subscription change ignored: sub %s is not user %s's current sub", sub_id, user.id)
        return

    # Events can arrive late or twice: act on the subscription's CURRENT status.
    live = _fetch_subscription(sub_id) if sub_id else None
    status = (live or subscription).get("status")

    if status in ("active", "trialing", "past_due"):
        # past_due = Stripe is still retrying the card; keep Pro until it gives up
        # (then the subscription becomes canceled/unpaid and we downgrade).
        user.tier = "pro"
        user.stripe_subscription_id = sub_id or user.stripe_subscription_id
    elif status in ("canceled", "unpaid", "incomplete_expired"):
        if user.tier == "pro":
            reason = ((live or subscription).get("cancellation_details") or {}).get("reason")
            track(user.id, "subscription_ended", status=status, reason=reason, subscription=sub_id)
        user.tier = "free"
    try:
        db.commit()
    except Exception:
        db.rollback()
        _log.exception("subscription_change commit failed user_id=%s (rolled back)", user.id)
        return
    _log.info("subscription_change user_id=%s status=%s tier=%s", user.id, status, user.tier)
