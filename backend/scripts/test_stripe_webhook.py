"""Regression tests for the Stripe webhook handler (routes/billing.py).

Run: python backend/scripts/test_stripe_webhook.py

Root cause these guard against (2026-11-10, prod webhook disable warning):
`construct_event` returns a StripeObject whose `.get` routes through
__getattr__ -> KeyError -> AttributeError in stripe-python 15.x. The handler
called `event["data"]["object"].get(...)`, so EVERY real delivery raised an
uncaught AttributeError and returned HTTP 500. Stripe flagged the endpoint for
disabling. Fix: verify the signature with construct_event, then read the event
from the RAW JSON as plain dicts. These tests assert a valid-signed event
returns 200 (not 500) for every handled type, a bad signature returns 400, and
the plain-dict path actually drives the tier change.
"""
import hashlib
import hmac
import json
import os
import sys
import time

_BACKEND = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, _BACKEND)                       # auth, models
sys.path.insert(0, os.path.join(_BACKEND, "routes"))  # billing

# Env must be set BEFORE importing billing (module reads these at import time).
TEST_SECRET = "whsec_test_" + "a" * 32
os.environ["STRIPE_SECRET_KEY"] = "sk_test_dummy"
os.environ["STRIPE_WEBHOOK_SECRET"] = TEST_SECRET
os.environ["STRIPE_PRICE_MONTHLY"] = "price_ps_month"
os.environ["STRIPE_PRICE_ANNUAL"] = "price_ps_year"
OURS = "price_ps_month"
OTHER = "price_ssbt_399"  # another product on the SHARED Stripe account

import billing  # noqa: E402

# Stripe subscription lookups are faked: sub id -> subscription dict.
FAKE_SUBS = {}
billing._fetch_subscription = lambda sid: FAKE_SUBS.get(sid)
TRACKED = []
billing.track = lambda uid, ev, **k: TRACKED.append((uid, ev))


def sub(sid, price, status="active", user_id=None, customer="cus_x"):
    d = {"id": sid, "object": "subscription", "status": status, "customer": customer,
         "items": {"data": [{"price": {"id": price}}]},
         "metadata": {"user_id": str(user_id)} if user_id else {}}
    FAKE_SUBS[sid] = d
    return d
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from models import get_db  # noqa: E402

passed = 0
failed = 0


def check(label, actual, expected):
    global passed, failed
    if actual == expected:
        passed += 1
        print(f"  PASS  {label}")
    else:
        failed += 1
        print(f"  FAIL  {label}: got {actual!r}, expected {expected!r}")


class FakeUser:
    def __init__(self, uid=1, tier="free"):
        self.id = uid
        self.tier = tier
        self.stripe_customer_id = None
        self.stripe_subscription_id = None
        # fields the dashboard layout reads when a page renders
        self.username = f"u{uid}"
        self.display_name = f"User {uid}"
        self.email = f"u{uid}@printshelf.app"
        self.avatar_url = None
        self.email_verified = True


class FakeQuery:
    def __init__(self, result):
        self._result = result

    def filter(self, *a, **k):
        return self

    def first(self):
        return self._result


class FakeSession:
    """Returns `user` for any query; records commit/rollback calls."""
    def __init__(self, user=None):
        self.user = user
        self.committed = False
        self.rolled_back = False

    def query(self, *a, **k):
        return FakeQuery(self.user)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def make_client(user=None):
    app = FastAPI()
    app.include_router(billing.router)
    app.dependency_overrides[get_db] = lambda: FakeSession(user)
    return TestClient(app, raise_server_exceptions=False)


def sign(payload: bytes, secret: str = TEST_SECRET) -> str:
    t = int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def event_bytes(etype, obj):
    return json.dumps({
        "id": "evt_test", "object": "event", "api_version": "2026-03-25.dahlia",
        "type": etype, "data": {"object": obj},
    }).encode()


def post(client, payload, header):
    return client.post("/stripe/webhook", content=payload,
                       headers={"stripe-signature": header, "Content-Type": "application/json"})


# --- 1. bad signature -> 400 (unchanged behavior) ---
c = make_client()
pl = event_bytes("invoice.payment_failed", {"object": "invoice", "customer": "cus_1"})
check("bad signature -> 400", post(c, pl, "t=1,v1=bogus").status_code, 400)

# --- 2. invoice.payment_failed valid sig -> 200 (was 500: the exact crash) ---
c = make_client()
pl = event_bytes("invoice.payment_failed", {"object": "invoice", "customer": "cus_1"})
r = post(c, pl, sign(pl))
check("invoice.payment_failed valid sig -> 200 (was 500)", r.status_code, 200)

# --- 3. checkout.session.completed drives the upgrade via the plain-dict path ---
sub("sub_7", OURS, user_id=7, customer="cus_7")
user = FakeUser(uid=7, tier="free")
c = make_client(user)
pl = event_bytes("checkout.session.completed", {
    "object": "checkout.session", "metadata": {"user_id": "7"},
    "customer": "cus_7", "subscription": "sub_7",
})
r = post(c, pl, sign(pl))
check("checkout.completed -> 200", r.status_code, 200)
check("checkout.completed upgraded user tier=pro", user.tier, "pro")
check("checkout.completed set customer id", user.stripe_customer_id, "cus_7")

# --- 4. customer.subscription.deleted -> downgrade to free ---
user = FakeUser(uid=9, tier="pro")
user.stripe_customer_id = "cus_9"
user.stripe_subscription_id = "sub_9"
c = make_client(user)
pl = event_bytes("customer.subscription.deleted", sub("sub_9", OURS, "canceled", 9, "cus_9"))
r = post(c, pl, sign(pl))
check("subscription.deleted -> 200", r.status_code, 200)
check("subscription.deleted downgraded tier=free", user.tier, "free")
check("subscription.deleted logged subscription_ended", (9, "subscription_ended") in TRACKED, True)

# --- 5. metadata missing/None must not crash (guard) -> 200 ---
c = make_client(None)
pl = event_bytes("checkout.session.completed", {"object": "checkout.session", "metadata": None})
check("checkout with metadata=None -> 200 (no crash)", post(c, pl, sign(pl)).status_code, 200)

# --- 6. unhandled event type -> 200 no-op ---
c = make_client()
pl = event_bytes("payment_intent.succeeded", {"object": "payment_intent"})
check("unhandled type -> 200", post(c, pl, sign(pl)).status_code, 200)

# --- 7. malformed JSON body with valid sig -> 400 (not 500) ---
c = make_client()
pl = b"not json at all"
check("malformed body -> 400", post(c, pl, sign(pl)).status_code, 400)

# ===== 2026-12-03 audit: shared Stripe account — other products' events =====

# --- 8. another product's checkout (no app tag, other price) must NOT upgrade ---
sub("sub_ssbt", OTHER, user_id=7)
user = FakeUser(uid=7, tier="free")
c = make_client(user)
pl = event_bytes("checkout.session.completed", {
    "object": "checkout.session", "mode": "subscription", "metadata": {"user_id": "7"},
    "customer": "cus_ssbt", "subscription": "sub_ssbt",
})
check("other-product checkout -> 200", post(c, pl, sign(pl)).status_code, 200)
check("other-product checkout did NOT upgrade", user.tier, "free")
check("other-product checkout did NOT overwrite customer", user.stripe_customer_id, None)

# --- 9. checkout tagged for another app is rejected without lookup ---
user = FakeUser(uid=7, tier="free")
c = make_client(user)
pl = event_bytes("checkout.session.completed", {
    "object": "checkout.session", "metadata": {"user_id": "7", "app": "ssbt"},
    "customer": "cus_7", "subscription": "sub_7",
})
post(c, pl, sign(pl))
check("app=ssbt checkout did NOT upgrade", user.tier, "free")

# --- 10. another product's subscription.deleted must NOT downgrade a paying user ---
user = FakeUser(uid=5, tier="pro")
user.stripe_customer_id = "cus_5"; user.stripe_subscription_id = "sub_5"
c = make_client(user)
pl = event_bytes("customer.subscription.deleted", sub("sub_ssbt5", OTHER, "canceled", 5, "cus_other"))
post(c, pl, sign(pl))
check("other-product cancel did NOT downgrade", user.tier, "pro")
check("other-product cancel did NOT touch sub id", user.stripe_subscription_id, "sub_5")

# --- 11. deletion of an OLD PrintShelf sub must not downgrade the current one ---
user = FakeUser(uid=5, tier="pro")
user.stripe_customer_id = "cus_5"; user.stripe_subscription_id = "sub_new"
c = make_client(user)
pl = event_bytes("customer.subscription.deleted", sub("sub_old", OURS, "canceled", 5, "cus_5"))
post(c, pl, sign(pl))
check("old-sub deletion did NOT downgrade", user.tier, "pro")

# --- 12. late 'updated active' after cancel: live status wins -> free ---
user = FakeUser(uid=6, tier="pro")
user.stripe_customer_id = "cus_6"; user.stripe_subscription_id = "sub_6"
c = make_client(user)
stale = dict(sub("sub_6", OURS, "active", 6, "cus_6"))
FAKE_SUBS["sub_6"]["status"] = "canceled"  # Stripe's current truth
pl = event_bytes("customer.subscription.updated", stale)
post(c, pl, sign(pl))
check("stale 'active' event, live canceled -> free", user.tier, "free")

# --- 13. past_due keeps Pro while Stripe retries ---
user = FakeUser(uid=8, tier="pro")
user.stripe_subscription_id = "sub_8"
c = make_client(user)
pl = event_bytes("customer.subscription.updated", sub("sub_8", OURS, "past_due", 8))
post(c, pl, sign(pl))
check("past_due keeps pro", user.tier, "pro")

# ===== success page =====
from auth import get_current_user_web_optional  # noqa: E402


def success_client(logged_in, sess):
    app = FastAPI()
    app.include_router(billing.router)
    app.dependency_overrides[get_db] = lambda: FakeSession(None)
    app.dependency_overrides[get_current_user_web_optional] = lambda: logged_in
    billing._stripe_get = lambda path, params=None: sess
    return TestClient(app, raise_server_exceptions=False)


paid = lambda uid, sid: {"status": "complete", "payment_status": "paid", "metadata": {"user_id": str(uid)},
                         "customer": "cus_s", "subscription": sid}

# --- 14. logged out -> login redirect, no upgrade ---
r = success_client(None, paid(3, "sub_7")).get("/dashboard/billing/success?session_id=cs_1", follow_redirects=False)
check("success logged-out -> 303 login", (r.status_code, r.headers.get("location", "").startswith("/login")), (303, True))

# --- 15. session naming a different user does NOT upgrade the viewer or them ---
me = FakeUser(uid=3, tier="free")
r = success_client(me, paid(99, "sub_7")).get("/dashboard/billing/success?session_id=cs_1", follow_redirects=False)
check("success other user's session -> no upgrade", me.tier, "free")
check("success other user's session -> page (200)", r.status_code, 200)

# --- 16. own session but another product's price -> no upgrade ---
me = FakeUser(uid=3, tier="free")
success_client(me, paid(3, "sub_ssbt")).get("/dashboard/billing/success?session_id=cs_1", follow_redirects=False)
check("success other-product session -> no upgrade", me.tier, "free")

# --- 17. own PrintShelf session -> upgrade + redirect ---
me = FakeUser(uid=3, tier="free")
r = success_client(me, paid(3, "sub_7")).get("/dashboard/billing/success?session_id=cs_1", follow_redirects=False)
check("success own session -> pro", me.tier, "pro")
check("success own session -> 303", r.status_code, 303)
check("success logged checkout_completed", (3, "checkout_completed") in TRACKED, True)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
