# Lego Buyer

Find the cheapest way to get every piece for a LEGO set: check what you own, hunt the rest at a
Bricks & Minifigs pick-a-brick wall (with a phone-friendly live checklist two people can update at
once), then buy whatever is left.

**Built so far:** set loading from Rebrickable with part images, the Have / Trip / Buy stages, live
multi-phone sync with offline tolerance, a printable PDF checklist, and LEGO Pick a Brick prices with
Bestseller/Standard tiers and the US service-fee / free-shipping math.
**Next:** BrickOwl availability and the buy-plan optimizer that splits an order between LEGO and
BrickOwl/BrickLink sellers.

## Where to buy (Buy tab)

- **LEGO Pick a Brick**: *Check LEGO prices* fills price, stock and the Bestseller/Standard tier.
  When LEGO doesn't say which tier a part is, tap the tier on the card to set it by hand (it's
  remembered for that element everywhere).
- **Marketplace prices**: with BrickLink API credentials (free: bricklink.com/v3/api.page; add
  `BRICKLINK_CONSUMER_KEY`, `BRICKLINK_CONSUMER_SECRET`, `BRICKLINK_TOKEN`, `BRICKLINK_TOKEN_SECRET`
  to `/etc/lego-buyer.env`), *Check BrickLink prices* pulls the price guide for each needed part.
- **Scenarios**: LEGO where possible / all marketplace / cheapest per part, each fully costed with
  LEGO's fee and shipping rules. Tap one to choose it; cards show which side each part landed on.
- **BrickOwl**: *Send … to a BrickOwl wishlist* creates (or replaces) a wishlist in your BrickOwl
  account with the marketplace parts; open it on BrickOwl and let their cart builder pick stores.
- **BrickLink**: download or copy the wanted-list XML for the marketplace parts and upload it on
  BrickLink.
- **Imported carts**: once BrickOwl's cart builder has picked stores, save its *Buy Wishlist* page
  (browser Save As → "Webpage, Single File" .mht, or .html) and upload it under *Import a BrickOwl
  cart*. The store totals become a scenario, and every allocated lot's price is matched to the
  part (by LEGO design id and BrickOwl colour name) and shown on the card as **BO $x.xx** linking
  to the store lot; the marketplace scenarios then use those real prices instead of the BrickLink
  guide. Pasting the page text or a printed PDF still works but only gives store totals; carts can
  also be entered by hand (or POSTed to `/api/sourcing/{list}/carts`) for BrickLink.

**How the Buy tab prices the marketplace.** With an imported BrickOwl cart page, each part costs what
that cart charges for it (averaged when the cart splits it across stores, scaled so every store adds up
to its real subtotal) and shipping is the sum for the stores a given split still needs, so *All
marketplace* equals the cart and the other splits are comparable with it. Type a figure in *Marketplace
shipping* to override; without a cart the estimates use the BrickLink price guide and a flat $5.
Two "what if" boxes sit under the shipping figure: a LEGO cash-back / discount percentage, and *assume
LEGO's fees and shipping are waived*; the *Cheapest per part* plan then lists exactly what to buy from
LEGO, what each line saves, and which cart stores are no longer needed (a store is dropped when LEGO can
supply everything it would send for less than its shipping).
*Download this list's price data* (under the scenarios) saves everything those numbers come from as one
JSON file for troubleshooting. LEGO prices that arrive without a Bestseller/Standard category are shown
in a *Category unknown* box, with fees marked as a minimum, and are re-checked on the next price check.

**Brick-built figures.** Rebrickable files some builds (destroyer droids, creatures, mechs) as
"minifigs", which keeps their pieces out of a set's parts list. On load, any figure of ten parts or
more is treated as ordinary building: its pieces are added to the set's parts and it is not listed as a
whole minifigure. Real minifigures stay whole and are left out unless *Include minifigures* is on; the
summary line says how many are hidden.

**Storage bins.** Part types are Rebrickable's part categories. They are grouped into about a dozen
bins in part-type order (bricks, slopes, plates, tiles, Technic, hinges, panels, wheels, minifigures,
the rest) so the list sorted by *Bin* can be worked through one physical bin at a time, with a sticky
heading per bin. `/bins` (linked from the home page and the Filters panel) renames, reorders and regroups
them; the suggestion lives in `app/bins.py` and a saved layout in the settings table. `/bins/print` is a
one-page guide to tape inside the lid: every bin in order with its part types and what each looks like.

**Pick a Brick file.** The Buy tab downloads LEGO's "Upload list" format (`elementId,quantity`, 200
different pieces per file, split into several files past that) for the LEGO side of the chosen plan or
for the whole list. Uploading the whole list is the quickest way to see what LEGO stocks: it fills the
bag with what it sells and lists the rest as unavailable. Save that page with the bag showing and give
it to *Import a LEGO Pick a Brick bag*: every piece in the bag gets LEGO's real price, the rest can be
marked as not sold, and *Pick a Brick file: LEGO side of this plan* then holds only the pieces worth
buying there.

**Orders.** After buying, save the order's page (BrickOwl: Order History, then the order; LEGO.com:
Account, Orders, the order, with *Show parts* opened; LEGO lots are matched by element id) and give
it to *Import an order you placed* on the Buy tab of the list, or of several lists opened together.
Each lot is matched to what is still needed and shared out to the lists in their order; *Mark as
owned* adds those pieces to each list's owned count in one go (with an undo), and *Sorting sheet*
(`/orders/<id>/print`) prints one row per bag with a column per set, whole-bag rows first. The match
is stored with the order, so the sheet can be reprinted after everything is marked.

**A set you already own.** For an alternate build or a MOC, *Use parts from a set I already own* on
the Buy tab takes a set number, compares that set's inventory (spares included; fetched from
Rebrickable if it isn't loaded) with what the list still needs by part and colour, and says how many
pieces overlap. The match is kept like an order: mark the shared pieces as owned (with an undo) and
print the list of parts to pull from the set.

**Cheaper colours.** *Cheaper colours for expensive parts* on the Buy tab takes every part costing at
least a set amount (50¢ by default, the 40 most expensive), asks Rebrickable which other colours the
part was made in and how many sets each appeared in, and shows them closest-looking first. Prices are
shown where another list already has that colour, and from BrickLink's price guide when its keys are
set. The picks are written to a new parts list (everything still to buy, with those colours swapped),
so the original list is untouched; send the new list to a BrickOwl wishlist for real prices.

**One box to add anything.** The box at the top of the home page takes a set number, a B-model or
sub-set number (`4488-1-b1`: an inventory shipped with the app if there is one, otherwise read from the
set's page on rebrickable.com), a minifigure (`fig-…`, a BrickLink or BrickOwl id, or a name — matches
are offered to tap), or the name of a bundled parts list. The separate minifigure, bundled-list and CSV
forms are folded under *More ways to add a list* as fallbacks.

**Rebrickable parts CSV.** B-models and sub-sets (e.g. `4488-1-b1`) exist on Rebrickable's site but
its API does not serve them, so *Load a set* cannot find them. On the set's Rebrickable page use
*Inventory → Export Parts → Rebrickable CSV*, then upload that file on the home page under *Or upload a
Rebrickable parts CSV*; each lot is looked up for its name, picture and element id and the result is a
parts list like any other. Inventories can also ship with the app (`app/inventories/<set_num>.csv` plus a
name in `index.json`); *Load a set* falls back to one when Rebrickable has no entry, as for `4488-1-b1`.

## Run it on a Raspberry Pi (free, always on)

Works on a Pi 4 (any RAM) with Raspberry Pi OS, no monitor needed.

1. **Flash the SD card headless.** In Raspberry Pi Imager pick *Raspberry Pi OS Lite (64-bit)*,
   click the gear / "Edit settings": hostname `legopi`, your username and password, your Wi-Fi
   name and password, and under *Services* enable SSH with password authentication. Write the card.
2. **Boot and connect.** Put the card in, power the Pi, wait ~2 minutes, then from your laptop:
   `ssh YOURUSER@legopi.local`.
3. **Install:**
   ```sh
   curl -fsSL https://raw.githubusercontent.com/Formicidae/Lego_Buyer/main/deploy/pi-install.sh -o pi-install.sh
   bash pi-install.sh
   ```
   It asks for the Rebrickable and BrickOwl keys and a passcode, installs the app as a service on
   port 8000, sets up a nightly database backup, and offers to set up **Tailscale Funnel**, which
   gives the Pi a stable public `https://legopi.<your-tailnet>.ts.net` address so both phones work
   from the store. The passcode gate protects it.
4. **Update later:** `bash /opt/lego-buyer/deploy/update.sh` (or Admin → *Update to latest*).
5. **Rotated BrickOwl key:** paste the new key under Admin → *API keys*; it is stored in the
   database and overrides the one in `/etc/lego-buyer.env`, no restart needed.

Phones keep working through short outages: the app caches the set and part images and queues taps
made while offline, syncing them when the Pi is reachable again.

## Deploy on Railway (paid alternative, ~$5/month)

1. **Create the service.** Railway → New Project → *Deploy from GitHub repo* → pick this repo.
   The `Dockerfile` is detected automatically. The first build takes a few minutes (the image
   includes Chromium for PDF rendering).
2. **Variables.** On the service → *Variables*, add:
   | Name | Value |
   |---|---|
   | `REBRICKABLE_API_KEY` | your key from rebrickable.com → Settings → API |
   | `BRICKOWL_API_KEY` | your key from brickowl.com → Settings → API (used in phase 2) |
   | `APP_PASSCODE` | any word; everyone using the site types it once per phone |
3. **Volume.** Service → *Settings* → *Volumes* → Add Volume, mount path **`/data`**.
   This holds the SQLite database so counts survive every redeploy.
4. **Domain.** Service → *Settings* → *Networking* → *Generate Domain*.
5. Open the domain, enter the passcode, type a set number (e.g. `75424`), Load.

`/health` reports whether each key and the passcode are configured.

## Using it

- **Lists.** A list is a LEGO set (loaded by number), a minifigure (by BrickOwl item number,
  BrickLink ID, Rebrickable `fig-` ID, or name; the figure's parts plus the whole figure as a unit),
  a BrickOwl wishlist (imported from your
  account; lots are matched to Rebrickable parts so they get the same pictures and LEGO prices),
  or a **bundled parts list**: a hand-made list of LEGO element IDs shipped in `app/partlists/`,
  for things like the numbered bags missing from a second-hand set. Each element is looked up on
  Rebrickable (about one a second), so a big list takes a few minutes. Lists marked `autoimport`
  are imported automatically the first time the server starts after an update; the rest can be
  picked from the home page. Included so far: 75382 UCS TIE Interceptor bags 1–11 (1,153 pieces,
  pilot as a whole figure) and 75305 Scout Trooper Helmet bag 1 (101 pieces).
  On the home page, tick several lists and *Open selected together* for one combined store
  checklist. Finds are credited to the lists in the order you ticked them, and every list keeps its
  own counts, so opening one list afterwards shows exactly what it still needs.
- **Admin** (`/admin`): update to the latest code, run diagnostics against Rebrickable, BrickOwl and
  lego.com, and read the app log, all from a phone.

- **Parts · At home** — go through your collection and tap *Have* (or the picture) once per piece
  you own. *All* marks a lot complete.
- **Parts · At the store** — tap *Exact* when you find the exact part, *Alt* for an acceptable
  substitute. *Mistake?* reveals the undo links. Every open phone updates within a few seconds and
  shows who tapped last. *Filters → Open checklist PDF* prints what is still missing, grouped by
  color so you can walk the wall.
- **Build** — for building an incomplete set. *Start build mode* marks every part as owned; as you
  build, tap *Missing* (or the picture) on whatever the box doesn't have. The Buy tab and the
  BrickOwl wishlist are derived from those marks, so there is nothing to "save": stop halfway, come
  back another day, keep marking. *Start over: mark everything as have* does the same from scratch
  for a set you have already counted (say, after the missing parts arrived): all counts are dropped,
  everything is owned in full and the build goes back to step 1. Import a **build order** (an LDraw `.ldr`/`.mpd` model with
  `0 STEP` markers — e.g. from the [LDraw OMR](https://library.ldraw.org/omr) or the LDraw forums —
  or a JSON steps file) and the parts are shown step by step with a *Step done → next* button;
  the current step is remembered on the server. Without one, parts are listed by type.
  JSON format: `{"source": "pdf", "steps": [{"book": 1, "page": 7, "step": 3,
  "parts": [{"part_num": "3001", "color_id": 4, "qty": 2}, {"element_id": "300126", "qty": 1}]}]}`.
  The import reports what didn't match the inventory and how many pieces the steps account for.
- **Buy** — what's left after both passes. *Check LEGO prices* looks every remaining element up on
  lego.com (about a second each, cached for a day) and shows Bestseller vs Standard subtotals against
  the $14-per-category service-fee minimum and the $35 free-shipping line. Copy a BrickLink
  wanted-list XML or a CSV for the rest.
  If lookups fail, run `deploy/probe-lego.py` on the server and share the output.
- Spare parts and minifigures are excluded by default; toggle them under *Filters*. Minifigures
  are treated as whole figures, not broken into parts.
- The ↻ button re-fetches the set from Rebrickable (if the inventory was corrected). Counts are
  kept.

## Run locally

```sh
pip install -r requirements.txt && playwright install chromium
cp .env.example .env   # fill in keys
export $(grep -v '^#' .env | xargs) DATA_DIR=./data
uvicorn app.main:app --reload
```

## Layout

```
app/main.py         Starlette app: routes, passcode auth
app/db.py           SQLite schema + queries (sets, parts, minifigs, progress, revisions)
app/rebrickable.py  Rebrickable API client
app/partlists.py    Bundled element-ID lists (app/partlists/*.json) → list rows via Rebrickable
app/swaps.py        Other colours for a list's expensive parts → a new list with the picks swapped
app/orders.py       A placed order's lots → which list each piece is for, mark as owned, sorting sheet
app/checklist.py    Printable checklist → HTML → PDF (Chromium)
app/templates/      index.html (the app), checklist.html (print), login.html
app/static/         app.js, style.css (no build step)
```
