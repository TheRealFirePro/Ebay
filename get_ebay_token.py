"""One-time helper: get the eBay refresh token for the firepro account.

The ACCOUNT OWNER (Matt) must sign in on the consent page, because the token acts for his account.
The refresh token lasts about 18 months; run this again before it expires.

    set EBAY_CLIENT_ID=...      (PowerShell: $env:EBAY_CLIENT_ID="...")
    set EBAY_CLIENT_SECRET=...
    set EBAY_RUNAME=...         (the "RuName" from developer.ebay.com > User Tokens)
    python get_ebay_token.py
"""
import base64
import os
import sys
import urllib.parse

import requests

SCOPE = "https://api.ebay.com/oauth/api_scope/sell.fulfillment"


def main() -> None:
    try:
        cid, secret, runame = (os.environ[k] for k in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "EBAY_RUNAME"))
    except KeyError as k:
        sys.exit(f"Set environment variable {k} first")

    url = "https://auth.ebay.com/oauth2/authorize?" + urllib.parse.urlencode(
        {"client_id": cid, "response_type": "code", "redirect_uri": runame, "scope": SCOPE})
    print("\n1. Send this link to the account owner. He signs in as firepro and clicks 'Agree':\n")
    print(url)
    print("\n2. After agreeing, the browser lands on a page whose address contains '?code=...'.")
    back = input("   Paste that FULL address here: ").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(back).query).get("code", [back])[0]

    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": runame},
        timeout=60,
    )
    if r.status_code != 200:
        sys.exit(f"Failed ({r.status_code}): {r.text}")
    d = r.json()
    days = int(d.get("refresh_token_expires_in", 0)) // 86400
    print(f"\n3. Save this as the GitHub secret EBAY_REFRESH_TOKEN (valid ~{days} days):\n")
    print(d["refresh_token"])


if __name__ == "__main__":
    main()
