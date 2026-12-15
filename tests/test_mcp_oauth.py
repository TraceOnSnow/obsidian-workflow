import asyncio
import base64
import hashlib
import html
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Mount

from markdown_library.mcp_oauth import (
    OAUTH_SCOPES, PersonalOAuthProvider, hash_owner_password, verify_owner_password,
)
from mcp.server.auth.provider import TokenError


ISSUER = "https://traceonsnow.com/library-auth"
RESOURCE = "https://traceonsnow.com/library-mcp"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
PASSWORD = "temporary test owner password"
VERIFIER = "A" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = hash_owner_password(PASSWORD)

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "oauth.sqlite"
        self.provider = self.new_provider()
        self.app = Starlette(routes=[Mount("/library-auth", routes=self.provider.auth_routes() + self.provider.login_routes())])
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://traceonsnow.com", follow_redirects=False)
        self.addAsyncCleanup(self.http.aclose)

    def new_provider(self, **kwargs):
        return PersonalOAuthProvider(self.db_path, ISSUER, RESOURCE, self.password_hash, **kwargs)

    async def use_provider(self, provider):
        self.provider = provider
        self.app = Starlette(routes=[Mount("/library-auth", routes=provider.auth_routes() + provider.login_routes())])
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://traceonsnow.com", follow_redirects=False)
        self.addAsyncCleanup(self.http.aclose)

    async def register(self, **kwargs):
        metadata = {"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none", "client_name": "Test client"}
        metadata.update(kwargs)
        return await self.http.post("/library-auth/register", json=metadata)

    async def start(self, client, **kwargs):
        params = dict(client_id=client["client_id"], response_type="code", redirect_uri=CALLBACK,
                      code_challenge=CHALLENGE, code_challenge_method="S256", resource=RESOURCE,
                      scope=" ".join(OAUTH_SCOPES), state="client-state")
        params.update(kwargs)
        return await self.http.get("/library-auth/authorize", params=params)

    async def login_form(self, client, **kwargs):
        redirect = await self.start(client, **kwargs)
        self.assertEqual(redirect.status_code, 302, redirect.text)
        response = await self.http.get(redirect.headers["location"])
        self.assertEqual(response.status_code, 200)
        fields = {name: html.unescape(value) for name, value in re.findall(r'name="(request|csrf)" value="([^"]+)"', response.text)}
        fields.update(password=PASSWORD, decision="allow")
        return fields, response

    async def grant(self, client, **kwargs):
        form, _ = await self.login_form(client, **kwargs)
        response = await self.http.post("/library-auth/login", data=form)
        self.assertEqual(response.status_code, 303, response.text)
        query = parse_qs(urlsplit(response.headers["location"]).query)
        self.assertEqual(query["state"], ["client-state"])
        return query["code"][0]

    async def exchange(self, client, code, **kwargs):
        fields = dict(grant_type="authorization_code", client_id=client["client_id"], code=code,
                      redirect_uri=CALLBACK, code_verifier=VERIFIER, resource=RESOURCE)
        if client.get("client_secret"):
            fields["client_secret"] = client["client_secret"]
        fields.update(kwargs)
        return await self.http.post("/library-auth/token", data=fields)

    async def test_persistent_code_token_rotation_revocation_and_hashed_storage(self):
        client = (await self.register()).json()
        code = await self.grant(client)
        restarted = self.new_provider()
        self.assertEqual((await restarted.get_client(client["client_id"])).client_name, "Test client")
        self.assertIsNotNone(await restarted.load_authorization_code(await restarted.get_client(client["client_id"]), code))
        response = await self.exchange(client, code)
        self.assertEqual(response.status_code, 200, response.text)
        tokens = response.json()
        access = await restarted.verify_token(tokens["access_token"])
        self.assertEqual(access.resource, RESOURCE)
        self.assertEqual(access.subject, "owner")
        self.assertEqual((await self.exchange(client, code)).json()["error"], "invalid_grant")
        rotated = await self.http.post("/library-auth/token", data={
            "grant_type": "refresh_token", "client_id": client["client_id"],
            "refresh_token": tokens["refresh_token"], "resource": RESOURCE})
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertIsNone(await restarted.verify_token(tokens["access_token"]))
        self.assertIsNone(await restarted.load_refresh_token(await restarted.get_client(client["client_id"]), tokens["refresh_token"]))
        current = rotated.json()
        raw = self.db_path.read_bytes()
        for secret in (code, tokens["access_token"], tokens["refresh_token"], current["access_token"], current["refresh_token"]):
            self.assertNotIn(secret.encode(), raw)
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)
        revoked = await self.http.post("/library-auth/revoke", data={
            "client_id": client["client_id"], "client_secret": "", "token": current["access_token"]})
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertIsNone(await restarted.verify_token(current["access_token"]))
        self.assertIsNone(await restarted.load_refresh_token(await restarted.get_client(client["client_id"]), current["refresh_token"]))

    async def test_redirect_allowlist_and_client_metadata_rejections(self):
        for callback in ["https://evil.example/callback", CALLBACK + "?next=https://evil.example",
                         CALLBACK + "#fragment", "https://chatgpt.com.evil.example/connector/oauth/id",
                         "https://chatgpt.com/connector/oauth/id/extra", "http://chatgpt.com/connector/oauth/id",
                         "https://user@chatgpt.com/connector/oauth/id"]:
            response = await self.register(redirect_uris=[callback])
            self.assertEqual(response.status_code, 400, callback)
            self.assertEqual(response.json()["error"], "invalid_redirect_uri")
        response = await self.register(redirect_uris=["https://chatgpt.com/connector/oauth/abc-DEF_123"])
        self.assertEqual(response.status_code, 201)
        self.assertEqual((await self.register(token_endpoint_auth_method="private_key_jwt")).status_code, 400)
        self.assertEqual((await self.register(scope="admin")).status_code, 400)

    async def test_no_open_redirect_and_bad_audience_pkce_or_redirect_cannot_redeem(self):
        client = (await self.register()).json()
        response = await self.start(client, redirect_uri="https://evil.example/")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("location", response.headers)
        response = await self.start(client, resource="https://evil.example/mcp")
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["error"], ["invalid_request"])
        code = await self.grant(client)
        for changes in [dict(code_verifier="wrong"), dict(resource="https://evil.example/mcp"), dict(redirect_uri=CALLBACK + "?changed=1")]:
            response = await self.exchange(client, code, **changes)
            self.assertEqual(response.status_code, 400, response.text)
        response = await self.exchange(client, code)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_native_loopback_dcr_reaches_owner_consent_and_exchanges_with_pkce(self):
        metadata = (await self.http.get('/library-auth/.well-known/oauth-authorization-server')).json()
        self.assertIn('none', metadata['token_endpoint_auth_methods_supported'])
        for callback in ['http://127.0.0.1:43123/callback',
                         'http://127.0.0.1:43124/callback/abcdefghijkl',
                         'http://[::1]:43125/callback/desktop_ABC-123']:
            with self.subTest(callback=callback):
                registration = await self.register(redirect_uris=[callback])
                self.assertEqual(registration.status_code, 201, registration.text)
                client = registration.json()
                code = await self.grant(client, redirect_uri=callback)
                bad = await self.exchange(client, code, redirect_uri=callback.replace('4312', '5312'))
                self.assertEqual(bad.status_code, 400)
                response = await self.exchange(client, code, redirect_uri=callback)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIsNotNone(await self.provider.verify_token(response.json()['access_token']))

    async def test_native_callback_policy_refuses_nonlocal_or_changed_routes(self):
        for callback in ['http://localhost:43123/callback', 'http://127.0.0.2:43123/callback',
                         'http://127.0.0.1.evil.example:43123/callback',
                         'http://127.0.0.1:0/callback', 'http://127.0.0.1/callback',
                         'http://127.0.0.1:43123/callback?next=secret',
                         'http://127.0.0.1:43123/callback#secret',
                         'http://user@127.0.0.1:43123/callback',
                         'http://127.0.0.1:43123/callback/id/extra',
                         'http://127.0.0.1:43123/callback/%61',
                         'https://127.0.0.1:43123/callback',
                         'http://127.0.0.1:43123/oauth/callback']:
            with self.subTest(callback=callback):
                response = await self.register(redirect_uris=[callback])
                self.assertEqual(response.status_code, 400)
        callback = 'http://127.0.0.1:43123/callback/desktop_id'
        client = (await self.register(redirect_uris=[callback])).json()
        for changed in ['http://127.0.0.1:53123/callback/desktop_id',
                        'http://127.0.0.1:43123/callback/other_id']:
            response = await self.start(client, redirect_uri=changed)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('location', response.headers)

    async def test_browser_csp_is_bound_to_pending_callback_for_allow_and_deny(self):
        callbacks = ['http://127.0.0.1:43123/callback/one',
                     'http://127.0.0.1:43124/callback/two']
        for index, callback in enumerate(callbacks):
            client = (await self.register(redirect_uris=[callback])).json()
            form, page = await self.login_form(client, redirect_uri=callback)
            csp = page.headers['content-security-policy']
            self.assertIn("form-action 'self' " + callback + ';', csp)
            self.assertNotIn(callbacks[1 - index], csp)
            self.assertIn("default-src 'none'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            result = await self.http.post('/library-auth/login', data={**form,
                'decision': 'allow' if index == 0 else 'deny',
                'redirect_uri': 'https://attacker.example/callback'},
                headers={'Origin': 'https://traceonsnow.com'})
            self.assertEqual(result.status_code, 303, result.text)
            self.assertTrue(result.headers['location'].startswith(callback + '?'))
            self.assertEqual(result.headers['content-security-policy'], csp)

    async def test_public_client_revocation_does_not_need_fake_client_secret(self):
        client = (await self.register()).json()
        code = await self.grant(client)
        tokens = (await self.exchange(client, code)).json()
        response = await self.http.post('/library-auth/revoke', data={
            'client_id': client['client_id'], 'token': tokens['refresh_token'],
            'token_type_hint': 'refresh_token'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(await self.provider.verify_token(tokens['access_token']))

    async def test_multipart_resource_bypass_and_duplicate_token_parameters_rejected(self):
        client = (await self.register()).json()
        code = await self.grant(client)
        response = await self.http.post("/library-auth/token", files={
            "grant_type": (None, "authorization_code"), "client_id": (None, client["client_id"]),
            "code": (None, code), "redirect_uri": (None, CALLBACK), "code_verifier": (None, VERIFIER),
            "resource": (None, "https://evil.example/mcp")})
        self.assertEqual(response.status_code, 400)
        response = await self.http.post("/library-auth/token", content="resource=" + RESOURCE + "&resource=" + RESOURCE,
                                        headers={"content-type": "application/x-www-form-urlencoded"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.exchange(client, code)).status_code, 200)

    async def test_csrf_cookie_origin_consent_password_and_replay(self):
        client = (await self.register(client_name='<img src=x onerror="alert(1)">')).json()
        form, response = await self.login_form(client)
        self.assertNotIn("<img", response.text)
        self.assertIn("&lt;img", response.text)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("Secure", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        for change in [dict(csrf="wrong"), dict(password="wrong"), dict(decision="unexpected")]:
            result = await self.http.post("/library-auth/login", data={**form, **change})
            self.assertIn(result.status_code, {400, 403})
        response = await self.http.post("/library-auth/login", data=form, headers={"origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://traceonsnow.com") as stranger:
            self.assertEqual((await stranger.post("/library-auth/login", data=form)).status_code, 403)
        response = await self.http.post("/library-auth/login", data={**form, "decision": "deny", "password": ""})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["error"], ["access_denied"])
        self.assertEqual((await self.http.post("/library-auth/login", data=form)).status_code, 403)

    async def test_failed_password_rate_limited_and_expired_browser_grant_rejected(self):
        client = (await self.register()).json()
        for _ in range(2):
            wrong, _ = await self.login_form(client)
            for _ in range(5):
                response = await self.http.post("/library-auth/login", data={**wrong, "password": "wrong"})
                self.assertEqual(response.status_code, 403)
        form, _ = await self.login_form(client)
        response = await self.http.post("/library-auth/login", data=form)
        self.assertEqual(response.status_code, 429)
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE objects SET expires=0 WHERE kind='pending'")
        self.assertEqual((await self.http.post("/library-auth/login", data=form)).status_code, 403)

    async def test_trusted_client_ip_header_separates_login_limits(self):
        await self.use_provider(self.new_provider(client_ip_header="X-Library-Client-IP"))
        client = (await self.register()).json()
        attacker = {"x-library-client-ip": "203.0.113.7"}
        for _ in range(2):
            wrong, _ = await self.login_form(client)
            for _ in range(5):
                response = await self.http.post("/library-auth/login", data={**wrong, "password": "wrong"}, headers=attacker)
                self.assertEqual(response.status_code, 403)
        form, _ = await self.login_form(client)
        self.assertEqual((await self.http.post("/library-auth/login", data=form, headers=attacker)).status_code, 429)
        response = await self.http.post("/library-auth/login", data=form, headers={"x-library-client-ip": " 198.51.100.9 "})
        self.assertEqual(response.status_code, 303, response.text)

    def test_client_ip_key_uses_only_a_configured_well_formed_header(self):
        def request(*values, client=None):
            return Request({"type": "http", "method": "POST", "path": "/login", "client": client,
                            "headers": [(b"x-library-client-ip", value.encode()) for value in values]})
        plain = self.new_provider()
        self.assertEqual(plain._client_ip(request("203.0.113.7")), "unknown")
        self.assertEqual(plain._client_ip(request("203.0.113.7", client=("192.0.2.1", 5))), "192.0.2.1")
        trusted = self.new_provider(client_ip_header="x-library-client-ip")
        self.assertEqual(trusted._client_ip(request(" 203.0.113.7 ")), "203.0.113.7")
        for values in [(), ("not-an-ip",), ("203.0.113.7, 198.51.100.9",), ("203.0.113.7", "198.51.100.9"), ("",)]:
            with self.subTest(values=values):
                self.assertEqual(trusted._client_ip(request(*values, client=("192.0.2.1", 5))), "unknown")
        # One IPv6 subscriber usually controls a whole /64; keep it in one bucket.
        self.assertEqual(trusted._client_ip(request("2001:db8:1:2::1")), trusted._client_ip(request("2001:db8:1:2::ffff")))
        self.assertNotEqual(trusted._client_ip(request("2001:db8:1:2::1")), trusted._client_ip(request("2001:db8:1:3::1")))
        for bad in ["X Library", "x-ip\r\n", "", "x" * 100]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.new_provider(client_ip_header=bad)

    async def test_successful_logins_do_not_consume_login_budget(self):
        client = (await self.register()).json()
        for _ in range(12):
            await self.grant(client)
        with sqlite3.connect(self.db_path) as db:
            counts = dict(db.execute("SELECT key,count FROM limits WHERE key LIKE 'login-%'").fetchall())
        self.assertTrue(all(count == 0 for count in counts.values()), counts)

    async def test_pending_request_is_invalidated_after_repeated_wrong_passwords(self):
        client = (await self.register()).json()
        form, _ = await self.login_form(client)
        for _ in range(4):
            response = await self.http.post("/library-auth/login", data={**form, "password": "wrong"})
            self.assertEqual(response.status_code, 403)
        # Reloading the page refreshes browser secrets but keeps the failure count.
        page = await self.http.get("/library-auth/login", params={"request": form["request"]})
        self.assertEqual(page.status_code, 200)
        form.update({name: html.unescape(value) for name, value in re.findall(r'name="(request|csrf)" value="([^"]+)"', page.text)})
        self.assertEqual((await self.http.post("/library-auth/login", data={**form, "password": "wrong"})).status_code, 403)
        self.assertEqual((await self.http.post("/library-auth/login", data=form)).status_code, 403)
        self.assertIn("expired", (await self.http.get("/library-auth/login", params={"request": form["request"]})).text)
        retry, _ = await self.login_form(client)
        for _ in range(4):
            await self.http.post("/library-auth/login", data={**retry, "password": "wrong"})
        self.assertEqual((await self.http.post("/library-auth/login", data=retry)).status_code, 303)

    async def test_trusted_client_ip_header_bounds_authorize_per_visitor(self):
        await self.use_provider(self.new_provider(client_ip_header="X-Library-Client-IP"))
        client = (await self.register()).json()
        busy = {"x-library-client-ip": "203.0.113.7"}
        for _ in range(60):
            self.assertEqual((await self.http.get("/library-auth/authorize", params=self.authorize_params(client),
                                                  headers=busy)).status_code, 302)
        self.assertEqual((await self.http.get("/library-auth/authorize", params=self.authorize_params(client),
                                              headers=busy)).status_code, 429)
        other = {"x-library-client-ip": "198.51.100.9"}
        self.assertEqual((await self.http.get("/library-auth/authorize", params=self.authorize_params(client),
                                              headers=other)).status_code, 302)

    async def test_trusted_client_ip_header_bounds_registration_per_visitor(self):
        await self.use_provider(self.new_provider(client_ip_header="X-Library-Client-IP"))
        busy = {"x-library-client-ip": "203.0.113.7"}
        # Rejected registrations return the per-visitor unit as well as the global one.
        for _ in range(12):
            response = await self.http.post("/library-auth/register", headers=busy, json={
                "redirect_uris": ["https://evil.example/callback"], "token_endpoint_auth_method": "none"})
            self.assertEqual(response.status_code, 400)
        for _ in range(10):
            self.assertEqual((await self.register_from(busy)).status_code, 201)
        self.assertEqual((await self.register_from(busy)).status_code, 429)
        self.assertEqual((await self.register_from({"x-library-client-ip": "198.51.100.9"})).status_code, 201)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT count FROM limits WHERE key='registration-global'").fetchone()[0], 11)

    async def test_per_visitor_budgets_are_off_without_trusted_header(self):
        client = (await self.register()).json()
        for _ in range(70):
            self.assertEqual((await self.start(client)).status_code, 302)
        for _ in range(11):
            self.assertEqual((await self.register()).status_code, 201)
        with sqlite3.connect(self.db_path) as db:
            keys = [row[0] for row in db.execute("SELECT key FROM limits")]
        self.assertFalse([key for key in keys if key.startswith(("authorize-ip:", "registration-ip:"))], keys)

    async def test_per_visitor_refusals_say_when_to_retry(self):
        await self.use_provider(self.new_provider(client_ip_header="X-Library-Client-IP"))
        client = (await self.register()).json()
        busy = {"x-library-client-ip": "203.0.113.7"}
        for _ in range(60):
            await self.http.get("/library-auth/authorize", params=self.authorize_params(client), headers=busy)
        refused = await self.http.get("/library-auth/authorize", params=self.authorize_params(client), headers=busy)
        self.assertEqual(refused.status_code, 429)
        self.assertTrue(3500 <= int(refused.headers["retry-after"]) <= 3600, refused.headers)
        for _ in range(10):
            await self.register_from(busy)
        refused = await self.register_from(busy)
        self.assertEqual(refused.status_code, 429)
        self.assertTrue(86000 <= int(refused.headers["retry-after"]) <= 86400, refused.headers)

    async def test_unknown_source_meets_only_the_global_budgets(self):
        # Configured header but a proxy that does not send it yet: everyone would
        # share one tiny per-visitor bucket, which is worse than no header at all.
        await self.use_provider(self.new_provider(client_ip_header="X-Library-Client-IP"))
        client = (await self.register()).json()
        for _ in range(70):
            self.assertEqual((await self.start(client)).status_code, 302)
        for _ in range(11):
            self.assertEqual((await self.register()).status_code, 201)
        with sqlite3.connect(self.db_path) as db:
            keys = [row[0] for row in db.execute("SELECT key FROM limits")]
        self.assertFalse([key for key in keys if key.startswith(("authorize-ip:", "registration-ip:"))], keys)

    async def test_expired_limit_rows_are_pruned(self):
        await self.use_provider(self.new_provider(client_ip_header="X-Library-Client-IP"))
        client = (await self.register()).json()
        for n in range(5):
            await self.http.get("/library-auth/authorize", params=self.authorize_params(client),
                                headers={"x-library-client-ip": f"203.0.113.{n}"})
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM limits WHERE key LIKE 'authorize-ip:%'").fetchone()[0], 5)
            db.execute("UPDATE limits SET start=start-86401")
        await self.http.get("/library-auth/authorize", params=self.authorize_params(client),
                            headers={"x-library-client-ip": "198.51.100.9"})
        with sqlite3.connect(self.db_path) as db:
            keys = [row[0] for row in db.execute("SELECT key FROM limits")]
        self.assertEqual(len([key for key in keys if key.startswith("authorize-ip:")]), 1, keys)

    def authorize_params(self, client):
        return dict(client_id=client["client_id"], response_type="code", redirect_uri=CALLBACK,
                    code_challenge=CHALLENGE, code_challenge_method="S256", resource=RESOURCE,
                    scope=" ".join(OAUTH_SCOPES), state="client-state")

    async def register_from(self, headers):
        return await self.http.post("/library-auth/register", headers=headers, json={
            "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none", "client_name": "Test client"})

    async def test_invalid_registrations_do_not_consume_registration_budget(self):
        for _ in range(100):
            response = await self.register(redirect_uris=["https://evil.example/callback"])
            self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.register(scope="admin")).status_code, 400)
        self.assertEqual((await self.register()).status_code, 201)
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE limits SET count=100 WHERE key='registration-global'")
        self.assertEqual((await self.register()).status_code, 429)

    async def test_idle_never_authorized_clients_expire_but_authorized_and_legacy_remain(self):
        idle = (await self.register()).json()
        authorized = (await self.register()).json()
        await self.grant(authorized)
        legacy = (await self.register()).json()
        in_progress = (await self.register()).json()
        with sqlite3.connect(self.db_path) as db:
            # Clients registered before idle tracking carry no marker: keep them.
            for row in db.execute("SELECT digest,payload FROM objects WHERE kind='unauthorized-client'").fetchall():
                if legacy["client_id"] in row[1]:
                    db.execute("DELETE FROM objects WHERE kind='unauthorized-client' AND digest=?", (row[0],))
            db.execute("UPDATE objects SET expires=0 WHERE kind='unauthorized-client'")
        self.assertEqual((await self.start(in_progress)).status_code, 302)
        self.assertEqual((await self.start(authorized)).status_code, 302)
        self.assertEqual((await self.register()).status_code, 201)
        self.assertIsNone(await self.provider.get_client(idle["client_id"]))
        for kept in (authorized, legacy, in_progress):
            self.assertIsNotNone(await self.provider.get_client(kept["client_id"]))

    async def test_consent_page_shows_client_id_and_exact_callback(self):
        client = (await self.register(redirect_uris=["http://127.0.0.1:43123/callback/desk_1"])).json()
        _, page = await self.login_form(client, redirect_uri="http://127.0.0.1:43123/callback/desk_1")
        visible = page.text.split("<details", 1)[0]
        self.assertIn(html.escape(client["client_id"]), visible)
        self.assertIn("http://127.0.0.1:43123/callback/desk_1", visible)

    async def test_client_secret_authentication_and_refresh_scope_audience(self):
        client = (await self.register(token_endpoint_auth_method="client_secret_post")).json()
        code = await self.grant(client)
        response = await self.exchange(client, code, client_secret="wrong")
        self.assertEqual(response.status_code, 401)
        tokens = (await self.exchange(client, code)).json()
        refresh = dict(grant_type="refresh_token", client_id=client["client_id"], client_secret=client["client_secret"],
                       refresh_token=tokens["refresh_token"], resource=RESOURCE)
        self.assertEqual((await self.http.post("/library-auth/token", data={**refresh, "resource": "https://evil.example"})).status_code, 400)
        self.assertEqual((await self.http.post("/library-auth/token", data={**refresh, "scope": "admin"})).status_code, 400)
        narrowed = await self.http.post("/library-auth/token", data={**refresh, "scope": "library:read"})
        self.assertEqual(narrowed.status_code, 200, narrowed.text)
        self.assertEqual(narrowed.json()["scope"], "library:read")
        self.assertEqual((await self.http.post("/library-auth/token", data=refresh)).status_code, 400)

    async def test_code_and_refresh_exchange_cannot_replay_loaded_grants(self):
        client = (await self.register()).json()
        code = await self.grant(client)
        info = await self.provider.get_client(client["client_id"])
        grant1 = await self.provider.load_authorization_code(info, code)
        grant2 = await self.provider.load_authorization_code(info, code)
        results = await asyncio.gather(self.provider.exchange_authorization_code(info, grant1),
                                       self.provider.exchange_authorization_code(info, grant2), return_exceptions=True)
        self.assertEqual(sum(isinstance(value, TokenError) for value in results), 1)
        tokens = next(value for value in results if not isinstance(value, Exception))
        refresh1 = await self.provider.load_refresh_token(info, tokens.refresh_token)
        refresh2 = await self.provider.load_refresh_token(info, tokens.refresh_token)
        results = await asyncio.gather(self.provider.exchange_refresh_token(info, refresh1, OAUTH_SCOPES),
                                       self.provider.exchange_refresh_token(info, refresh2, OAUTH_SCOPES), return_exceptions=True)
        self.assertEqual(sum(isinstance(value, TokenError) for value in results), 1)

    async def test_operator_revocation_and_client_deletion(self):
        client = (await self.register()).json()
        tokens = (await self.exchange(client, await self.grant(client))).json()
        self.provider.revoke_all_tokens()
        self.assertIsNone(await self.provider.verify_token(tokens["access_token"]))
        tokens = (await self.exchange(client, await self.grant(client))).json()
        self.provider.delete_client(client["client_id"])
        self.assertIsNone(await self.provider.get_client(client["client_id"]))
        self.assertIsNone(await self.provider.verify_token(tokens["access_token"]))

    async def test_expired_codes_tokens_and_cross_client_grants_rejected(self):
        client = (await self.register()).json()
        other = (await self.register()).json()
        code = await self.grant(client)
        self.assertEqual((await self.exchange(other, code)).status_code, 400)
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE objects SET expires=0 WHERE kind='code'")
        self.assertEqual((await self.exchange(client, code)).status_code, 400)
        tokens = (await self.exchange(client, await self.grant(client))).json()
        other_info = await self.provider.get_client(other["client_id"])
        self.assertIsNone(await self.provider.load_refresh_token(other_info, tokens["refresh_token"]))
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE objects SET expires=0 WHERE kind IN ('access','refresh')")
        self.assertIsNone(await self.provider.verify_token(tokens["access_token"]))
        info = await self.provider.get_client(client["client_id"])
        self.assertIsNone(await self.provider.load_refresh_token(info, tokens["refresh_token"]))

    async def test_password_hash_and_extra_callbacks(self):
        self.assertTrue(verify_owner_password(PASSWORD, self.password_hash))
        self.assertFalse(verify_owner_password("wrong", self.password_hash))
        self.assertFalse(verify_owner_password(PASSWORD, "bad hash"))
        with self.assertRaises(ValueError):
            self.new_provider(allowed_redirect_uris=["http://evil.example/callback"])
        provider = self.new_provider(allowed_redirect_uris=["http://localhost:8765/callback"])
        self.assertTrue(provider._allowed_redirect("http://localhost:8765/callback"))
        self.assertFalse(provider._allowed_redirect("http://localhost:8765/callback?next=evil"))


if __name__ == "__main__":
    unittest.main()
