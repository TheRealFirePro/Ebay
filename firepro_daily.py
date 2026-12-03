"""FirePro daily RMI shipping run.

Every weekday morning:
  1. Pull every paid, unshipped eBay order (Monday therefore picks up Fri/Sat/Sun orders).
     order_source "shippo" (default): the orders Shippo imports from the connected eBay store.
     order_source "ebay": straight from the eBay Fulfillment API (needs eBay developer keys).
  2. Buy a 4x6 UPS label for each box through Shippo.
  3. Mark the order shipped with tracking: Shippo does it for labels linked to an imported order
     ("shippo"); the eBay API upload does it for "ebay".
  4. Build one 8.5x11 packing slip per order.
  5. Email RMI one message with labels.pdf (4x6) + packing-slips.pdf (8.5x11), CC FirePro.

Modes (safe by default):
  python firepro_daily.py                     preview: reads eBay orders, buys nothing, uploads nothing, emails nobody
  python firepro_daily.py --sample sample_orders.json   offline preview with fake orders (no eBay needed)
  python firepro_daily.py --email-to me@x.com            preview, but email the result only to that address
  python firepro_daily.py --live              the real run: buy labels, upload tracking, email RMI + CC

Secrets come from environment variables (see README.md).
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import io
import json
import os
import shutil
import smtplib
import subprocess
import sys
import tempfile
import time
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader, PdfWriter

HERE = Path(__file__).resolve().parent
CENTRAL = ZoneInfo("America/Chicago")
EBAY_API = "https://api.ebay.com"
SHIPPO_API = "https://api.goshippo.com"
EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.fulfillment"
TIMEOUT = 60


class Problem(Exception):
    """An order that needs a human (unknown SKU, no rate, label failed...)."""


# --------------------------------------------------------------------------- helpers

def env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        sys.exit(f"Missing environment variable {name} (see README.md)")
    return val


def load_config() -> dict:
    return json.loads((HERE / "firepro_config.json").read_text(encoding="utf-8"))


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(CENTRAL):%H:%M:%S CT}] {msg}", flush=True)


# --------------------------------------------------------------------------- eBay

def ebay_access_token() -> str:
    cid, secret = env("EBAY_CLIENT_ID"), env("EBAY_CLIENT_SECRET")
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = requests.post(
        f"{EBAY_API}/identity/v1/oauth2/token",
        headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "refresh_token", "refresh_token": env("EBAY_REFRESH_TOKEN"), "scope": EBAY_SCOPE},
        timeout=TIMEOUT,
    )
    if r.status_code != 200:
        sys.exit(f"eBay token refresh failed ({r.status_code}): {r.text[:500]}")
    return r.json()["access_token"]


def ebay_unshipped_orders(token: str) -> list[dict]:
    """All orders not yet fully shipped, paid, and with no cancel request."""
    url = f"{EBAY_API}/sell/fulfillment/v1/order"
    params = {"filter": "orderfulfillmentstatus:{NOT_STARTED|IN_PROGRESS}", "limit": 200}
    headers = {"Authorization": f"Bearer {token}"}
    orders: list[dict] = []
    while url:
        r = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
        if r.status_code != 200:
            sys.exit(f"eBay getOrders failed ({r.status_code}): {r.text[:500]}")
        data = r.json()
        orders.extend(data.get("orders", []))
        url, params = data.get("next"), None
    keep = []
    for o in orders:
        if o.get("orderPaymentStatus") != "PAID":
            log(f"skip {o['orderId']}: payment status {o.get('orderPaymentStatus')}")
            continue
        if (o.get("cancelStatus") or {}).get("cancelState", "NONE_REQUESTED") != "NONE_REQUESTED":
            log(f"skip {o['orderId']}: cancellation {o['cancelStatus'].get('cancelState')}")
            continue
        keep.append(o)
    keep.sort(key=lambda o: o.get("creationDate", ""))
    return keep


def ebay_upload_tracking(token: str, order_id: str, items: list[tuple[str, int]], tracking: str) -> None:
    """One tracking number for one box; items = [(lineItemId, quantity in this box), ...]."""
    r = requests.post(
        f"{EBAY_API}/sell/fulfillment/v1/order/{order_id}/shipping_fulfillment",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={
            "lineItems": [{"lineItemId": lid, "quantity": q} for lid, q in items],
            "shippedDate": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "shippingCarrierCode": "UPS",
            "trackingNumber": tracking,
        },
        timeout=TIMEOUT,
    )
    if r.status_code not in (200, 201):
        raise Problem(f"eBay tracking upload failed ({r.status_code}): {r.text[:300]}")


# --------------------------------------------------------------------------- Shippo

class Shippo:
    def __init__(self, key: str):
        self.h = {"Authorization": f"ShippoToken {key}", "Content-Type": "application/json"}
        self.test = key.startswith("shippo_test_")

    def _req(self, method: str, path: str, **kw) -> dict:
        r = requests.request(method, f"{SHIPPO_API}{path}", headers=self.h, timeout=TIMEOUT, **kw)
        if r.status_code >= 300:
            raise Problem(f"Shippo {method} {path} failed ({r.status_code}): {r.text[:300]}")
        return r.json()

    def existing_labels(self) -> dict[str, dict]:
        """Recent successful labels keyed by our metadata, so a re-run never buys twice."""
        found: dict[str, dict] = {}
        data = self._req("GET", "/transactions/", params={"results": 200})
        for t in data.get("results", []):
            if t.get("status") == "SUCCESS" and t.get("metadata") and t.get("tracking_number"):
                found.setdefault(t["metadata"], t)
        return found

    def unshipped_store_orders(self) -> list[dict]:
        """Paid, not yet shipped orders imported from the connected eBay store, in the same
        shape as the eBay Fulfillment API orders the rest of this script uses."""
        url, params = f"{SHIPPO_API}/orders/", {"order_status[]": "PAID", "shop_app": "eBay", "results": 100}
        raw: list[dict] = []
        while url:
            r = requests.get(url, headers=self.h, params=params, timeout=TIMEOUT)
            if r.status_code >= 300:
                sys.exit(f"Shippo list orders failed ({r.status_code}): {r.text[:500]}")
            data = r.json()
            raw.extend(data.get("results", []))
            url, params = data.get("next"), None
        orders = []
        for o in raw:
            a = o.get("to_address") or {}
            orders.append({
                "orderId": o.get("order_number") or o["object_id"],
                "_shippo_order": o["object_id"],
                "creationDate": o.get("placed_at") or o.get("object_created"),
                "lineItems": [{"lineItemId": li.get("object_id") or f"{o['object_id']}-{i}",
                               "sku": (li.get("sku") or "").strip(), "quantity": int(li.get("quantity") or 1),
                               "title": li.get("title") or ""}
                              for i, li in enumerate(o.get("line_items") or [], 1)],
                "fulfillmentStartInstructions": [{"shippingStep": {"shipTo": {
                    "fullName": a.get("name", ""), "email": a.get("email", ""),
                    "primaryPhone": {"phoneNumber": a.get("phone", "")},
                    "contactAddress": {"addressLine1": a.get("street1", ""), "addressLine2": a.get("street2", ""),
                                       "city": a.get("city", ""), "stateOrProvince": a.get("state", ""),
                                       "postalCode": a.get("zip", ""), "countryCode": a.get("country", "US")},
                }}}],
            })
        orders.sort(key=lambda o: o.get("creationDate") or "")
        return orders

    def buy_label(self, cfg: dict, ship_to: dict, box: dict, metadata: str, order_id: str = "") -> dict:
        extra = {}
        if cfg.get("declare_dangerous_goods"):
            extra["dangerous_goods"] = {"contains": True}
        shipment = self._req("POST", "/shipments/", json={
            "address_from": cfg["ship_from"],
            "address_to": ship_to,
            "parcels": [{
                "length": str(box["box_in"][0]), "width": str(box["box_in"][1]), "height": str(box["box_in"][2]),
                "distance_unit": "in", "weight": str(box["weight_oz"]), "mass_unit": "oz",
            }],
            "extra": extra,
            "async": False,
        })
        token = cfg["shippo_servicelevel_token"]
        rates = [x for x in shipment.get("rates", []) if (x.get("servicelevel") or {}).get("token") == token]
        if not rates:
            offered = sorted({(x.get("servicelevel") or {}).get("token") for x in shipment.get("rates", [])} - {None})
            msgs = "; ".join(m.get("text", "") for m in shipment.get("messages", []))[:300]
            raise Problem(f"no '{token}' rate (offered: {', '.join(offered) or 'none'}) {msgs}")
        rate = min(rates, key=lambda x: float(x["amount"]))
        t = self._req("POST", "/transactions/", json={
            "rate": rate["object_id"], "label_file_type": "PDF_4x6", "async": False, "metadata": metadata,
            **({"order": order_id} if order_id else {}),   # links the label: Shippo marks the order shipped
        })
        if t.get("status") != "SUCCESS":
            msgs = "; ".join(m.get("text", "") for m in t.get("messages", []))
            raise Problem(f"label purchase failed: {msgs[:300]}")
        t["_cost"] = rate["amount"]
        return t

    def refund(self, transaction_id: str) -> None:
        try:
            self._req("POST", "/refunds/", json={"transaction": transaction_id, "async": False})
        except Problem as e:
            log(f"WARNING refund of {transaction_id} failed: {e}")


def pack_boxes(order: dict, cfg: dict) -> list[dict]:
    """Split an order into boxes (RMI, Nov 28): extinguishers from different listings share a box,
    up to cfg["combine_max_per_box"] (4) extinguishers per box. A bundle is never split.
    SKUs with "combine": false (the Track Packs, longer box) always ship alone.
    A box holding one unit uses that SKU's own box; 2 singles use combined_box_small;
    anything else combined uses combined_box_large (14x12x3).
    Each box: {"key", "box_in", "weight_oz", "items": [(lineItemId, sku, qty)]}."""
    units, alone = [], []
    for li in order["lineItems"]:
        if li.get("lineItemFulfillmentStatus", "NOT_STARTED") == "FULFILLED":
            continue
        sku = li["sku"].strip()
        info = cfg["skus"][sku]
        for n in range(1, int(li.get("quantity", 1)) + 1):
            (units if info.get("combine", True) else alone).append((li["lineItemId"], sku, n))
    cap = int(cfg.get("combine_max_per_box", 4))
    ext = lambda u: int(cfg["skus"][u[1]].get("extinguishers", 1))
    bins: list[list[tuple]] = []
    for u in sorted(units, key=lambda u: (-ext(u), u[0], u[2])):   # first fit, biggest first
        for bn in bins:
            if sum(ext(x) for x in bn) + ext(u) <= cap:
                bn.append(u)
                break
        else:
            bins.append([u])
    bins += [[u] for u in alone]
    boxes = []
    for bn in bins:
        if len(bn) == 1:
            box_in = cfg["skus"][bn[0][1]]["box_in"]
        elif len(bn) == 2 and all(ext(u) == 1 and cfg["skus"][u[1]].get("single") for u in bn):
            box_in = cfg["combined_box_small"]
        else:
            box_in = cfg["combined_box_large"]
        items: dict[tuple[str, str], int] = {}
        for lid, sku, _ in bn:
            items[(lid, sku)] = items.get((lid, sku), 0) + 1
        boxes.append({"key": "+".join(f"{lid}:{n}" for lid, _, n in bn), "box_in": box_in,
                      "weight_oz": sum(cfg["skus"][u[1]]["weight_oz"] for u in bn),
                      "items": [(lid, sku, q) for (lid, sku), q in items.items()]})
    return boxes


def shippo_address_to(order: dict) -> dict:
    st = order["fulfillmentStartInstructions"][0]["shippingStep"]["shipTo"]
    a = st.get("contactAddress", {})
    return {
        "name": st.get("fullName", ""),
        "street1": a.get("addressLine1", ""),
        "street2": a.get("addressLine2", ""),
        "city": a.get("city", ""),
        "state": a.get("stateOrProvince", ""),
        "zip": a.get("postalCode", ""),
        "country": a.get("countryCode", "US"),
        "phone": (st.get("primaryPhone") or {}).get("phoneNumber", ""),
        "email": st.get("email", ""),
    }


# --------------------------------------------------------------------------- packing slips

SLIP_CSS = """
@page { size: Letter; margin: 0.5in; }
* { box-sizing: border-box; }
body { margin: 0; font-family: Arial, Helvetica, sans-serif; color: #111; font-size: 11pt; background: #fff; }
.page { width: 7.5in; margin: 0 auto; break-after: page; }
.page:last-child { break-after: auto; }
.test { border: 1.5px dashed #111; text-align: center; font-weight: 700; font-size: 9pt; letter-spacing: .06em; padding: 4px; margin-bottom: 16px; }
header { display: flex; justify-content: space-between; align-items: flex-end; border-bottom: 3px solid #111; padding-bottom: 10px; }
.brand { font-size: 32pt; line-height: 1; letter-spacing: .01em; }
.brand b { font-weight: 900; } .brand span { font-weight: 400; }
.ttl { font-size: 17pt; font-weight: 700; letter-spacing: .06em; }
.meta { display: flex; justify-content: space-between; margin: 12px 0 14px; font-size: 10.5pt; }
.lbl { font-size: 8.5pt; font-weight: 700; letter-spacing: .1em; text-transform: uppercase; margin-bottom: 3px; }
.to { line-height: 1.4; margin-bottom: 18px; }
table { width: 100%; border-collapse: collapse; }
th { border-top: 2px solid #111; border-bottom: 2px solid #111; text-align: left; font-size: 9pt; padding: 5px 8px; }
td { border-bottom: 1px solid #111; padding: 9px 8px; vertical-align: top; }
tr { break-inside: avoid; }
.c { text-align: center; width: 0.6in; }
.box { display: inline-block; width: 15px; height: 15px; border: 1.5px solid #111; }
.sku { font-weight: 700; font-size: 16pt; width: 0.8in; }
.name { font-weight: 700; }
.each { font-size: 9pt; font-weight: 700; margin-top: 4px; }
ul { margin: 4px 0 0; padding-left: 18px; font-size: 10.5pt; line-height: 1.35; }
.qty { font-weight: 700; font-size: 16pt; }
.tot { display: flex; justify-content: space-between; margin-top: 10px; font-size: 10.5pt; }
.line { display: inline-block; border-bottom: 1px solid #111; width: 1.8in; margin-left: 6px; }
.note { margin-top: 48px; border-top: 3px solid #111; padding-top: 12px; font-size: 11.5pt; line-height: 1.5; break-inside: avoid; }
.note p { margin: 0 0 10px; }
.code { font-weight: 700; white-space: nowrap; }
"""


def slip_page(order: dict, cfg: dict, test_banner: bool) -> str:
    e = html.escape
    st = order["fulfillmentStartInstructions"][0]["shippingStep"]["shipTo"]
    a = st.get("contactAddress", {})
    addr = [e(a.get("addressLine1", ""))]
    if a.get("addressLine2"):
        addr.append(e(a["addressLine2"]))
    addr.append(f"{e(a.get('city', ''))}, {e(a.get('stateOrProvince', ''))} {e(a.get('postalCode', ''))}")
    created = dt.datetime.fromisoformat(order["creationDate"].replace("Z", "+00:00")).astimezone(CENTRAL)

    rows, total = [], 0
    for li in order["lineItems"]:
        sku = (li.get("sku") or "").strip()
        info = cfg["skus"].get(sku)
        qty = int(li.get("quantity", 1))
        total += qty
        name = e(info["name"] if info else li.get("title", ""))
        contents = ""
        if info and info.get("single"):   # singles: list the total contents
            contents = "<ul>" + "".join(f"<li>{n * qty} × {e(t)}</li>" for n, t in info["contents"]) + "</ul>"
        elif info:
            each = '<div class="each">Each box contains:</div>' if qty > 1 else ""
            contents = each + "<ul>" + "".join(f"<li>{n} × {e(t)}</li>" for n, t in info["contents"]) + "</ul>"
        rows.append(
            f'<tr><td class="c"><span class="box"></span></td><td class="sku">{e(sku) or "?"}</td>'
            f'<td><div class="name">{name}</div>{contents}</td><td class="c qty">{qty}</td></tr>'
        )

    boxes = pack_boxes(order, cfg)
    if len(boxes) > 1:   # tell the packer what goes in which box
        plan = " · ".join(f"Box {i}: " + " + ".join(f"{q} × SKU {e(sku)}" for _, sku, q in b["items"])
                          for i, b in enumerate(boxes, 1))
        rows.append(f'<tr><td></td><td colspan="3"><b>Packing:</b> {plan}</td></tr>')

    msg = cfg["slip_message_html"]
    if dt.date.today() <= dt.date.fromisoformat(cfg["coupon_end_date"]):   # never print an expired code
        msg += (cfg["slip_coupon_html"].replace("{coupon_code}", e(cfg["coupon_code"]))
                .replace("{coupon_end_text}", e(cfg["coupon_end_text"])))
    banner = '<div class="test">TEST / PREVIEW, NOT FOR SHIPPING</div>' if test_banner else ""
    return f"""<div class="page">{banner}
  <header><div class="brand"><b>FIRE</b><span>PRO</span></div><div class="ttl">PACKING SLIP</div></header>
  <div class="meta"><span>Order # <b>{e(order['orderId'])}</b></span><span>{created:%b %d, %Y} · {e(cfg['service_display_name'])}</span></div>
  <div class="to"><div class="lbl">Ship to</div><b>{e(st.get('fullName', ''))}</b><br>{'<br>'.join(addr)}</div>
  <table><thead><tr><th class="c">✓</th><th>SKU</th><th>Item and box contents</th><th class="c">Qty</th></tr></thead>
  <tbody>{''.join(rows)}</tbody></table>
  <div class="tot"><span>Total Items: <b>{total}</b> · Boxes: <b>{len(boxes)}</b></span><span>Packed by<span class="line"></span></span></div>
  <div class="note"><p>{msg}</p><p>{e(cfg['slip_questions_line'])}</p></div>
</div>"""


def find_browser() -> str:
    cands = [os.environ.get("CHROME_PATH", ""), "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
             r"C:\Program Files\Google\Chrome\Application\chrome.exe",
             r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
             r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
    for c in cands:
        if c and (shutil.which(c) or Path(c).exists()):
            return shutil.which(c) or c
    sys.exit("No Chrome/Edge found for PDF rendering; set CHROME_PATH")


def html_to_pdf(html_text: str, out_pdf: Path) -> None:
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "slips.html"
        src.write_text(html_text, encoding="utf-8")
        cmd = [find_browser(), "--headless", "--disable-gpu", "--no-sandbox", "--no-pdf-header-footer",
               "--print-to-pdf-no-header", f"--user-data-dir={Path(td) / 'profile'}",
               f"--print-to-pdf={out_pdf.resolve()}", src.as_uri()]
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    if not out_pdf.exists() or out_pdf.stat().st_size == 0:
        sys.exit("Packing slip PDF was not created")


# --------------------------------------------------------------------------- email

def send_email(cfg: dict, to: list[str], cc: list[str], subject: str, body: str, files: list[Path]) -> None:
    msg = EmailMessage()
    sender = env("MAIL_FROM", required=False) or env("SMTP_USER")
    msg["From"], msg["To"], msg["Subject"] = sender, ", ".join(to), subject
    if cc:
        msg["Cc"] = ", ".join(cc)
        if sender.lower() not in (c.lower() for c in cc):
            msg["Reply-To"] = ", ".join(cc)   # sent from a separate sending account: replies still reach FirePro
    msg.set_content(body)
    for f in files:
        msg.add_attachment(f.read_bytes(), maintype="application", subtype="pdf", filename=f.name)
    host, port = env("SMTP_HOST", required=False) or "smtp.gmail.com", int(env("SMTP_PORT", required=False) or 465)
    with smtplib.SMTP_SSL(host, port, timeout=TIMEOUT) as s:
        s.login(env("SMTP_USER"), env("SMTP_PASSWORD"))
        s.send_message(msg, to_addrs=to + cc)


# --------------------------------------------------------------------------- main run

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="buy real labels, upload tracking to eBay, email RMI + CC")
    ap.add_argument("--sample", type=Path, help="use orders from this JSON file instead of eBay (no labels bought)")
    ap.add_argument("--email-to", help="preview mode: email the result only to this address")
    ap.add_argument("--out", type=Path, default=HERE / "out", help="folder for the PDFs and summary")
    args = ap.parse_args()
    if args.live and args.sample:
        sys.exit("--live cannot be combined with --sample")

    cfg = load_config()
    now = dt.datetime.now(CENTRAL)
    run_dir = args.out / now.strftime("%Y-%m-%d_%H%M")
    run_dir.mkdir(parents=True, exist_ok=True)
    mode = "LIVE" if args.live else ("SAMPLE" if args.sample else "PREVIEW")
    log(f"mode {mode}, output {run_dir}")

    # 1. orders
    token = None
    source = cfg.get("order_source", "shippo")
    if args.sample:
        orders = json.loads(args.sample.read_text(encoding="utf-8"))["orders"]
    elif source == "shippo":
        # Imported store orders belong to the live account. While testing with a test key,
        # SHIPPO_LIVE_KEY (optional) is used only to READ them; labels are still test labels.
        reader = env("SHIPPO_LIVE_KEY", required=False) or env("SHIPPO_API_KEY")
        orders = Shippo(reader).unshipped_store_orders()
    else:
        token = ebay_access_token()
        orders = ebay_unshipped_orders(token)
    log(f"{len(orders)} order(s) to ship")

    # 2-3. labels + tracking
    shippo = None
    if args.live or (env("SHIPPO_API_KEY", required=False).startswith("shippo_test_") and not args.sample):
        shippo = Shippo(env("SHIPPO_API_KEY"))
        if args.live and shippo.test:
            sys.exit("--live needs a shippo_live_ key")
    existing = shippo.existing_labels() if shippo else {}

    done, problems, label_pdfs, total_cost = [], [], [], 0.0
    for o in orders:
        oid = o["orderId"]
        order_labels: list[dict] = []
        try:
            for li in o["lineItems"]:
                if li.get("lineItemFulfillmentStatus", "NOT_STARTED") == "FULFILLED":
                    continue
                if (li.get("sku") or "").strip() not in cfg["skus"]:
                    raise Problem(f"unknown SKU '{li.get('sku')}' on '{li.get('title', '')[:60]}'")
            for box in pack_boxes(o, cfg):
                what = " + ".join(f"{sku}x{q}" if q > 1 else sku for _, sku, q in box["items"])
                meta = f"ebay:{oid}:{box['key']}"
                if not shippo:
                    order_labels.append({"sku": what, "tracking": "(preview: no label bought)"})
                    continue
                t = existing.get(meta)
                bought = t is None
                if bought:
                    link = o.get("_shippo_order", "") if (args.live and not shippo.test) else ""
                    t = shippo.buy_label(cfg, shippo_address_to(o), box, meta, order_id=link)
                    total_cost += float(t.get("_cost", 0) or 0)
                if args.live and source == "ebay":
                    try:
                        ebay_upload_tracking(token, oid, [(lid, q) for lid, _, q in box["items"]],
                                             t["tracking_number"])
                    except Problem as up_err:
                        if bought:
                            shippo.refund(t["object_id"])   # don't leave a paid label for an un-shipped order
                            raise
                        # label from an earlier run: its tracking is most likely already on eBay
                        log(f"note {oid}: re-used earlier label, eBay upload said: {up_err}")
                r = requests.get(t["label_url"], timeout=TIMEOUT)
                r.raise_for_status()
                order_labels.append({"sku": what, "tracking": t["tracking_number"], "pdf": r.content})
            label_pdfs.extend(x["pdf"] for x in order_labels if "pdf" in x)   # only when the whole order worked
            done.append((o, order_labels))
            log(f"ok {oid}: " + ", ".join(f"{x['sku']} {x['tracking']}" for x in order_labels))
        except (Problem, requests.RequestException) as p:
            partial = [x for x in order_labels if "pdf" in x]
            for i, x in enumerate(partial, 1):   # keep any label already bought so it can be sent by hand
                (run_dir / f"PARTIAL {oid} box{i} {x['tracking']}.pdf").write_bytes(x["pdf"])
            if partial:
                p = Problem(f"{p} | labels already bought for part of this order: "
                            + ", ".join(x["tracking"] for x in partial))
            problems.append((oid, str(p)))
            log(f"PROBLEM {oid}: {p}")

    # 4. PDFs
    files: list[Path] = []
    if label_pdfs:
        w = PdfWriter()
        for b in label_pdfs:
            for page in PdfReader(io.BytesIO(b)).pages:
                w.add_page(page)
        lab = run_dir / f"FirePro labels {now:%Y-%m-%d}.pdf"
        with open(lab, "wb") as fh:
            w.write(fh)
        files.append(lab)
    if done:
        pages = "\n".join(slip_page(o, cfg, test_banner=not args.live) for o, _ in done)
        doc = f'<!doctype html><html><head><meta charset="utf-8"><style>{SLIP_CSS}</style></head><body>{pages}</body></html>'
        slips = run_dir / f"FirePro packing slips {now:%Y-%m-%d}.pdf"
        html_to_pdf(doc, slips)
        files.append(slips)

    # summary
    lines = [f"FirePro orders for {now:%A, %b %d, %Y}", ""]
    if done:
        lines.append(f"{len(done)} order(s), {sum(len(x) for _, x in done)} box(es). Attached: 4x6 labels and 8.5x11 packing slips.")
        lines.append("")
        for o, labs in done:
            items = ", ".join(f"SKU {li.get('sku')} x{li.get('quantity')}" for li in o["lineItems"])
            lines.append(f"- Order {o['orderId']}: {items}")
            for i, x in enumerate(labs, 1):
                lines.append(f"    Box {i} (SKU {x['sku']}): UPS {x['tracking']}")
    else:
        lines.append("No new orders to ship today.")
    if problems:
        lines += ["", "NEEDS ATTENTION (no label was made for these, FirePro will handle):"]
        lines += [f"- Order {oid}: {why}" for oid, why in problems]
    lines += ["", "Reminder: every box gets the black-and-white Limited Quantity mark. Ship UPS ground only.",
              "Questions about these orders: reply to this email (FirePro is on CC)."]
    body = "\n".join(lines)
    if shippo:
        log(f"label spend this run: ${total_cost:.2f}{' (TEST labels)' if shippo.test else ''}")
    (run_dir / "summary.txt").write_text(body, encoding="utf-8")
    print("\n" + body + "\n")

    # 5. email
    subject = f"FirePro shipping {now:%a %b %d}: {len(done)} order(s)" + (" + NEEDS ATTENTION" if problems else "")
    if args.live:
        if done or problems or cfg.get("send_when_no_orders"):
            send_email(cfg, [cfg["rmi_email"]], cfg["cc_emails"], subject, body, files)
            log(f"emailed {cfg['rmi_email']} (cc {', '.join(cfg['cc_emails'])})")
    elif args.email_to:
        send_email(cfg, [args.email_to], [], "[PREVIEW] " + subject, body, files)
        log(f"preview emailed to {args.email_to}")
    else:
        log("preview only: nothing bought, uploaded or emailed")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
