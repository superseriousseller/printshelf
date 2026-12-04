"""Web dashboard CRUD — server-rendered Jinja UI for printers, filaments, prints.

All endpoints require an authenticated session cookie. No JS framework;
forms POST → server redirects → page re-renders. Photo upload + URL import
are wired in subsequent tasks.
"""
import csv
import io
from urllib.parse import urlencode
import json
import os
from datetime import date, datetime

import httpx
import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import nullslast, or_
from sqlalchemy.orm import Session

from auth import SESSION_COOKIE_NAME, filament_preview_enabled, get_current_user_web_optional, instruments_index_enabled
from limits import enforce_collection_limit, enforce_filament_limit, enforce_print_limit
from models import (
    AffiliateClick,
    Collection,
    CollectionPrint,
    Filament,
    FilamentStatus,
    Follow,
    Print,
    PrintLink,
    PrintStatus,
    PRINT_CATEGORIES,
    VALID_PRINT_CATEGORIES,
    Printer,
    SourcePlatform,
    User,
    get_db,
)
from email_service import send_feed_notification
from import_service import ImportError_, extract as extract_url
from filament_import_service import extract as extract_filament_url
from affiliate import apply_affiliate, build_preview_catalog, filament_buy_url, is_allowed_link_domain, store_search_url
from models import ImportCache
from routes.billing import cancel_user_subscription
from click_log import record_click
from net_guard import safe_get
from storage import MAX_UPLOAD_BYTES, UploadError, delete_image, upload_image

_log = logging.getLogger(__name__)
_IMPORT_CACHE_TTL_DAYS = 14

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(_BACKEND_DIR, "templates"))


# Expose the feature flag to this router's templates (sidebar nav / studio).
templates.env.globals["filament_preview_enabled"] = filament_preview_enabled
templates.env.globals["instruments_index_enabled"] = instruments_index_enabled


def _require_user(user: Optional[User]) -> Optional[RedirectResponse]:
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return None


def _ctx(user: User, db: Optional[Session] = None, **extra) -> dict:
    base = {"current_user": user, "user": user, **extra}
    if db is not None:
        # Badge matches the "All" tab the Prints nav link lands on (queued + printed),
        # not just the printed subset — otherwise the count undershoots the list shown.
        base["sidebar_prints"] = db.query(Print).filter(Print.user_id == user.id).count()
        base["sidebar_queue"] = db.query(Print).filter(Print.user_id == user.id, Print.queued == True).count()  # noqa: E712
        base["sidebar_filaments"] = db.query(Filament).filter(Filament.user_id == user.id).count()
        base["sidebar_collections"] = db.query(Collection).filter(Collection.user_id == user.id).count()
        base["sidebar_printers"] = db.query(Printer).filter(Printer.user_id == user.id).count()
    return base


def _parse_int_list(raw: list[str]) -> list[int]:
    out = []
    for v in raw:
        v = (v or "").strip()
        if not v:
            continue
        try:
            out.append(int(v))
        except ValueError:
            continue
    return out


def _parse_date(s: str) -> Optional[date]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _parse_float(s: str) -> Optional[float]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def _parse_int(s: str, min_val: Optional[int] = None, max_val: Optional[int] = None) -> Optional[int]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        v = int(s)
        if min_val is not None and v < min_val:
            return None
        if max_val is not None and v > max_val:
            return None
        return v
    except ValueError:
        return None


def _parse_supports(s: str) -> Optional[bool]:
    if s == "yes":
        return True
    if s == "no":
        return False
    return None


def _normalize_hex(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = value.strip()
    if not v:
        return None
    return v if v.startswith("#") else f"#{v}"


# ============== Queue redirect ==============

@router.get("/queue")
def queue_redirect():
    return RedirectResponse(url="/dashboard/prints?queued=true", status_code=301)


# ============== Printers ==============

_POSTPROCESS_SCRIPT = os.path.join(os.path.dirname(_BACKEND_DIR), "tools", "printshelf_postprocess.py")


@router.get("/connect", response_class=HTMLResponse)
def connect_slicer(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Setup page: download the personalized post-processing script + instructions."""
    if (r := _require_user(user)) is not None:
        return r
    base = os.environ.get("APP_URL", "https://printshelf.app").rstrip("/")
    return templates.TemplateResponse(
        request, "dashboard/connect.html",
        _ctx(user, db=db, api_key=user.api_key, base_url=base,
             slicer_public=bool((user.socials or {}).get("_slicer_public"))),
    )


@router.post("/connect/visibility")
def connect_visibility(
    auto_public: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Save whether auto-logged (slicer) prints go straight to the public profile.
    Stored on the account so it applies to every slice with no script re-download."""
    if (r := _require_user(user)) is not None:
        return r
    soc = dict(user.socials or {})
    if str(auto_public).lower() in {"1", "true", "yes", "on"}:
        soc["_slicer_public"] = True
    else:
        soc.pop("_slicer_public", None)
    user.socials = soc or None
    db.commit()
    return RedirectResponse("/dashboard/connect", status_code=303)


@router.get("/connect/printshelf_postprocess.py")
def download_postprocess(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
):
    """Serve the post-processing script with the user's API key + base URL baked in."""
    if (r := _require_user(user)) is not None:
        return r
    try:
        with open(_POSTPROCESS_SCRIPT) as fh:
            script = fh.read()
    except OSError:
        _log.exception("post-process script missing at %s", _POSTPROCESS_SCRIPT)
        raise HTTPException(status_code=500, detail="Script temporarily unavailable")
    base = os.environ.get("APP_URL", "https://printshelf.app").rstrip("/")
    script = script.replace("__PRINTSHELF_API_KEY__", user.api_key).replace(
        "__PRINTSHELF_BASE_URL__", base)
    return Response(
        content=script, media_type="text/x-python",
        headers={"Content-Disposition": 'attachment; filename="printshelf_postprocess.py"'},
    )


_SHORTCUT_FILE = os.path.join(_BACKEND_DIR, "static", "shortcuts", "PrintShelf.shortcut")


@router.get("/connect/PrintShelf.shortcut")
def download_shortcut():
    """Serve the signed iOS 'Add to PrintShelf' share-sheet shortcut (keyless — auth
    is the browser session via /share, so the file is identical for every user)."""
    try:
        with open(_SHORTCUT_FILE, "rb") as fh:
            blob = fh.read()
    except OSError:
        _log.exception("shortcut file missing at %s", _SHORTCUT_FILE)
        raise HTTPException(status_code=500, detail="Shortcut temporarily unavailable")
    return Response(
        content=blob, media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="PrintShelf.shortcut"'},
    )


@router.get("/printers", response_class=HTMLResponse)
def list_printers(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    printers = (
        db.query(Printer).filter(Printer.user_id == user.id)
        .order_by(Printer.created_at.desc()).all()
    )
    return templates.TemplateResponse(
        request, "dashboard/printers_list.html",
        _ctx(user, db=db, printers=printers),
    )


@router.get("/printers/new", response_class=HTMLResponse)
def new_printer(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    return templates.TemplateResponse(
        request, "dashboard/printer_form.html",
        _ctx(user, db=db, printer=None, errors=[], values={}),
    )


@router.post("/printers")
def create_printer(
    request: Request,
    name: str = Form(...),
    brand: str = Form(""),
    model: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    if not name.strip():
        return templates.TemplateResponse(
            request, "dashboard/printer_form.html",
            _ctx(user, db=db, printer=None, errors=["Name is required."], values={"name": name, "brand": brand, "model": model}),
            status_code=400,
        )
    p = Printer(user_id=user.id, name=name.strip(), brand=brand.strip() or None, model=model.strip() or None, created_via="web")
    db.add(p)
    db.commit()
    return RedirectResponse("/dashboard/printers", status_code=303)


@router.get("/printers/{printer_id}/edit", response_class=HTMLResponse)
def edit_printer(
    request: Request,
    printer_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Printer).filter(Printer.id == printer_id, Printer.user_id == user.id).first()
    if p is None:
        return RedirectResponse("/dashboard/printers", status_code=303)
    return templates.TemplateResponse(
        request, "dashboard/printer_form.html",
        _ctx(user, db=db, printer=p, errors=[], values={"name": p.name, "brand": p.brand or "", "model": p.model or ""}),
    )


@router.post("/printers/{printer_id}")
def update_printer(
    request: Request,
    printer_id: int,
    name: str = Form(...),
    brand: str = Form(""),
    model: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Printer).filter(Printer.id == printer_id, Printer.user_id == user.id).first()
    if p is None:
        return RedirectResponse("/dashboard/printers", status_code=303)
    if not name.strip():
        return templates.TemplateResponse(
            request, "dashboard/printer_form.html",
            _ctx(user, db=db, printer=p, errors=["Name is required."], values={"name": name, "brand": brand, "model": model}),
            status_code=400,
        )
    p.name = name.strip()
    p.brand = brand.strip() or None
    p.model = model.strip() or None
    db.commit()
    return RedirectResponse("/dashboard/printers", status_code=303)


@router.post("/printers/{printer_id}/delete")
def delete_printer(
    printer_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Printer).filter(Printer.id == printer_id, Printer.user_id == user.id).first()
    if p is not None:
        db.delete(p)
        db.commit()
    return RedirectResponse("/dashboard/printers", status_code=303)


# ============== Filaments ==============

@router.get("/filaments", response_class=HTMLResponse)
def list_filaments(
    request: Request,
    cap: Optional[str] = None,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    filaments = (
        db.query(Filament).filter(Filament.user_id == user.id)
        .order_by(Filament.created_at.desc()).all()
    )
    return templates.TemplateResponse(
        request, "dashboard/filaments_list.html",
        _ctx(user, db=db, filaments=filaments, statuses=[s.value for s in FilamentStatus], cap_hit=cap == "1"),
    )


def _filament_form_ctx(user: User, db: Optional[Session], filament: Optional[Filament], errors: list, values: dict) -> dict:
    return _ctx(
        user,
        db=db,
        filament=filament,
        errors=errors,
        values=values,
        statuses=[s.value for s in FilamentStatus],
    )


@router.get("/filaments/new", response_class=HTMLResponse)
def new_filament(
    request: Request,
    import_url: Optional[str] = None,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    defaults: dict = {"diameter": "1.75", "status": "own"}
    import_error: Optional[str] = None
    import_notice: Optional[str] = None
    import_partial: bool = False
    if import_url:
        # Even if scraping fails outright, we still keep the URL the user
        # pasted — they can fill in the rest manually and the Buy link
        # still works.
        defaults["source_url"] = import_url.strip()
        try:
            result = extract_filament_url(import_url.strip())
        except ImportError_ as e:
            import_error = str(e)
            result = None
        except Exception:
            _log.exception("filament import failed for %s", import_url)
            import_error = "Couldn't read that page — paste the fields manually."
            result = None
        if result:
            import_partial = bool(result.get("partial"))
            store = result.get("store") or "manual"
            if store == "manual":
                # Unknown store — OG scraping may have salvaged something, but
                # we have no brand defaults and the user can't expect auto-fill.
                # Show the same yellow notice as the partial case.
                import_partial = True
                import_notice = (
                    "Unknown store — we don't auto-detect brand/material for that site. "
                    "URL saved; fill the fields in manually."
                )
            elif import_partial:
                import_notice = (
                    f"Partial pre-fill from {store} — the page blocked metadata, "
                    f"please double-check the fields below."
                )
            else:
                import_notice = f"Pre-filled from {store}."
            # Don't overwrite defaults with None/empty values.
            for k_src, k_dst in [
                ("brand", "brand"), ("material", "material"),
                ("color_name", "color_name"),
            ]:
                v = result.get(k_src)
                if v:
                    defaults[k_dst] = v
            # Always store the user's pasted URL — never the redirect target.
            # MatterHackers (and others) 302 our scrape to a category/home page
            # when bot detection fires; using `r.url` there would strip the
            # deep product path and break the Buy redirector.
            defaults["source_url"] = import_url.strip()
            if result.get("price") is not None:
                defaults["price_at_save"] = result["price"]
    ctx = _filament_form_ctx(user, db, None, [], defaults)
    ctx["import_error"] = import_error
    ctx["import_notice"] = import_notice
    ctx["import_partial"] = import_partial
    return templates.TemplateResponse(request, "dashboard/filament_form.html", ctx)


@router.post("/filaments")
def create_filament(
    request: Request,
    brand: str = Form(...),
    material: str = Form(...),
    color_name: str = Form(""),
    color_hex: str = Form(""),
    diameter: str = Form("1.75"),
    finish: str = Form(""),
    wishlist: str = Form(""),
    source_url: str = Form(""),
    price_at_save: str = Form(""),
    spool_weight_g: str = Form(""),
    notes: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    try:
        enforce_filament_limit(db, user)
    except HTTPException as e:
        if e.status_code == 402:
            return RedirectResponse("/dashboard/upgrade?cap_hit=1", status_code=303)
        raise
    status = "want" if wishlist else "own"
    errors = []
    try:
        diameter_f = float(diameter or "1.75")
    except ValueError:
        diameter_f = 1.75
        errors.append("Diameter must be a number.")
    price_f: Optional[float] = None
    if price_at_save.strip():
        try:
            price_f = float(price_at_save.strip())
        except ValueError:
            errors.append("Price must be a number.")
    spool_weight_i: Optional[int] = None
    if spool_weight_g.strip():
        try:
            spool_weight_i = int(float(spool_weight_g.strip()))
            if spool_weight_i <= 0:
                spool_weight_i = None
        except ValueError:
            errors.append("Spool weight must be a number.")
    if errors:
        return templates.TemplateResponse(
            request, "dashboard/filament_form.html",
            _filament_form_ctx(user, db, None, errors, {
                "brand": brand, "material": material, "color_name": color_name,
                "color_hex": color_hex, "diameter": diameter, "finish": finish,
                "status": status, "source_url": source_url, "price_at_save": price_at_save,
                "spool_weight_g": spool_weight_g, "notes": notes,
            }),
            status_code=400,
        )
    f = Filament(
        user_id=user.id, brand=brand.strip(), material=material.strip(),
        color_name=color_name.strip() or None, color_hex=_normalize_hex(color_hex),
        diameter=diameter_f, finish=finish.strip() or None, status=status,
        source_url=source_url.strip() or None, price_at_save=price_f,
        spool_weight_g=spool_weight_i, notes=notes.strip() or None,
        created_via="web",
    )
    db.add(f)
    db.commit()
    return RedirectResponse("/dashboard/filaments", status_code=303)


@router.post("/filaments/quick-add")
def quick_add_filament(
    brand: str = Form(...),
    material: str = Form(...),
    color_name: str = Form(""),
    color_hex: str = Form(""),
    finish: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Minimal filament creation for the inline quick-add tier of the
    filament picker (own filaments -> community suggestions -> this). Same
    required-field floor as the full form (brand + material), everything
    else optional. Fetch-only, JSON in/out — returns the filament in the
    exact shape _print_form_ctx's filaments_json uses so the picker's
    existing addChip() can consume it with no changes."""
    if user is None:
        return JSONResponse({"error": "Log in to add a filament."}, status_code=401)
    brand, material = brand.strip(), material.strip()
    if not brand or not material:
        return JSONResponse({"error": "Brand and material are required."}, status_code=400)
    try:
        enforce_filament_limit(db, user)
    except HTTPException as e:
        if e.status_code == 402:
            return JSONResponse({"error": "Free tier filament limit reached."}, status_code=402)
        raise
    f = Filament(
        user_id=user.id, brand=brand, material=material,
        color_name=color_name.strip() or None, color_hex=_normalize_hex(color_hex),
        diameter=1.75, finish=finish.strip() or None, status="own",
        created_via="web",
    )
    db.add(f)
    db.commit()
    return JSONResponse({
        "id": f.id, "brand": f.brand, "material": f.material,
        "colorName": f.color_name, "colorHex": f.color_hex, "finish": f.finish,
    })


@router.get("/filaments/{filament_id}/edit", response_class=HTMLResponse)
def edit_filament(
    request: Request,
    filament_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    f = db.query(Filament).filter(Filament.id == filament_id, Filament.user_id == user.id).first()
    if f is None:
        return RedirectResponse("/dashboard/filaments", status_code=303)
    return templates.TemplateResponse(
        request, "dashboard/filament_form.html",
        _filament_form_ctx(user, db, f, [], {
            "brand": f.brand, "material": f.material,
            "color_name": f.color_name or "", "color_hex": f.color_hex or "",
            "diameter": str(f.diameter), "finish": f.finish or "", "status": f.status,
            "source_url": f.source_url or "",
            "price_at_save": f.price_at_save if f.price_at_save is not None else "",
            "spool_weight_g": f.spool_weight_g if f.spool_weight_g is not None else "",
            "notes": f.notes or "",
        }),
    )


@router.post("/filaments/{filament_id}")
def update_filament(
    request: Request,
    filament_id: int,
    brand: str = Form(...),
    material: str = Form(...),
    color_name: str = Form(""),
    color_hex: str = Form(""),
    diameter: str = Form("1.75"),
    finish: str = Form(""),
    wishlist: str = Form(""),
    source_url: str = Form(""),
    price_at_save: str = Form(""),
    spool_weight_g: str = Form(""),
    notes: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    f = db.query(Filament).filter(Filament.id == filament_id, Filament.user_id == user.id).first()
    if f is None:
        return RedirectResponse("/dashboard/filaments", status_code=303)
    try:
        diameter_f = float(diameter or "1.75")
    except ValueError:
        diameter_f = 1.75
    f.status = "want" if wishlist else "own"
    f.finish = finish.strip() or None
    f.brand = brand.strip()
    f.material = material.strip()
    f.color_name = color_name.strip() or None
    f.color_hex = _normalize_hex(color_hex)
    f.color_hex_source = None  # user-confirmed via form edit
    f.diameter = diameter_f
    f.source_url = source_url.strip() or None
    if price_at_save.strip():
        try:
            f.price_at_save = float(price_at_save.strip())
        except ValueError:
            pass
    else:
        f.price_at_save = None
    if spool_weight_g.strip():
        try:
            w = int(float(spool_weight_g.strip()))
            f.spool_weight_g = w if w > 0 else None
        except ValueError:
            pass
    else:
        f.spool_weight_g = None
    f.notes = notes.strip() or None
    db.commit()
    return RedirectResponse("/dashboard/filaments", status_code=303)


@router.post("/filaments/{filament_id}/delete")
def delete_filament(
    filament_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    f = db.query(Filament).filter(Filament.id == filament_id, Filament.user_id == user.id).first()
    if f is not None:
        db.delete(f)
        db.commit()
    return RedirectResponse("/dashboard/filaments", status_code=303)


@router.post("/filaments/{filament_id}/mark-owned")
def mark_filament_owned(
    filament_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    f = db.query(Filament).filter(Filament.id == filament_id, Filament.user_id == user.id).first()
    if f is not None:
        f.status = "own"
        db.commit()
    return RedirectResponse("/dashboard/filaments", status_code=303)


@router.get("/filaments/{filament_id}/buy")
def buy_filament(
    request: Request,
    filament_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """302 to the filament's buy URL with an affiliate tag applied.

    Uses the filament's product URL when it has one; otherwise falls back to a
    brand store-search (Amazon for unrecognized brands). Tags come from env vars
    per `affiliate.py` — if none is set for the store we redirect to the bare URL.
    Only the requesting user's own filaments are honored, so no one can bounce
    traffic through another user's source links.
    """
    if (r := _require_user(user)) is not None:
        return r
    f = db.query(Filament).filter(Filament.id == filament_id, Filament.user_id == user.id).first()
    if f is None:
        return RedirectResponse("/dashboard/filaments", status_code=303)
    target = filament_buy_url(
        brand=f.brand, material=f.material, color=f.color_name or "",
        finish=f.finish or "", source_url=f.source_url or "",
    )
    if not target:
        return RedirectResponse("/dashboard/filaments", status_code=303)
    from filament_import_service import detect_store
    store = detect_store(target)
    record_click(db, request, user_id=user.id, store=store, surface="dashboard_filament_buy", filament_id=f.id)
    _log.info("filament buy click filament_id=%s user=%s store=%s target=%s", f.id, user.id, store, target)
    return RedirectResponse(target, status_code=302)


# ============== Prints ==============

@router.get("/prints", response_class=HTMLResponse)
def list_prints(
    request: Request,
    queued: Optional[str] = None,
    search: Optional[str] = None,
    sort: Optional[str] = None,
    cap: Optional[str] = None,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    q = db.query(Print).filter(Print.user_id == user.id)
    queued_filter = None
    if queued == "true":
        q = q.filter(Print.queued == True)  # noqa: E712
        queued_filter = "true"
    elif queued == "false":
        q = q.filter(Print.queued == False)  # noqa: E712
        queued_filter = "false"
    search_val = (search or "").strip()
    if search_val:
        q = q.filter(Print.title.ilike(f"%{search_val}%"))
    sort_map = {
        "oldest": Print.created_at.asc(),
        "title": Print.title.asc(),
        "rating": nullslast(Print.rating.desc()),
        "date": nullslast(Print.print_date.desc()),
    }
    rows = q.order_by(sort_map.get(sort or "", Print.created_at.desc())).all()
    printer_names = {p.id: p.name for p in db.query(Printer).filter(Printer.user_id == user.id).all()}
    fil_meta = {f.id: f for f in db.query(Filament).filter(Filament.user_id == user.id).all()}
    private_finished_count = db.query(Print).filter(
        Print.user_id == user.id,
        Print.queued == False,      # noqa: E712
        Print.is_public == False,   # noqa: E712
    ).count()

    # Filament-capture prompt: your single most recent (non-queued) print,
    # regardless of the list's own filters/sort, if it has no filament yet.
    # Queued/wishlist prints are skipped — nothing's been made yet, so "which
    # filament did you use" doesn't apply.
    filament_prompt_print = None
    latest = (
        db.query(Print)
        .filter(Print.user_id == user.id, Print.queued == False)  # noqa: E712
        .order_by(Print.created_at.desc())
        .first()
    )
    if latest is not None and not latest.filament_ids:
        filament_prompt_print = latest

    picker_ctx = {}
    if filament_prompt_print is not None:
        own_filaments = db.query(Filament).filter(Filament.user_id == user.id).order_by(Filament.brand, Filament.material).all()
        picker_ctx = {
            "prompt_print": filament_prompt_print,
            "prompt_filaments": own_filaments,
            "prompt_filaments_json": json.dumps([
                {"id": f.id, "brand": f.brand, "material": f.material,
                 "colorName": f.color_name, "colorHex": f.color_hex, "finish": f.finish}
                for f in own_filaments
            ]),
            "prompt_community_json": _community_filament_json(
                db, exclude_keys={(f.brand.lower(), f.material.lower(), (f.finish or "").lower(), (f.color_name or "").lower()) for f in own_filaments}
            ),
            "prompt_last_used": _last_used_filament(db, user.id),
        }

    return templates.TemplateResponse(
        request, "dashboard/prints_list.html",
        _ctx(user, db=db, prints=rows, queued_filter=queued_filter,
             printer_names=printer_names, fil_meta=fil_meta,
             private_finished_count=private_finished_count,
             search=search_val, sort=sort or "newest", cap_hit=cap == "1",
             **picker_ctx),
    )


def _parse_links(labels: list[str], urls: list[str], errors: list) -> list[tuple[str, str]]:
    """Validate all submitted URLs (even without a label), then collect labeled pairs."""
    # Check every non-empty URL regardless of whether a label was provided
    for url in urls:
        if url.strip() and not is_allowed_link_domain(url.strip()):
            errors.append(
                "Only links to supported stores are allowed "
                "(Amazon, Bambu Lab, Polymaker, Anycubic, MatterHackers, SUNLU, FlashForge)."
            )
            break
    # Save only pairs where both label and URL are provided and domain is allowed
    pairs = [
        (l.strip(), u.strip())
        for l, u in zip(labels, urls)
        if l.strip() and u.strip() and is_allowed_link_domain(u.strip())
    ]
    if len(pairs) > 5:
        errors.append("Maximum 5 links per print.")
        pairs = pairs[:5]
    return pairs


def _save_links(db: Session, print_id: int, user_id: int, pairs: list[tuple[str, str]]) -> None:
    db.query(PrintLink).filter(PrintLink.print_id == print_id).delete()
    for i, (label, url) in enumerate(pairs):
        db.add(PrintLink(print_id=print_id, user_id=user_id, label=label, url=url, sort_order=i))
    db.commit()


def _last_used_filament(db: Session, user_id: int) -> Optional[dict]:
    """Most recent filament this user attached to any print, in the picker's
    JSON shape — powers the "same as last time" one-tap default. Looks back
    across the last 20 prints (not just the most recent) in case the latest
    one's filament_ids is empty or was since deleted."""
    rows = (
        db.query(Print.filament_ids)
        .filter(Print.user_id == user_id, Print.filament_ids.isnot(None))
        .order_by(Print.created_at.desc())
        .limit(20)
        .all()
    )
    for (fids,) in rows:
        if not fids:
            continue
        f = db.query(Filament).filter(Filament.id == fids[0], Filament.user_id == user_id).first()
        if f:
            return {"id": f.id, "brand": f.brand, "material": f.material,
                    "colorName": f.color_name, "colorHex": f.color_hex, "finish": f.finish}
    return None


def _community_filament_json(db: Session, exclude_keys: set) -> str:
    """Cross-user filament suggestions for the picker's 'from the community'
    tier — reuses build_preview_catalog (Preview studio's exact same query)
    rather than standing up a second mechanism for the same problem. Remaps
    its brand/material/finish/color_hex/color_name keys to the picker's
    camelCase shape; drops buyUrl (not relevant here)."""
    catalog = build_preview_catalog(db, exclude_keys=exclude_keys, limit=200)
    return json.dumps([
        {"brand": c["brand"], "material": c["material"], "finish": c["finish"] or None,
         "colorHex": c["color_hex"] or None, "colorName": c["color_name"] or None}
        for c in catalog
    ])


def _print_form_ctx(user: User, db: Session, p: Optional[Print], errors: list, values: dict) -> dict:
    printers = db.query(Printer).filter(Printer.user_id == user.id).order_by(Printer.name).all()
    filaments = db.query(Filament).filter(Filament.user_id == user.id).order_by(Filament.brand, Filament.material).all()
    filaments_json = json.dumps([
        {"id": f.id, "brand": f.brand, "material": f.material,
         "colorName": f.color_name, "colorHex": f.color_hex, "finish": f.finish}
        for f in filaments
    ])
    own_keys = {(f.brand.lower(), f.material.lower(), (f.finish or "").lower(), (f.color_name or "").lower()) for f in filaments}
    community_json = _community_filament_json(db, exclude_keys=own_keys)
    selected_ids = set(int(i) for i in (values.get("filament_ids") or []) if i)
    filament_by_id = {f.id: f for f in filaments}
    selected_filaments = [filament_by_id[i] for i in selected_ids if i in filament_by_id]
    return _ctx(
        user, db=db, print_=p, errors=errors, values=values,
        printers=printers, filaments=filaments, filaments_json=filaments_json,
        community_json=community_json, mode="form", uid="printform", print_id=None,
        last_used=_last_used_filament(db, user.id),
        selected_filaments=selected_filaments, selected_ids=selected_ids,
        platforms=[p.value for p in SourcePlatform],
        statuses=[s.value for s in PrintStatus],
        categories=PRINT_CATEGORIES,
    )


@router.get("/prints/new", response_class=HTMLResponse)
def new_print(
    request: Request,
    queued: Optional[str] = None,
    import_url: Optional[str] = None,
    reprint: Optional[int] = None,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    defaults = {
        "queued": "1" if queued == "true" else "",
        "status": "queued" if queued == "true" else "printed",
        "source_platform": "manual",
        "is_public": "1",
    }
    import_error: Optional[str] = None
    import_notice: Optional[str] = None
    import_partial: bool = False

    if reprint:
        src = db.query(Print).filter(Print.id == reprint, Print.user_id == user.id).first()
        if src:
            defaults.update({
                "title": src.title or "",
                "designer": src.designer or "",
                "source_platform": src.source_platform or "manual",
                "source_url": src.source_url or "",
                "thumbnail_url": src.thumbnail_url or "",
                "printer_id": str(src.printer_id) if src.printer_id else "",
                "filament_ids": src.filament_ids or [],
                "layer_height": str(src.layer_height) if src.layer_height else "",
                "infill_pct": str(src.infill_pct) if src.infill_pct is not None else "",
                "supports": "1" if src.supports else "",
                "is_public": "1" if src.is_public else "",
            })
            import_notice = f"Pre-filled from \"{src.title}\". Add a new photo and set your outcome."
    if import_url:
        # Check cache first; on miss, scrape.
        from datetime import datetime, timedelta
        row = db.query(ImportCache).filter(ImportCache.source_url == import_url.strip()).first()
        result: Optional[dict] = None
        if row and (datetime.utcnow() - row.fetched_at) < timedelta(days=_IMPORT_CACHE_TTL_DAYS):
            result = {
                "platform": row.platform,
                "title": row.title,
                "designer": row.designer,
                "thumbnail_url": row.thumbnail_url,
                "source_url": row.source_url,
                "partial": (row.raw_metadata or {}).get("partial", False),
            }
        else:
            try:
                result = extract_url(import_url.strip())
                if row is None:
                    row = ImportCache(source_url=import_url.strip())
                    db.add(row)
                row.platform = result["platform"]
                row.title = result["title"]
                row.designer = result.get("designer")
                row.thumbnail_url = result.get("thumbnail_url")
                row.raw_metadata = result
                row.fetched_at = datetime.utcnow()
                db.commit()
            except ImportError_ as e:
                import_error = str(e)
        if result:
            import_partial = bool(result.get("partial"))
            if import_partial:
                import_notice = (
                    f"Title pulled from the URL ({result.get('platform')}) — "
                    f"add a photo and designer manually below."
                )
            else:
                import_notice = f"Pre-filled from {result.get('platform')}."
            defaults.update({
                "title": result.get("title") or "",
                "designer": result.get("designer") or "",
                "source_platform": result.get("platform") or "manual",
                "source_url": import_url.strip(),
                "thumbnail_url": result.get("thumbnail_url") or "",
            })
        else:
            defaults["source_url"] = import_url.strip()

    ctx = _print_form_ctx(user, db, None, [], defaults)
    ctx["import_error"] = import_error
    ctx["import_notice"] = import_notice
    ctx["import_partial"] = import_partial
    return templates.TemplateResponse(request, "dashboard/print_form.html", ctx)


async def _resolve_photo(photo_file: Optional[UploadFile], photo_url: str, existing: str = "") -> tuple[str, list[str]]:
    """Returns (resolved_photo_url, errors). Uploaded file wins over typed URL."""
    errors: list[str] = []
    if photo_file is not None and photo_file.filename:
        raw = await photo_file.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            errors.append(f"Photo too large (max {MAX_UPLOAD_BYTES // 1024 // 1024}MB).")
            return existing, errors
        try:
            return upload_image(raw, prefix="p"), errors
        except UploadError as e:
            errors.append(f"Photo: {e}")
            return existing, errors
        except Exception as e:
            _log.exception("dashboard photo upload failed")
            errors.append("Photo upload failed.")
            return existing, errors
    if photo_url.strip():
        return photo_url.strip(), errors
    return existing, errors


@router.post("/prints")
async def create_print(
    request: Request,
    title: str = Form(""),
    designer: str = Form(""),
    source_platform: str = Form("manual"),
    source_url: str = Form(""),
    thumbnail_url: str = Form(""),
    photo_url: str = Form(""),
    photo_file: Optional[UploadFile] = File(None),
    printer_id: str = Form(""),
    filament_ids: list[str] = Form(default=[]),
    status: str = Form("printed"),
    rating: str = Form(""),
    notes: str = Form(""),
    print_date: str = Form(""),
    queued: str = Form(""),
    is_public: str = Form(""),
    layer_height: str = Form(""),
    infill_pct: str = Form(""),
    supports: str = Form(""),
    print_time_mins: str = Form(""),
    filament_used_g: str = Form(""),
    video_url: str = Form(""),
    link_labels: list[str] = Form(default=[]),
    link_urls: list[str] = Form(default=[]),
    category: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    try:
        enforce_print_limit(db, user)
    except HTTPException as e:
        if e.status_code == 402:
            return RedirectResponse("/dashboard/upgrade?cap_hit=1", status_code=303)
        raise
    errors: list[str] = []

    # Auto-import: if the user pasted a source URL but skipped the "Pre-fill
    # form" button, fill missing fields from the URL before validating.
    if source_url.strip() and not title.strip():
        try:
            result = extract_url(source_url.strip())
            title = title or (result.get("title") or "")
            designer = designer or (result.get("designer") or "")
            if not thumbnail_url.strip() and result.get("thumbnail_url"):
                thumbnail_url = result["thumbnail_url"]
            if source_platform in ("", "manual") and result.get("platform"):
                source_platform = result["platform"]
            # Stash in import cache for next time
            from datetime import datetime
            row = db.query(ImportCache).filter(ImportCache.source_url == source_url.strip()).first()
            if row is None:
                row = ImportCache(source_url=source_url.strip())
                db.add(row)
            row.platform = result["platform"]
            row.title = result["title"]
            row.designer = result.get("designer")
            row.thumbnail_url = result.get("thumbnail_url")
            row.raw_metadata = result
            row.fetched_at = datetime.utcnow()
            db.commit()
        except ImportError_ as e:
            errors.append(f"Couldn't auto-fill from that URL ({e}). Add a title manually.")

    if not title.strip():
        errors.append("Title is required (or paste a source URL we can pull a title from).")
    if source_platform not in {p.value for p in SourcePlatform}:
        errors.append("Invalid source platform.")
    category_val = category.strip() or None
    if category_val and category_val not in VALID_PRINT_CATEGORIES:
        errors.append("Invalid category.")
        category_val = None
    if status == "queued":
        queued = "1"
        status = "printed"
    if status not in {s.value for s in PrintStatus} - {"queued"}:
        errors.append("Invalid status.")

    rating_int: Optional[int] = None
    if rating.strip():
        try:
            rating_int = int(rating)
            if rating_int < 1 or rating_int > 5:
                errors.append("Rating must be 1-5.")
                rating_int = None
        except ValueError:
            errors.append("Rating must be a number.")

    printer_id_int: Optional[int] = None
    if printer_id.strip():
        try:
            printer_id_int = int(printer_id)
            owned = db.query(Printer.id).filter(Printer.id == printer_id_int, Printer.user_id == user.id).first()
            if not owned:
                errors.append("Printer not found.")
                printer_id_int = None
        except ValueError:
            errors.append("Invalid printer.")

    fil_ids = _parse_int_list(filament_ids)
    if fil_ids:
        rows = db.query(Filament.id).filter(Filament.user_id == user.id, Filament.id.in_(fil_ids)).all()
        owned_ids = {r[0] for r in rows}
        missing = [f for f in fil_ids if f not in owned_ids]
        if missing:
            errors.append(f"Filaments not found: {missing}")

    # Resolve photo: uploaded file wins over typed URL
    resolved_photo_url, photo_errors = await _resolve_photo(photo_file, photo_url, existing="")
    errors.extend(photo_errors)

    layer_height_f = _parse_float(layer_height)
    infill_pct_i = _parse_int(infill_pct, min_val=0, max_val=100)
    supports_b = _parse_supports(supports)
    print_time_i = _parse_int(print_time_mins, min_val=1)
    filament_used_f = _parse_float(filament_used_g)

    valid_links = _parse_links(link_labels, link_urls, errors)

    if errors:
        values = {
            "title": title, "designer": designer, "source_platform": source_platform,
            "source_url": source_url, "thumbnail_url": thumbnail_url, "photo_url": photo_url,
            "printer_id": printer_id, "filament_ids": fil_ids, "status": status,
            "rating": rating, "notes": notes, "print_date": print_date,
            "queued": queued, "is_public": is_public,
            "layer_height": layer_height, "infill_pct": infill_pct,
            "supports": supports, "print_time_mins": print_time_mins,
            "filament_used_g": filament_used_g, "video_url": video_url,
            "links": [{"label": l, "url": u} for l, u in zip(link_labels, link_urls)],
            "category": category,
        }
        return templates.TemplateResponse(
            request, "dashboard/print_form.html",
            _print_form_ctx(user, db, None, errors, values),
            status_code=400,
        )

    p = Print(
        user_id=user.id, title=title.strip(),
        designer=designer.strip() or None,
        source_platform=source_platform,
        source_url=source_url.strip() or None,
        thumbnail_url=thumbnail_url.strip() or None,
        photo_url=resolved_photo_url or None,
        printer_id=printer_id_int,
        filament_ids=fil_ids,
        status=status, rating=rating_int,
        notes=notes.strip() or None,
        queued=bool(queued),
        is_public=bool(is_public),
        print_date=_parse_date(print_date),
        layer_height=layer_height_f,
        infill_pct=infill_pct_i,
        supports=supports_b,
        print_time_mins=print_time_i,
        filament_used_g=filament_used_f,
        video_url=video_url.strip() or None,
        category=category_val,
        created_via="web",
    )
    db.add(p)
    db.commit()
    _save_links(db, p.id, user.id, valid_links)

    # Notify followers when a public non-queued print is logged
    if p.is_public and not p.queued:
        followers = (
            db.query(User)
            .join(Follow, Follow.follower_id == User.id)
            .filter(Follow.following_id == user.id, User.notify_feed == True, User.unsubscribe_token != None)  # noqa: E712
            .all()
        )
        print_url = f"{os.environ.get('APP_URL', 'https://printshelf.app')}/@{user.username}/prints/{p.url_id}"
        display = user.display_name or user.username
        for follower in followers:
            send_feed_notification(follower.email, user.username, display, p.title, print_url, follower.unsubscribe_token)

    target = "/dashboard/prints?queued=true" if p.queued else "/dashboard/prints"
    return RedirectResponse(target, status_code=303)


@router.get("/prints/{print_id}/edit", response_class=HTMLResponse)
def edit_print(
    request: Request,
    print_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is None:
        return RedirectResponse("/dashboard/prints", status_code=303)
    existing_links = db.query(PrintLink).filter(PrintLink.print_id == p.id).order_by(PrintLink.sort_order).all()
    values = {
        "title": p.title, "designer": p.designer or "",
        "source_platform": p.source_platform, "source_url": p.source_url or "",
        "thumbnail_url": p.thumbnail_url or "", "photo_url": p.photo_url or "",
        "printer_id": str(p.printer_id) if p.printer_id else "",
        "filament_ids": p.filament_ids or [],
        "status": "queued" if p.queued else p.status, "rating": str(p.rating) if p.rating else "",
        "notes": p.notes or "",
        "print_date": p.print_date.isoformat() if p.print_date else "",
        "queued": "1" if p.queued else "",
        "is_public": "1" if p.is_public else "",
        "layer_height": str(p.layer_height) if p.layer_height is not None else "",
        "infill_pct": str(p.infill_pct) if p.infill_pct is not None else "",
        "supports": ("yes" if p.supports is True else ("no" if p.supports is False else "")),
        "print_time_mins": str(p.print_time_mins) if p.print_time_mins is not None else "",
        "filament_used_g": str(p.filament_used_g) if p.filament_used_g is not None else "",
        "video_url": p.video_url or "",
        "links": [{"label": lk.label, "url": lk.url} for lk in existing_links],
        "category": p.category or "",
    }
    return templates.TemplateResponse(
        request, "dashboard/print_form.html",
        _print_form_ctx(user, db, p, [], values),
    )


@router.post("/prints/{print_id}")
async def update_print(
    request: Request,
    print_id: int,
    title: str = Form(...),
    designer: str = Form(""),
    source_platform: str = Form("manual"),
    source_url: str = Form(""),
    thumbnail_url: str = Form(""),
    photo_url: str = Form(""),
    photo_file: Optional[UploadFile] = File(None),
    printer_id: str = Form(""),
    filament_ids: list[str] = Form(default=[]),
    status: str = Form("printed"),
    rating: str = Form(""),
    notes: str = Form(""),
    print_date: str = Form(""),
    queued: str = Form(""),
    is_public: str = Form(""),
    layer_height: str = Form(""),
    infill_pct: str = Form(""),
    supports: str = Form(""),
    print_time_mins: str = Form(""),
    filament_used_g: str = Form(""),
    video_url: str = Form(""),
    link_labels: list[str] = Form(default=[]),
    link_urls: list[str] = Form(default=[]),
    category: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is None:
        return RedirectResponse("/dashboard/prints", status_code=303)

    rating_int: Optional[int] = None
    if rating.strip():
        try:
            rating_int = int(rating)
            if rating_int < 1 or rating_int > 5:
                rating_int = None
        except ValueError:
            pass

    printer_id_int: Optional[int] = None
    if printer_id.strip():
        try:
            printer_id_int = int(printer_id)
            owned = db.query(Printer.id).filter(Printer.id == printer_id_int, Printer.user_id == user.id).first()
            if not owned:
                printer_id_int = None
        except ValueError:
            pass

    fil_ids = _parse_int_list(filament_ids)
    if fil_ids:
        rows = db.query(Filament.id).filter(Filament.user_id == user.id, Filament.id.in_(fil_ids)).all()
        owned_ids = {r[0] for r in rows}
        fil_ids = [f for f in fil_ids if f in owned_ids]

    # Photo: uploaded file replaces existing; otherwise typed URL or keep existing
    resolved_photo_url, photo_errors = await _resolve_photo(photo_file, photo_url, existing=p.photo_url or "")
    if photo_errors:
        values = {
            "title": title, "designer": designer, "source_platform": source_platform,
            "source_url": source_url, "thumbnail_url": thumbnail_url, "photo_url": photo_url,
            "printer_id": printer_id, "filament_ids": fil_ids,
            "status": "queued" if p.queued else p.status,
            "rating": rating, "notes": notes, "print_date": print_date,
            "queued": "1" if p.queued else "", "is_public": "1" if p.is_public else "",
        }
        return templates.TemplateResponse(
            request, "dashboard/print_form.html",
            _print_form_ctx(user, db, p, photo_errors, values),
            status_code=400,
        )

    p.title = title.strip()
    p.designer = designer.strip() or None
    if source_platform in {sp.value for sp in SourcePlatform}:
        p.source_platform = source_platform
    p.source_url = source_url.strip() or None
    p.thumbnail_url = thumbnail_url.strip() or None
    p.photo_url = resolved_photo_url or None
    p.printer_id = printer_id_int
    p.filament_ids = fil_ids
    if status == "queued":
        p.queued = True
    else:
        if status in {s.value for s in PrintStatus} - {"queued"}:
            p.status = status
        p.queued = False
    p.rating = rating_int
    p.notes = notes.strip() or None
    p.print_date = _parse_date(print_date)
    p.is_public = bool(is_public)
    p.layer_height = _parse_float(layer_height)
    p.infill_pct = _parse_int(infill_pct, min_val=0, max_val=100)
    p.supports = _parse_supports(supports)
    p.print_time_mins = _parse_int(print_time_mins, min_val=1)
    p.filament_used_g = _parse_float(filament_used_g)
    p.video_url = video_url.strip() or None
    category_val = category.strip() or None
    p.category = category_val if (category_val is None or category_val in VALID_PRINT_CATEGORIES) else p.category

    link_errors: list[str] = []
    valid_links = _parse_links(link_labels, link_urls, link_errors)
    if link_errors:
        db.rollback()
        values = {
            "title": title, "designer": designer, "source_platform": source_platform,
            "source_url": source_url, "thumbnail_url": thumbnail_url, "photo_url": photo_url,
            "printer_id": printer_id, "filament_ids": fil_ids,
            "status": "queued" if p.queued else p.status,
            "rating": rating, "notes": notes, "print_date": print_date,
            "queued": "1" if p.queued else "", "is_public": is_public,
            "layer_height": layer_height, "infill_pct": infill_pct,
            "supports": supports, "print_time_mins": print_time_mins,
            "filament_used_g": filament_used_g, "video_url": video_url,
            "links": [{"label": l, "url": u} for l, u in zip(link_labels, link_urls)],
        }
        return templates.TemplateResponse(
            request, "dashboard/print_form.html",
            _print_form_ctx(user, db, p, link_errors, values),
            status_code=400,
        )

    db.commit()
    _save_links(db, p.id, user.id, valid_links)
    return RedirectResponse("/dashboard/prints", status_code=303)


@router.get("/prints/{print_id}/photo", response_class=HTMLResponse)
def photo_upload_form(
    print_id: int,
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is None:
        return RedirectResponse("/dashboard/prints", status_code=303)
    return templates.TemplateResponse(request, "dashboard/photo_upload.html",
        _ctx(user, db=db, print_=p, error=None))


@router.post("/prints/{print_id}/photo")
async def photo_upload_submit(
    print_id: int,
    request: Request,
    photo_file: Optional[UploadFile] = File(None),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is None:
        return RedirectResponse("/dashboard/prints", status_code=303)

    resolved, errors = await _resolve_photo(photo_file, "", existing=p.photo_url or "")
    if errors:
        return templates.TemplateResponse(request, "dashboard/photo_upload.html",
            _ctx(user, db=db, print_=p, error=errors[0]), status_code=400)

    p.photo_url = resolved or p.photo_url
    db.commit()
    return RedirectResponse("/dashboard/prints", status_code=303)


@router.post("/prints/{print_id}/printed")
def mark_print_done(
    print_id: int,
    publish: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is not None:
        p.queued = False
        p.status = "printed"
        if p.print_date is None:
            p.print_date = date.today()
        # Queue -> post conversion: "Mark printed & post" also makes it public so it
        # lands in the feed/explore/profile (those query public + not-queued).
        if publish:
            p.is_public = True
            _log.info("print %s marked printed + posted by user %s", print_id, user.id)
        db.commit()
    return RedirectResponse("/dashboard/prints?queued=false", status_code=303)


@router.post("/prints/{print_id}/publish")
def publish_print(
    print_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Owner one-click publish of a finished-but-private print to their profile."""
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is not None and not p.is_public:
        p.is_public = True
        db.commit()
        _log.info("print %s published to profile by user %s", print_id, user.id)
    return RedirectResponse("/dashboard/prints?queued=false", status_code=303)


@router.post("/prints/{print_id}/filaments")
def attach_filaments(
    print_id: int,
    filament_ids: list[str] = Form(default=[]),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Owner-only, session-cookie, fetch-only — replaces filament_ids on an
    already-saved print. Backs the dashboard-list post-save filament prompt
    (and the picker's 'attach' mode generally) so attaching a filament after
    the fact doesn't require reopening the full print-edit form."""
    if user is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    fil_ids = _parse_int_list(filament_ids)
    if fil_ids:
        owned_ids = {r[0] for r in db.query(Filament.id).filter(Filament.user_id == user.id, Filament.id.in_(fil_ids)).all()}
        if any(fid not in owned_ids for fid in fil_ids):
            return JSONResponse({"error": "filament not found"}, status_code=400)
    p.filament_ids = fil_ids
    db.commit()
    return JSONResponse({"filamentIds": fil_ids})


@router.post("/prints/{print_id}/delete")
def delete_print(
    print_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    p = db.query(Print).filter(Print.id == print_id, Print.user_id == user.id).first()
    if p is not None:
        db.delete(p)
        db.commit()
    return RedirectResponse("/dashboard/prints", status_code=303)


# ============== Account settings ==============

_SOCIAL_URL_TEMPLATES = {
    "makerworld":  "https://makerworld.com/en/@{handle}",
    "printables":  "https://www.printables.com/@{handle}",
    "instagram":   "https://www.instagram.com/{handle}",
    "tiktok":      "https://www.tiktok.com/@{handle}",
    "youtube":     "https://www.youtube.com/@{handle}",
    "x":           "https://x.com/{handle}",
    "thingiverse": "https://www.thingiverse.com/{handle}",
}


def _social_to_url(platform: str, value: str) -> str:
    """Accept a bare handle or full URL; always return a full https URL."""
    v = value.strip().rstrip("/")
    if not v:
        return ""
    if v.startswith("https://") or v.startswith("http://"):
        return v
    handle = v.lstrip("@")
    tmpl = _SOCIAL_URL_TEMPLATES.get(platform, "")
    return tmpl.format(handle=handle) if tmpl else v


def _url_to_handle(value: str) -> str:
    """Strip the platform base URL; return just the bare handle (no @)."""
    v = value.strip().rstrip("/")
    if v.startswith("https://") or v.startswith("http://"):
        v = v.split("/")[-1]
    return v.lstrip("@")

@router.get("/account", response_class=HTMLResponse)
def account_settings(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    s = user.socials or {}
    values = {
        "display_name": user.display_name or "",
        "bio": user.bio or "",
        "avatar_url": user.avatar_url or "",
        **{f"social_{k}": _url_to_handle(s.get(k, "")) for k in _SOCIAL_URL_TEMPLATES},
    }
    return templates.TemplateResponse(
        request, "dashboard/account_form.html",
        _ctx(user, db=db, errors=[], saved=False, values=values),
    )


@router.post("/account", response_class=HTMLResponse)
async def save_account_settings(
    request: Request,
    display_name: str = Form(""),
    bio: str = Form(""),
    avatar_url: str = Form(""),
    avatar_file: Optional[UploadFile] = File(None),
    social_makerworld: str = Form(""),
    social_printables: str = Form(""),
    social_instagram: str = Form(""),
    social_tiktok: str = Form(""),
    social_youtube: str = Form(""),
    social_x: str = Form(""),
    social_thingiverse: str = Form(""),
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password_confirm: str = Form(""),
    notify_follow: str = Form(""),
    notify_feed: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    from auth import hash_password, verify_password
    errors = []
    display_name = display_name.strip()
    bio = bio.strip()
    avatar_url = avatar_url.strip()

    raw_handles = {
        "makerworld": social_makerworld.strip(),
        "printables": social_printables.strip(),
        "instagram": social_instagram.strip(),
        "tiktok": social_tiktok.strip(),
        "youtube": social_youtube.strip(),
        "x": social_x.strip(),
        "thingiverse": social_thingiverse.strip(),
    }

    if len(display_name) > 100:
        errors.append("Display name must be 100 characters or fewer.")
    if avatar_url and not avatar_url.startswith(("http://", "https://")):
        errors.append("Avatar URL must start with http:// or https://")

    # Avatar file upload — takes precedence over URL field if provided
    if avatar_file and avatar_file.filename:
        uploaded_url, upload_errors = await _resolve_photo(avatar_file, "", existing=user.avatar_url or "")
        if upload_errors:
            errors.extend(upload_errors)
        elif uploaded_url:
            avatar_url = uploaded_url

    # Mirror external avatar URLs to our CDN — external URLs (e.g. Google/Discord)
    # change or expire, causing the avatar to disappear. Re-host on our storage once.
    elif avatar_url and not avatar_url.startswith(("https://cdn.printshelf.app", "/uploads/")):
        try:
            # SSRF guard on the URL and every redirect hop (same as imports).
            resp = safe_get(avatar_url, timeout=10, headers={"User-Agent": "PrintShelf/1.0"})
            resp.raise_for_status()
            raw = resp.content
            if 0 < len(raw) <= MAX_UPLOAD_BYTES:
                mirrored = upload_image(raw, prefix="av")
                _log.info("avatar mirrored user_id=%s -> %s", user.id, mirrored)
                avatar_url = mirrored
        except Exception as exc:
            _log.warning("avatar mirror failed user_id=%s url=%s err=%s", user.id, avatar_url, exc)

    # Password change — only if any password field is filled
    new_password_hash = None
    if current_password or new_password or new_password_confirm:
        if not current_password:
            errors.append("Enter your current password to change it.")
        elif not verify_password(current_password, user.password_hash):
            errors.append("Current password is incorrect.")
        elif len(new_password) < 8:
            errors.append("New password must be at least 8 characters.")
        elif new_password != new_password_confirm:
            errors.append("New passwords don't match.")
        else:
            new_password_hash = hash_password(new_password)

    # Normalise handles → full URLs for storage
    resolved_socials = {k: _social_to_url(k, v) for k, v in raw_handles.items()}

    values = {
        "display_name": display_name, "bio": bio, "avatar_url": avatar_url,
        **{f"social_{k}": v for k, v in raw_handles.items()},
    }
    if errors:
        return templates.TemplateResponse(
            request, "dashboard/account_form.html",
            _ctx(user, db=db, errors=errors, saved=False, values=values),
            status_code=400,
        )

    user.display_name = display_name or None
    user.bio = bio or None
    user.avatar_url = avatar_url or None
    _prefs = {k: v for k, v in (user.socials or {}).items() if k.startswith("_")}
    _merged = {k: v for k, v in resolved_socials.items() if v}
    _merged.update(_prefs)
    user.socials = _merged or None
    user.notify_follow = bool(notify_follow)
    user.notify_feed = bool(notify_feed)
    if new_password_hash:
        user.password_hash = new_password_hash
    db.commit()
    _log.info("account settings updated user_id=%s", user.id)
    return templates.TemplateResponse(
        request, "dashboard/account_form.html",
        _ctx(user, db=db, errors=[], saved=True, values=values),
    )


# ============== Feed ==============

@router.get("/feed", response_class=HTMLResponse)
def feed(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    following_ids = [
        row.following_id
        for row in db.query(Follow.following_id).filter(Follow.follower_id == user.id).all()
    ]
    feed_items = []
    if following_ids:
        rows = (
            db.query(Print, User)
            .join(User, Print.user_id == User.id)
            .filter(
                Print.user_id.in_(following_ids),
                Print.is_public == True,   # noqa: E712
                Print.queued == False,     # noqa: E712
            )
            .order_by(Print.created_at.desc())
            .limit(50)
            .all()
        )
        feed_items = [{"print": p, "user": u} for p, u in rows]

    # Cold start: if the personalized feed is empty (following nobody, or the
    # people followed haven't posted public prints), fall back to a global
    # discovery feed so the page is never a dead end for an active site.
    is_discover = False
    if not feed_items:
        is_discover = True
        rows = (
            db.query(Print, User)
            .join(User, Print.user_id == User.id)
            .filter(
                Print.user_id != user.id,
                Print.is_public == True,   # noqa: E712
                Print.queued == False,     # noqa: E712
                or_(Print.photo_url.isnot(None), Print.thumbnail_url.isnot(None)),
            )
            .order_by(Print.created_at.desc())
            .limit(50)
            .all()
        )
        feed_items = [{"print": p, "user": u} for p, u in rows]

    return templates.TemplateResponse(
        request, "dashboard/feed.html",
        _ctx(user, db=db, section="feed", feed_items=feed_items,
             is_discover=is_discover, follows_nobody=not following_ids),
    )


# ============== Collections ==============

def _collection_cards(db: Session, owner_id: int, include_empty: bool, visible_only: bool):
    """Build [{collection, count, cover}] for a user's collections.

    include_empty: keep collections with 0 prints (dashboard manage view).
    visible_only: count/cover only public, non-queued prints (public profile view).
    """
    cols = db.query(Collection).filter(Collection.user_id == owner_id).order_by(Collection.created_at.desc()).all()
    cards = []
    for c in cols:
        pids = [r.print_id for r in db.query(CollectionPrint.print_id).filter(CollectionPrint.collection_id == c.id).all()]
        cover = None
        count = 0
        if pids:
            q = db.query(Print).filter(Print.id.in_(pids), Print.user_id == owner_id)
            if visible_only:
                q = q.filter(Print.is_public == True, Print.queued == False)  # noqa: E712
            members = q.order_by(Print.created_at.desc()).all()
            count = len(members)
            for p in members:
                img = p.photo_url or p.thumbnail_url
                if img:
                    cover = {"img": img, "fx": p.focal_x or 50, "fy": p.focal_y or 50}
                    break
        if count == 0 and not include_empty:
            continue
        cards.append({"c": c, "count": count, "cover": cover})
    return cards


@router.get("/collections", response_class=HTMLResponse)
def collections_list(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    cards = _collection_cards(db, user.id, include_empty=True, visible_only=False)
    return templates.TemplateResponse(
        request, "dashboard/collections_list.html",
        _ctx(user, db=db, section="collections", collections=cards),
    )


@router.post("/collections")
def create_collection(
    name: str = Form(...),
    description: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    name = name.strip()
    if not name:
        return RedirectResponse("/dashboard/collections", status_code=303)
    try:
        enforce_collection_limit(db, user)
    except HTTPException as e:
        if e.status_code == 402:
            return RedirectResponse("/dashboard/upgrade?cap_hit=1", status_code=303)
        raise
    c = Collection(user_id=user.id, name=name[:100], description=(description.strip()[:500] or None))
    db.add(c)
    db.commit()
    return RedirectResponse(f"/dashboard/collections/{c.id}", status_code=303)


@router.get("/collections/{collection_id}", response_class=HTMLResponse)
def collection_detail(
    request: Request,
    collection_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    c = db.query(Collection).filter(Collection.id == collection_id, Collection.user_id == user.id).first()
    if c is None:
        return RedirectResponse("/dashboard/collections", status_code=303)
    pids = [r.print_id for r in db.query(CollectionPrint.print_id).filter(CollectionPrint.collection_id == c.id).order_by(CollectionPrint.created_at.desc()).all()]
    prints, fil_meta = [], {}
    if pids:
        prints = db.query(Print).filter(Print.id.in_(pids), Print.user_id == user.id).order_by(Print.created_at.desc()).all()
        all_fil_ids = {fid for p in prints for fid in (p.filament_ids or [])}
        if all_fil_ids:
            fil_meta = {f.id: f for f in db.query(Filament).filter(Filament.id.in_(all_fil_ids), Filament.user_id == user.id).all()}
    return templates.TemplateResponse(
        request, "dashboard/collection_detail.html",
        _ctx(user, db=db, section="collections", collection=c, prints=prints, fil_meta=fil_meta),
    )


@router.post("/collections/{collection_id}")
def update_collection(
    collection_id: int,
    name: str = Form(...),
    description: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    c = db.query(Collection).filter(Collection.id == collection_id, Collection.user_id == user.id).first()
    if c is None:
        return RedirectResponse("/dashboard/collections", status_code=303)
    name = name.strip()
    if name:
        c.name = name[:100]
    c.description = description.strip()[:500] or None
    db.commit()
    return RedirectResponse(f"/dashboard/collections/{c.id}", status_code=303)


@router.post("/collections/{collection_id}/delete")
def delete_collection(
    collection_id: int,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    c = db.query(Collection).filter(Collection.id == collection_id, Collection.user_id == user.id).first()
    if c is not None:
        db.delete(c)
        db.commit()
    return RedirectResponse("/dashboard/collections", status_code=303)


@router.post("/collections/{collection_id}/remove")
def remove_from_collection(
    collection_id: int,
    print_id: int = Form(...),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    c = db.query(Collection).filter(Collection.id == collection_id, Collection.user_id == user.id).first()
    if c is None:
        return RedirectResponse("/dashboard/collections", status_code=303)
    db.query(CollectionPrint).filter(
        CollectionPrint.collection_id == c.id, CollectionPrint.print_id == print_id
    ).delete(synchronize_session=False)
    db.commit()
    return RedirectResponse(f"/dashboard/collections/{c.id}", status_code=303)


# ============== Filament preview studio ==============

@router.get("/preview", response_class=HTMLResponse)
def filament_preview(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    if not filament_preview_enabled():
        return RedirectResponse("/dashboard", status_code=303)
    fils = db.query(Filament).filter(Filament.user_id == user.id).order_by(Filament.brand, Filament.material).all()
    filaments = [
        # Pass the RAW hex (empty when absent) so the viewer can derive a color from
        # color_name instead of washing a null-hex "Matte Black" out to neutral grey.
        # id → the "Buy this filament" link hits the tracked /buy redirector.
        {"id": f.id, "brand": f.brand, "material": f.material, "finish": f.finish or "",
         "color_hex": f.color_hex or "", "color_name": f.color_name or ""}
        for f in fils
    ]

    # Buyable catalog = distinct filaments the whole community has logged (not just
    # this user's), excluding the ones this user already owns. Buy → tracked redirector.
    owned_keys = {(f.brand.lower(), f.material.lower(), (f.finish or "").lower(), (f.color_name or "").lower()) for f in fils}
    catalog = build_preview_catalog(db, exclude_keys=owned_keys, buy_base="/dashboard/filaments/buy-search")

    return templates.TemplateResponse(
        request, "dashboard/preview.html",
        _ctx(user, db=db, section="preview", filaments=filaments, catalog=catalog),
    )


@router.get("/filaments/buy-search")
def buy_filament_search(
    request: Request,
    brand: str = "",
    material: str = "",
    color: str = "",
    finish: str = "",
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Tracked Buy for a catalog (non-owned) filament → brand store search."""
    if (r := _require_user(user)) is not None:
        return r
    target = store_search_url(brand, material, color, finish)
    if not target:
        return RedirectResponse("/dashboard/filaments", status_code=303)
    from filament_import_service import detect_store
    store = detect_store(target)
    record_click(db, request, user_id=user.id, store=store, surface="dashboard_catalog_buy")
    _log.info("catalog buy click user=%s brand=%s store=%s", user.id, brand, store)
    return RedirectResponse(target, status_code=302)


# ============== Data export ==============

def _export_filename(user: User, ext: str) -> str:
    stamp = datetime.utcnow().strftime("%Y-%m-%d")
    return f"printshelf-export-{user.username}-{stamp}.{ext}"


@router.get("/account/export.json")
def export_json(
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Full account data dump (owner only) — printers, filaments, prints."""
    if (r := _require_user(user)) is not None:
        return r

    printers = db.query(Printer).filter(Printer.user_id == user.id).order_by(Printer.created_at).all()
    filaments = db.query(Filament).filter(Filament.user_id == user.id).order_by(Filament.created_at).all()
    prints = db.query(Print).filter(Print.user_id == user.id).order_by(Print.created_at).all()

    # Print links keyed by print for inline embedding.
    links_by_print: dict[int, list] = {}
    for lk in db.query(PrintLink).filter(PrintLink.user_id == user.id).order_by(PrintLink.sort_order).all():
        links_by_print.setdefault(lk.print_id, []).append({"label": lk.label, "url": lk.url})

    def print_entry(p: Print) -> dict:
        d = p.to_dict()
        d["links"] = links_by_print.get(p.id, [])
        return d

    payload = {
        "exportedAt": datetime.utcnow().isoformat() + "Z",
        "account": {
            "username": user.username,
            "displayName": user.display_name,
            "email": user.email,
            "bio": user.bio,
            "socials": user.socials or {},
            "createdAt": user.created_at.isoformat() if user.created_at else None,
        },
        "printers": [pr.to_dict() for pr in printers],
        "filaments": [f.to_dict() for f in filaments],
        "prints": [print_entry(p) for p in prints],
    }
    body = json.dumps(payload, indent=2, ensure_ascii=False)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{_export_filename(user, "json")}"'},
    )


@router.get("/account/export.csv")
def export_csv(
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    """Prints flattened to CSV for spreadsheets (owner only)."""
    if (r := _require_user(user)) is not None:
        return r

    prints = db.query(Print).filter(Print.user_id == user.id).order_by(Print.created_at).all()

    # Resolve printer names + filament labels so the CSV is human-readable (no IDs).
    printers = {pr.id: pr for pr in db.query(Printer).filter(Printer.user_id == user.id).all()}
    filaments = {f.id: f for f in db.query(Filament).filter(Filament.user_id == user.id).all()}

    def printer_name(pid):
        pr = printers.get(pid)
        if not pr:
            return ""
        return ((pr.brand or "") + " " + (pr.model or "")).strip() or pr.name

    def material_list(fids):
        out = []
        for fid in fids or []:
            f = filaments.get(fid)
            if f:
                out.append(f"{f.brand} {f.material}" + (f" {f.color_name}" if f.color_name else ""))
        return "; ".join(out)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "title", "designer", "status", "rating", "category", "printer", "filaments",
        "layer_height_mm", "infill_pct", "supports", "print_time_mins", "filament_used_g",
        "print_date", "created_at", "is_public", "source_platform", "source_url", "video_url", "notes",
    ])
    for p in prints:
        writer.writerow([
            p.title, p.designer or "", p.status, p.rating or "", p.category or "",
            printer_name(p.printer_id), material_list(p.filament_ids),
            p.layer_height if p.layer_height is not None else "",
            p.infill_pct if p.infill_pct is not None else "",
            "" if p.supports is None else ("yes" if p.supports else "no"),
            p.print_time_mins if p.print_time_mins is not None else "",
            p.filament_used_g if p.filament_used_g is not None else "",
            p.print_date.isoformat() if p.print_date else "",
            p.created_at.isoformat() if p.created_at else "",
            "yes" if p.is_public else "no",
            p.source_platform or "", p.source_url or "", p.video_url or "", p.notes or "",
        ])

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{_export_filename(user, "csv")}"'},
    )


# ============== Account deletion ==============

@router.get("/account/delete", response_class=HTMLResponse)
def delete_account_confirm(
    request: Request,
    user: Optional[User] = Depends(get_current_user_web_optional),
):
    if (r := _require_user(user)) is not None:
        return r
    return templates.TemplateResponse(
        request, "dashboard/delete_account.html",
        {"current_user": user, "user": user},
    )


@router.post("/account/delete")
def delete_account(
    request: Request,
    confirm: str = Form(""),
    user: Optional[User] = Depends(get_current_user_web_optional),
    db: Session = Depends(get_db),
):
    if (r := _require_user(user)) is not None:
        return r
    if confirm.strip().upper() != "DELETE":
        return templates.TemplateResponse(
            request, "dashboard/delete_account.html",
            {"current_user": user, "user": user, "error": "Type DELETE to confirm."},
            status_code=422,
        )

    # Stop billing first: deleting the account must not leave a live subscription.
    cancel_user_subscription(user)

    # Delete R2 photos (best-effort). Storage keys are content-addressed and a
    # photo_url is free text, so only delete an image nobody else references.
    def _shared(url: str) -> bool:
        return (
            db.query(Print.id).filter(Print.user_id != user.id, Print.photo_url == url).first() is not None
            or db.query(User.id).filter(User.id != user.id, User.avatar_url == url).first() is not None
        )

    prints = db.query(Print).filter(Print.user_id == user.id).all()
    for url in {p.photo_url for p in prints if p.photo_url} | ({user.avatar_url} if user.avatar_url else set()):
        if not _shared(url):
            delete_image(url)

    # Delete all user data
    db.query(Print).filter(Print.user_id == user.id).delete()
    db.query(Filament).filter(Filament.user_id == user.id).delete()
    db.query(Printer).filter(Printer.user_id == user.id).delete()
    db.query(Follow).filter(
        (Follow.follower_id == user.id) | (Follow.following_id == user.id)
    ).delete(synchronize_session=False)
    db.delete(user)
    db.commit()

    response = RedirectResponse("/?deleted=1", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response
