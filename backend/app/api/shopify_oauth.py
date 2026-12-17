"""
Shopify OAuth for Nirvul360.

Why this exists
---------------
Shopify removed the legacy "custom app -> Reveal Admin API access token" flow.
New stores can no longer produce a `shpat_...` token for a merchant to paste in,
so any integration that asks the merchant for an access token is dead on arrival.

This module replaces that with the standard OAuth authorization-code flow:
the merchant presses "Connect", approves the scopes on Shopify, and we exchange
the returned code for an offline access token ourselves. Nothing is ever pasted.

Flow
----
1. GET  /api/integrations/shopify/install?shop=<shop>.myshopify.com   (authenticated)
   -> returns { authorize_url }, which the browser follows.
2. Shopify sends the merchant back to
   GET /api/integrations/shopify/callback?code&shop&state&hmac&timestamp   (public)
   -> we verify, exchange the code for a token, store it, and redirect to the UI.
"""
import os
import re
import hmac
import json
import time
import hashlib
import secrets
from urllib.parse import urlencode
from typing import Dict, Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.api.auth import require_agency_owner
from app.domain.merchants import get_settings, update_settings
from app.lib.dates import now_iso
from app.lib.audit import log_audit

router = APIRouter(prefix="/api/integrations/shopify", tags=["Integrations", "Shopify"])

# A shop domain is the only thing we will ever redirect a merchant to.
SHOP_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-]*\.myshopify\.com$")

# Read-only: Nirvul360 keeps books, it never writes to the merchant's store.
DEFAULT_SCOPES = "read_orders,read_products,read_customers,read_fulfillments,read_inventory"

STATE_TTL_SECONDS = 15 * 60


def _cfg() -> Dict[str, str]:
    api_key = os.getenv("SHOPIFY_API_KEY", "").strip()
    api_secret = os.getenv("SHOPIFY_API_SECRET", "").strip()
    if not api_key or not api_secret:
        raise HTTPException(
            status_code=503,
            detail="Shopify is not configured on this server. Set SHOPIFY_API_KEY and SHOPIFY_API_SECRET.",
        )
    app_base = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
    if not app_base:
        raise HTTPException(
            status_code=503,
            detail="Shopify is not configured on this server. Set APP_BASE_URL to this API's public address.",
        )
    return {
        "api_key": api_key,
        "api_secret": api_secret,
        "scopes": os.getenv("SHOPIFY_SCOPES", DEFAULT_SCOPES).strip() or DEFAULT_SCOPES,
        "redirect_uri": f"{app_base}/api/integrations/shopify/callback",
        "frontend_url": (os.getenv("FRONTEND_URL", "").strip().rstrip("/") or app_base),
    }


def _normalise_shop(raw: Optional[str]) -> str:
    """Accept 'my-shop', 'my-shop.myshopify.com' or a full admin URL; return the shop domain."""
    shop = (raw or "").strip().lower()
    if not shop:
        raise HTTPException(status_code=400, detail="Your Shopify store address is required.")
    shop = re.sub(r"^https?://", "", shop).split("/")[0]
    if "." not in shop:
        shop = f"{shop}.myshopify.com"
    if not SHOP_RE.match(shop):
        raise HTTPException(
            status_code=400,
            detail="That is not a Shopify store address. It looks like your-store.myshopify.com.",
        )
    return shop


def _sign_state(payload: str, api_secret: str) -> str:
    return hmac.new(api_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _make_state(merchant_id: int, shop: str, api_secret: str) -> str:
    body = json.dumps(
        {"m": int(merchant_id), "s": shop, "n": secrets.token_urlsafe(16), "t": int(time.time())},
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"{body}.{_sign_state(body, api_secret)}"


def _read_state(state: str, api_secret: str) -> Dict[str, Any]:
    try:
        body, signature = state.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad state")
    if not hmac.compare_digest(signature, _sign_state(body, api_secret)):
        raise HTTPException(status_code=400, detail="Bad state")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Bad state")
    if int(time.time()) - int(data.get("t", 0)) > STATE_TTL_SECONDS:
        raise HTTPException(status_code=400, detail="This connection link expired. Press Connect again.")
    return data


def _verify_shopify_hmac(params: Dict[str, str], api_secret: str) -> bool:
    """Shopify signs every redirect: HMAC-SHA256 over the sorted query string, minus `hmac`."""
    received = params.get("hmac", "")
    if not received:
        return False
    message = "&".join(
        f"{k}={v}" for k, v in sorted(params.items()) if k not in ("hmac", "signature")
    )
    expected = hmac.new(api_secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received)


@router.get("/install")
async def shopify_install(shop: str, current: Dict[str, Any] = Depends(require_agency_owner)):
    """Start the connection. Returns the Shopify consent URL for the browser to follow."""
    cfg = _cfg()
    shop_domain = _normalise_shop(shop)
    m_id = current["merchantId"]

    state = _make_state(m_id, shop_domain, cfg["api_secret"])

    # Remember the nonce so a replayed or forged callback cannot be accepted.
    update_settings(
        m_id,
        {"integrations": {"shopify_oauth": {"pending_state": state, "shop": shop_domain, "started_at": now_iso()}}},
        current["actor"],
    )

    query = urlencode(
        {
            "client_id": cfg["api_key"],
            "scope": cfg["scopes"],
            "redirect_uri": cfg["redirect_uri"],
            "state": state,
            # offline = a token that keeps working after the merchant logs out.
            "grant_options[]": "",
        }
    )
    return {
        "ok": True,
        "shop": shop_domain,
        "authorize_url": f"https://{shop_domain}/admin/oauth/authorize?{query}",
    }


@router.get("/callback")
async def shopify_callback(request: Request):
    """Shopify sends the merchant back here. Verify everything, then swap code for a token."""
    cfg = _cfg()
    params = {k: v for k, v in request.query_params.items()}

    if not _verify_shopify_hmac(params, cfg["api_secret"]):
        raise HTTPException(status_code=400, detail="This request did not come from Shopify.")

    shop_domain = _normalise_shop(params.get("shop"))
    code = params.get("code", "")
    state = params.get("state", "")
    if not code:
        raise HTTPException(status_code=400, detail="Shopify did not send an authorization code.")

    data = _read_state(state, cfg["api_secret"])
    m_id = int(data["m"])
    if data.get("s") != shop_domain:
        raise HTTPException(status_code=400, detail="This link belongs to a different store.")

    saved = (get_settings(m_id).get("integrations", {}) or {}).get("shopify_oauth", {}) or {}
    if not saved.get("pending_state") or not hmac.compare_digest(str(saved["pending_state"]), state):
        raise HTTPException(status_code=400, detail="This connection link was already used. Press Connect again.")

    async with httpx.AsyncClient(timeout=20) as client:
        res = await client.post(
            f"https://{shop_domain}/admin/oauth/access_token",
            json={"client_id": cfg["api_key"], "client_secret": cfg["api_secret"], "code": code},
        )
    if res.status_code != 200:
        # Never echo the body: it can carry credentials.
        raise HTTPException(status_code=502, detail="Shopify refused the connection. Press Connect and try again.")

    token = (res.json() or {}).get("access_token")
    if not token:
        raise HTTPException(status_code=502, detail="Shopify did not return an access token.")

    update_settings(
        m_id,
        {
            "integrations": {
                "store_website": {
                    "connected": True,
                    "platform": "shopify",
                    "store_url": f"https://{shop_domain}",
                    "api_key": token,          # the Admin API access token
                    "api_secret": "",
                    "auth_method": "oauth",
                    "scopes": cfg["scopes"],
                    "auto_sync": True,
                    "connected_at": now_iso(),
                },
                # burn the nonce so the callback cannot be replayed
                "shopify_oauth": {"pending_state": "", "shop": shop_domain, "connected_at": now_iso()},
            }
        },
        "shopify_oauth",
    )

    log_audit(
        merchant_id=m_id,
        action="store_website_connected",
        actor="shopify_oauth",
        entity="integrations",
        details={"platform": "shopify", "store_url": f"https://{shop_domain}", "auth_method": "oauth"},
    )

    return RedirectResponse(url=f"{cfg['frontend_url']}/integrations?shopify=connected", status_code=302)
