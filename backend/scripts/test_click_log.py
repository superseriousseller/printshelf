"""Tests for bot-filtered affiliate click logging (click_log.py, 2026-12-03 audit).

Run: python backend/scripts/test_click_log.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("DATABASE_URL", None)

import click_log  # noqa: E402
import rate_limiter  # noqa: E402

passed = failed = 0


def check(label, actual, expected):
    global passed, failed
    if actual == expected:
        passed += 1; print(f"  PASS  {label}")
    else:
        failed += 1; print(f"  FAIL  {label}: got {actual!r}, expected {expected!r}")


class Req:
    def __init__(self, ua, ip="5.6.7.8"):
        self.headers = {"user-agent": ua, "x-forwarded-for": ip}
        self.client = None


class DB:
    def __init__(self):
        self.rows = []
    def add(self, r):
        self.rows.append(r)
    def commit(self):
        pass


IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")
for ua in ["Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
           "facebookexternalhit/1.1", "python-httpx/0.27", "curl/8.4.0", "",
           "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 HeadlessChrome/120.0 Safari/537.36",
           "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)"]:
    check(f"bot UA not logged: {ua[:40]!r}", click_log.is_bot(ua), True)
check("real iPhone Safari is a person", click_log.is_bot(IPHONE), False)

rate_limiter._store.clear()
db = DB()
logged = [click_log.record_click(db, Req(IPHONE), user_id=None, store="amazon", surface="print_detail_filament",
                                 filament_id=1, print_id=14) for _ in range(8)]
check("burst: only the first 5 clicks in a minute from one IP are logged", sum(logged), 5)
check("logged row carries print_id", db.rows[0].print_id, 14)
check("logged row carries user agent", db.rows[0].user_agent, IPHONE)
db2 = DB()
click_log.record_click(db2, Req("Googlebot/2.1"), user_id=None, store="amazon", surface="x")
check("bot click writes nothing", len(db2.rows), 0)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
