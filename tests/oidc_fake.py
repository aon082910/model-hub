"""A fake OpenID Connect provider for the single sign-on tests: discovery, a token endpoint that answers with an ID token
(claims built from the nonce of the last started sign-in) and a user-info endpoint. Patch httpx.get and httpx.post with
its methods."""
import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx

ISSUER = "https://idp.example"
CLIENT_ID = "modelhub"
REDIRECT = "https://hub.example/api/auth/oidc/callback"
DISCOVERY = {"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/authorize", "token_endpoint": f"{ISSUER}/token", "userinfo_endpoint": f"{ISSUER}/userinfo"}


def jwt(claims: dict, header: dict = None) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc(header or {'alg': 'RS256', 'typ': 'JWT'})}.{enc(claims)}.c2lnbmF0dXJl"


class FakeProvider:
    def __init__(self, info: dict):
        self.info = info                     # the user-info answer
        self.id_claims = {}                  # changes to the ID token's claims (a value of None removes the claim)
        self.send_id_token = True
        self.fail_token = False
        self.nonce = ""                      # set by begin() from the authorization address
        self.token_calls = []
        self.userinfo_calls = 0
        self.discovery = dict(DISCOVERY)

    def get(self, url, **kw):
        if url.endswith("/.well-known/openid-configuration"):
            assert kw.get("follow_redirects") is False
            return httpx.Response(200, json=self.discovery)
        assert url == self.discovery["userinfo_endpoint"] and kw["headers"]["Authorization"] == "Bearer at-123"
        self.userinfo_calls += 1
        return httpx.Response(200, json=self.info)

    def post(self, url, **kw):
        assert url == self.discovery["token_endpoint"] and kw.get("follow_redirects") is False
        self.token_calls.append(kw["data"])
        if self.fail_token:
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": self.info.get("sub"), "nonce": self.nonce, "iat": now, "exp": now + 300}
        for k, v in self.id_claims.items():
            if v is None:
                claims.pop(k, None)
            else:
                claims[k] = v
        body = {"access_token": "at-123", "token_type": "Bearer"}
        if self.send_id_token:
            body["id_token"] = jwt(claims)
        return httpx.Response(200, json=body)


def settings(**more) -> dict:
    return {"oidc_issuer": ISSUER + "/", "oidc_client_id": CLIENT_ID, "oidc_redirect_url": REDIRECT, **more}


def begin(c, provider: FakeProvider = None):
    """Start a sign-in with client c; returns (location, query). The provider learns the nonce, as a real one would."""
    r = c.get("/api/auth/oidc/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    if provider is not None:
        provider.nonce = q["nonce"]
    return r.headers["location"], q
