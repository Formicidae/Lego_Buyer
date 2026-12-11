"""BrickOwl: read the account's wishlists and turn their lots into the same part rows a set uses.

Wishlist endpoints need only the API key (no catalog approval). Each lot is mapped to a Rebrickable
part + color through Rebrickable's own BrickOwl cross-references, so wishlist parts get the same
images, element IDs and LEGO prices as set parts.
"""
import os
import re
import subprocess
import tempfile
import time

import requests

from . import rebrickable
from . import db
from .config import API_USER_AGENT, BRICKOWL_API_KEY, CHROMIUM_PATH

API_HEADERS = {"User-Agent": API_USER_AGENT}

BASE = "https://api.brickowl.com/v1"


class BrickOwlError(Exception):
    pass


def api_key():
    """The key saved on the Admin page wins; the server's BRICKOWL_API_KEY env var is the fallback."""
    try:
        return (db.setting_get("brickowl_api_key") or BRICKOWL_API_KEY or "").strip()
    except Exception:
        return BRICKOWL_API_KEY


def key_source():
    try:
        if db.setting_get("brickowl_api_key"):
            return "admin"
    except Exception:
        pass
    return "env" if BRICKOWL_API_KEY else ""


def _get(path, **params):
    key = api_key()
    if not key:
        raise BrickOwlError("No BrickOwl API key: add it on the Admin page.")
    r = requests.get(f"{BASE}/{path}", params={"key": key, **params}, headers=API_HEADERS, timeout=30)
    if r.status_code == 401:
        raise BrickOwlError("BrickOwl rejected the API key.")
    if r.status_code == 403:
        raise BrickOwlError("this key doesn't have BrickOwl catalog access (BrickOwl grants it on request)")
    if r.status_code >= 400:
        raise BrickOwlError(f"BrickOwl error {r.status_code}: {r.text[:200]}")
    data = r.json()
    if isinstance(data, dict) and data.get("error"):
        raise BrickOwlError(str(data["error"]))
    return data


def _as_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        # Some BrickOwl endpoints return {id: {...}} maps or {"lots": [...]} wrappers.
        for k in ("lists", "wishlists", "lots", "results"):
            if isinstance(data.get(k), list):
                return data[k]
        if all(isinstance(v, dict) for v in data.values()):
            return list(data.values())
    return []


def wishlists():
    out = []
    for w in _as_list(_get("wishlist/lists")):
        wid = w.get("wishlist_id") or w.get("id")
        if wid is None:
            continue
        out.append({"wishlist_id": str(wid), "name": w.get("name") or f"Wishlist {wid}", "description": w.get("description") or "", "count": w.get("lot_count") or w.get("count")})
    return out


def wishlist_lots(wishlist_id):
    return _as_list(_get("wishlist/lots", wishlist_id=wishlist_id))


_BOID_RE = re.compile(r"^(\d+)(?:-(\d+))?$")


def split_boid(boid):
    """'44980-38' -> ('44980', '38'); '44980' -> ('44980', None)."""
    m = _BOID_RE.match(str(boid or "").strip())
    return (m.group(1), m.group(2)) if m else (None, None)


# ---------- Rebrickable cross-reference ----------

_color_map = {"at": 0, "bo_to_rb": {}, "colors": {}}


def _colors():
    """BrickOwl color id -> Rebrickable color row."""
    if time.time() - _color_map["at"] > 86400 or not _color_map["bo_to_rb"]:
        rows = rebrickable._paged("/colors/")
        bo_to_rb, colors = {}, {}
        for c in rows:
            colors[c["id"]] = c
            ext = (c.get("external_ids") or {}).get("BrickOwl") or {}
            for bo_id in ext.get("ext_ids") or []:
                bo_to_rb.setdefault(str(bo_id), c)
        _color_map.update({"at": time.time(), "bo_to_rb": bo_to_rb, "colors": colors})
    return _color_map


_part_cache = {}


def part_by_boid(base_boid):
    if base_boid in _part_cache:
        return _part_cache[base_boid]
    data = rebrickable._get("/parts/", {"brickowl_id": base_boid, "inc_part_details": 1, "page_size": 5})
    results = data.get("results") or []
    part = results[0] if results else None
    _part_cache[base_boid] = part
    return part


def part_color_details(part_num, color_id):
    try:
        return rebrickable._get(f"/parts/{part_num}/colors/{color_id}/")
    except rebrickable.RebrickableError:
        return None


def lot_to_part(lot, cats):
    """Map one wishlist lot to a set_parts-shaped dict. Returns (part_or_None, reason)."""
    boid = lot.get("boid") or lot.get("item_boid") or ""
    base, boid_color = split_boid(boid)
    if not base:
        return None, f"no BOID on lot {lot.get('lot_id')}"
    qty = int(lot.get("minimum_quantity") or lot.get("qty") or lot.get("quantity") or 1)
    bo_color = str(lot.get("color_id") or lot.get("colour_id") or boid_color or "")

    part = part_by_boid(base)
    time.sleep(1.0)
    if not part:
        return None, f"BOID {base} ({lot.get('name') or '?'}) not in Rebrickable"
    cmap = _colors()
    color = cmap["bo_to_rb"].get(bo_color)
    if not color:
        # Non-part items (minifigs, sets) or unknown color: keep it, uncolored.
        color = {"id": -1, "name": lot.get("color_name") or "Unknown color", "rgb": None, "external_ids": {}}
    img, element = part.get("part_img_url"), None
    if color["id"] != -1:
        det = part_color_details(part["part_num"], color["id"])
        time.sleep(1.0)
        if det:
            img = det.get("part_img_url") or img
            els = det.get("elements") or []
            if els:
                element = str(max(els, key=lambda e: int(e) if str(e).isdigit() else 0))
    return {
        "part_num": part["part_num"],
        "part_name": part.get("name", part["part_num"]),
        "part_cat_id": part.get("part_cat_id"),
        "color_id": color["id"],
        "color_name": color.get("name", "Unknown"),
        "color_rgb": color.get("rgb"),
        "element_id": element,
        "quantity": qty,
        "is_spare": False,
        "img_url": img,
        "external_ids": {"part": part.get("external_ids") or {}, "color": color.get("external_ids") or {}, "boid": boid, "lot_id": lot.get("lot_id")},
    }, None


def fetch_wishlist(wishlist_id, on_progress=None):
    """Returns (list_info, parts, minifigs, categories, colors, problems)."""
    lists = {w["wishlist_id"]: w for w in wishlists()}
    info = lists.get(str(wishlist_id)) or {"wishlist_id": str(wishlist_id), "name": f"Wishlist {wishlist_id}"}
    lots = wishlist_lots(wishlist_id)
    cats = rebrickable.part_categories()
    parts, problems, colors = [], [], {}
    for i, lot in enumerate(lots):
        p, why = lot_to_part(lot, cats)
        if p:
            parts.append(p)
            colors[p["color_id"]] = {"id": p["color_id"], "name": p["color_name"], "rgb": p["color_rgb"], "is_trans": False, "external_ids": p["external_ids"].get("color")}
        else:
            problems.append(why)
        if on_progress:
            on_progress(i + 1, len(lots))
    merged = {}
    for p in parts:
        k = (p["part_num"], p["color_id"], False)
        if k in merged:
            merged[k]["quantity"] += p["quantity"]
        else:
            merged[k] = p
    list_info = {
        "set_num": f"bo-{info['wishlist_id']}",
        "name": info["name"],
        "year": None,
        "num_parts": sum(p["quantity"] for p in merged.values()),
        "set_img_url": None,
        "kind": "wishlist",
        "source_id": str(info["wishlist_id"]),
    }
    return list_info, list(merged.values()), [], cats, colors, problems


# ---------- Minifigures: BrickOwl ID -> Rebrickable minifig ----------

_BL_FIG_RE = re.compile(r"\b([a-z]{2,5}\d{3,4}[a-z]?)\b")
_RB_FIG_RE = re.compile(r"\b(fig-\d{6})\b")


def catalog_lookup(boid):
    """Needs BrickOwl 'catalog approval' on the key; raises BrickOwlError otherwise."""
    return _get("catalog/lookup", boid=str(boid))


def _strip_tags(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


_UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Mobile Safari/537.36"


def fetch_html(url):
    """BrickOwl's site refuses plain HTTP clients, so fall back to the real (headless) Chromium we have for PDFs."""
    try:
        r = requests.get(url, headers={"User-Agent": _UA, "Accept": "text/html,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"}, timeout=30, allow_redirects=True)
        if r.status_code == 200 and "<title" in r.text.lower():
            return r.text, r.url, "http"
        if r.status_code == 404:
            raise BrickOwlError("BrickOwl has no such item.")
        status = r.status_code
    except requests.RequestException as e:
        status = str(e)
    if not CHROMIUM_PATH:
        raise BrickOwlError(f"BrickOwl's website blocks automated page reads (HTTP {status}) and no browser is configured")
    with tempfile.TemporaryDirectory() as td:
        cmd = [CHROMIUM_PATH, "--headless=new", "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage", f"--user-agent={_UA}",
               f"--user-data-dir={os.path.join(td, 'p')}", "--virtual-time-budget=8000", "--dump-dom", url]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=90).stdout
        except Exception as e:
            raise BrickOwlError(f"browser read failed: {e}")
    if not out or len(out) < 500:
        raise BrickOwlError(f"BrickOwl's website blocks automated page reads (HTTP {status}; browser got nothing)")
    low = out.lower()
    if "just a moment" in low or "verify you are human" in low or "access denied" in low:
        raise BrickOwlError("BrickOwl's website put up a bot check; the browser fallback couldn't get past it")
    m = re.search(r'<link rel="canonical" href="([^"]+)"', out)
    return out, (m.group(1) if m else url), "browser"


def _parse_item_page(html, url, boid=None):
    text = _strip_tags(html)
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    name = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    name = re.sub(r"\s*[|\-–]\s*Brick Owl.*$", "", name)
    out = {"boid": boid, "name": name, "url": url, "bl_id": None, "rb_id": None, "is_minifig": "minifig" in (url + name).lower()}
    mm = _RB_FIG_RE.search(text)
    if mm:
        out["rb_id"] = mm.group(1)
    near = re.search(r"BrickLink[^.]{0,120}", text, re.I)
    if near:
        mb = _BL_FIG_RE.search(near.group(0).replace("BrickLink", ""))
        if mb:
            out["bl_id"] = mb.group(1)
    if not out["boid"]:
        mu = re.search(r"-(\d{5,8})(?:[/?#]|$)", url)
        out["boid"] = mu.group(1) if mu else None
    return out


def scrape_item(boid):
    """Public item page: name plus any BrickLink / Rebrickable IDs it shows."""
    html, url, how = fetch_html(f"https://www.brickowl.com/boid/{boid}")
    item = _parse_item_page(html, url, str(boid))
    item["via"] = how
    return item


def search_item(query):
    """BrickOwl's own catalog search (handles BrickLink IDs); returns the first hit as an item dict or None."""
    html, url, how = fetch_html(f"https://www.brickowl.com/search/catalog?query={requests.utils.quote(query)}&jump=1")
    if "/catalog/" in url and "/search/" not in url:
        item = _parse_item_page(html, url)  # jump=1 sent us straight to the single result
    else:
        m = re.search(r'href="(/catalog/[^"]+-\d{5,8})"[^>]*>([^<]{3,120})<', html)
        if not m:
            return None
        html2, url2, how = fetch_html("https://www.brickowl.com" + m.group(1))
        item = _parse_item_page(html2, url2)
    item["via"] = how
    return item


def resolve_minifig(query: str):
    """Turn whatever the user typed into Rebrickable minifig candidates.
    Accepts a Rebrickable fig id (fig-000123), a BrickOwl item number (415730), a BrickLink id (sw0001), or a name."""
    q = query.strip()
    notes, candidates, seen = [], [], set()

    def add(cands):
        for c in cands:
            if c["fig_num"] not in seen:
                seen.add(c["fig_num"])
                candidates.append(c)

    if re.fullmatch(r"fig-\d+", q, re.I):
        try:
            info = rebrickable._get(f"/minifigs/{q.lower()}/")
            add([{"fig_num": info["set_num"], "name": info.get("name"), "num_parts": info.get("num_parts"), "img_url": info.get("set_img_url")}])
        except rebrickable.RebrickableError as e:
            notes.append(str(e))
        return candidates, notes, {"query": q}

    source = {"query": q}
    if re.fullmatch(r"\d{5,8}", q):
        # BrickOwl item number. Try the API (needs catalog approval), then the public page.
        item = None
        try:
            data = catalog_lookup(q)
            ids = data.get("ids") or data.get("item_ids") or []
            item = {"boid": q, "name": data.get("name") or "", "bl_id": None, "rb_id": None, "is_minifig": (data.get("type") or "").lower() == "minifigure"}
            for i in ids if isinstance(ids, list) else []:
                t, v = (i.get("type") or "").lower(), str(i.get("id") or "")
                if "rebrickable" in t and v:
                    item["rb_id"] = v if v.startswith("fig-") else f"fig-{v.zfill(6)}"
                elif t in ("bl_item_no", "bricklink") and v:
                    item["bl_id"] = v
            source["via"] = "api"
        except BrickOwlError as e:
            notes.append(f"BrickOwl API lookup: {e}")
            try:
                item = scrape_item(q)
                source["via"] = "page"
            except BrickOwlError as e2:
                notes.append(str(e2))
        if item:
            source.update({k: item.get(k) for k in ("name", "bl_id", "rb_id", "is_minifig")})
            if item.get("rb_id"):
                try:
                    info = rebrickable._get(f"/minifigs/{item['rb_id']}/")
                    add([{"fig_num": info["set_num"], "name": info.get("name"), "num_parts": info.get("num_parts"), "img_url": info.get("set_img_url")}])
                except rebrickable.RebrickableError as e:
                    notes.append(f"Rebrickable {item['rb_id']}: {e}")
            if item.get("bl_id") and not candidates:
                add(resolve_bl_id(item["bl_id"], notes, source))
            if item.get("name") and not candidates:
                clean = re.sub(r"^LEGO\s+", "", item["name"], flags=re.I)
                clean = re.sub(r"\s+Minifigure.*$", "", clean, flags=re.I)
                source["search"] = clean
                try:
                    add(rebrickable.minifig_search(clean))
                except rebrickable.RebrickableError as e:
                    notes.append(str(e))
        return candidates, notes, source

    # Free text: Rebrickable name search. BrickLink ids aren't searchable there, so go via BrickOwl's search.
    try:
        add(rebrickable.minifig_search(q))
    except rebrickable.RebrickableError as e:
        notes.append(str(e))
    if not candidates and re.fullmatch(r"[a-z]{2,5}\d{3,4}[a-z]?", q, re.I):
        add(resolve_bl_id(q, notes, source))
    if not candidates and re.fullmatch(r"[a-z]{2,5}\d{3,4}[a-z]?", q, re.I):
        try:
            item = search_item(q)
        except BrickOwlError as e:
            item = None
            notes.append(str(e))
        if item:
            source.update({k: item.get(k) for k in ("name", "boid", "bl_id", "rb_id", "via")})
            if item.get("rb_id"):
                try:
                    info = rebrickable._get(f"/minifigs/{item['rb_id']}/")
                    add([{"fig_num": info["set_num"], "name": info.get("name"), "num_parts": info.get("num_parts"), "img_url": info.get("set_img_url")}])
                except rebrickable.RebrickableError as e:
                    notes.append(str(e))
            if item.get("name") and not candidates:
                clean = re.sub(r"^LEGO\s+", "", item["name"], flags=re.I)
                clean = re.sub(r"\s+Minifigure.*$", "", clean, flags=re.I)
                source["search"] = clean
                try:
                    add(rebrickable.minifig_search(clean))
                except rebrickable.RebrickableError as e:
                    notes.append(str(e))
        elif not notes:
            notes.append("BrickOwl search found nothing for that ID")
    return candidates, notes, source


# ---------- BrickLink ID -> Rebrickable via Brickset ----------

def brickset_minifig(bl_id):
    """Brickset lists minifigs by BrickLink ID with their name and the sets they appear in."""
    try:
        r = requests.get(f"https://brickset.com/minifigs/{bl_id.lower()}", headers={"User-Agent": _UA, "Accept": "text/html"}, timeout=30)
    except requests.RequestException as e:
        raise BrickOwlError(f"Brickset unreachable: {e}")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise BrickOwlError(f"Brickset HTTP {r.status_code}")
    html = r.text
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    # "LEGO minifigures SW0445: Clone Trooper, 501st Legion ... | Brickset"
    name = re.sub(r"^.*?\b" + re.escape(bl_id) + r"\s*:\s*", "", title, flags=re.I)
    name = re.sub(r"\s*\|\s*Brickset.*$", "", name).strip()
    if not name or name.lower() == title.lower():
        return None
    sets = []
    for sm in re.finditer(r"/sets/(\d{3,7}-\d{1,2})\b", html):
        if sm.group(1) not in sets:
            sets.append(sm.group(1))
    return {"bl_id": bl_id.lower(), "name": name, "sets": sets[:12]}


def _tokens(s):
    return set(t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if t not in ("lego", "minifigure", "minifig", "the", "a", "of", "with", "and"))


def rebrickable_figs_in_sets(set_nums, want_name):
    """Rebrickable minifigs from the given sets, ranked by name similarity to want_name."""
    want = _tokens(want_name)
    seen, scored = set(), []
    for sn in set_nums:
        try:
            data = rebrickable._get("/minifigs/", {"in_set_num": sn, "page_size": 50})
        except rebrickable.RebrickableError:
            continue
        time.sleep(1.0)
        for mf in data.get("results", []):
            if mf["set_num"] in seen:
                continue
            seen.add(mf["set_num"])
            have = _tokens(mf.get("name"))
            score = len(want & have) / max(1, len(want | have))
            scored.append((score, {"fig_num": mf["set_num"], "name": mf.get("name"), "num_parts": mf.get("num_parts"), "img_url": mf.get("set_img_url"), "match": round(score, 2)}))
    scored.sort(key=lambda x: -x[0])
    return [c for s, c in scored if s > 0] or [c for s, c in scored]


def resolve_bl_id(bl_id, notes, source):
    """BrickLink minifig id -> Rebrickable candidates, best match first."""
    try:
        bs = brickset_minifig(bl_id)
    except BrickOwlError as e:
        notes.append(f"Brickset: {e}")
        return []
    if not bs:
        notes.append(f"Brickset doesn't know minifig {bl_id}")
        return []
    source.update({"brickset_name": bs["name"], "sets": bs["sets"]})
    cands = rebrickable_figs_in_sets(bs["sets"], bs["name"]) if bs["sets"] else []
    if not cands:
        clean = re.sub(r"\s*[-(].*$", "", bs["name"])
        try:
            cands = rebrickable.minifig_search(clean)
        except rebrickable.RebrickableError as e:
            notes.append(str(e))
    return cands


# ---------- Push a buy list into a BrickOwl wishlist (needs only the API key) ----------

def _post(path, **params):
    key = api_key()
    if not key:
        raise BrickOwlError("No BrickOwl API key: add it on the Admin page.")
    r = requests.post(f"{BASE}/{path}", data={"key": key, **params}, headers=API_HEADERS, timeout=30)
    data = r.json() if r.content else {}
    if r.status_code >= 400 or (isinstance(data, dict) and data.get("error")):
        raise BrickOwlError(str((data or {}).get("error") or f"HTTP {r.status_code}"))
    return data


def push_wishlist(name, items, on_progress=None):
    """Create (or replace) a wishlist called `name` with the given {boid, color_id, qty} items.
    Returns (wishlist_id, problems)."""
    existing = {w["name"]: w["wishlist_id"] for w in wishlists()}
    wid = existing.get(name)
    if wid:
        for lot in wishlist_lots(wid):
            lid = lot.get("lot_id") or lot.get("id")
            if lid:
                try:
                    _post("wishlist/delete_lot", wishlist_id=wid, lot_id=lid)
                except BrickOwlError:
                    pass
                time.sleep(0.15)
    else:
        res = _post("wishlist/create_list", name=name, description="Made by Lego Buyer", public=0)
        wid = str(res.get("wishlist_id") or res.get("id") or "")
        if not wid:
            raise BrickOwlError(f"BrickOwl didn't return a wishlist id: {res}")
    problems = []
    for n, it in enumerate(items):
        try:
            res = _post("wishlist/create_lot", wishlist_id=wid, boid=it["boid"], color_id=it["color_id"])
            lid = res.get("lot_id") or res.get("id")
            if lid and it["qty"] > 1:
                _post("wishlist/update", wishlist_id=wid, lot_id=lid, minimum_quantity=it["qty"])
        except BrickOwlError as e:
            problems.append(f"{it.get('name') or it['boid']}: {e}")
        time.sleep(0.15)
        if on_progress:
            on_progress(n + 1, len(items))
    return str(wid), problems
