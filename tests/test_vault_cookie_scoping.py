"""Z6 — Head 6 must not hand one domain's cookies to another.

THE DEFECT, as measured before any code was written:

``SecurityVault.isolate_cookies`` called ``page.context.cookies()`` with no
URL, capturing the ENTIRE browser-context jar -- every domain the context had
ever touched -- and returned it. Its two production callers
(``hydra_aci/auth/sessions.py`` ``login`` and ``login_wizard``) feed that
return value straight into ``_promote_cookies_to_signer``, which joins EVERY
cookie in the jar into one ``Cookie`` header and vaults it as a secret scoped
to the login domain. A signer bound to site A therefore replays site B's
session cookie to site A. That is cross-domain credential leakage on the live
path, out of the one component whose whole job is holding secrets correctly.

``cookie_header_for_url`` does pass the URL to Playwright, which filters; but
its ``except TypeError`` fallback re-reads the whole jar with no filter, and
any context double whose ``cookies()`` accepts-and-ignores a URL (both of this
repo's own ``_FakeContext`` doubles do exactly that) is likewise unfiltered.
Nothing on either path enforced ``Secure``, path, or expiry in Python.

PREDICTION (written before the fix):
  1. ``isolate_cookies`` on a jar holding two registrable domains returns only
     the cookies applicable to the page's own URL; the foreign one disappears.
  2. A composed header never carries a foreign domain's cookie, on either the
     URL-filtered path or the TypeError fallback.
  3. A ``Secure`` cookie is withheld from an ``http://`` header and kept for
     ``https://``; a path-scoped cookie is withheld outside its path.
  4. ANTI-REGRESSION: a legitimate same-domain cookie still composes into the
     header, and ``restore_cookies`` still restores the FULL captured jar --
     dropping cookies a working authenticated flow depends on would be a worse
     outcome than the leak.
REFUTED IF: the in-scope cookie stops reaching the header, or restore returns
a smaller jar than was captured.

No real cookie value appears here; every value is an obvious fake.
"""

from typing import Any, Dict, List, Optional

import pytest

from hydra_aci.heads.head6_vault import SecurityVault


# The victim: a cookie belonging to a DIFFERENT registrable domain that merely
# happened to be in the same browser context.
FOREIGN = {"name": "foreign_sid", "value": "fake-foreign", "domain": "other-site.test", "path": "/"}
# The cookie the authenticated flow actually depends on.
IN_SCOPE = {"name": "app_sid", "value": "fake-app", "domain": "app.example.test", "path": "/"}


class _JarContext:
    """A context whose ``cookies()`` accepts a URL and IGNORES it.

    This is not a strawman: both ``tests/test_auth_sessions.py`` and
    ``tests/probe/test_probe_login_promotion.py`` ship a ``_FakeContext``
    with exactly this signature and exactly this behaviour, and a browser
    driver that silently returns the whole jar is indistinguishable from it.
    """

    def __init__(self, cookies: List[Dict[str, Any]]):
        self._cookies = list(cookies)
        self.added: List[Dict[str, Any]] = []

    async def cookies(self, url: Optional[str] = None) -> List[Dict[str, Any]]:
        return list(self._cookies)

    async def add_cookies(self, cookies: List[Dict[str, Any]]) -> None:
        self.added.extend(cookies)


class _LegacyContext(_JarContext):
    """A context whose ``cookies()`` takes NO url -- drives the TypeError fallback."""

    async def cookies(self) -> List[Dict[str, Any]]:  # type: ignore[override]
        return list(self._cookies)


class _Page:
    def __init__(self, url: str, cookies: List[Dict[str, Any]], legacy: bool = False):
        self.url = url
        self.context = (_LegacyContext if legacy else _JarContext)(cookies)


def _names(cookies: Any) -> set:
    return {c.get("name") for c in cookies or []}


def _header_names(header: str) -> set:
    return {p.split("=", 1)[0].strip() for p in header.split(";") if p.strip()}


class TestIsolateCookiesIsScoped:
    @pytest.mark.asyncio
    async def test_isolate_cookies_does_not_return_a_foreign_domains_cookie(self):
        """THE LEAK. sessions.py promotes this return value into a Cookie
        header scoped to the login domain."""
        page = _Page("https://app.example.test/dashboard", [IN_SCOPE, FOREIGN])
        vault = SecurityVault()

        captured = await vault.isolate_cookies(page, "sess-z6")

        assert "foreign_sid" not in _names(captured)
        # ANTI-REGRESSION: the cookie the flow needs is still there.
        assert "app_sid" in _names(captured)

    @pytest.mark.asyncio
    async def test_restore_cookies_still_restores_the_full_captured_jar(self):
        """Scoping what LEAVES Head 6 must not shrink what it can put back:
        restoring into the same context is not a leak, and an SSO flow's
        identity-provider cookies live on another domain by design."""
        page = _Page("https://app.example.test/dashboard", [IN_SCOPE, FOREIGN])
        vault = SecurityVault()

        await vault.isolate_cookies(page, "sess-z6")
        restored = await vault.restore_cookies(page, "sess-z6")

        assert restored is True
        assert _names(page.context.added) == {"app_sid", "foreign_sid"}

    @pytest.mark.asyncio
    async def test_isolate_cookies_honours_an_explicit_url_over_the_page_url(self):
        page = _Page("https://app.example.test/dashboard", [IN_SCOPE, FOREIGN])
        vault = SecurityVault()

        captured = await vault.isolate_cookies(
            page, "sess-z6", url="https://other-site.test/"
        )

        assert _names(captured) == {"foreign_sid"}


class TestCookieHeaderIsScoped:
    @pytest.mark.asyncio
    async def test_header_omits_a_foreign_domains_cookie(self):
        page = _Page("https://app.example.test/", [IN_SCOPE, FOREIGN])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://app.example.test/api/me")

        assert _header_names(header) == {"app_sid"}

    @pytest.mark.asyncio
    async def test_header_omits_a_foreign_cookie_on_the_typeerror_fallback(self):
        """The fallback path re-read the ENTIRE jar with no filter at all."""
        page = _Page("https://app.example.test/", [IN_SCOPE, FOREIGN], legacy=True)
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://app.example.test/api/me")

        assert _header_names(header) == {"app_sid"}

    @pytest.mark.asyncio
    async def test_secure_cookie_is_withheld_from_an_http_header(self):
        secure_cookie = {
            "name": "secure_sid",
            "value": "fake-secure",
            "domain": "app.example.test",
            "path": "/",
            "secure": True,
        }
        page = _Page("http://app.example.test/", [IN_SCOPE, secure_cookie])
        vault = SecurityVault()

        insecure = await vault.cookie_header_for_url(page, "http://app.example.test/api")
        encrypted = await vault.cookie_header_for_url(page, "https://app.example.test/api")

        assert _header_names(insecure) == {"app_sid"}
        assert _header_names(encrypted) == {"app_sid", "secure_sid"}

    @pytest.mark.asyncio
    async def test_path_scoped_cookie_is_withheld_outside_its_path(self):
        admin_cookie = {
            "name": "admin_sid",
            "value": "fake-admin",
            "domain": "app.example.test",
            "path": "/admin",
        }
        page = _Page("https://app.example.test/", [IN_SCOPE, admin_cookie])
        vault = SecurityVault()

        public = await vault.cookie_header_for_url(page, "https://app.example.test/api")
        admin = await vault.cookie_header_for_url(page, "https://app.example.test/admin/x")

        assert _header_names(public) == {"app_sid"}
        assert _header_names(admin) == {"app_sid", "admin_sid"}

    @pytest.mark.asyncio
    async def test_host_only_cookie_does_not_reach_a_sibling_subdomain(self):
        """A host-only cookie (no leading dot) is for that host and no other."""
        page = _Page("https://app.example.test/", [IN_SCOPE])
        vault = SecurityVault()

        sibling = await vault.cookie_header_for_url(page, "https://evil.app.example.test/")

        assert sibling == ""

    @pytest.mark.asyncio
    async def test_domain_cookie_does_reach_a_subdomain(self):
        """ANTI-REGRESSION: the leading-dot form is the normal shape of a
        real session cookie and must keep working across subdomains."""
        domain_cookie = {
            "name": "sso_sid",
            "value": "fake-sso",
            "domain": ".example.test",
            "path": "/",
        }
        page = _Page("https://app.example.test/", [domain_cookie])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://app.example.test/api")

        assert _header_names(header) == {"sso_sid"}

    @pytest.mark.asyncio
    async def test_suffix_lookalike_domain_is_not_matched(self):
        """``notexample.test`` must never satisfy ``example.test``."""
        page = _Page("https://example.test/", [{"name": "sid", "value": "fake", "domain": "example.test", "path": "/"}])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://notexample.test/")

        assert header == ""

    @pytest.mark.asyncio
    async def test_expired_cookie_is_not_replayed(self):
        expired = {
            "name": "stale_sid",
            "value": "fake-stale",
            "domain": "app.example.test",
            "path": "/",
            "expires": 1_000_000,  # 1970-01-12
        }
        page = _Page("https://app.example.test/", [IN_SCOPE, expired])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://app.example.test/api")

        assert _header_names(header) == {"app_sid"}


class TestScopingDoesNotBreakWorkingFlows:
    """The regression bound. Every case here PASSED before the fix and must
    keep passing: a filter that starts dropping cookies a live authenticated
    flow depends on is worse than the leak it closes."""

    @pytest.mark.asyncio
    async def test_localhost_refapp_cookie_still_composes(self):
        """The repo's own refapp is loopback. Losing its cookie would break
        every hermetic auth flow -- and this suite has been burned by a
        loopback misconfiguration before."""
        page = _Page("http://localhost:8099/", [
            {"name": "refapp_session", "value": "fake-tok", "domain": "localhost", "path": "/"},
        ])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "http://localhost:8099/api/me")

        assert _header_names(header) == {"refapp_session"}

    @pytest.mark.asyncio
    async def test_loopback_ip_cookie_still_composes(self):
        page = _Page("http://127.0.0.1:8099/", [
            {"name": "refapp_session", "value": "fake-tok", "domain": "127.0.0.1", "path": "/"},
        ])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "http://127.0.0.1:8099/api/me")

        assert _header_names(header) == {"refapp_session"}

    @pytest.mark.asyncio
    async def test_ipv6_literal_host_cookie_still_composes(self):
        """``urlparse().hostname`` drops the brackets an IPv6 host keeps in
        ``http.cookiejar``; without normalising, every IPv6 cookie would be
        silently withheld."""
        page = _Page("http://[::1]:8099/", [
            {"name": "v6_session", "value": "fake-tok", "domain": "[::1]", "path": "/"},
        ])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "http://[::1]:8099/api/me")

        assert _header_names(header) == {"v6_session"}

    @pytest.mark.asyncio
    async def test_port_is_not_part_of_cookie_scope(self):
        """Cookies ignore ports; scoping must not invent a port check."""
        page = _Page("https://app.example.test/", [IN_SCOPE])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://app.example.test:8443/api")

        assert _header_names(header) == {"app_sid"}

    @pytest.mark.asyncio
    async def test_cookie_without_a_domain_key_is_still_sent(self):
        """Hand-built cookie dicts in existing doubles omit ``domain``; an
        unscoped cookie defaults to the request host rather than vanishing."""
        page = _Page("https://example.test/", [{"name": "sid", "value": "fake"}])
        vault = SecurityVault()

        header = await vault.cookie_header_for_url(page, "https://example.test/api")

        assert _header_names(header) == {"sid"}

    @pytest.mark.asyncio
    async def test_session_id_still_records_the_captured_jar(self):
        page = _Page("https://app.example.test/", [IN_SCOPE])
        vault = SecurityVault()

        await vault.cookie_header_for_url(
            page, "https://app.example.test/api", session_id="sess-hdr"
        )

        assert "sess-hdr" in vault.session_cookies

    @pytest.mark.asyncio
    async def test_unparseable_url_does_not_silently_drop_the_session(self):
        """Fail-open with a warning, never a silent empty jar: an unusable URL
        is a scoping failure, and silently returning nothing would look like a
        clean logout."""
        page = _Page("", [IN_SCOPE, FOREIGN])
        vault = SecurityVault()

        captured = await vault.isolate_cookies(page, "sess-nourl")

        assert _names(captured) == {"app_sid", "foreign_sid"}
