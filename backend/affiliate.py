"""Affiliate-link rewriter for filament source URLs.

Bare URLs are stored in the DB — tags are injected at click-time by the
`/dashboard/filaments/{id}/buy` redirector. That keeps us aligned with
Amazon Associates' ToS (which prohibits long-term storage of affiliate-
tagged links outside their API) and lets us swap tags later without a
data migration.

Tags come from env vars. An empty/unset tag means "redirect to the bare
URL" — useful before Cam has signed up for a given affiliate program.

Direct affiliate programs (appends ?param=tag to the product URL):
  AMAZON_AFFILIATE_TAG          Amazon Associates tracking id (e.g. "printshelf-20")
  BAMBU_AFFILIATE_REF           Bambu Lab Store referral code
  POLYMAKER_AFFILIATE_REF       Polymaker (Superfiliate) ref token, e.g. "superfiliate-PLUGGEDIN3D"
  SUNLU_AFFILIATE_REF           SUNLU sca_ref token (e.g. "9625568.zGmL14Ga1b")

Impact network programs (appends irpid + attribution flags to product URL):
  FLASHFORGE_IMPACT_PID         FlashForge Impact publisher ID (7371845)

Awin network programs (wraps product URL in Awin redirect):
  AWIN_AFFILIATE_ID             Your Awin publisher ID (shared across all Awin merchants)
  ANYCUBIC_AWIN_MERCHANT_ID     Anycubic's Awin merchant ID (129417 — US programme,
                                    joined/Active 2026-08-31; replaced old 69360)
  CREALITY_AWIN_MERCHANT_ID     Creality Official Store's Awin merchant ID (97013 —
                                    joined/Active 2026-08-31)
  MATTERHACKERS_AWIN_MERCHANT_ID   MatterHackers' Awin merchant ID (97427) — MatterHackers has
                                    no direct program; it's run through Awin, same as Anycubic.
  ESUN_AWIN_MERCHANT_ID         eSUN official store's Awin merchant ID (99267) — approved 7/30,
                                    run through Awin (no direct eSUN affiliate program exists).

Shopify Collabs programs (rewrites product URL to a /discount/<code>?redirect=<path> link):
  WEST3D_COLLABS_CODE           West3D discount/attribution code (PLUGGEDIN3D) — approved 8/10.
                                    Attribution is discount-code-based: the link applies the code
                                    (which credits the affiliate) then redirects to the product.
"""
import os
import re
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

from filament_import_service import detect_store

# Domains from which Print Links are accepted. Only supported affiliate
# stores — ensures every saved link gets a tag and prevents spam/off-topic links.
_ALLOWED_LINK_DOMAINS: frozenset[str] = frozenset({
    "www.amazon.com", "amazon.com", "amzn.to", "a.co",
    "us.biqu.equipment", "biqu.equipment",
    "us.elegoo.com", "elegoo.com", "www.elegoo.com",
    "mintion.net", "www.mintion.net",
    "us.store.bambulab.com", "eu.store.bambulab.com", "store.bambulab.com",
    "us.polymaker.com", "polymaker.com", "shop.polymaker.com",
    "store.anycubic.com",
    "store.creality.com", "www.creality.com", "creality.com",
    "www.matterhackers.com", "matterhackers.com",
    "store.sunlu.com", "www.sunlu.com", "sunlu.com",
    "www.flashforge.com", "flashforge.com",
    "esun3dstore.com", "www.esun3dstore.com", "esun3d.com", "www.esun3d.com",
    "west3d.com", "www.west3d.com",
    # Up2Stream / Arylic — DIY-audio affiliate partner (code PLUGGEDIN3D, 15% off).
    # pluggedin3d.com = PluggedIn3D's own vanity-redirect domain; e.g. /stereo 302s
    # through the tracked links.pluggedin3d.com/go/ counter to the Up2Stream affiliate.
    "up2stream.net", "www.up2stream.net", "arylic.com", "www.arylic.com",
    "pluggedin3d.com", "www.pluggedin3d.com",
})


def is_allowed_link_domain(url: str) -> bool:
    """Return True if url is from a supported affiliate store."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
        return host in _ALLOWED_LINK_DOMAINS
    except Exception:
        return False


_AWIN_BASE = "https://www.awin1.com/cread.php"

# Awin network merchants: store → env var holding that merchant's Awin ID.
# The publisher (affiliate) ID is shared — read once from AWIN_AFFILIATE_ID.
_AWIN_MERCHANT = {
    "anycubic": "ANYCUBIC_AWIN_MERCHANT_ID",
    "creality": "CREALITY_AWIN_MERCHANT_ID",
    "matterhackers": "MATTERHACKERS_AWIN_MERCHANT_ID",
    "esun": "ESUN_AWIN_MERCHANT_ID",
    # 2026-12-03: joined Awin programmes that were never wired (BIQU is the one
    # that has actually paid: 39 sales / $340 in a year).
    "elegoo": "ELEGOO_AWIN_MERCHANT_ID",
    "biqu": "BIQU_AWIN_MERCHANT_ID",
    "mintion": "MINTION_AWIN_MERCHANT_ID",
}

# Shopify Collabs merchants: store → (env_var holding the discount/attribution code,
# store base URL). Attribution is the discount code — the buy link rewrites the product
# URL to `<base>/discount/<code>?redirect=<path+query>`, which applies the code (crediting
# the affiliate) then 302s to the product. Verified live 2026-08-10.
_SHOPIFY_COLLABS = {
    "west3d": ("WEST3D_COLLABS_CODE", "https://west3d.com"),
}

# Impact network merchants: store → env var holding the publisher ID (irpid).
# Static params (irgwc, afsrc, utm_source) appended alongside irpid.
# irclickid is skipped — Impact falls back to cookie-based attribution.
_IMPACT_MERCHANT = {
    "flashforge": "FLASHFORGE_IMPACT_PID",
}

# Direct affiliate programs: store → (env_var, query_param_name).
# MatterHackers is NOT here — it's an Awin merchant (see _AWIN_MERCHANT).
_STORE_TAG = {
    "amazon":    ("AMAZON_AFFILIATE_TAG", "tag"),
    "bambu":     ("BAMBU_AFFILIATE_REF", "ref"),
    "polymaker": ("POLYMAKER_AFFILIATE_REF", "ref"),
    "sunlu":     ("SUNLU_AFFILIATE_REF", "sca_ref"),
}


def _impact_url(url: str, pid: str) -> str:
    _IMPACT_PARAMS = {"irpid", "irgwc", "afsrc", "utm_source"}
    parsed = urlparse(url)
    pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if k not in _IMPACT_PARAMS]
    pairs += [("irpid", pid), ("irgwc", "1"), ("afsrc", "1"), ("utm_source", "impact")]
    return urlunparse(parsed._replace(query=urlencode(pairs)))


def _shopify_collabs_url(url: str, base: str, code: str) -> str:
    parsed = urlparse(url)
    redirect = parsed.path or "/"
    if parsed.query:
        redirect += "?" + parsed.query
    return f"{base}/discount/{code}?redirect={quote_plus(redirect)}"


def _awin_url(destination: str, merchant_id: str) -> str:
    affiliate_id = (os.environ.get("AWIN_AFFILIATE_ID") or "").strip()
    if not affiliate_id:
        return destination
    return f"{_AWIN_BASE}?awinmid={merchant_id}&awinaffid={affiliate_id}&ued={quote_plus(destination)}"


def _tag_for(store: str) -> tuple[str, str] | None:
    spec = _STORE_TAG.get(store)
    if spec is None:
        return None
    env_var, param = spec
    tag = (os.environ.get(env_var) or "").strip()
    if not tag:
        return None
    return param, tag


def apply_affiliate(url: str) -> str:
    """Return `url` with the appropriate affiliate tag added (or replaced).

    No-ops when:
      - the URL isn't from a known store
      - no affiliate env var is set for that store
      - the URL is malformed
    """
    if not url or not url.startswith(("http://", "https://")):
        return url
    if (urlparse(url).hostname or "").lower().endswith("awin1.com"):
        return url  # already an Awin link; detect_store unwraps it, don't wrap twice
    store = detect_store(url)

    # Impact network: append irpid + static attribution flags.
    impact_env = _IMPACT_MERCHANT.get(store)
    if impact_env:
        pid = (os.environ.get(impact_env) or "").strip()
        if pid:
            return _impact_url(url, pid)
        return url

    # Shopify Collabs: rewrite to a discount-redirect link.
    collab = _SHOPIFY_COLLABS.get(store)
    if collab:
        env_var, base = collab
        code = (os.environ.get(env_var) or "").strip()
        if code:
            return _shopify_collabs_url(url, base, code)
        return url

    # Bambu Lab's Awin programme (46345) is PENDING as of 2026-12-03. The day it
    # approves, setting BAMBU_AWIN_MERCHANT_ID=46345 switches Bambu links to it.
    if store == "bambu":
        bambu_awin = (os.environ.get("BAMBU_AWIN_MERCHANT_ID") or "").strip()
        if bambu_awin:
            return _awin_url(url, bambu_awin)

    # Awin network: wrap the URL in an Awin redirect.
    merchant_env = _AWIN_MERCHANT.get(store)
    if merchant_env:
        merchant_id = (os.environ.get(merchant_env) or "").strip()
        if merchant_id:
            return _awin_url(url, merchant_id)
        return url

    # Direct programs: append ?param=tag.
    spec = _tag_for(store)
    if spec is None:
        return url
    param, tag = spec
    parsed = urlparse(url)
    # Replace any existing value for this param so we never double up.
    pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != param]
    pairs.append((param, tag))
    return urlunparse(parsed._replace(query=urlencode(pairs)))


# Brand → store-search URL template ({q} = URL-encoded query). Buy-link fallback
# for filaments with no exact product URL. Substring-matched against the brand
# (spaces stripped) so "Bambu Lab"/"BAMBULAB" → bambu, "Matter Hackers" → mh.
# Search paths verified live (2026-06-27).
_BRAND_SEARCH: list[tuple[str, str]] = [
    ("bambu",         "https://us.store.bambulab.com/search?q={q}"),
    ("polyterra",     "https://us.polymaker.com/search?q={q}"),
    ("polylite",      "https://us.polymaker.com/search?q={q}"),
    ("panchroma",     "https://us.polymaker.com/search?q={q}"),
    ("polymaker",     "https://us.polymaker.com/search?q={q}"),
    ("sunlu",         "https://store.sunlu.com/search?q={q}"),
    ("anycubic",      "https://store.anycubic.com/search?q={q}"),
    ("creality",      "https://store.creality.com/search?q={q}"),
    ("matterhackers", "https://www.matterhackers.com/store/c?q={q}"),
    ("flashforge",    "https://www.flashforge.com/search?q={q}"),
    ("esun",          "https://esun3dstore.com/search?q={q}"),
    ("west3d",        "https://west3d.com/search?q={q}"),
    ("elegoo",        "https://us.elegoo.com/search?q={q}"),
    ("biqu",          "https://biqu.equipment/search?q={q}"),
]


def _search_query(*parts: str) -> str:
    """Build a store-search query from catalog fields. Cleans what catalog names
    drag in (2026-12-03 audit): SKU codes like '(30403)', '·' separators and
    repeated words ('PLA Matte Matte', 'PETG PETG Basic') that hurt search hits."""
    text = " ".join(p.strip() for p in parts if p and p.strip())
    text = re.sub(r"\(\s*[A-Za-z]?\d{3,}\s*\)", " ", text)
    text = text.replace("·", " ").replace("|", " ")
    words, seen = [], set()
    for w in text.split():
        k = w.lower().strip(",.-")
        if not k or k in seen:
            continue
        seen.add(k)
        words.append(w.strip(",-"))
    return quote_plus(" ".join(words))


def _bambu_to_amazon(brand: str) -> bool:
    """Bambu's own affiliate program (via Sovrn) is still unapproved, so every
    Bambu link that goes to bambulab.com earns $0. Until BAMBU_AFFILIATE_REF is
    set, route Bambu filament buy-links to an Amazon search instead — Amazon
    carries Bambu filament + printers and pays via AMAZON_AFFILIATE_TAG
    (printshelf-20), and each sale also counts toward Associates' order floor.
    Auto-reverts to bambulab.com the moment BAMBU_AFFILIATE_REF is configured.
    """
    key = (brand or "").lower().replace(" ", "")
    has_bambu_program = bool((os.environ.get("BAMBU_AFFILIATE_REF") or "").strip()
                             or (os.environ.get("BAMBU_AWIN_MERCHANT_ID") or "").strip())
    return "bambu" in key and not has_bambu_program


def store_search_url(brand: str, material: str = "", color: str = "", finish: str = "") -> str | None:
    """Affiliate-tagged 'Buy' link for a filament with no product URL.

    Searches the brand's own store for the material/finish/color; brands with no
    dedicated store fall back to an Amazon search (which carries ~every brand).
    Returns None only when the brand is blank. The affiliate tag is applied via
    apply_affiliate, so the link works bare today and monetizes once the ref is set.
    """
    brand = (brand or "").strip()
    if not brand:
        return None
    key = brand.lower().replace(" ", "")
    # Bambu earns nothing on its own store until Sovrn approves → send to Amazon.
    if not _bambu_to_amazon(brand):
        for needle, tmpl in _BRAND_SEARCH:
            if needle in key:
                bare = tmpl.format(q=_search_query(material, finish, color))
                tagged = apply_affiliate(bare)
                if tagged != bare:
                    return tagged
                # Store's affiliate ref isn't configured: an untagged store link
                # earns nothing, so use the tagged Amazon search below instead.
                break
    # Catch-all (incl. Bambu fallback): no monetized store → Amazon search.
    return apply_affiliate("https://www.amazon.com/s?k=" + _search_query(brand, material, finish, color))


def filament_buy_url(
    brand: str = "", material: str = "", color: str = "", finish: str = "", source_url: str = "",
) -> str | None:
    """Best Buy URL for a filament: its product URL (affiliate-tagged) if present,
    otherwise a store-search fallback by brand. None when neither is available."""
    # Bambu product URLs point at bambulab.com and earn $0 while Sovrn is pending;
    # ignore the bare source_url and send the click to a tagged Amazon search.
    # Only send shoppers to a saved product URL on a known store; anything else
    # (free-text field) would make /buy an open redirect.
    if source_url and is_allowed_link_domain(source_url) and not _bambu_to_amazon(brand):
        return apply_affiliate(source_url)
    return store_search_url(brand, material, color, finish)


def program_status() -> list[dict]:
    """Which stores currently have a live affiliate tag/ref configured (env vars
    set) vs. which redirect bare — used by /admin to show whether clicks are
    actually monetized, since we have no revenue API to query directly."""
    rows = []
    for store, (env_var, _param) in _STORE_TAG.items():
        rows.append({
            "store": store, "env_var": env_var,
            "configured": bool((os.environ.get(env_var) or "").strip()),
        })
    awin_id_set = bool((os.environ.get("AWIN_AFFILIATE_ID") or "").strip())
    for store, env_var in _AWIN_MERCHANT.items():
        rows.append({
            "store": store, "env_var": f"AWIN_AFFILIATE_ID + {env_var}",
            "configured": awin_id_set and bool((os.environ.get(env_var) or "").strip()),
        })
    for store, env_var in _IMPACT_MERCHANT.items():
        rows.append({
            "store": store, "env_var": env_var,
            "configured": bool((os.environ.get(env_var) or "").strip()),
        })
    for store, (env_var, _base) in _SHOPIFY_COLLABS.items():
        rows.append({
            "store": store, "env_var": env_var,
            "configured": bool((os.environ.get(env_var) or "").strip()),
        })
    return sorted(rows, key=lambda r: r["store"])


def build_preview_catalog(db, exclude_keys=None, buy_base="/preview/buy", limit=200):
    """Community-sourced buyable-filament catalog for the preview studio: the
    distinct (brand, material, finish, color_name, color_hex) across ALL users'
    filaments, deduped, excluding `exclude_keys` (e.g. the viewer's own), each
    with a `buyUrl` pointing at a tracked store-search redirector. Shared by the
    dashboard studio and the public /preview demo."""
    from models import Filament
    exclude_keys = exclude_keys or set()
    rows = (
        db.query(Filament.brand, Filament.material, Filament.finish, Filament.color_name, Filament.color_hex)
        .filter((Filament.color_hex.isnot(None)) | (Filament.color_name.isnot(None)))
        .distinct().all()
    )
    seen, catalog = set(), []
    for brand, material, finish, color_name, color_hex in rows:
        key = (brand.lower(), material.lower(), (finish or "").lower(), (color_name or "").lower())
        if key in seen or key in exclude_keys:
            continue
        seen.add(key)
        catalog.append({
            "brand": brand, "material": material, "finish": finish or "",
            "color_hex": color_hex or "", "color_name": color_name or "",
            "buyUrl": buy_base + "?" + urlencode(
                {"brand": brand, "material": material, "color": color_name or "", "finish": finish or ""}),
        })
    catalog.sort(key=lambda c: (c["brand"].lower(), c["material"].lower(), c["color_name"].lower()))
    return catalog[:limit]
