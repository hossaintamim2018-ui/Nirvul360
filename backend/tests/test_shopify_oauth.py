"""Shopify OAuth: shop validation, Shopify's HMAC rule, and our signed state."""
import hmac
import hashlib
import json
import time

import pytest
from fastapi import HTTPException

from app.api.shopify_oauth import (
    _normalise_shop,
    _verify_shopify_hmac,
    _make_state,
    _read_state,
    _sign_state,
)

SECRET = "test_api_secret"


def _signed(params: dict, secret: str = SECRET) -> dict:
    message = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    out = dict(params)
    out["hmac"] = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return out


# --- shop domain -------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("my-shop", "my-shop.myshopify.com"),
        ("My-Shop.myshopify.com", "my-shop.myshopify.com"),
        ("https://my-shop.myshopify.com/admin", "my-shop.myshopify.com"),
        ("  my-shop.myshopify.com  ", "my-shop.myshopify.com"),
    ],
)
def test_normalise_shop_accepts_real_shops(raw, expected):
    assert _normalise_shop(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "evil.com", "shop.myshopify.com.evil.com", "my shop"])
def test_normalise_shop_rejects_anything_else(raw):
    """We redirect the merchant to this value, so only *.myshopify.com may pass."""
    with pytest.raises(HTTPException) as e:
        _normalise_shop(raw)
    assert e.value.status_code == 400


# --- Shopify's HMAC ----------------------------------------------------------

def test_hmac_accepts_a_genuine_shopify_redirect():
    params = _signed({"code": "abc", "shop": "my-shop.myshopify.com", "state": "s", "timestamp": "1"})
    assert _verify_shopify_hmac(params, SECRET) is True


def test_hmac_rejects_a_tampered_parameter():
    params = _signed({"code": "abc", "shop": "my-shop.myshopify.com", "state": "s", "timestamp": "1"})
    params["code"] = "stolen"
    assert _verify_shopify_hmac(params, SECRET) is False


def test_hmac_rejects_a_missing_signature():
    assert _verify_shopify_hmac({"code": "abc", "shop": "my-shop.myshopify.com"}, SECRET) is False


def test_hmac_rejects_another_apps_secret():
    params = _signed({"code": "abc", "shop": "my-shop.myshopify.com"}, secret="someone_elses_secret")
    assert _verify_shopify_hmac(params, SECRET) is False


def test_hmac_ignores_the_signature_fields_themselves():
    """`hmac` and `signature` are excluded from the signed message, per Shopify."""
    params = _signed({"code": "abc", "shop": "my-shop.myshopify.com"})
    params["signature"] = "legacy-value-shopify-may-add"
    assert _verify_shopify_hmac(params, SECRET) is True


# --- our state ---------------------------------------------------------------

def test_state_round_trips_the_merchant_and_shop():
    state = _make_state(42, "my-shop.myshopify.com", SECRET)
    data = _read_state(state, SECRET)
    assert data["m"] == 42
    assert data["s"] == "my-shop.myshopify.com"


def test_state_is_unique_per_call():
    a = _make_state(42, "my-shop.myshopify.com", SECRET)
    b = _make_state(42, "my-shop.myshopify.com", SECRET)
    assert a != b, "a reused nonce would let a callback be replayed"


def test_state_rejects_a_forged_merchant_id():
    state = _make_state(42, "my-shop.myshopify.com", SECRET)
    body, signature = state.rsplit(".", 1)
    forged = json.loads(body)
    forged["m"] = 999                      # point the token at someone else's books
    tampered = json.dumps(forged, separators=(",", ":"), sort_keys=True) + "." + signature
    with pytest.raises(HTTPException):
        _read_state(tampered, SECRET)


def test_state_rejects_another_servers_signature():
    state = _make_state(42, "my-shop.myshopify.com", SECRET)
    with pytest.raises(HTTPException):
        _read_state(state, "a_different_secret")


def test_state_expires():
    body = json.dumps(
        {"m": 42, "s": "my-shop.myshopify.com", "n": "nonce", "t": int(time.time()) - 3600},
        separators=(",", ":"),
        sort_keys=True,
    )
    stale = f"{body}.{_sign_state(body, SECRET)}"
    with pytest.raises(HTTPException) as e:
        _read_state(stale, SECRET)
    assert "expired" in e.value.detail.lower()


def test_state_rejects_garbage():
    for bad in ["", "no-dot", "{}.deadbeef"]:
        with pytest.raises(HTTPException):
            _read_state(bad, SECRET)
