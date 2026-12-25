import contextlib
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import bins, bricklink, brickowl, cartparse, csvlist, db, jobs, lego, orders, partlists, rebrickable, sourcing, steps, swaps, views
from .checklist import build_checklist, render_checklist_html, render_checklist_pdf
from .config import APP_PASSCODE, SECRET, REBRICKABLE_API_KEY, DATA_DIR, CHROMIUM_PATH

LOG_PATH = DATA_DIR / "app.log"
_handler = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
for _name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
    logging.getLogger(_name).addHandler(_handler)
logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger("lego_buyer")

templates = Jinja2Templates(directory="app/templates")


def _asset_version():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=os.path.join(os.path.dirname(__file__), ".."),
                              capture_output=True, text=True, timeout=5).stdout.strip() or str(int(time.time()))
    except Exception:
        return str(int(time.time()))


ASSET_V = _asset_version()
templates.env.globals["asset_v"] = ASSET_V

COOKIE = "lb_auth"


def _token() -> str:
    return hmac.new(SECRET.encode(), b"lego-buyer-session", hashlib.sha256).hexdigest()


def _authed(request: Request) -> bool:
    if not APP_PASSCODE:
        return True  # No passcode configured: open (dev only).
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if path.startswith("/static/") or path in ("/login", "/health", "/sw.js", "/manifest.webmanifest") or _authed(request):
            resp = await call_next(request)
            if path.startswith("/static/") or path == "/sw.js":
                # Phones cache JS/CSS aggressively; force a revalidation so updates show up on the next load.
                resp.headers["Cache-Control"] = "no-cache, must-revalidate"
            return resp
        if path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse(f"/login?next={path}", status_code=303)


# ---------- Pages ----------

async def login(request: Request):
    error = None
    if request.method == "POST":
        form = await request.form()
        if APP_PASSCODE and hmac.compare_digest(form.get("passcode", "").strip(), APP_PASSCODE):
            resp = RedirectResponse(form.get("next") or "/", status_code=303)
            resp.set_cookie(COOKIE, _token(), max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax")
            return resp
        error = "That passcode isn't right."
    return templates.TemplateResponse(request, "login.html", {"error": error, "next": request.query_params.get("next", "/")})


async def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {"set_num": None, "view_keys": "", "sets": db.list_sets()})


async def set_page(request: Request):
    set_num = request.path_params["set_num"]
    if not db.get_set(set_num):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "index.html", {"set_num": set_num, "view_keys": "", "sets": db.list_sets()})


async def view_page(request: Request):
    keys = views.parse_keys(request.path_params["keys"])
    if not views.view_info(keys):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "index.html", {"set_num": "", "view_keys": ",".join(keys), "sets": db.list_sets()})


async def bins_page(request: Request):
    return templates.TemplateResponse(request, "bins.html", {})


async def bins_print_page(request: Request):
    """One printable page: every bin in order with the part types filed in it and what those look like."""
    return templates.TemplateResponse(request, "bins_print.html", {"layout": bins.layout(), "hint": bins.hint})


async def api_bins(request: Request):
    """GET the storage bins (categories grouped and ordered); POST {"bins": [...]} to save; DELETE to go back to the suggestion."""
    if request.method == "GET":
        return JSONResponse(bins.layout())
    if request.method == "DELETE":
        return JSONResponse(bins.reset())
    try:
        return JSONResponse(bins.save((await request.json()).get("bins")))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


async def admin_page(request: Request):
    return templates.TemplateResponse(request, "admin.html", {"sets": db.list_sets()})


async def sw(request: Request):
    # Served from the root so the worker's scope covers the whole app.
    return FileResponse("app/static/sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})


async def manifest(request: Request):
    return JSONResponse(
        {
            "name": "Lego Buyer", "short_name": "Lego Buyer", "start_url": "/", "display": "standalone",
            "background_color": "#f4f1e8", "theme_color": "#0c2117",
            "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
        },
        media_type="application/manifest+json",
    )


async def health(request: Request):
    return JSONResponse(
        {
            "ok": True,
            "rebrickable_key": bool(REBRICKABLE_API_KEY),
            "brickowl_key": bool(brickowl.api_key()),
            "passcode": bool(APP_PASSCODE),
        }
    )


# ---------- API ----------

def _looks_like_set_num(raw):
    return bool(re.fullmatch(r"[A-Za-z0-9]+(?:-\d+)?(?:-[A-Za-z]\d+)*", raw)) and any(ch.isdigit() for ch in raw)


async def api_sets(request: Request):
    """POST {"set_num": text}: add whatever the text names. Tried in order: a BrickOwl wishlist (bo-<id>),
    a parts list bundled with the app (its name or slug), a minifigure (fig-<n>), a Rebrickable set number
    (falling back to an inventory bundled with the app, then - for B-models and sub-sets - the set's page
    on rebrickable.com), and finally a minifigure search (BrickOwl / BrickLink id or name).
    Answers {"set"} when it is loaded, {"job"} when an import was started, or {"candidates"} to choose from."""
    if request.method == "POST":
        body = await request.json()
        raw = (body.get("set_num") or "").strip()
        low = raw.lower()
        log.info("load list: %r", raw)
        if low.startswith("bo-"):
            return JSONResponse({"job": jobs.start_wishlist_import(raw[3:]), "set": None})
        pl = partlists.find(raw)
        if pl:
            return JSONResponse({"job": jobs.start_partlist_import(pl["slug"]), "set": None})
        if low.startswith(partlists.PREFIX):
            return JSONResponse({"error": f"No bundled parts list called {raw[len(partlists.PREFIX):]!r}."}, status_code=400)
        tried_set = False
        try:
            if low.startswith("fig-"):
                set_info, parts, figs, cats, colors = await run_in_threadpool(rebrickable.fetch_minifig, low)
                db.replace_set(set_info, parts, figs, cats, colors)
                return JSONResponse({"set": db.get_set(set_info["set_num"])})
            if _looks_like_set_num(raw):
                tried_set = True
                set_num = rebrickable.normalize_set_num(raw)
                try:
                    set_info, parts, figs, cats, colors = await run_in_threadpool(rebrickable.fetch_set, set_num)
                    db.replace_set(set_info, parts, figs, cats, colors)
                    return JSONResponse({"set": db.get_set(set_info["set_num"])})
                except rebrickable.RebrickableError as e:
                    if "doesn't know" not in str(e):
                        raise
                inv = csvlist.bundled(set_num)
                if inv:
                    # Not in the API, but its inventory ships with the app.
                    return JSONResponse({"job": jobs.start_csv_import(set_num, inv["name"], inv["rows"], as_set={"set_num": set_num, "year": inv["year"], "img": inv["img"]}), "set": None})
                if re.search(r"-[bs]\d+$", set_num):
                    # B-models and sub-sets have a page on rebrickable.com but no API entry: read the page.
                    return JSONResponse({"job": jobs.start_csv_import(set_num, set_num, None, as_set={"set_num": set_num}, from_site=True), "set": None})
        except rebrickable.RebrickableError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception as e:  # network etc.
            return JSONResponse({"error": f"Couldn't load the set: {e}"}, status_code=502)
        # Not a set: a minifigure by BrickOwl id, BrickLink id or name?
        try:
            cands, notes, source = await run_in_threadpool(brickowl.resolve_minifig, raw)
        except Exception as e:
            log.exception("load list: minifig resolve failed for %r", raw)
            cands, notes, source = [], [f"minifigure lookup failed: {e}"], {}
        if cands:
            return JSONResponse({"candidates": cands, "notes": notes, "source": source, "tried_set": tried_set})
        what = "a Rebrickable set number, a bundled parts list or a minifigure" if tried_set else "a bundled parts list or a minifigure"
        return JSONResponse({"error": f"Nothing found for “{raw}”: it isn't {what}." + (f" ({'; '.join(notes)})" if notes else "")}, status_code=400)
    return JSONResponse({"sets": db.list_sets()})


async def api_set(request: Request):
    set_num = request.path_params["set_num"]
    s = db.get_set(set_num)
    if not s:
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "DELETE":
        db.delete_set(set_num)
        return JSONResponse({"ok": True})
    parts, figs = db.set_items(set_num)
    return JSONResponse({"set": s, "parts": parts, "minifigs": figs, "rev": db.get_rev(set_num)})


async def api_progress(request: Request):
    set_num = request.path_params["set_num"]
    if request.method == "GET":
        client_rev = int(request.query_params.get("rev", "-1"))
        rev = db.get_rev(set_num)
        if rev == client_rev:
            return JSONResponse({"rev": rev, "changed": False})
        return JSONResponse({"rev": rev, "changed": True, "progress": db.progress_snapshot(set_num), "set": db.get_set(set_num), "steps_meta": db.steps_meta(set_num)})
    body = await request.json()
    key, field, who = body.get("key"), body.get("field"), (body.get("who") or "")[:40]
    if field not in ("owned", "found_exact", "found_alt") or not key:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if "value" in body:
        row = db.set_progress(set_num, key, who, **{field: body["value"]})
    else:
        row = db.adjust_progress(set_num, key, field, body.get("delta", 1), who)
    return JSONResponse(row)


async def api_settings(request: Request):
    set_num = request.path_params["set_num"]
    body = await request.json()
    db.update_set_settings(set_num, **body)
    return JSONResponse({"set": db.get_set(set_num), "rev": db.get_rev(set_num)})


async def api_finish_trip(request: Request):
    set_num = request.path_params["set_num"]
    body = await request.json()
    summary = db.finish_trip(set_num, (body.get("who") or "")[:40])
    return JSONResponse({**summary, "rev": db.get_rev(set_num)})


async def api_reset(request: Request):
    set_num = request.path_params["set_num"]
    body = await request.json()
    db.reset_progress(set_num, body.get("fields", []))
    return JSONResponse({"rev": db.get_rev(set_num)})


async def api_build_start(request: Request):
    """Switch a set to build mode: everything not yet counted becomes owned; missing parts get marked as you build.
    {"reset": true} starts over: all counts are dropped and everything is owned in full again."""
    set_num = request.path_params["set_num"]
    if not db.get_set(set_num):
        return JSONResponse({"error": "not found"}, status_code=404)
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    reset = bool(body.get("reset"))
    res = db.start_build_mode(set_num, (body.get("who") or "")[:40], reset=reset)
    log.info("build mode %s: %s (%d items marked owned)", "reset" if reset else "started", set_num, res["marked"])
    return JSONResponse({**res, "set": db.get_set(set_num)})


async def api_steps(request: Request):
    """Build order. GET: steps with parts resolved to inventory keys. POST: import an LDraw (.ldr/.mpd) or JSON
    file (multipart 'file', or raw text/JSON body). DELETE: forget the build order."""
    set_num = request.path_params["set_num"]
    if not db.get_set(set_num):
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "GET":
        job = jobs.status(f"steps:{set_num}")
        meta = db.steps_meta(set_num)
        if meta and steps.bundled_path(set_num) and job.get("state") not in ("running", "failed") and steps.needs_reimport(meta, set_num):
            meta = None  # bundled file replaced, or imported before element-id lookups existed: do it again
        if not meta and steps.bundled_path(set_num) and job.get("state") not in ("running", "failed"):
            # First look at a set we ship a build order for: import it in the background (element-id
            # lookups on Rebrickable can take a minute) and let the page poll for it.
            job = jobs.start_steps_import(set_num, bundled=True)
            log.info("bundled build order import started for %s", set_num)
        return JSONResponse({"steps": db.steps(set_num), "meta": db.steps_meta(set_num), "rev": db.get_rev(set_num), "job": job})
    if request.method == "DELETE":
        db.delete_steps(set_num)
        return JSONResponse({"ok": True, "rev": db.get_rev(set_num)})
    ctype = request.headers.get("content-type", "")
    text, filename = "", ""
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        up = form.get("file")
        if up is not None and getattr(up, "filename", None):
            filename = up.filename
            text = (await up.read()).decode("utf-8", errors="replace")
        else:
            text = form.get("text") or ""
    else:
        text = (await request.body()).decode("utf-8", errors="replace")
    if not text.strip():
        return JSONResponse({"error": "no file or text given"}, status_code=400)
    job = jobs.start_steps_import(set_num, text=text, filename=filename)
    log.info("steps import started: %s from %s (%d bytes)", set_num, filename or "text", len(text))
    return JSONResponse({"job": job, "rev": db.get_rev(set_num)})


async def api_prices(request: Request):
    set_num = request.path_params["set_num"]
    if not db.get_set(set_num):
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "POST":
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        return JSONResponse(jobs.start_price_job(set_num, force=bool(body.get("force"))))
    return JSONResponse(jobs.status(f"prices:{set_num}"))


def _buyplan(s, parts, job):
    """What's still needed after owned + found, priced against LEGO with the US fee rules applied."""
    count_alt = bool(s.get("count_alt", 1))
    items = []
    for p in parts:
        if p["is_spare"] and not s.get("include_spares"):
            continue
        rem = max(0, p["quantity"] - p["owned"] - p["found_exact"] - (p["found_alt"] if count_alt else 0))
        if rem <= 0:
            continue
        sold = p.get("lego_price") is not None and p.get("lego_available")
        items.append({"key": p["key"], "element_id": p["element_id"], "qty": rem, "price": p.get("lego_price"),
                      "tier": p.get("tier") if sold else None, "sold_by_lego": bool(sold), "checked": p.get("price_checked_at") is not None})
    lego_items = [i for i in items if i["sold_by_lego"]]
    plan = lego.plan_fees(lego_items)
    return {
        "lego": plan,
        "lego_lots": len(lego_items),
        "not_sold_by_lego": [i for i in items if i["checked"] and not i["sold_by_lego"]],
        "unpriced": [i for i in items if not i["checked"]],
        "job": job,
    }


async def api_buyplan(request: Request):
    set_num = request.path_params["set_num"]
    s = db.get_set(set_num)
    if not s:
        return JSONResponse({"error": "not found"}, status_code=404)
    parts, figs = db.set_items(set_num)
    return JSONResponse(_buyplan(s, parts, jobs.status(f"prices:{set_num}")))


# ---------- Sourcing (set or view) ----------

def _target(ident):
    """'75424-1' -> (info, parts, [set_num]); 'v:a,b' -> (view info, merged parts, [a, b])."""
    if ident.startswith("v:"):
        keys = views.parse_keys(ident[2:])
        info = views.view_info(keys)
        if not info:
            return None, [], []
        parts, _ = views.items(keys)
        return info, parts, keys
    info = db.get_set(ident)
    if not info:
        return None, [], []
    parts, _ = db.set_items(ident)
    return info, parts, [ident]


async def api_sourcing(request: Request):
    info, parts, keys = _target(request.path_params["ident"])
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    items = sourcing.needed_items(info, parts)
    ident = request.path_params["ident"]
    carts = db.carts(ident)
    opts = {"market_shipping": None}
    try:
        if request.query_params.get("ship") not in (None, ""):
            opts["market_shipping"] = max(0.0, float(request.query_params["ship"]))
    except ValueError:
        pass
    # "What if" assumptions for LEGO: a cash-back / discount percentage, and fees + shipping waived.
    try:
        opts["lego_off"] = min(90.0, max(0.0, float(request.query_params.get("lego_off") or 0))) / 100
    except ValueError:
        opts["lego_off"] = 0.0
    opts["lego_free"] = request.query_params.get("lego_free") in ("1", "true")
    # The newest imported cart that lists its lots prices the estimates: what each part costs there and
    # which stores (and so how much shipping) a given split still needs.
    lot_cart = next((c for c in carts if any(st.get("lot_list") for st in c["stores"])), None)
    ctx = sourcing.cart_context(items, lot_cart) if lot_cart else None
    if ctx:
        opts["cart"] = ctx
        marker = f"{sourcing.ALLOC_VERSION}:{lot_cart['id']}"
        if db.setting_get(f"bo_alloc:{ident}") != marker:
            # Carts imported by an older version stored each part's cheapest lot price; store the real average once.
            prices = sourcing.alloc_prices(items, ctx["alloc"])
            if prices:
                await run_in_threadpool(db.save_bo_prices, prices)
            db.setting_set(f"bo_alloc:{ident}", marker)
    sc = sourcing.scenarios(items, opts) + sourcing.cart_scenarios(items, carts, opts)
    sc.sort(key=lambda x: (bool(x.get("incomplete")), x["total"]))
    lego_info = {"off": round(opts["lego_off"] * 100, 2), "free": opts["lego_free"]}
    ship_info = {"user": opts["market_shipping"], "default": sourcing.DEFAULTS["market_shipping"],
                 "cart": ({"name": lot_cart["name"], "total": lot_cart["shipping_total"], "stores": len(lot_cart["stores"]),
                           "unmatched_lots": len(ctx["unmatched"])} if ctx else None)}
    bl_job = jobs.status(f"blprices:{keys[0]}")
    bo_ok, bo_skipped = sourcing.brickowl_wishlist_items(items)
    return JSONResponse({
        "items": items, "scenarios": sc, "shipping": ship_info, "lego_assume": lego_info, "bricklink_configured": bricklink.configured(), "bl_job": bl_job,
        "bo_push": jobs.status(f"bopush:{keys[0]}"), "bo_skipped": [i["key"] for i in bo_skipped],
        "unpriced_lego": sum(1 for i in items if not i["lego_checked"]), "unpriced_bl": sum(1 for i in items if not i["bl_checked"]),
    })


async def api_sourcing_bl(request: Request):
    info, parts, keys = _target(request.path_params["ident"])
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not bricklink.configured():
        return JSONResponse({"error": "BrickLink API credentials are not set. Add BRICKLINK_CONSUMER_KEY, BRICKLINK_CONSUMER_SECRET, BRICKLINK_TOKEN and BRICKLINK_TOKEN_SECRET to /etc/lego-buyer.env and restart."}, status_code=400)
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    items = sourcing.needed_items(info, parts)
    needed_keys = {i["key"] for i in items}
    want = [p for p in parts if p["key"] in needed_keys] if not info.get("kind") == "view" else [p for p in parts if p["key"] in needed_keys]
    for k in keys:
        jobs.start_bricklink_job(k, want, force=bool(body.get("force")))
    return JSONResponse(jobs.status(f"blprices:{keys[0]}"))


async def api_sourcing_bo(request: Request):
    """Create/replace a BrickOwl wishlist with the parts chosen for the marketplace."""
    info, parts, keys = _target(request.path_params["ident"])
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    body = await request.json()
    items = sourcing.needed_items(info, parts)
    chosen = set(body.get("keys") or [i["key"] for i in items])
    ok, skipped = sourcing.brickowl_wishlist_items([i for i in items if i["key"] in chosen])
    if not ok:
        return JSONResponse({"error": "none of the chosen parts have BrickOwl IDs"}, status_code=400)
    name = (body.get("name") or f"Lego Buyer: {info['name']}")[:60]
    return JSONResponse({**jobs.start_brickowl_push(keys[0], name, ok), "skipped": [i["key"] for i in skipped]})


async def api_carts(request: Request):
    """Imported cart configurations. POST body: {source, name, stores:[{name, subtotal, shipping, lots}], keys:[...], url}."""
    ident = request.path_params["ident"]
    if request.method == "GET":
        return JSONResponse({"carts": db.carts(ident)})
    if request.method == "DELETE":
        db.delete_cart(int(request.query_params.get("id", "0")))
        return JSONResponse({"ok": True})
    body = await request.json()
    stores = body.get("stores") or []
    try:
        parts_total = float(body.get("parts_total") if body.get("parts_total") is not None else sum(float(s.get("subtotal") or 0) for s in stores))
        ship_total = float(body.get("shipping_total") if body.get("shipping_total") is not None else sum(float(s.get("shipping") or 0) for s in stores))
    except (TypeError, ValueError):
        return JSONResponse({"error": "subtotal/shipping must be numbers"}, status_code=400)
    name = (body.get("name") or time.strftime("%b %d %H:%M"))[:60]
    cid = db.add_cart(ident, (body.get("source") or "BrickOwl")[:20], name, stores, body.get("keys") or [], parts_total, ship_total,
                      body.get("lots_covered"), body.get("lots_missing"), body.get("url"))
    log.info("cart imported: %s %s %s total=%.2f", ident, body.get("source"), name, parts_total + ship_total)
    return JSONResponse({"id": cid})


async def api_cart_import(request: Request):
    """Import BrickOwl's "Buy Wishlist" page: multipart with a 'file' (PDF or .txt) or form/json 'text'."""
    ident = request.path_params["ident"]
    info, parts, keys = _target(ident)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    ctype = request.headers.get("content-type", "")
    text, name, source, page = "", "", "BrickOwl", None
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        up = form.get("file")
        name = (form.get("name") or "")[:60]
        source = (form.get("source") or "BrickOwl")[:20]
        if up is not None and getattr(up, "filename", None):
            data = await up.read()
            kind = None if data[:5] == b"%PDF-" else _page_kind(data)
            if kind in ("lego_order", "bo_order"):
                return await _import_order(ident, info, parts, data)
            if kind == "lego_bag":
                return await _import_lego_bag(ident, info, parts, data, False)
            if up.filename.lower().endswith(".pdf") or data[:5] == b"%PDF-":
                try:
                    text = cartparse.pdf_text(data)
                except ValueError as e:
                    return JSONResponse({"error": str(e)}, status_code=400)
            elif cartparse.is_page(data, up.filename):
                try:
                    page = cartparse.parse_buy_wishlist_page(data)
                except ValueError as e:
                    return JSONResponse({"error": str(e)}, status_code=400)
            else:
                text = data.decode("utf-8", "replace")
        else:
            text = form.get("text") or ""
    else:
        body = await request.json()
        text, name, source = body.get("text") or "", (body.get("name") or "")[:60], (body.get("source") or "BrickOwl")[:20]
    parsed = page or cartparse.parse_buy_wishlist(text)
    if not parsed["stores"]:
        return JSONResponse({"error": "Couldn't find any store rows. Save the Buy Wishlist page (Webpage, Single File .mht) and upload it, or paste the whole page text."}, status_code=400)
    items = sourcing.needed_items(info, parts)
    chosen_keys = body_keys = None
    if ctype.startswith("multipart/form-data"):
        body_keys = form.get("keys")
    lot_prices, matched_keys, unmatched = {}, set(), []
    n_lots = sum(len(st.get("lot_list") or []) for st in parsed["stores"])
    if n_lots:
        # The saved page lists every allocated lot: remember each part's real BrickOwl price for the per-part comparison.
        alloc, unmatched = sourcing.allocate(items, parsed["stores"])
        lot_prices, matched_keys = sourcing.alloc_prices(items, alloc), set(alloc)
        if lot_prices:
            await run_in_threadpool(db.save_bo_prices, lot_prices)
    if body_keys:
        chosen_keys = [k for k in body_keys.split(",") if k]
    elif matched_keys:
        chosen_keys = sorted(matched_keys)
    else:
        chosen_keys = [i["key"] for i in items if i["lego_price"] is None]
    label = name or f"{len(parsed['stores'])} store{'s' if len(parsed['stores']) != 1 else ''} · {time.strftime('%b %d %H:%M')}"
    parts_total = round(sum(st["subtotal"] for st in parsed["stores"]), 2)
    ship_total = round(sum(st["shipping"] for st in parsed["stores"]), 2)
    stores = [{**st, "lot_list": st.get("lot_list") or []} for st in parsed["stores"]]
    cid = db.add_cart(ident, source, label, stores, chosen_keys, parts_total, ship_total,
                      parsed["lots_covered"], parsed["lots_missing"], parsed["url"])
    if lot_prices:
        db.setting_set(f"bo_alloc:{ident}", f"{sourcing.ALLOC_VERSION}:{cid}")
    no_lot = [f"{i['color_name']} {i['name']}" for i in items if n_lots and i["key"] in set(chosen_keys) and i["key"] not in matched_keys]
    log.info("cart imported from page: %s %s stores=%d total=%.2f missing=%s lots=%d matched=%d unmatched=%d",
             ident, label, len(parsed["stores"]), parsed["total"], parsed["lots_missing"], n_lots, len(matched_keys), len(unmatched))
    return JSONResponse({"id": cid, "stores": [{k: v for k, v in st.items() if k != "lot_list"} for st in stores], "total": parsed["total"],
                         "lots_covered": parsed["lots_covered"], "lots_missing": parsed["lots_missing"],
                         "lots": n_lots, "matched": len(matched_keys), "priced": len(lot_prices), "unmatched": unmatched[:40],
                         "parts_without_lot": no_lot[:40]})


async def api_sourcing_export(request: Request):
    """Everything the Buy tab is computed from, as one JSON file to attach when something looks wrong:
    each part with its counts and LEGO / BrickLink / BrickOwl prices, the imported carts with their lots,
    and the scenarios as the server works them out."""
    ident = request.path_params["ident"]
    info, parts, keys = _target(ident)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    items = sourcing.needed_items(info, parts)
    carts = db.carts(ident)
    lot_cart = next((c for c in carts if any(st.get("lot_list") for st in c["stores"])), None)
    opts = {"market_shipping": None}
    ctx = sourcing.cart_context(items, lot_cart) if lot_cart else None
    if ctx:
        opts["cart"] = ctx
    fields = ("key", "part_num", "part_name", "color_id", "color_name", "element_id", "quantity", "is_spare", "owned", "found_exact", "found_alt",
              "lego_price", "lego_tier", "tier_manual", "tier", "lego_available", "lego_limit", "lego_error", "price_checked_at",
              "bl_price", "bl_qty", "bl_checked_at", "bo_price", "bo_qty", "bo_store", "bo_checked_at")
    out = {
        "exported_at": time.time(), "app_version": _git("rev-parse", "--short", "HEAD"), "ident": ident,
        "list": {k: info.get(k) for k in ("set_num", "name", "kind", "num_parts", "include_spares", "count_alt", "import_notes")},
        "parts": [{**{f: p.get(f) for f in fields},
                   "ids": {k: v for k, v in ((p.get("external_ids") or {}).get("part") or {}).items() if k in ("LEGO", "BrickLink", "BrickOwl")},
                   "bo_colors": ((p.get("external_ids") or {}).get("color") or {}).get("BrickOwl")} for p in parts],
        "carts": carts,
        "cart_match": ({"cart_id": ctx["cart_id"], "alloc": ctx["alloc"], "unmatched_lots": ctx["unmatched"],
                        "parts_without_lot": [i["key"] for i in items if i["key"] not in ctx["alloc"]]} if ctx else None),
        "scenarios": sourcing.scenarios(items, opts) + sourcing.cart_scenarios(items, carts, opts),
        "lego_plan": _buyplan(info, parts, None)["lego"] if not ident.startswith("v:") else None,
        "jobs": {n: jobs.status(f"{n}:{keys[0]}") for n in ("prices", "blprices", "bopush")},
        "keys": {"brickowl": bool(brickowl.api_key()), "bricklink": bricklink.configured()},
    }
    fname = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"lego-buyer-{ident}-{time.strftime('%Y%m%d-%H%M')}.json")
    return Response(json.dumps(out, indent=1, default=str), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


async def api_sourcing_xml(request: Request):
    info, parts, keys = _target(request.path_params["ident"])
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    items = sourcing.needed_items(info, parts)
    chosen = request.query_params.get("keys")
    if chosen:
        ks = set(chosen.split(","))
        items = [i for i in items if i["key"] in ks]
    return Response(sourcing.bricklink_xml(items), media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="wanted-{time.strftime("%Y%m%d")}.xml"'})


def _page_kind(raw):
    """Which saved page this is, so a page dropped on the wrong import box still ends up in the right place:
    "lego_order", "bo_order", "lego_bag" (a Pick a Brick bag) or None (a cart page, a PDF, text...)."""
    try:
        page = cartparse.page_html(raw)
    except Exception:
        return None
    if cartparse.is_lego_order(page):
        return "lego_order"
    if "q-row" in page and re.search(r"Order\s+#\d+\s*\|\s*Brick Owl", page):
        return "bo_order"
    if 'data-test="element-cart-item"' in page:
        return "lego_bag"
    return None


async def _import_order(ident, info, parts, raw):
    kind = _page_kind(raw)
    source = "LEGO" if kind == "lego_order" else "BrickOwl"
    try:
        order = cartparse.parse_lego_order_page(raw) if source == "LEGO" else cartparse.parse_order_page(raw)
    except ValueError as e:
        if kind is None:
            return JSONResponse({"error": "This is neither a BrickOwl order page nor a LEGO order page. Save the page that lists the order's items. (A BrickOwl Buy Wishlist page goes under Import a BrickOwl cart.)"}, status_code=400)
        return JSONResponse({"error": str(e)}, status_code=400)
    old = db.find_order(ident, source, order["order_no"])
    if old and old["applied_at"]:
        return JSONResponse({**orders.summary(old), "already": True, "kind": "order"})
    result = orders.match(info, parts, _figs(ident), order)
    oid = db.save_order(ident, source, order["order_no"], order["store"], order["total"], {"order": order, "result": result},
                        replace_id=old["id"] if old else None)
    s = orders.summary(db.get_order(oid))
    log.info("order import for %s: #%s, %d lots, %d of %d pieces placed", ident, order["order_no"], s["lots"], s["placed"], s["pieces"])
    return JSONResponse({**s, "kind": "order"})


async def _import_lego_bag(ident, info, parts, raw, complete):
    try:
        bag = cartparse.parse_lego_bag(raw)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not bag["items"] and not bag["unavailable"]:
        return JSONResponse({"error": "No pieces found in that page's bag. Save the Pick a Brick page while the bag panel lists the pieces."}, status_code=400)
    items = sourcing.needed_items(info, parts)
    mine = {str(i["element_id"]): i for i in items if i.get("element_id")}
    in_bag = {b["element_id"]: b for b in bag["items"]}
    if complete and not any(el in mine for el in in_bag):
        return JSONResponse({"error": "None of the pieces in that bag are on this list, so nothing was changed. Is it the bag for a different list?"}, status_code=400)

    def save():
        for el, b in in_bag.items():
            db.save_price(el, {"price": b["price"], "tier": None, "available": True, "limit": None})
        gone = set(bag["unavailable"]) | ({el for el in mine if el not in in_bag} if complete else set())
        for el in gone:
            db.save_price(el, None)
        return gone
    gone = await run_in_threadpool(save)
    on_list = [el for el in in_bag if el in mine]
    short = [el for el in on_list if in_bag[el]["qty"] < mine[el]["qty"]]
    log.info("LEGO bag import for %s: %d in bag (%d on this list), %d marked not sold, complete=%s", ident, len(in_bag), len(on_list), len(gone), complete)
    return JSONResponse({
        "kind": "lego_bag", "in_bag": len(in_bag), "on_list": len(on_list), "not_on_list": len(in_bag) - len(on_list),
        "pieces": sum(b["qty"] for b in bag["items"]), "subtotal": bag["subtotal"],
        "not_sold": len(gone), "unknown": 0 if complete else len([el for el in mine if el not in in_bag and el not in gone]),
        "short": len(short), "complete": complete,
    })


def _figs(ident):
    if ident.startswith("v:"):
        return views.items(views.parse_keys(ident[2:]))[1]
    return db.set_items(ident)[1]


async def api_orders(request: Request):
    """GET: the orders imported for this list. POST (multipart 'file'): import a saved BrickOwl or LEGO.com order
    page and match its lots to what the list (or the lists opened together, in their order) still needs."""
    ident = request.path_params["ident"]
    info, parts, keys = _target(ident)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "GET":
        return JSONResponse({"orders": [orders.summary(o) for o in db.orders(ident)]})
    form = await request.form()
    up = form.get("file")
    if up is None or not getattr(up, "filename", None):
        return JSONResponse({"error": "Choose the saved order page first."}, status_code=400)
    raw = await up.read()
    if _page_kind(raw) == "lego_bag":
        return await _import_lego_bag(ident, info, parts, raw, False)
    return await _import_order(ident, info, parts, raw)


async def api_donor_set(request: Request):
    """POST {"set_num"}: a set that is already owned, compared with this list. Its inventory (the loaded copy,
    else straight from Rebrickable) is matched like an order, so the pieces the two share can be marked as
    owned in one go, undone, and printed as a pull list."""
    ident = request.path_params["ident"]
    info, parts, keys = _target(ident)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    body = await request.json()
    try:
        want = rebrickable.normalize_set_num(str(body.get("set_num") or ""))
    except rebrickable.RebrickableError:
        return JSONResponse({"error": "Type the number of the set you own, e.g. 75424."}, status_code=400)
    if want in ([l["set_num"] for l in info.get("lists") or []] + [info["set_num"]]):
        return JSONResponse({"error": "That is this list itself. Type the set whose parts you already have."}, status_code=400)
    donor = db.get_set(want)
    if donor:
        donor_parts = db.set_items(want)[0]
    else:
        try:
            donor, donor_parts, _figs_, _cats, _cols = await run_in_threadpool(rebrickable.fetch_set, want)
        except rebrickable.RebrickableError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    order = orders.from_set(donor, donor_parts)
    if not order["lots"]:
        return JSONResponse({"error": f"{donor['set_num']} has no parts inventory to compare."}, status_code=400)
    old = db.find_order(ident, "Set", donor["set_num"])
    if old and old["applied_at"]:
        return JSONResponse({**orders.summary(old), "already": True, "kind": "order"})
    result = orders.match(info, parts, [], order)
    oid = db.save_order(ident, "Set", donor["set_num"], donor["name"], None, {"order": order, "result": result}, replace_id=old["id"] if old else None)
    s = orders.summary(db.get_order(oid))
    log.info("owned set %s against %s: %d of the set's %d pieces are wanted", donor["set_num"], ident, s["placed"], s["pieces"])
    return JSONResponse({**s, "kind": "order"})


async def api_order(request: Request):
    """POST {"action": "apply" | "undo", "who"}: mark the order's pieces as owned on their lists, or take that back.
    DELETE: forget the order (owned counts stay as they are)."""
    o = db.get_order(int(request.path_params["order_id"]))
    if not o:
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "DELETE":
        db.delete_order(o["id"])
        return JSONResponse({"ok": True})
    body = await request.json()
    action, who = body.get("action"), (body.get("who") or "")[:40]
    if action == "apply" and o["applied_at"]:
        return JSONResponse({"error": "This order's pieces are already marked as owned."}, status_code=400)
    if action == "undo" and not o["applied_at"]:
        return JSONResponse({"error": "This order's pieces are not marked as owned."}, status_code=400)
    if action not in ("apply", "undo"):
        return JSONResponse({"error": "unknown action"}, status_code=400)
    n = await run_in_threadpool(orders.apply, o, who, action == "undo")
    log.info("order #%s %s: %d pieces", o["order_no"], action, n)
    return JSONResponse({**orders.summary(db.get_order(o["id"])), "changed": n})


async def order_print_page(request: Request):
    """The sorting sheet for an order: one row per lot, one column per list, the number of pieces for each."""
    o = db.get_order(int(request.path_params["order_id"]))
    if not o:
        return Response("No such order", status_code=404)
    res = o["data"]["result"]
    if o["source"] != "Set" and any(r["matched"] and "on_lists" not in r for r in res["rows"]):
        # An order matched before the sheet named the lists a part is on: look those up now. Which lists
        # have a part does not depend on what has been marked since, only the split did.
        try:
            info, parts, _keys = _target(o["ident"])
            if info:
                fresh = orders.match(info, parts, _figs(o["ident"]), o["data"]["order"])["rows"]
                for r, f in zip(res["rows"], fresh):
                    r.setdefault("on_lists", f.get("on_lists") or [])
        except Exception:
            log.exception("order %s: could not look up which lists its parts are on", o["id"])
    cols = [l for l in res["lists"] if any(s["set_num"] == l["set_num"] for r in res["rows"] for s in r["split"])]
    rows = []
    for n, r in enumerate(res["rows"]):
        per = {}
        for s in r["split"]:
            per[s["set_num"]] = per.get(s["set_num"], 0) + s["qty"]
        only = next(iter(per)) if len(per) == 1 and not r["extra"] else None
        # For pieces no list still needed: the lists that use this part, with how many each uses.
        where = ", ".join(f"{l['name']} (uses {l['quantity']})" for l in r.get("on_lists") or []) if r["extra"] and r["matched"] else ""
        rows.append({**r, "n": n, "per": per, "only": only, "where": where})
    from_set = o["source"] == "Set"
    if from_set:  # a pull list: only what this list takes out of the owned set
        rows = [r for r in rows if r["per"]]
        for r in rows:
            r["qty"], r["extra"], r["only"] = sum(r["per"].values()), 0, (next(iter(r["per"])) if len(r["per"]) == 1 else None)
            r["note"] = "; ".join(n for n in (r["note"] or "").split("; ") if n and "more than still needed" not in n)
    totals = {l["set_num"]: sum(r["per"].get(l["set_num"], 0) for r in rows) for l in cols}
    return templates.TemplateResponse(request, "order_print.html", {
        "o": o, "order": o["data"]["order"], "cols": cols, "rows": rows, "totals": totals, "from_set": from_set,
        "other": sum(r["extra"] for r in rows), "pieces": sum(r["qty"] for r in rows)})


async def api_lego_bag_import(request: Request):
    """Import a saved LEGO Pick a Brick page (multipart 'file'): every piece in the bag gets LEGO's real
    price and counts as sold by LEGO; pieces in its "Unavailable" box count as not sold. With complete=1
    (the whole list was uploaded to LEGO first), every other piece of this list with an element id is
    marked not sold as well. An order page chosen here by mistake is imported as an order."""
    ident = request.path_params["ident"]
    info, parts, keys = _target(ident)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    form = await request.form()
    up = form.get("file")
    if up is None or not getattr(up, "filename", None):
        return JSONResponse({"error": "Choose the saved Pick a Brick page first."}, status_code=400)
    raw = await up.read()
    if _page_kind(raw) in ("lego_order", "bo_order"):
        return await _import_order(ident, info, parts, raw)
    return await _import_lego_bag(ident, info, parts, raw, str(form.get("complete") or "") in ("1", "true", "on"))


async def api_sourcing_pab(request: Request):
    """LEGO Pick a Brick upload file (elementId,quantity). ?keys= limits it to those parts; LEGO takes 200
    different pieces per file, so ?part=2 is the second 200."""
    info, parts, keys = _target(request.path_params["ident"])
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    items = sourcing.needed_items(info, parts)
    chosen = request.query_params.get("keys")
    if chosen is not None:
        ks = set(chosen.split(","))
        items = [i for i in items if i["key"] in ks]
    rows, _ = sourcing.pick_a_brick_rows(items)
    try:
        part = max(1, int(request.query_params.get("part") or 1))
    except ValueError:
        part = 1
    n = sourcing.PAB_MAX_LOTS
    chunk = rows[(part - 1) * n:part * n]
    suffix = f"-{part}" if len(rows) > n else ""
    return Response(sourcing.pick_a_brick_csv(chunk), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="pick-a-brick-{time.strftime("%Y%m%d")}{suffix}.csv"'})


def _market_pricer(ident, items):
    """item -> what one costs on the marketplace (imported cart, else stored BrickOwl / BrickLink price), else at LEGO."""
    lot_cart = next((c for c in db.carts(ident) if any(st.get("lot_list") for st in c["stores"])), None)
    ctx = sourcing.cart_context(items, lot_cart) if lot_cart else None

    def price(i):
        p = sourcing.market_price(i, ctx)
        return p if p is not None else i.get("lego_price")
    return price


async def api_sourcing_swaps(request: Request):
    """GET: the colour-swap scan for this list (a job: {"state", "done", "total", "result"}).
    POST {"min": 0.5}: start a scan of the parts costing at least that much each.
    POST {"name", "swaps": {part key: colour id}}: write everything still needed, with those colours swapped, to a new parts list."""
    ident = request.path_params["ident"]
    info, parts, keys = _target(ident)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "GET":
        return JSONResponse(jobs.status(f"swaps:{ident}"))
    body = await request.json()
    items = sourcing.needed_items(info, parts)
    if "swaps" in body:
        chosen = {str(k): int(v) for k, v in (body.get("swaps") or {}).items()}
        name = (body.get("name") or "").strip() or f"{info['name']} color swap"
        rows = swaps.rows_with_swaps(items, chosen)
        if not rows:
            return JSONResponse({"error": "Nothing is left to buy on this list."}, status_code=400)
        slug = csvlist.slugify(name)
        log.info("colour swap list: %r -> %s, %d rows, %d swapped", name, slug, len(rows), len(chosen))
        return JSONResponse({**jobs.start_csv_import(slug, name, rows), "rows": len(rows), "name": name})
    try:
        min_price = max(0.0, float(body.get("min") if body.get("min") not in (None, "") else 0.5))
    except (TypeError, ValueError):
        min_price = 0.5
    price = await run_in_threadpool(_market_pricer, ident, items)
    return JSONResponse(jobs.start_swap_scan(ident, items, price, min_price))


async def api_tier(request: Request):
    body = await request.json()
    eid, tier = str(body.get("element_id") or ""), body.get("tier")
    if not eid or tier not in (None, "", "Bestseller", "Standard"):
        return JSONResponse({"error": "bad request"}, status_code=400)
    db.set_manual_tier(eid, tier or None)
    return JSONResponse({"ok": True})


# ---------- Combined views (mirror the set endpoints) ----------

def _view(request):
    keys = views.parse_keys(request.path_params["keys"])
    info = views.view_info(keys)
    return keys, info


async def api_view(request: Request):
    keys, info = _view(request)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    parts, figs = views.items(keys)
    return JSONResponse({"set": info, "parts": parts, "minifigs": figs, "rev": views.rev(keys)})


async def api_view_progress(request: Request):
    keys, info = _view(request)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.method == "GET":
        r = views.rev(keys)
        if r == request.query_params.get("rev"):
            return JSONResponse({"rev": r, "changed": False})
        return JSONResponse({"rev": r, "changed": True, "progress": views.progress_snapshot(keys), "set": info})
    body = await request.json()
    key, field, who = body.get("key"), body.get("field"), (body.get("who") or "")[:40]
    if field not in ("owned", "found_exact", "found_alt") or not key:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if "value" in body:
        row = views.set_value(keys, key, field, body["value"], who, bool(info["count_alt"]))
    else:
        row = views.adjust(keys, key, field, body.get("delta", 1), who, bool(info["count_alt"]))
    if row is None:
        return JSONResponse({"error": "unknown item"}, status_code=404)
    return JSONResponse({**row, "rev": views.rev(keys)})


async def api_view_settings(request: Request):
    keys, info = _view(request)
    body = await request.json()
    for k in keys:
        db.update_set_settings(k, **body)
    return JSONResponse({"set": views.view_info(keys), "rev": views.rev(keys)})


async def api_view_reset(request: Request):
    keys, info = _view(request)
    body = await request.json()
    for k in keys:
        db.reset_progress(k, body.get("fields", []))
    return JSONResponse({"rev": views.rev(keys)})


async def api_view_finish_trip(request: Request):
    keys, info = _view(request)
    body = await request.json()
    total = {"pieces": 0, "lots": 0, "lego_value": 0.0}
    for k in keys:
        r = db.finish_trip(k, (body.get("who") or "")[:40])
        for f in total:
            total[f] += r[f]
    total["lego_value"] = round(total["lego_value"], 2)
    return JSONResponse({**total, "rev": views.rev(keys)})


async def api_view_prices(request: Request):
    keys, info = _view(request)
    if request.method == "POST":
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        for k in keys:
            jobs.start_price_job(k, force=bool(body.get("force")))
    sts = [jobs.status(f"prices:{k}") for k in keys]
    agg = {"state": "running" if any(x["state"] == "running" for x in sts) else ("failed" if any(x["state"] == "failed" for x in sts) else ("done" if any(x["state"] == "done" for x in sts) else "idle")),
           "done": sum(x.get("done", 0) for x in sts), "total": sum(x.get("total", 0) for x in sts),
           "errors": sum(x.get("errors", 0) for x in sts), "not_sold": sum(x.get("not_sold", 0) for x in sts),
           "last_error": next((x.get("last_error") for x in sts if x.get("last_error")), None),
           "message": next((x.get("message") for x in sts if x.get("message")), None)}
    return JSONResponse(agg)


async def api_view_buyplan(request: Request):
    keys, info = _view(request)
    if not info:
        return JSONResponse({"error": "not found"}, status_code=404)
    parts, figs = views.items(keys)
    return JSONResponse(_buyplan(info, parts, jobs.status(f"prices:{keys[0]}")))


async def view_checklist_html(request: Request):
    keys, info = _view(request)
    if not info:
        return RedirectResponse("/", status_code=303)
    ctx = build_checklist(info, *views.items(keys), mode=request.query_params.get("mode", "trip"), order=request.query_params.get("order", "color"))
    return HTMLResponse(render_checklist_html(ctx))


async def view_checklist_pdf(request: Request):
    keys, info = _view(request)
    if not info:
        return RedirectResponse("/", status_code=303)
    mode = request.query_params.get("mode", "trip")
    ctx = build_checklist(info, *views.items(keys), mode=mode, order=request.query_params.get("order", "color"))
    try:
        pdf = await run_in_threadpool(render_checklist_pdf, ctx)
    except Exception as e:
        return JSONResponse({"error": f"PDF rendering failed: {e}"}, status_code=500)
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="combined-{mode}-checklist-{time.strftime("%Y%m%d")}.pdf"'})


async def api_minifig_resolve(request: Request):
    q = (request.query_params.get("q") or "").strip()
    log.info("minifig resolve: q=%r", q)
    if not q:
        return JSONResponse({"error": "type an ID or a name"}, status_code=400)
    t0 = time.time()
    try:
        cands, notes, source = await run_in_threadpool(brickowl.resolve_minifig, q)
    except Exception as e:
        log.exception("minifig resolve: q=%r failed", q)
        return JSONResponse({"error": f"Lookup failed: {e}"}, status_code=502)
    log.info("minifig resolve: q=%r -> %d candidates in %.1fs; source=%s; notes=%s", q, len(cands), time.time() - t0, source, notes)
    return JSONResponse({"candidates": cands, "notes": notes, "source": source})


# ---------- BrickOwl ----------

async def api_bo_wishlists(request: Request):
    try:
        return JSONResponse({"wishlists": await run_in_threadpool(brickowl.wishlists)})
    except brickowl.BrickOwlError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": f"Couldn't reach BrickOwl: {e}"}, status_code=502)


async def api_bo_import(request: Request):
    body = await request.json()
    wid = str(body.get("wishlist_id") or "").strip()
    if not wid:
        return JSONResponse({"error": "wishlist_id required"}, status_code=400)
    return JSONResponse(jobs.start_wishlist_import(wid))


async def api_partlists(request: Request):
    """Parts lists bundled with the app (app/partlists/*.json), with whether each is already imported."""
    if request.method == "POST":
        body = await request.json()
        slug = str(body.get("slug") or "").strip()
        if not slug or not (partlists.DIR / f"{slug}.json").is_file():
            return JSONResponse({"error": "unknown parts list"}, status_code=400)
        return JSONResponse(jobs.start_partlist_import(slug))
    out = []
    for pl in partlists.available():
        pl["imported"] = bool(db.get_set(pl["set_num"]))
        pl["job"] = jobs.status(f"import:{pl['set_num']}")
        out.append(pl)
    return JSONResponse({"partlists": out})


async def api_csvlist(request: Request):
    """Import a Rebrickable parts CSV as a parts list. JSON {name, filename, text}, or multipart (file, name)."""
    if request.headers.get("content-type", "").startswith("application/json"):
        body = await request.json()
        data, filename, name = (body.get("text") or "").encode("utf-8"), body.get("filename") or "list.csv", body.get("name") or ""
    else:
        form = await request.form()
        up = form.get("file")
        if up is None or not getattr(up, "filename", None):
            return JSONResponse({"error": "Choose the CSV file first."}, status_code=400)
        data, filename, name = await up.read(), up.filename, form.get("name") or ""
    if not data.strip():
        return JSONResponse({"error": "Choose the CSV file first."}, status_code=400)
    try:
        rows = csvlist.parse(data)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    name = name.strip() or re.sub(r"\.csv$", "", filename, flags=re.I)
    slug = csvlist.slugify(name)
    log.info("csv list: %r -> %s, %d rows", name, slug, len(rows))
    return JSONResponse({**jobs.start_csv_import(slug, name, rows), "rows": len(rows)})


async def api_job(request: Request):
    return JSONResponse(jobs.status(request.path_params["name"]))


# ---------- Admin ----------

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _git(*args):
    try:
        return subprocess.run(["git", *args], cwd=APP_ROOT, capture_output=True, text=True, timeout=120).stdout.strip()
    except Exception as e:
        return f"(git failed: {e})"


def QUERY_CACHE_LEN():
    try:
        return len(lego.QUERY_CACHE.read_text())
    except OSError:
        return 0


def _diagnostics():
    out = {"version": _git("log", "-1", "--format=%h %s (%cd)", "--date=short"), "branch": _git("rev-parse", "--abbrev-ref", "HEAD")}
    out["keys"] = {"rebrickable": bool(REBRICKABLE_API_KEY), "brickowl": (brickowl.key_source() or False), "passcode": bool(APP_PASSCODE)}
    out["pdf_engine"] = f"system chromium ({CHROMIUM_PATH})" if CHROMIUM_PATH else "playwright"
    if bricklink.configured():
        try:
            g = bricklink.price_guide("PART", "3001", color_id=5)
            out["bricklink"] = f"ok: 2x4 red brick avg ${g['avg']:.2f}, {g['lots']} lots"
        except Exception as e:
            out["bricklink"] = f"FAIL: {e}"
    else:
        out["bricklink"] = "no API credentials (BRICKLINK_* in /etc/lego-buyer.env)"
    try:
        du = shutil.disk_usage(DATA_DIR)
        out["disk_free_mb"] = du.free // 1_000_000
    except Exception:
        pass
    try:
        with open("/proc/meminfo") as f:
            mem = {l.split(":")[0]: int(l.split()[1]) // 1024 for l in f if l.startswith(("MemTotal", "MemAvailable"))}
        out["memory_mb"] = mem
    except Exception:
        pass
    try:
        out["rebrickable"] = "ok" if rebrickable._get("/colors/", {"page_size": 1}).get("count") else "unexpected response"
    except Exception as e:
        out["rebrickable"] = f"FAIL: {e}"
    try:
        out["brickowl"] = f"ok, {len(brickowl.wishlists())} wishlists"
    except Exception as e:
        out["brickowl"] = f"FAIL: {e}"
    out["lego_query"] = f"cached, {QUERY_CACHE_LEN()} chars" if lego.QUERY_CACHE.exists() else "not discovered yet"
    try:
        r = lego.lookup("6204668")
        out["lego"] = f"ok via {r['source']}: ${r['price']:.2f}" + (f" ({r['tier']})" if r and r.get("tier") else " (tier unknown)") if r else "element 6204668 not found?"
    except Exception as e:
        out["lego"] = f"FAIL: {e}"
    try:
        out["tailscale"] = subprocess.run(["tailscale", "funnel", "status"], capture_output=True, text=True, timeout=10).stdout.strip() or "(no funnel configured)"
    except Exception:
        out["tailscale"] = "(tailscale not installed)"
    return out


async def api_admin_discover(request: Request):
    def run():
        debug = []
        try:
            q = lego.discover_query(force=True, debug=debug)
        except lego.QueryNotFound as e:
            return {"error": str(e), "samples": debug[:12], "element_page": lego.page_tier_probe("6204668")}
        try:
            probe = lego.graphql_lookup("6204668")
        except Exception as e:
            probe = f"FAIL: {e}"
        out = {"chars": len(q), "head": q[:300], "variables": lego.query_variables(q, "6204668"), "probe_6204668": probe,
               "default_input": next((d["default_input_raw"] for d in debug if "default_input_raw" in d), None)}
        if isinstance(probe, str):
            out["samples"] = debug[:8]
            # Show the raw GraphQL answer too, so a field mismatch is visible.
            try:
                body = {"operationName": "PickABrickQuery", "variables": lego.query_variables(q, "6204668"), "query": q}
                r = lego._session.post(lego.GRAPHQL_URL, headers=lego.HEADERS, data=json.dumps(body), timeout=20)
                out["raw_response"] = r.text[:1200]
            except Exception as e:
                out["raw_response"] = str(e)
        out["element_page"] = lego.page_tier_probe("6204668")
        return out
    try:
        res = await run_in_threadpool(run)
        return JSONResponse(res, status_code=200 if "error" not in res else 500)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


async def api_admin_diagnostics(request: Request):
    return JSONResponse(await run_in_threadpool(_diagnostics))


async def api_admin_logs(request: Request):
    n = int(request.query_params.get("lines", "200"))
    try:
        with open(LOG_PATH, "r", errors="replace") as f:
            lines = f.readlines()[-n:]
    except FileNotFoundError:
        lines = []
    return Response("".join(lines) or "(no log yet)", media_type="text/plain")


async def api_admin_keys(request: Request):
    """GET: which keys are set (masked). POST {"brickowl": "..."}: save the BrickOwl key and test it;
    an empty value removes the saved key and falls back to the server's env file."""
    if request.method == "GET":
        k = brickowl.api_key()
        return JSONResponse({"brickowl": {"set": bool(k), "source": brickowl.key_source(), "tail": k[-4:] if k else ""}})
    body = await request.json()
    if "brickowl" in body:
        key = (body.get("brickowl") or "").strip()
        await run_in_threadpool(db.setting_set, "brickowl_api_key", key)
        log.info("admin: BrickOwl API key %s", "saved" if key else "removed")
        try:
            n = len(await run_in_threadpool(brickowl.wishlists))
            test = f"ok, {n} wishlists"
        except Exception as e:  # bad key, or BrickOwl unreachable: the key is saved either way
            test = f"FAIL: {e}"
        k = brickowl.api_key()
        return JSONResponse({"brickowl": {"set": bool(k), "source": brickowl.key_source(), "tail": k[-4:] if k else "", "test": test}})
    return JSONResponse({"error": "nothing to save"}, status_code=400)


async def api_admin_update(request: Request):
    """git pull + pip install, then exit so systemd (Restart=always) brings up the new code."""
    def run():
        log.info("admin update: pulling")
        before = _git("rev-parse", "HEAD")
        pull = _git("pull", "--ff-only")
        after = _git("rev-parse", "HEAD")
        log.info("admin update: %s", pull)
        pip = os.path.join(APP_ROOT, ".venv", "bin", "pip")
        if os.path.exists(pip):
            subprocess.run([pip, "install", "-q", "-r", os.path.join(APP_ROOT, "requirements.txt")], cwd=APP_ROOT, timeout=600)
        log.info("admin update: restarting (%s -> %s)", before[:7], after[:7])
        time.sleep(1.5)
        os._exit(0)

    if not os.path.isdir(os.path.join(APP_ROOT, ".git")):
        return JSONResponse({"error": "not a git checkout"}, status_code=400)
    threading.Thread(target=run, daemon=True).start()
    return JSONResponse({"ok": True, "message": "Updating and restarting; give it ~20 seconds."})


# ---------- Checklist ----------

async def checklist_html(request: Request):
    set_num = request.path_params["set_num"]
    s = db.get_set(set_num)
    if not s:
        return RedirectResponse("/", status_code=303)
    mode = request.query_params.get("mode", "trip")
    ctx = build_checklist(s, *db.set_items(set_num), mode=mode, order=request.query_params.get("order", "color"))
    return HTMLResponse(render_checklist_html(ctx))


async def checklist_pdf(request: Request):
    set_num = request.path_params["set_num"]
    s = db.get_set(set_num)
    if not s:
        return RedirectResponse("/", status_code=303)
    mode = request.query_params.get("mode", "trip")
    ctx = build_checklist(s, *db.set_items(set_num), mode=mode, order=request.query_params.get("order", "color"))
    try:
        pdf = await run_in_threadpool(render_checklist_pdf, ctx)
    except Exception as e:
        return JSONResponse({"error": f"PDF rendering failed: {e}"}, status_code=500)
    fname = f"{set_num}-{mode}-checklist-{time.strftime('%Y%m%d')}.pdf"
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{fname}"'})


routes = [
    Route("/", home),
    Route("/login", login, methods=["GET", "POST"]),
    Route("/health", health),
    Route("/sw.js", sw),
    Route("/manifest.webmanifest", manifest),
    Route("/s/{set_num}", set_page),
    Route("/v/{keys}", view_page),
    Route("/v/{keys}/checklist", view_checklist_html),
    Route("/v/{keys}/checklist.pdf", view_checklist_pdf),
    Route("/admin", admin_page),
    Route("/bins", bins_page),
    Route("/bins/print", bins_print_page),
    Route("/api/bins", api_bins, methods=["GET", "POST", "DELETE"]),
    Route("/api/views/{keys}", api_view),
    Route("/api/views/{keys}/progress", api_view_progress, methods=["GET", "POST"]),
    Route("/api/views/{keys}/settings", api_view_settings, methods=["POST"]),
    Route("/api/views/{keys}/reset", api_view_reset, methods=["POST"]),
    Route("/api/views/{keys}/finish_trip", api_view_finish_trip, methods=["POST"]),
    Route("/api/views/{keys}/prices", api_view_prices, methods=["GET", "POST"]),
    Route("/api/views/{keys}/buyplan", api_view_buyplan),
    Route("/api/minifigs/resolve", api_minifig_resolve),
    Route("/api/sourcing/{ident}", api_sourcing),
    Route("/api/sourcing/{ident}/bricklink", api_sourcing_bl, methods=["POST"]),
    Route("/api/sourcing/{ident}/brickowl", api_sourcing_bo, methods=["POST"]),
    Route("/api/sourcing/{ident}/wanted.xml", api_sourcing_xml),
    Route("/api/sourcing/{ident}/pick-a-brick.csv", api_sourcing_pab),
    Route("/api/sourcing/{ident}/lego-bag", api_lego_bag_import, methods=["POST"]),
    Route("/api/sourcing/{ident}/orders", api_orders, methods=["GET", "POST"]),
    Route("/api/sourcing/{ident}/donor", api_donor_set, methods=["POST"]),
    Route("/api/orders/{order_id:int}", api_order, methods=["POST", "DELETE"]),
    Route("/orders/{order_id:int}/print", order_print_page),
    Route("/api/sourcing/{ident}/swaps", api_sourcing_swaps, methods=["GET", "POST"]),
    Route("/api/sourcing/{ident}/export.json", api_sourcing_export),
    Route("/api/sourcing/{ident}/carts", api_carts, methods=["GET", "POST", "DELETE"]),
    Route("/api/sourcing/{ident}/carts/import", api_cart_import, methods=["POST"]),
    Route("/api/tier", api_tier, methods=["POST"]),
    Route("/api/brickowl/wishlists", api_bo_wishlists),
    Route("/api/brickowl/import", api_bo_import, methods=["POST"]),
    Route("/api/partlists", api_partlists, methods=["GET", "POST"]),
    Route("/api/csvlists", api_csvlist, methods=["POST"]),
    Route("/api/jobs/{name}", api_job),
    Route("/api/admin/diagnostics", api_admin_diagnostics),
    Route("/api/admin/logs", api_admin_logs),
    Route("/api/admin/update", api_admin_update, methods=["POST"]),
    Route("/api/admin/keys", api_admin_keys, methods=["GET", "POST"]),
    Route("/api/admin/discover_lego", api_admin_discover, methods=["POST"]),
    Route("/s/{set_num}/checklist", checklist_html),
    Route("/s/{set_num}/checklist.pdf", checklist_pdf),
    Route("/api/sets", api_sets, methods=["GET", "POST"]),
    Route("/api/sets/{set_num}", api_set, methods=["GET", "DELETE"]),
    Route("/api/sets/{set_num}/progress", api_progress, methods=["GET", "POST"]),
    Route("/api/sets/{set_num}/settings", api_settings, methods=["POST"]),
    Route("/api/sets/{set_num}/reset", api_reset, methods=["POST"]),
    Route("/api/sets/{set_num}/build_start", api_build_start, methods=["POST"]),
    Route("/api/sets/{set_num}/steps", api_steps, methods=["GET", "POST", "DELETE"]),
    Route("/api/sets/{set_num}/finish_trip", api_finish_trip, methods=["POST"]),
    Route("/api/sets/{set_num}/prices", api_prices, methods=["GET", "POST"]),
    Route("/api/sets/{set_num}/buyplan", api_buyplan),
    Mount("/static", StaticFiles(directory="app/static"), name="static"),
]

@contextlib.asynccontextmanager
async def lifespan(app):
    db.init()
    try:
        jobs.autoimport_partlists()
    except Exception as e:  # never block startup on this
        log.warning("partlist autoimport skipped: %s", e)
    yield


app = Starlette(routes=routes, middleware=[Middleware(AuthMiddleware)], lifespan=lifespan)
