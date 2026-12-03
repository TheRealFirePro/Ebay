# FirePro daily RMI shipping automation

Every weekday at about 5:30 am Central (6:30 am in summer), a scheduled job on GitHub Actions does the following:

1. It pulls every **paid, unshipped** eBay order. Monday's run therefore picks up the Friday, Saturday and Sunday orders. Orders with a cancellation request are skipped.
2. It buys a **4x6 UPS label** for each box through **Shippo** (UPS Ground Saver, cheapest rate).
3. It uploads the tracking number to eBay, so the order shows as shipped and the buyer gets tracking.
4. It builds one **8.5x11 packing slip** per order: SKU, box contents, "Total Items", and Matt's thank-you note with the coupon code.
5. It sends **one email** to RMI_Shipping@RMIHomes.org, CC therealfirepro@gmail.com, with two attachments: `FirePro labels <date>.pdf` (4x6) and `FirePro packing slips <date>.pdf` (8.5x11). The email body lists each order, its SKUs and its tracking numbers.

If an order can't be handled (unknown SKU, no rate, label error), it is listed under **NEEDS ATTENTION** in the email and no label is made for it. If eBay rejects a tracking upload, the label just bought is refunded automatically. Re-running the job never buys a second label for the same box.

The safety net: the script only spends money with `--live` **and** a `shippo_live_` key. Without both, it is a preview.

## Files

| File | What it is |
|---|---|
| `firepro_daily.py` | The script |
| `firepro_config.json` | Ship-from address, emails, UPS service, coupon code, SKU box sizes, weights and contents (no secrets) |
| `get_ebay_token.py` | One-time helper to connect the eBay account |
| `sample_orders.json` | Fake orders for offline testing |
| `.github/workflows/daily.yml` | The weekday schedule |

## One-time setup

### 1. Shippo (Matt's account, pays for labels)
1. Sign up at goshippo.com and add a payment card. UPS rates are included; no UPS account is needed.
2. Go to Settings → API and copy the **test** key (`shippo_test_…`) and the **live** key (`shippo_live_…`).
3. **Before going live, confirm with Shippo support** that UPS Limited Quantity (UN3178, ground) can go on **UPS Ground Saver**. If it can only go on UPS Ground, change `firepro_config.json` to `"shippo_servicelevel_token": "ups_ground"` and `"service_display_name": "UPS Ground"`.

### 2. eBay developer keys
1. Create a free account at developer.ebay.com and create a **Production** keyset (App ID = Client ID, Cert ID = Client Secret).
2. If eBay asks about "Marketplace account deletion" notifications, choose the exemption (this app doesn't store eBay user data).
3. Under **User Tokens**, add an "eBay Redirect URL" (RuName). The defaults are fine. Copy the RuName.
4. Run the helper on any PC:
   ```
   pip install -r requirements.txt
   $env:EBAY_CLIENT_ID="..."; $env:EBAY_CLIENT_SECRET="..."; $env:EBAY_RUNAME="..."
   python get_ebay_token.py
   ```
   It prints a link. **Matt opens it, signs in as firepro and clicks Agree.** Paste back the address he lands on. The helper then prints the **refresh token**, which is valid for about 18 months. Run it again before it expires.

### 3. Sending email
Use a Gmail account (Matt's, or a new one like `firepro.shipping@gmail.com`) with 2-Step Verification turned on. Create an **App password** at myaccount.google.com → Security → App passwords.

### 4. Config
In `firepro_config.json`:
- Fill in `ship_from.phone`. UPS requires a shipper phone number.
- Check that `coupon_code` matches the coupon live in eBay.

### 5. GitHub
1. Create a **private** repository and upload these files, keeping the `.github/workflows` folder.
2. Go to Settings → Secrets and variables → Actions → New repository secret, and add:

   | Secret | Value |
   |---|---|
   | `EBAY_CLIENT_ID` | eBay App ID |
   | `EBAY_CLIENT_SECRET` | eBay Cert ID |
   | `EBAY_REFRESH_TOKEN` | from `get_ebay_token.py` |
   | `SHIPPO_API_KEY` | start with the **test** key |
   | `SHIPPO_LIVE_KEY` | the **live** key, used only to *read* the imported eBay orders while testing (test keys may not see store orders) |
   | `SMTP_USER` | the Gmail address |
   | `SMTP_PASSWORD` | the Gmail app password |
   | `MAIL_FROM` | optional, e.g. `FirePro Shipping <firepro.shipping@gmail.com>` |

## Where the orders come from

`order_source` in `firepro_config.json`:
- `shippo` (default): Shippo's eBay store connection imports the orders. Labels bought for them are linked to the order, so Shippo marks it shipped and sends the tracking to eBay. No eBay developer keys needed (the `EBAY_*` secrets can stay empty).
- `ebay`: reads orders and uploads tracking through the eBay Fulfillment API. Needs the `EBAY_*` secrets.

## Testing, then going live

1. **Offline (no keys needed):** `python firepro_daily.py --sample sample_orders.json`. Check the packing slip PDF in `out/`.
2. **Real orders, test labels:** with the **test** Shippo key, go to Actions → "FirePro daily RMI email" → Run workflow, set mode `preview` and email_to `your address`. This reads the real eBay orders and buys free *test* labels. Nothing is uploaded to eBay and RMI is not emailed. Check the email and the PDFs. The run's PDFs are also kept under the run's **Artifacts** for 30 days.
3. **Go live:** replace the `SHIPPO_API_KEY` secret with the **live** key. From then on, the weekday schedule runs live automatically. While the test key is set, a scheduled run stops immediately without doing anything.

## How it handles special cases
- **Several extinguishers in one order** (RMI, Nov 28): they share a box, up to 4 extinguishers per box, one label per box. Bundles are never split (a 3-pack + a single = one box; a 4-pack + a single = two boxes). Box: one unit alone keeps its own box; 2 singles = 14x6x4; any other combination = 14x12x3. Weight = the units added together. The packing slip shows "Boxes: N" and a "Packing:" line saying what goes in which box.
- **Track Packs (200, 400)** always ship in their own 16x9x3 box (`"combine": false`).
- **Unknown or missing SKU on a listing:** the order goes under NEEDS ATTENTION. Fix the SKU in eBay or add it to `firepro_config.json`.
- **No orders:** RMI still gets a short "No new orders to ship today" email (set `send_when_no_orders` to `false` to skip it).
- **The job fails:** GitHub emails the repository owner. The email to RMI still goes out for the orders that worked.
