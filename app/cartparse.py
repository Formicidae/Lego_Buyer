"""Parse BrickOwl's "Buy Wishlist" page into stores: from the saved page (.mht / .html, which also gives
every allocated lot with its price), or from text copied off the page / its printed PDF (store totals only)."""
import email
import html as htmlmod
import io
import re
from email import policy

TOTAL_RE = re.compile(r"Total:\s*\$(\d+\.\d{2})")
UNALLOC_RE = re.compile(r"Unallocated\s*\((\d+)\s*Items?\s*in\s*(\d+)\s*Lots?\)", re.I)
WISHLIST_RE = re.compile(r"wishlist=(\d+)")


def pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise ValueError("PDF reading needs the pypdf package (pip install pypdf)") from e
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((pg.extract_text() or "") for pg in reader.pages)


# Figures for a selected store, in either column order the text extractors produce.
FIG_A = re.compile(r"(?P<needed>\d+)\s+(?P<alloc>\d+)\s*/\s*(?P<items>\d+)\s*(?:\(\d+\)\s*)?\$(?P<total>\d+\.\d{2})\s*(?:\(\d+\)\s*)?\(Incl\.\s*\$(?P<ship>\d+\.\d{2})\)")
FIG_B = re.compile(r"\$(?P<total>\d+\.\d{2})\s+(?P<needed>\d+)\s+(?P<alloc>\d+)\s*/\s*(?P<items>\d+)\s*(?:\((?P<fb>\d+)\)\s*)?\(Incl\.\s*\$(?P<ship>\d+\.\d{2})\)")
LEAD_NAME = re.compile(r"([A-Za-z][A-Za-z0-9&'’.,!\- ]{1,70}?)\s*(?:\((?P<fb>\d+)\))?\s*$")
NAME_RE = re.compile(r"([A-Za-z][A-Za-z0-9&'’.,!\- ]{1,70}?)\s*\((\d{1,6})\)")
NOT_NAMES = {"unallocated", "lot", "lots", "item", "items", "including", "incl", "total", "store", "stores", "needed", "allocated"}


def _clean_name(n):
    n = re.split(r"minimum order|Show More|Hide More|limited to \d+\.|shipping\)", n)[-1]
    n = re.sub(r"^(?:\d+\.\d{2}\s*|x\s*|\d+\s+)+", "", n)  # price / count fragments from the item grid
    n = re.sub(r"^(?:Store|Lots|Items|Needed|Allocated|Total|\(Including)\s*", "", n)
    return n.strip(" -,")


def parse_buy_wishlist(text: str):
    flat = re.sub(r"\s+", " ", text)
    names = []
    for m in NAME_RE.finditer(flat):
        n = _clean_name(m.group(1))
        if n and n.lower() not in NOT_NAMES and not n.replace(" ", "").isdigit() and "$" not in n:
            names.append((m.start(), n, m.group(2)))
    figs = sorted([m for m in FIG_A.finditer(flat)] + [m for m in FIG_B.finditer(flat)], key=lambda m: m.start())
    stores = []
    col_rows = [m for m in figs if "fb" not in m.groupdict()]
    # Column-order text (PDF extractors) lists selected stores first, in the same order as their figure rows.
    col_names = iter(names)
    for m in figs:
        n = fb = None
        if "fb" in m.groupdict():  # layout order: the name sits right before the $total
            lead = LEAD_NAME.search(flat[max(0, m.start() - 90):m.start()])
            if lead:
                cand = _clean_name(lead.group(1))
                if cand and cand.lower() not in NOT_NAMES and not cand.replace(" ", "").isdigit():
                    n, fb = cand, (lead.group("fb") or m.group("fb"))
        if not n:
            try:
                _, n, fb = next(col_names)
            except StopIteration:
                continue
        total, ship = float(m.group("total")), float(m.group("ship"))
        stores.append({"name": f"{n} ({fb})" if fb else n, "subtotal": round(total - ship, 2), "shipping": ship, "total": total,
                       "needed_lots": int(m.group("needed")), "lots": int(m.group("alloc")), "items": int(m.group("items"))})
    return _finish(flat, stores)


def _finish(flat, stores):
    totals = TOTAL_RE.findall(flat)
    grand = float(totals[-1]) if totals else round(sum(s["total"] for s in stores), 2)
    un = UNALLOC_RE.search(flat)
    wl = WISHLIST_RE.search(flat)
    return {
        "stores": stores, "total": grand, "lots_covered": sum(s["lots"] for s in stores),
        "lots_missing": int(un.group(2)) if un else 0, "items_missing": int(un.group(1)) if un else 0,
        "url": f"https://www.brickowl.com/wishlist/magic?wishlist={wl.group(1)}" if wl else None,
    }


# ---------- saved page (.mht / .html): stores plus every allocated lot ----------

def is_page(data: bytes, filename: str = "") -> bool:
    head = data[:4096].lower()
    return filename.lower().endswith((".mht", ".mhtml", ".html", ".htm")) or b"<html" in head or b"mime-version:" in head or b"<!doctype html" in head


def page_html(data: bytes) -> str:
    """The page's HTML from a saved .mht (MIME multipart/related) or a plain .html file."""
    head = data[:4096].lower()
    if b"mime-version:" in head or b"content-type: multipart/related" in head:
        msg = email.message_from_bytes(data, policy=policy.default)
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                # Chrome saves the page as UTF-8 without saying so; decoding by the (missing) declared
                # charset would turn every non-ASCII character (75° slopes) into a replacement mark.
                raw = part.get_payload(decode=True) or b""
                for enc in ([part.get_content_charset()] if part.get_content_charset() else []) + ["utf-8", "cp1252"]:
                    try:
                        return raw.decode(enc)
                    except (UnicodeDecodeError, LookupError):
                        continue
                return raw.decode("utf-8", "replace")
        raise ValueError("No HTML in this .mht file")
    return data.decode("utf-8", "replace")


STORE_RE = re.compile(r'<a href="(https://[^"]+\.brickowl\.com/)" target="_blank">([^<]+)</a>\s*<a href="[^"]*">\((\d+)\)</a>')
FIGS_RE = re.compile(r'<td class="a-center">(\d+)</td><td class="a-center">(\d+)\s*/\s*(\d+)</td><td class="a-center"><span class="price">\$(\d+\.\d{2})</span><div class="f08">\(Incl\. <span class="price">\$(\d+\.\d{2})')
LOT_RE = re.compile(r'title="([^"]+)" target="_blank" href="([^"]+)">.*?(\d+) x\s*<span class="regular-price">\s*<span class="price">\$(\d+\.\d{2,})', re.S)
IDS_RE = re.compile(r"\s*\(([\d\s/a-z]+)\)\s*$")


def parse_lot_title(title: str):
    """'LEGO Dark Stone Gray Plate 2 x 4 (3020)' -> ('Dark Stone Gray Plate 2 x 4', ['3020']).
    The colour is left in the name: the caller matches it against the BrickOwl colour names it knows."""
    name = htmlmod.unescape(title).strip()
    name = re.sub(r"^LEGO\s+", "", name)
    ids = []
    m = IDS_RE.search(name)
    if m:
        ids = [t.strip() for t in m.group(1).split("/") if t.strip()]
        name = name[:m.start()].strip()
    return name, ids


def parse_buy_wishlist_page(data: bytes):
    h = page_html(data)
    stores = []
    for blk in re.split(r'<tr class="(?:odd|even)">', h)[1:]:
        sm = STORE_RE.search(blk)
        fm = FIGS_RE.search(blk)
        if not sm or not fm:
            continue
        lots = []
        for lm in LOT_RE.finditer(blk):
            name, ids = parse_lot_title(lm.group(1))
            lots.append({"name": name, "ids": ids, "qty": int(lm.group(3)), "price": float(lm.group(4)), "url": htmlmod.unescape(lm.group(2))})
        total, ship = float(fm.group(4)), float(fm.group(5))
        stores.append({"name": f"{htmlmod.unescape(sm.group(2))} ({sm.group(3)})", "url": sm.group(1), "subtotal": round(total - ship, 2),
                       "shipping": ship, "total": total, "needed_lots": int(fm.group(1)), "lots": int(fm.group(2)), "items": int(fm.group(3)),
                       "lot_list": lots})
    flat = re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", "", h, flags=re.S))
    out = _finish(re.sub(r"\s+", " ", htmlmod.unescape(flat)), stores)
    wl = WISHLIST_RE.search(h)
    if wl:
        out["url"] = f"https://www.brickowl.com/wishlist/magic?wishlist={wl.group(1)}"
    return out


# ---------- a saved LEGO Pick a Brick page (the bag after "Upload list") ----------

_BAG_ROW = re.compile(r'(?=<[^>]+data-test="element-cart-item")')
_BAG_NUM = re.compile(r"\$\s*([\d,]+\.\d{2})")


def is_lego_bag(page: str) -> bool:
    return 'data-test="element-cart-item"' in page or ("Pick a Brick" in page and "lego.com" in page.lower())


def parse_lego_bag(data: bytes):
    """-> {"items": [{element_id, design_id, name, price, qty}], "subtotal", "unavailable": [element ids]}
    from LEGO's Pick a Brick page saved with pieces in the bag. Every bag row carries the element id, the
    price of one and the quantity; the "Unavailable Pieces" box lists what an uploaded list asked for
    that LEGO does not sell."""
    page = page_html(data)
    if not is_lego_bag(page):
        raise ValueError("This doesn't look like a saved LEGO Pick a Brick page.")
    items, seen = [], set()
    for chunk in _BAG_ROW.split(page)[1:]:
        def field(name):
            m = re.search(r'data-test="%s"[^>]*>([^<]*)<' % name, chunk)
            return htmlmod.unescape(m.group(1)).strip() if m else ""
        ids = re.match(r"(\d{4,9})\s*/\s*(\w+)", field("element-cart-item-details"))
        price = _BAG_NUM.search(field("element-cart-item-price"))
        if not ids or not price or ids.group(1) in seen:
            continue
        seen.add(ids.group(1))
        qty = re.search(r'data-test="stepper-input"[^>]*\bvalue="(\d+)"', chunk)
        items.append({"element_id": ids.group(1), "design_id": ids.group(2), "name": field("cart-item-title"),
                      "price": float(price.group(1).replace(",", "")), "qty": int(qty.group(1)) if qty else 1})
    unavailable = []
    at = page.find("Unavailable Pieces")
    if at >= 0:
        for row in re.findall(r"<tr\b.*?</tr>", page[at:at + 400000], re.S):
            cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)]
            if cells and re.fullmatch(r"\d{4,9}", cells[0]) and cells[0] not in seen:
                unavailable.append(cells[0])
    sub = re.search(r'data-test="(?:pab-)?(?:bag|cart)-(?:sub)?total[^"]*"[^>]*>\s*\$([\d,]+\.\d{2})', page)
    subtotal = float(sub.group(1).replace(",", "")) if sub else round(sum(i["price"] * i["qty"] for i in items), 2)
    return {"items": items, "subtotal": subtotal, "unavailable": unavailable}


# ---------- a saved BrickOwl order page (Order History -> an order) ----------

def parse_order_page(data: bytes):
    """-> {"order_no", "store", "date", "subtotal", "shipping", "total", "lots": [{name, ids, qty, price,
    category, img, minifig}]} from BrickOwl's page for one order. A lot's name keeps its colour in front
    ("Medium Stone Gray Angle Connector #1"), as on the cart page, so the same matching applies."""
    page = page_html(data)
    head = re.search(r"<title>\s*(.*?)\s+Order\s+#(\d+)\s*\|\s*Brick Owl", page, re.S)
    if not head or "q-row" not in page:
        raise ValueError("This doesn't look like a saved BrickOwl order page (Order History, then the order).")
    text = re.sub(r"<[^>]+>", "\n", page)

    def money(label):
        m = re.search(label + r"\s*\n\s*\$([\d,]+\.\d{2})", text)
        return float(m.group(1).replace(",", "")) if m else None
    date = re.search(r"Order Date\s*\n\s*([^\n]+)", text)
    lots = []
    for row in re.split(r"(?=<tr\b)", page):
        qty = re.search(r'class="q-row[^"]*">\s*<span>[^<]*</span>\s*<span>(\d+)</span>', row)
        img = re.search(r'<img[^>]+src="([^"]+)"[^>]*\btitle="([^"]+)"', row) or re.search(r'<img[^>]+title="([^"]+)"[^>]*\bsrc="([^"]+)"', row)
        if not qty or not img:
            continue
        src, title = (img.group(1), img.group(2)) if img.re.pattern.startswith('<img[^>]+src') else (img.group(2), img.group(1))
        name, ids = parse_lot_title(title)
        cat = re.search(r"<small>\s*([^<]+?)\s*</small>", row)
        price = re.search(r'<span class="price">\s*\$([\d,]+\.\d+)', row)
        category = htmlmod.unescape(cat.group(1)).strip() if cat else ""
        lots.append({"name": name, "ids": ids, "qty": int(qty.group(1)), "price": float(price.group(1).replace(",", "")) if price else None,
                     "category": category, "img": src, "minifig": category.lower().startswith("minifig")})
    if not lots:
        raise ValueError("No items found on that order page.")
    return {"order_no": head.group(2), "store": htmlmod.unescape(head.group(1)).strip(), "date": date.group(1).strip() if date else None,
            "subtotal": money("Subtotal"), "shipping": money("Shipping"), "total": money("Order Total"), "lots": lots}


# ---------- a saved LEGO.com order page (Account -> Orders -> Order details) ----------

def is_lego_order(page: str) -> bool:
    return "Order details" in page and "LEGO Shop" in page and "SKU:" in page


def parse_lego_order_page(data: bytes):
    """The same shape as parse_order_page, from LEGO.com's "Order details" page with the Pick a Brick parts
    shown ("Show parts"). LEGO names a piece without its colour ("FLAT TILE 2X2"); the SKU is the element
    id, which says both shape and colour, so each lot carries "element_id" and is matched on that."""
    page = page_html(data)
    if not is_lego_order(page):
        raise ValueError("This doesn't look like a saved LEGO order page (Account, Orders, then the order, with its parts shown).")
    text = [l.strip() for l in re.sub(r"<[^>]+>", "\n", page).splitlines() if l.strip()]

    def after(label, pat=r".+"):
        for n, line in enumerate(text[:-1]):
            if line == label and re.fullmatch(pat, text[n + 1]):
                return text[n + 1]
        return None
    money = lambda label: (lambda v: float(v.strip("$").replace(",", "")) if v else None)(after(label, r"\$[\d,]+\.\d{2}"))
    lots = []
    for chunk in re.split(r"(?=<li\b)", page):
        sku = re.search(r"SKU:\s*</span>\s*<span[^>]*>\s*(\d{4,9})\s*<", chunk)
        qty = re.search(r"Quantity:\s*(\d+)", chunk)
        if not sku or not qty:
            continue
        name = re.search(r'<img[^>]*\balt="([^"]*)"', chunk)
        img = re.search(r'<img[^>]*\bsrc="([^"]+)"', chunk)
        price = re.search(r'data-test="product-price".*?\$([\d,]+\.\d{2})', chunk, re.S)
        n = int(qty.group(1))
        total = float(price.group(1).replace(",", "")) if price else None
        lots.append({"name": htmlmod.unescape(name.group(1)).strip() if name else sku.group(1), "ids": [], "element_id": sku.group(1), "qty": n,
                     "price": round(total / n, 4) if total is not None and n else None, "category": "", "img": img.group(1) if img else None, "minifig": False})
    if not lots:
        raise ValueError("No Pick a Brick parts found on that order page. Tap \"Show parts\" on the order before saving the page.")
    return {"order_no": after("Order number", r"[A-Z]?\d{6,}") or "LEGO", "store": "LEGO Pick a Brick", "date": after("Order date") or after("Date placed"),
            "subtotal": money("Subtotal"), "shipping": money("Delivery"), "total": money("Total"), "lots": lots}
