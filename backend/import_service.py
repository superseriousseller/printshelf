"""Model URL → metadata extractor.

Promoted from the validated spike in backend/scripts/scraper_spike.py.

Per-platform behavior (decided in the spike):

  printables   ✓  Uses non-standard `<meta name="og:..."`. Needs the
                  `facebookexternalhit/1.1` UA — browser UAs get 403.
  thingiverse  ✓  Standard og:property tags with a normal browser UA.
  cults3d      ✓  Standard og:property tags with a normal browser UA.
  makerworld   ✗  Server returns shell HTML; real metadata is hydrated
                  client-side. Returns 200 with `manual=true` so the
                  client knows to ask the user to paste fields manually.
                  (The Chrome extension reads the rendered DOM directly
                  for Makerworld — server-side scraping isn't the path.)
"""
import json
import logging
import os
import re
from typing import Optional
from urllib.parse import urlparse, urlencode

import httpx
from bs4 import BeautifulSoup

from net_guard import UnsafeURLError, assert_public_url, safe_get, safe_head

logger = logging.getLogger(__name__)

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
UNFURL_UA = "facebookexternalhit/1.1"

BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}
UNFURL_HEADERS = {"User-Agent": UNFURL_UA, "Accept": "text/html"}

REQUEST_TIMEOUT = 15.0

# Optional Cloudflare Worker proxy for sites that block Railway IPs (e.g. Makerworld).
# Set CF_FETCH_PROXY_URL and CF_FETCH_PROXY_SECRET in env to enable.
_CF_PROXY_URL = os.environ.get("CF_FETCH_PROXY_URL", "").rstrip("/")
_CF_PROXY_SECRET = os.environ.get("CF_FETCH_PROXY_SECRET", "")


class ImportError_(Exception):
    """Raised when import can't proceed — message is safe to return to the client."""


def detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "makerworld" in host:
        return "makerworld"
    if "printables" in host:
        return "printables"
    if "cults3d" in host or "cults." in host:
        return "cults3d"
    if "thingiverse" in host:
        return "thingiverse"
    return "manual"


# Known model/content platforms worth naming explicitly on "View on X" links.
# Deliberately broader than detect_platform()'s SourcePlatform-enum values above —
# this is display-only, not stored, so it's safe to recognize sites (Patreon,
# MyMiniFactory, Thangs) that aren't first-class import sources.
_DISPLAY_NAMES = {
    "makerworld": "MakerWorld",
    "printables": "Printables",
    "thingiverse": "Thingiverse",
    "cults3d": "Cults3D",
    "myminifactory": "MyMiniFactory",
    "patreon": "Patreon",
    "thangs": "Thangs",
}


def platform_display_name(url: Optional[str]) -> Optional[str]:
    """Human-friendly source name for a "View on X" link. Recognized platforms
    get their proper name; anything else falls back to its bare domain
    ("patreon.com") instead of a vague "the source" — so a brand-new/unlisted
    site still gets a useful, specific label."""
    if not url:
        return None
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return None
    for key, name in _DISPLAY_NAMES.items():
        if key in host:
            return name
    return host[4:] if host.startswith("www.") else host


def _headers_for(platform: str) -> dict:
    return UNFURL_HEADERS if platform == "printables" else BROWSER_HEADERS


def _og(soup: BeautifulSoup, key: str) -> Optional[str]:
    """Read `og:<key>` from either `property=` (standard) or `name=` (Printables)."""
    for attr in ("property", "name"):
        el = soup.find("meta", attrs={attr: f"og:{key}"})
        if el and el.get("content"):
            return el["content"].strip()
    return None


def _title_from_url_slug(url: str) -> Optional[str]:
    """Extract a human-readable title from a URL slug.

    Most model platforms put the title in the URL as kebab-case after a
    numeric ID (Makerworld, Printables) or after a category (Cults3D).
    This is the last-resort signal when the page itself blocks scraping
    or hydrates metadata client-side (Makerworld).

    Examples:
      /en/models/2815747-fruit-trinket-trays-cherry  → "Fruit Trinket Trays Cherry"
      /model/3-josef-prusa-figure-zombie              → "Josef Prusa Figure Zombie"
      /en/3d-model/game/cosplay-g1-megatron           → "Cosplay G1 Megatron"

    Returns None when the slug yields nothing useful.
    """
    path = urlparse(url).path.rstrip("/")
    if not path:
        return None
    last = path.split("/")[-1]
    # Strip a leading numeric ID + dash ("2815747-fruit..." → "fruit...")
    m = re.match(r"^\d+-(.+)$", last)
    if m:
        last = m.group(1)
    # Drop pure-numeric segments (e.g. "/models/2" → "2")
    if last.isdigit():
        return None
    words = [w for w in last.split("-") if w]
    if not words:
        return None
    # Capitalize but preserve all-caps tokens that look intentional (G1, X1C)
    out = []
    for w in words:
        if w.isupper() and len(w) <= 4:
            out.append(w)
        elif re.match(r"^[a-z]\d+[a-z]?$", w, re.I):  # G1, X1C, v2
            out.append(w.upper())
        else:
            out.append(w.capitalize())
    return " ".join(out)


def _clean_title(title: str) -> str:
    """Strip platform site-name suffixes and trailing author attributions.

    Printables og:title is "Model Name by Author | Download free STL | Printables.com".
    We want just "Model Name".
    """
    had_pipe = " | " in title
    pipe = title.find(" | ")
    if pipe != -1:
        title = title[:pipe].strip()
    # Strip " by Author" only when the title had a "|" separator (platform-attribution pattern)
    if had_pipe:
        m = re.match(r"^(.*?)\s+by\s+\S.*$", title, re.IGNORECASE)
        if m and m.group(1).strip():
            title = m.group(1).strip()
    return title


def _extract_designer(soup: BeautifulSoup, title: Optional[str]) -> Optional[str]:
    # JSON-LD author / creator
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            author = node.get("author") or node.get("creator")
            if isinstance(author, dict) and author.get("name"):
                return str(author["name"]).strip()
            if isinstance(author, str) and author.strip():
                return author.strip()

    # Printables packs the designer in the og:title: "Title by Author | …"
    if title:
        m = re.search(r"\bby\s+([^|]+?)(?:\s*\|\s*|$)", title)
        if m:
            return m.group(1).strip()
    return None


def _looks_generic(platform: str, title: Optional[str], description: Optional[str], thumbnail: Optional[str]) -> bool:
    if platform == "makerworld":
        if thumbnail and "og-icon" in thumbnail:
            return True
        if description and "leading 3D printing model community" in description:
            return True
    return False


def _fetch_via_proxy(url: str) -> httpx.Response:
    """Fetch url through the Cloudflare Worker proxy, returning an httpx.Response-like object."""
    proxy_url = _CF_PROXY_URL + "?" + urlencode({"url": url, "token": _CF_PROXY_SECRET})
    with httpx.Client(timeout=REQUEST_TIMEOUT, follow_redirects=True) as c:
        resp = c.get(proxy_url)
    # Surface the original URL from the proxy response header if available
    proxied_url = resp.headers.get("x-proxied-url", url)
    proxied_status = int(resp.headers.get("x-proxied-status", resp.status_code))
    # Patch status_code so downstream error handling sees the real target's status
    resp._proxied_url = proxied_url
    resp._proxied_status = proxied_status
    return resp


# --- Product-image resolver for the print-detail "Items used" cards -----------
# Returns a real product photo for an affiliate item link (og:image / Amazon
# hi-res / Shopify), so items render like the links page (image + title) instead
# of bare text tags. Seeded for the common known links (guaranteed instant, no
# network), best-effort fetch + in-process cache for the rest. Never raises;
# short timeout; safe to call at render time.
_LINK_IMG_SEED = {
    "amazon:B006LW0WDQ": "https://m.media-amazon.com/images/I/71Aiwp41kGL._AC_SL1500_.jpg",
    "amazon:B00N9866QM": "https://m.media-amazon.com/images/I/616s+o+k4KL._AC_SL1500_.jpg",
    "amazon:B08BZ972B5": "https://m.media-amazon.com/images/I/71Js9os90VL._AC_SL1500_.jpg",
    "pluggedin3d.com/stereo": "https://www.up2stream.net/cdn/shop/files/2.1_amplifier.jpg?v=1755659613",
}
_link_img_cache: dict = {}


def _norm_url_key(url: str) -> str:
    u = (url or "").split("?")[0].strip().lower()
    for p in ("https://", "http://"):
        if u.startswith(p):
            u = u[len(p):]
    if u.startswith("www."):
        u = u[4:]
    return u.rstrip("/")


def _link_img_key(url: str) -> str:
    try:
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if "amazon" in host or "amzn" in host:
        m = re.search(r"/(?:dp|gp/product|gp/aw/d|product)/([A-Z0-9]{10})", url or "", re.I)
        if m:
            return "amazon:" + m.group(1).upper()
    return _norm_url_key(url)


def _thumb_size(img: Optional[str]) -> Optional[str]:
    if not img:
        return img
    if "media-amazon.com" in img or "ssl-images-amazon" in img:
        return re.sub(r"\._[A-Za-z0-9,_\-]+_\.jpg", "._AC_SL320_.jpg", img)
    if "/cdn/shop/" in img:  # Shopify product CDN
        return img.split("?")[0] + "?width=320"
    return img


def _og_image(body: Optional[str]) -> Optional[str]:
    for pat in (
        r'property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)',
        r'content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'"hiRes":"(https://[^"]+\.jpg)"',
        r'"large":"(https://[^"]+\.jpg)"',
    ):
        m = re.search(pat, body or "")
        if m:
            return m.group(1).replace("&amp;", "&")
    return None


def resolve_link_image(url: str) -> Optional[str]:
    if not url:
        return None
    key = _link_img_key(url)
    if key in _LINK_IMG_SEED:
        return _thumb_size(_LINK_IMG_SEED[key])
    if key in _link_img_cache:
        return _link_img_cache[key] or None
    img = None
    try:
        try:
            r = safe_get(url, headers=BROWSER_HEADERS, timeout=6.0)
            if getattr(r, "status_code", 500) < 400:
                img = _og_image(r.text)
        except Exception:
            img = None
        if not img and _CF_PROXY_URL:
            try:
                r = _fetch_via_proxy(url)
                if getattr(r, "_proxied_status", getattr(r, "status_code", 500)) < 400:
                    img = _og_image(r.text)
            except Exception:
                img = None
    except Exception:
        img = None
    # Reject obvious site logos (e.g. a Shopify homepage og:image is the brand logo).
    if img and "logo" in img.rsplit("/", 1)[-1].lower():
        img = None
    img = _thumb_size(img) if img else None
    _link_img_cache[key] = img or ""
    return img


def _makerworld_model_id(url: str) -> Optional[str]:
    """Pull the numeric model id from a Makerworld URL (/[locale/]models/<id>-<slug>)."""
    m = re.search(r"/models/(\d+)", urlparse(url).path)
    return m.group(1) if m else None


def canonical_model_url(url: str) -> Optional[str]:
    """A stable per-model dedup key derived from the URL path only (no network),
    so the same model shared via different slug / query / fragment / locale variants
    collapses to one key. Returns e.g. "makerworld:1150715", or None when no stable
    id can be found (caller then falls back to exact-URL matching)."""
    try:
        parsed = urlparse(url or "")
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if "makerworld" in host:
        m = re.search(r"/models/(\d+)", path)
        return f"makerworld:{m.group(1)}" if m else None
    if "printables" in host:
        m = re.search(r"/model/(\d+)", path)
        return f"printables:{m.group(1)}" if m else None
    if "thingiverse" in host:
        m = re.search(r"thing:(\d+)", path)
        return f"thingiverse:{m.group(1)}" if m else None
    if "cults3d" in host or "cults." in host:
        # Cults uses a slug, not a numeric id. Drop locale segments (2-letter) and
        # key on the final path segment (the design slug).
        segs = [seg for seg in path.split("/") if seg and not re.fullmatch(r"[a-z]{2}", seg)]
        return f"cults3d:{segs[-1].lower()}" if segs else None
    return None


def _fetch_json(url: str, use_proxy: bool):
    """Fetch a JSON endpoint (optionally via the CF proxy). Returns (status, parsed_or_None)."""
    if use_proxy:
        r = _fetch_via_proxy(url)
        status = getattr(r, "_proxied_status", r.status_code)
    else:
        r = safe_get(url, headers={**BROWSER_HEADERS, "Accept": "application/json"},
                     timeout=REQUEST_TIMEOUT)
        status = r.status_code
    if status >= 400:
        return status, None
    try:
        return status, json.loads(r.text)
    except Exception:
        return status, None


def _validate_thumbnail(url: str) -> Optional[str]:
    """HEAD-check a thumbnail. Drop only on a definitive 4xx/5xx from the CDN
    (e.g. Makerworld returns 503 for very recently uploaded model covers).
    Fail *open* on network errors — the server's HEAD can be flaky where the
    end-user's browser will still load the CDN image fine."""
    try:
        head = safe_head(url, timeout=5.0)
        if head.status_code >= 400:
            logger.info("makerworld cover CDN %s — skipping %s", head.status_code, url[:80])
            return None
    except UnsafeURLError:
        logger.info("dropping non-public thumbnail url %s", (url or "")[:80])
        return None
    except Exception:
        pass
    return url


def _extract_makerworld_api(url: str, use_proxy: bool) -> Optional[dict]:
    """Makerworld hydrates its HTML client-side and 403s server-side scrapers, so
    og: tags never arrive. Its public design API, however, returns the real title,
    cover image and designer as JSON. Prefer it; callers fall back to the HTML/slug
    path if this returns None."""
    mid = _makerworld_model_id(url)
    if not mid:
        return None
    api = f"https://makerworld.com/api/v1/design-service/design/{mid}"
    try:
        status, data = _fetch_json(api, use_proxy)
    except (httpx.RequestError, UnsafeURLError) as e:
        logger.warning("makerworld api fetch failed for id=%s: %s", mid, e)
        return None
    logger.info("makerworld api fetch: id=%s status=%s ok=%s", mid, status, bool(data))
    if not isinstance(data, dict):
        return None
    title = (data.get("title") or "").strip()
    if not title:
        return None
    cover = (data.get("coverUrl") or "").strip() or None
    if cover:
        cover = _validate_thumbnail(cover)
    creator = data.get("designCreator")
    designer = None
    if isinstance(creator, dict):
        designer = (creator.get("name") or "").strip() or None
    return {
        "platform": "makerworld",
        "title": _clean_title(title),
        "designer": designer,
        "thumbnail_url": cover,
        "source_url": url,
    }


def _extract(url: str) -> dict:
    """Fetch and parse a model URL.

    Returns a dict with keys: platform, title, designer, thumbnail_url, source_url.
    Raises ImportError_ when extraction fails in a way the client should surface.
    """
    if not url or not url.startswith(("http://", "https://")):
        raise ImportError_("Provide a full http(s) URL")
    try:
        assert_public_url(url)
    except UnsafeURLError as e:
        raise ImportError_(str(e))

    platform = detect_platform(url)
    use_proxy = platform == "makerworld" and bool(_CF_PROXY_URL and _CF_PROXY_SECRET)

    # Makerworld: the HTML is JS-hydrated and 403s scrapers (even through the proxy),
    # so prefer the public design API which returns title + cover + designer as JSON.
    # Falls through to the legacy HTML/slug path if the API is unavailable.
    if platform == "makerworld":
        api_result = _extract_makerworld_api(url, use_proxy)
        if api_result:
            return api_result

    try:
        if use_proxy:
            r = _fetch_via_proxy(url)
            effective_url = getattr(r, "_proxied_url", url)
            effective_status = getattr(r, "_proxied_status", r.status_code)
            logger.info("makerworld proxy fetch: status=%s url=%s", effective_status, effective_url)
        else:
            r = safe_get(url, headers=_headers_for(platform), timeout=REQUEST_TIMEOUT)
            effective_url = str(r.url)
            effective_status = r.status_code
    except UnsafeURLError as e:
        raise ImportError_(str(e))
    except httpx.RequestError as e:
        logger.warning("import fetch failed for %s: %s", url, e)
        # Even with a network failure we can sometimes salvage a title from the URL slug.
        slug_title = _title_from_url_slug(url)
        if slug_title:
            return {
                "platform": platform, "title": slug_title, "designer": None,
                "thumbnail_url": None, "source_url": url, "partial": True,
            }
        raise ImportError_("Could not reach that URL")

    if effective_status >= 400:
        # Source blocked us (Cloudflare / Railway IP rep / etc). Try the slug.
        slug_title = _title_from_url_slug(effective_url)
        if slug_title:
            return {
                "platform": platform, "title": slug_title, "designer": None,
                "thumbnail_url": None, "source_url": effective_url, "partial": True,
            }
        if platform == "makerworld":
            raise ImportError_(
                "Makerworld blocks server-side imports — paste the title and photo manually for now"
            )
        raise ImportError_(f"Source returned {effective_status} — try a different URL or paste manually")

    soup = BeautifulSoup(r.text, "html.parser")
    title = _og(soup, "title")
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
    description = _og(soup, "description")
    thumbnail = _og(soup, "image")
    # Makerworld CDN sometimes returns 503 for thumbnails of very recently uploaded models.
    # Validate before storing so we don't save a broken URL.
    if thumbnail and platform == "makerworld":
        try:
            head = safe_head(thumbnail, timeout=5.0)
            if head.status_code >= 400:
                logger.info("makerworld thumbnail CDN %s for %s — skipping", head.status_code, thumbnail[:80])
                thumbnail = None
        except Exception:
            # Includes UnsafeURLError — a non-public og:image is dropped, not fetched.
            thumbnail = None
    designer = _extract_designer(soup, title)  # uses raw title to pull "by Author" attribution
    if title:
        title = _clean_title(title)
    # Strip Makerworld's " - Free/Paid 3D Print Model - MakerWorld" suffix
    if platform == "makerworld" and title:
        m = re.match(r"^(.*?)\s+-\s+(?:Free|Paid)\s+3D Print Model\b", title)
        if m and m.group(1).strip():
            title = m.group(1).strip()

    if _looks_generic(platform, title, description, thumbnail):
        # Page metadata is JS-hydrated. Salvage the title from the URL slug if possible.
        slug_title = _title_from_url_slug(effective_url)
        if slug_title:
            return {
                "platform": platform,
                "title": slug_title,
                "designer": None,
                "thumbnail_url": None,
                "source_url": effective_url,
                "partial": True,
            }
        raise ImportError_(
            "That page doesn't expose metadata to scrapers — paste the title and photo manually "
            "(or use the Chrome extension which reads the rendered page)"
        )

    if not title:
        # Last-ditch: try the slug
        slug_title = _title_from_url_slug(effective_url)
        if slug_title:
            return {
                "platform": platform,
                "title": slug_title,
                "designer": None,
                "thumbnail_url": thumbnail,
                "source_url": effective_url,
                "partial": True,
            }
        raise ImportError_("No title found at that URL")

    return {
        "platform": platform,
        "title": title.strip(),
        "designer": designer,
        "thumbnail_url": thumbnail,
        "source_url": effective_url,
        "partial": False,
    }


def extract(url: str) -> dict:
    """Public entry: same as _extract, but failed imports are logged as
    `import_failed` events (by host) so broken importers show up in metrics."""
    try:
        return _extract(url)
    except ImportError_ as e:
        try:
            from urllib.parse import urlparse
            from events import track
            track(None, "import_failed", kind="model", host=(urlparse(url).hostname or "")[:80], reason=str(e)[:120])
        except Exception:
            pass
        raise
