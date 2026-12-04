"""Affiliate click logging with bot filtering (2026-12-03 audit).

Before this, every request to a Buy redirect was logged: crawlers walking the
public print pages produced bursts of 200+ "clicks" a minute, so the click
counts said nothing about real shoppers. Now:
  - known crawler / script user agents are not logged,
  - more than BURST_MAX clicks from one IP inside BURST_WINDOW seconds are not
    logged (a person doesn't open 5 Buy links in a minute),
  - logged rows carry the user agent and the print id.
The redirect itself always happens; only the logging is filtered.
"""
import re
from typing import Optional

from fastapi import Request
from sqlalchemy.orm import Session

import rate_limiter
from models import AffiliateClick

BURST_MAX = 5
BURST_WINDOW = 60

_BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|scrap|preview|fetch|monitor|scan|check|validator|"
    r"facebookexternalhit|embedly|quora link|outbrain|pinterest|bitly|"
    r"python|curl|wget|httpx|aiohttp|requests/|go-http|java/|okhttp|axios|node-fetch|undici|"
    r"headless|phantom|lighthouse|pagespeed|gtmetrix|chrome-lighthouse|"
    r"semrush|ahrefs|mj12|dotbot|petal|bytespider|gptbot|ccbot|claude|anthropic|perplexity|"
    r"applebot|bingpreview|yandex|baidu|duckduck|sogou|seznam",
    re.I,
)


def is_bot(user_agent: str) -> bool:
    ua = (user_agent or "").strip()
    if len(ua) < 20 or not ua.lower().startswith("mozilla/"):
        return True
    return bool(_BOT_RE.search(ua))


def record_click(
    db: Session,
    request: Request,
    *,
    user_id: Optional[int],
    store: Optional[str],
    surface: str,
    filament_id: Optional[int] = None,
    print_id: Optional[int] = None,
) -> bool:
    """Log one affiliate click unless it looks automated. Returns True if logged."""
    ua = request.headers.get("user-agent", "") if request is not None else ""
    if is_bot(ua):
        return False
    ip = rate_limiter.client_ip(request) if request is not None else "unknown"
    if not rate_limiter.check(ip, "affiliate-click", max_attempts=BURST_MAX, window_secs=BURST_WINDOW):
        return False
    db.add(AffiliateClick(
        user_id=user_id, filament_id=filament_id, store=store or None, surface=surface,
        print_id=print_id, user_agent=ua[:300],
    ))
    db.commit()
    return True
