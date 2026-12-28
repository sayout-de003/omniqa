"""OpenID Connect, authorization code flow with PKCE. All requests to the provider go through safe_http: the customer
chose the address, so it must not lead into our own network."""

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt

from ...core.errors import Invalid
from ..notifications.safe_http import DeliveryBlocked, check_target, request
from .errors import SsoError

ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")
LEEWAY = 60


@dataclass(frozen=True)
class Provider:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None
    basic_auth: bool


@dataclass(frozen=True)
class Client:
    client_id: str
    secret: str
    redirect_uri: str
    trust_email: bool = False


def _json(method: str, url: str, what: str, **kw) -> dict[str, Any]:
    try:
        r = request(method, url, timeout=10, max_bytes=1024 * 1024, **kw)
        body = r.json() if r.status_code == 200 else None
    except (DeliveryBlocked, Invalid) as e:
        raise SsoError("provider_unreachable", f"{what}: {e}") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        raise SsoError("provider_unreachable", f"{what} failed: {type(e).__name__}.") from None
    if not isinstance(body, dict):
        raise SsoError("provider_error", f"{what}: the identity provider answered with status {r.status_code}.")
    return body


def discover(issuer: str) -> Provider:
    doc = _json("GET", issuer.rstrip("/") + "/.well-known/openid-configuration", "Reading the provider's configuration")
    if doc.get("issuer") != issuer:
        raise SsoError("provider_error", f"The provider calls itself {str(doc.get('issuer'))[:200]!r}. Use exactly that as "
                       "the issuer.")
    try:
        urls = [check_target(doc[k]) for k in ("authorization_endpoint", "token_endpoint", "jwks_uri")]
        userinfo = doc.get("userinfo_endpoint")
        if userinfo:
            check_target(userinfo)
    except (KeyError, TypeError, AttributeError, Invalid):
        raise SsoError("provider_error", "The provider's configuration has a missing or unusable address.") from None
    methods = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    return Provider(issuer, *urls, userinfo, basic_auth="client_secret_basic" in methods)


def authorization_url(p: Provider, c: Client, *, state: str, nonce: str, verifier: str, login_hint: str | None,
                      reauthenticate: bool) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {"response_type": "code", "client_id": c.client_id, "redirect_uri": c.redirect_uri, "state": state,
              "scope": "openid email profile", "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"}
    if login_hint:
        params["login_hint"] = login_hint
    if reauthenticate:
        params |= {"prompt": "login", "max_age": "0"}
    return f"{p.authorization_endpoint}{'&' if '?' in p.authorization_endpoint else '?'}{urlencode(params)}"


def claims_from_code(p: Provider, c: Client, *, code: str, nonce: str, verifier: str) -> dict[str, Any]:
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": c.redirect_uri, "code_verifier": verifier}
    headers = {"Accept": "application/json"}
    if p.basic_auth:  # RFC 6749 2.3.1: both parts are form-encoded first
        pair = f"{quote(c.client_id, safe='')}:{quote(c.secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form |= {"client_id": c.client_id, "client_secret": c.secret}
    tokens = _json("POST", p.token_endpoint, "Exchanging the sign-in code", data=form, headers=headers)
    if not isinstance(tokens.get("id_token"), str):
        raise SsoError("provider_error", "The provider sent no ID token.")
    claims = verify_id_token(tokens["id_token"], _json("GET", p.jwks_uri, "Reading the provider's keys"), issuer=p.issuer,
                             client_id=c.client_id, nonce=nonce)
    if not claims.get("email") and p.userinfo_endpoint and isinstance(tokens.get("access_token"), str):
        info = _json("GET", p.userinfo_endpoint, "Reading the profile",
                     headers={"Authorization": f"Bearer {tokens['access_token']}"})
        if info.get("sub") != claims["sub"]:
            raise SsoError("invalid_response", "The profile belongs to another person than the ID token.")
        claims |= {k: info[k] for k in ("email", "email_verified", "name") if k in info}
    return claims


def verify_id_token(token: str, jwks: dict[str, Any], *, issuer: str, client_id: str, nonce: str) -> dict[str, Any]:
    try:
        header = jwt.get_unverified_header(token)
        alg = header.get("alg")
        if alg not in ALGORITHMS:  # never "none", and never HMAC with a public key as the secret
            raise SsoError("invalid_response", f"The ID token uses the algorithm {str(alg)[:20]!r}, which is not accepted.")
        claims = jwt.decode(token, _key(jwks, header.get("kid"), alg), algorithms=[alg], audience=client_id, issuer=issuer,
                            leeway=LEEWAY, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except (jwt.PyJWTError, ValueError, TypeError) as e:
        raise SsoError("invalid_response", f"The ID token is not valid: {type(e).__name__}.") from None
    many = isinstance(claims["aud"], list) and len(claims["aud"]) > 1
    if (many or "azp" in claims) and claims.get("azp") != client_id:
        raise SsoError("invalid_response", "The ID token was issued to another application.")
    if not isinstance(claims.get("nonce"), str) or claims["nonce"] != nonce:
        raise SsoError("invalid_response", "The ID token belongs to another sign-in.")
    if not isinstance(claims["sub"], str) or not claims["sub"]:
        raise SsoError("invalid_response", "The ID token names no person.")
    return claims


def _key(jwks: dict[str, Any], kid: str | None, alg: str):
    family = "OKP" if alg == "EdDSA" else "EC" if alg.startswith("ES") else "RSA"
    keys = [k for k in jwks.get("keys", []) if isinstance(k, dict) and k.get("kty") == family
            and k.get("use", "sig") == "sig" and (kid is None or k.get("kid") == kid)]
    if len(keys) != 1:
        raise SsoError("invalid_response", "The provider does not publish the key that signed the ID token.")
    return jwt.PyJWK.from_json(json.dumps(keys[0]), algorithm=alg).key
