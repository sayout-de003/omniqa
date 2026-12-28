import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from omniqa.modules.sso import oidc
from omniqa.modules.sso.errors import SsoError

ISSUER, CLIENT, NONCE = "https://idp.example", "client-1", "nonce-1"
KEY = rsa.generate_private_key(65537, 2048)


def jwk(key, kid="k1") -> dict:
    algorithm = jwt.algorithms.ECAlgorithm if isinstance(key, ec.EllipticCurvePrivateKey) else jwt.algorithms.RSAAlgorithm
    return json.loads(algorithm.to_jwk(key.public_key())) | {"kid": kid, "use": "sig"}


def token(key=KEY, alg="RS256", kid="k1", **change) -> str:
    t = int(time.time())
    claims = {"iss": ISSUER, "aud": CLIENT, "sub": "s1", "nonce": NONCE, "iat": t, "exp": t + 300} | change
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm=alg, headers={"kid": kid})


def verify(value: str, keys=None):
    return oidc.verify_id_token(value, {"keys": keys or [jwk(KEY)]}, issuer=ISSUER, client_id=CLIENT, nonce=NONCE)


def test_a_correct_token_is_accepted():
    assert verify(token())["sub"] == "s1"
    curve = ec.generate_private_key(ec.SECP256R1())
    assert verify(token(curve, "ES256"), [jwk(curve)])["sub"] == "s1"


@pytest.mark.parametrize("change", [
    {"iss": "https://other.example"}, {"iss": ISSUER + "/"}, {"aud": "other"}, {"aud": [CLIENT, "other"]}, {"azp": "other"},
    {"nonce": "other"}, {"nonce": None}, {"exp": 1}, {"exp": None}, {"iat": None}, {"sub": None}, {"sub": ""}, {"nonce": 1},
], ids=str)
def test_tokens_with_wrong_claims_are_refused(change):
    with pytest.raises(SsoError):
        verify(token(**change))


def test_forged_tokens_are_refused():
    other = rsa.generate_private_key(65537, 2048)
    unsigned = jwt.encode({"iss": ISSUER, "aud": CLIENT, "sub": "s1", "nonce": NONCE, "iat": 1, "exp": 2**32}, None, algorithm="none")
    # The classic confusion: HMAC with the public key, which everybody knows, as the secret.
    shared = token(jwk(KEY)["n"].encode(), "HS256")
    for bad in (token(other), unsigned, shared, token(kid="unknown"), "x.y.z", "", token()[:-6] + "AAAAAA"):
        with pytest.raises(SsoError):
            verify(bad)


def test_discovery_must_name_the_same_issuer_and_only_https(monkeypatch):
    good = {"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/a", "token_endpoint": f"{ISSUER}/t", "jwks_uri": f"{ISSUER}/k"}
    answer = dict(good)
    monkeypatch.setattr(oidc, "_json", lambda *a, **k: answer)
    assert oidc.discover(ISSUER).basic_auth
    for change in ({"issuer": "https://evil.example"}, {"token_endpoint": "http://idp.example/t"}, {"jwks_uri": None},
                   {"userinfo_endpoint": "file:///etc/passwd"}):
        answer = good | change
        with pytest.raises(SsoError):
            oidc.discover(ISSUER)


def test_authorization_url_uses_pkce():
    p = oidc.Provider(ISSUER, f"{ISSUER}/a?x=1", "", "", None, True)
    c = oidc.Client(CLIENT, "secret", "https://qa.example/cb")
    url = oidc.authorization_url(p, c, state="s", nonce="n", verifier="dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
                                 login_hint=None, reauthenticate=True)
    # The example of RFC 7636, appendix B.
    assert "code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM&code_challenge_method=S256" in url
    assert url.startswith(f"{ISSUER}/a?x=1&") and "prompt=login" in url and "secret" not in url
