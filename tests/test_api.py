"""
API-level integration tests for COAT CKAN extensions.

Runs against a live CKAN instance (COAT_URL env var or http://localhost:5000).
Requires:
  - ckan.auth.user_create_organizations = true
  - coat / coatcustom / datasetversions plugins enabled
  - a regular (non-sysadmin) test user created by the test entrypoint,
    with its token at /tokens/api_user_token or $CKAN_TEST_USER_TOKEN
"""

import json
import os
import time
import uuid
import zipfile
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import jinja2
import pytest
import requests
from tenacity import retry, stop_after_delay, wait_fixed

BASE = os.environ.get("COAT_URL", "http://localhost:5000")

# Fixed identity: the user is created once by the test entrypoint (see
# custom/coat-entrypoint-dev.sh) and its token is shared via the /tokens
# volume, so the name must be stable across runs.
TEST_USER_NAME = "test_apiuser"
TEST_USER_EMAIL = "apiuser@uit.no"
TEST_USER_PASSWORD = "TestPassword123!"  # pragma: allowlist secret
TEST_USER_FULLNAME = "Test API User"

# Required COAT schema fields for every dataset
PKG_DEFAULTS = {
    "notes": "Test dataset for automated API tests.",
    "topic_category": "Biota",
    "license_id": "CC-BY_4.0",
    "state": "active",
}

# Required COAT schema fields for every state variable
SV_DEFAULTS = {
    "type": "state-variable",
    "notes": "Test state variable.",
    "state": "active",
    "license_id": "CC-BY_4.0",
    "temporal_start": "2020-01-01",
    "temporal_end": "2024-12-31",
}


def uid():
    return uuid.uuid4().hex[:8]


def extras(pkg):
    return {e["key"]: e["value"] for e in pkg.get("extras", [])}


def make_user(fullname=None):
    """Create a fresh CKAN user (requires create_user_via_api = true)."""
    tag = uid()
    kwargs = dict(
        name=f"test_user_{tag}",
        email=f"user_{tag}@test.coat.no",
        password=TEST_USER_PASSWORD,
    )
    if fullname:
        kwargs["fullname"] = fullname
    return CKANClient(BASE).action("user_create", **kwargs)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class CKANAPIError(Exception):
    def __init__(self, action, error, status_code):
        self.action = action
        self.error = error
        self.status_code = status_code
        super().__init__(f"{action} failed ({status_code}): {error}")


class CKANClient:
    """Minimal CKAN API client."""

    def __init__(self, base_url, api_key=None):
        self.base_url = base_url
        self.api = f"{base_url}/api/3/action"
        self.session = requests.Session()
        if api_key:
            self.session.headers["Authorization"] = api_key

    def action(self, action_name, **kwargs):
        resp = self.session.post(f"{self.api}/{action_name}", json=kwargs)
        body = resp.json()
        if not body.get("success"):
            raise CKANAPIError(action_name, body.get("error", {}), resp.status_code)
        return body["result"]

    def post(self, action_name, **kwargs):
        """Return the raw response without raising on failure."""
        return self.session.post(f"{self.api}/{action_name}", json=kwargs)

    def create_package(self, org_id, *, author, **overrides):
        title = overrides.pop("title", f"Test Package {uid()}")
        return self.action(
            "package_create",
            **{
                **PKG_DEFAULTS,
                "title": title,
                "owner_org": org_id,
                "private": True,
                "author": author,
                **overrides,
            },
        )

    def create_sv(self, org_id, *dataset_names, **overrides):
        """Create a state variable and return the package_show result.

        dataset_names are joined as the 'datasets' field. Extra keyword
        arguments are passed through to package_create.
        """
        sv = self.action(
            "package_create",
            **{
                **SV_DEFAULTS,
                "title": overrides.pop("title", f"Test SV {uid()}"),
                "owner_org": org_id,
                "private": True,
                "datasets": ",".join(dataset_names),
                **overrides,
            },
        )
        # after_show computes resource_citations; package_create does not trigger it
        return self.action("package_show", id=sv["id"])

    def create_dmp(self, org_id, *, author, **overrides):
        """Create a data management plan (DMP)."""
        return self.action(
            "package_create",
            **{
                "type": "dmp",
                "title": f"Test DMP {uid()}",
                "notes": "Test data management plan.",
                "owner_org": org_id,
                "private": True,
                "state": "active",
                "license_id": "CC-BY_4.0",
                "author": author,
                **overrides,
            },
        )

    def update_package(self, pkg_id, **overrides):
        """Fetch current state, apply overrides, and update (CKAN does a full replace)."""
        pkg = self.action("package_show", id=pkg_id)
        pkg.update(overrides)
        return self.action("package_update", **pkg)

    def publish(self, pkg_id):
        return self.update_package(pkg_id, private=False)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@retry(stop=stop_after_delay(60), wait=wait_fixed(2), reraise=True)
def _wait_for_ckan():
    requests.get(f"{BASE}/api/3/action/status_show", timeout=5).raise_for_status()


def _read_file(path):
    """Return stripped file content, or None if the file is missing/empty."""
    try:
        content = Path(path).read_text().strip()
        return content or None
    except OSError:
        return None


@pytest.fixture(scope="session")
def client():
    """Authenticated CKAN client, created once for the entire test session."""
    _wait_for_ckan()
    anon = CKANClient(BASE)
    api_key = None

    # --- Test entrypoint path: regular user created via the CKAN CLI ---
    # The oauth2 plugin blocks user_create for everyone (including
    # sysadmins), so the dev entrypoint creates the user with the CLI and
    # writes its token to the shared /tokens volume.
    user_token = os.environ.get("CKAN_TEST_USER_TOKEN") or _read_file("/tokens/api_user_token")
    if user_token:
        return CKANClient(BASE, user_token)

    # --- CKAN 2.10+ path: api keys removed; use sysadmin token ---
    sysadmin_key = os.environ.get("CKAN_API_KEY") or _read_file("/tokens/api_token")
    if sysadmin_key:
        admin_client = CKANClient(BASE, sysadmin_key)
        try:
            admin_client.action(
                "user_create",
                name=TEST_USER_NAME,
                email=TEST_USER_EMAIL,
                password=TEST_USER_PASSWORD,
                fullname=TEST_USER_FULLNAME,
            )
        except CKANAPIError:
            pass  # user already exists from a previous run
        token_data = admin_client.action(
            "api_token_create",
            user=TEST_USER_NAME,
            name="integration_test",
        )
        return CKANClient(BASE, token_data["token"])

    # --- CKAN 2.9 fallback: anonymous user_create returned apikey ---
    try:
        user = anon.action(
            "user_create",
            name=TEST_USER_NAME,
            email=TEST_USER_EMAIL,
            password=TEST_USER_PASSWORD,
            fullname=TEST_USER_FULLNAME,
        )
        api_key = user.get("apikey")
    except CKANAPIError as exc:
        print(f"user_create failed: {exc}")

    api_key = api_key or os.environ.get("CKAN_API_KEY")
    if not api_key:
        pytest.fail(
            "Cannot obtain an API key. "
            "Set ckan.auth.create_user_via_api = true, or provide CKAN_API_KEY."
        )
    return CKANClient(BASE, api_key)


@pytest.fixture(scope="session")
def org(client):
    """One shared test organisation for the whole session."""
    return client.action(
        "organization_create",
        name=f"test-org-{uid()}",
        title="Test Org",
        description="Organization for automated API tests.",
        datamanager=TEST_USER_NAME,
        image_url="",
    )


@pytest.fixture
def anon():
    """Unauthenticated client."""
    return CKANClient(BASE)


@pytest.fixture
def pkg(client, org):
    """Fresh private package for each test."""
    return client.create_package(org["id"], author=TEST_USER_EMAIL)


@pytest.fixture
def pub(client, pkg):
    """Published (public) package for each test."""
    return client.publish(pkg["id"])


# ---------------------------------------------------------------------------
# Package lifecycle
# ---------------------------------------------------------------------------


class TestPackageLifecycle:
    def test_create_is_private(self, pkg):
        assert pkg["private"] is True
        assert pkg["state"] == "active"

    def test_create_public_rejected(self, client, org):
        resp = client.post(
            "package_create",
            **{
                **PKG_DEFAULTS,
                "title": f"Should Fail {uid()}",
                "owner_org": org["id"],
                "private": False,
                "author": TEST_USER_NAME,
            },
        )
        assert not resp.json()["success"]

    def test_create_sets_version_and_base_name(self, client, org):
        tag = uid()
        title = f"Version Base Name Test {tag}"
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, title=title)
        assert pkg["version"] == "1"
        assert pkg["name"].endswith("_v1")
        pkg_extras = extras(pkg)
        assert "base_name" in pkg_extras
        assert pkg_extras["base_name"] == f"version-base-name-test-{tag}"

    def test_make_public(self, client, pkg):
        assert client.publish(pkg["id"])["private"] is False

    def test_public_protected_from_edits(self, client, pub):
        current = client.action("package_show", id=pub["id"])
        current["title"] = "Modified Title"
        resp = client.post("package_update", **current)
        assert not resp.json().get("success")
        assert resp.status_code == 403

    def test_public_can_be_made_private(self, client, pub):
        assert client.update_package(pub["id"], private=True)["private"] is True

    def test_delete_private(self, client, pkg):
        client.action("package_delete", id=pkg["id"])
        assert client.action("package_show", id=pkg["id"])["state"] == "deleted"

    def test_delete_public_blocked(self, client, pub):
        resp = client.post("package_delete", id=pub["id"])
        assert not resp.json()["success"]
        assert resp.status_code == 403

    def test_mutations_not_callable_via_get(self, client, pkg):
        resp = client.session.get(f"{client.api}/package_delete", params={"id": pkg["id"]})
        assert resp.status_code == 400
        assert client.action("package_show", id=pkg["id"])["state"] == "active"


# ---------------------------------------------------------------------------
# Draft
# ---------------------------------------------------------------------------


class TestDraftBehavior:
    def test_draft_forced_private(self, client, org):
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, state="draft")
        assert client.update_package(pkg["id"], private=False, state="draft")["private"] is True


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


class TestResourceManagement:
    def test_create_resource(self, client, pkg):
        res = client.action(
            "resource_create",
            package_id=pkg["id"],
            name="data.csv",
            url="http://example.com/data.csv",
        )
        assert res["name"] == "data.csv"
        assert res["package_id"] == pkg["id"]

    def test_resource_extension_lowercased(self, client, pkg):
        res = client.action(
            "resource_create",
            package_id=pkg["id"],
            name="DATA.CSV",
            url="http://example.com/data.csv",
        )
        assert res["name"] == "DATA.csv"

    def test_multiple_resources(self, client, pkg):
        for i in range(2):
            client.action(
                "resource_create",
                package_id=pkg["id"],
                name=f"data{i}.csv",
                url=f"http://example.com/data{i}.csv",
            )
        assert len(client.action("package_show", id=pkg["id"])["resources"]) == 2


# ---------------------------------------------------------------------------
# Embargo
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "days,use_anon,expected_url",
    [
        (30, True, "#resource-under-embargo"),  # future embargo: hidden for anon
        (30, False, "http://example.com/res.csv"),  # future embargo: visible for auth
        (-1, True, "http://example.com/res.csv"),  # past embargo: visible for anon
    ],
)
def test_embargo(days, use_anon, expected_url, client, org, anon):
    embargo_date = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")
    pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, embargo=embargo_date)
    client.action(
        "resource_create",
        package_id=pkg["id"],
        name="res.csv",
        url="http://example.com/res.csv",
    )
    client.publish(pkg["id"])

    viewer = anon if use_anon else client
    shown = viewer.action("package_show", id=pkg["id"])
    assert shown["resources"][0]["url"] == expected_url


# ---------------------------------------------------------------------------
# Versioning
# ---------------------------------------------------------------------------


class TestVersioning:
    def test_name_suffix_and_version(self, pkg):
        assert "_v1" in pkg["name"]
        assert pkg["version"] == "1"

    def test_version_stable_across_updates(self, client, pkg):
        assert client.update_package(pkg["id"], title="Updated Title")["version"] == "1"

    def test_base_name_stable_across_updates(self, client, pkg):
        before = extras(pkg).get("base_name")
        after = client.update_package(pkg["id"], title="Different Title")
        assert extras(after).get("base_name") == before


class TestVersionCollapse:
    """Search collapses to the latest version via the version_i Solr field."""

    def test_search_returns_latest_version_only(self, client, org):
        tag = uid()
        title = f"Collapse Test {tag}"
        v1 = client.create_package(org["id"], author=TEST_USER_EMAIL, title=title, version="1")
        v2 = client.create_package(org["id"], author=TEST_USER_EMAIL, title=title, version="2")
        client.publish(v1["id"])
        client.publish(v2["id"])
        result = client.action("package_search", q=f'"{tag}"')
        ids = {r["id"] for r in result["results"]}
        assert ids == {v2["id"]}


class TestVersionIdentityManaged:
    """name, version and base_name are managed server-side, not by callers."""

    def test_create_rejects_divergent_name(self, client, org):
        """A submitted name that does not match base + version is rejected."""
        resp = client.post(
            "package_create",
            **{
                **PKG_DEFAULTS,
                "title": f"Identity Test {uid()}",
                "name": f"custom-name-{uid()}",
                "owner_org": org["id"],
                "private": True,
                "author": TEST_USER_EMAIL,
            },
        )
        assert not resp.json()["success"]

    def test_create_rejects_non_numeric_version(self, client, org):
        resp = client.post(
            "package_create",
            **{
                **PKG_DEFAULTS,
                "title": f"Identity Test {uid()}",
                "version": "abc",
                "owner_org": org["id"],
                "private": True,
                "author": TEST_USER_EMAIL,
            },
        )
        assert not resp.json()["success"]

    def test_create_via_raw_action_enforced(self, client, org):
        """The ckan_package_create alias enforces the same rules."""
        resp = client.post(
            "ckan_package_create",
            **{
                **PKG_DEFAULTS,
                "title": f"Identity Test {uid()}",
                "name": f"custom-name-{uid()}",
                "owner_org": org["id"],
                "private": True,
                "author": TEST_USER_EMAIL,
            },
        )
        assert not resp.json()["success"]

    def test_create_accepts_consistent_values(self, client, org):
        tag = uid()
        pkg = client.create_package(
            org["id"], author=TEST_USER_EMAIL, title=f"Identity {tag}", version="3"
        )
        assert pkg["name"].endswith("_v3")
        assert extras(pkg)["base_name"] == f"identity-{tag}"

    def test_sysadmin_bypass_honored(self, client, org):
        """Sysadmins may set divergent identity values (data curation)."""
        sysadmin_key = os.environ.get("CKAN_API_KEY") or _read_file("/tokens/api_token")
        if not sysadmin_key:
            pytest.skip("no sysadmin token available")
        admin = CKANClient(BASE, sysadmin_key)
        tag = uid()
        pkg = admin.action(
            "package_create",
            **{
                **PKG_DEFAULTS,
                "title": f"Sysadmin Bypass {tag}",
                "name": f"sysadmin-custom-{tag}",
                "version": "99",
                "owner_org": org["id"],
                "private": True,
                "author": TEST_USER_EMAIL,
            },
        )
        assert pkg["name"] == f"sysadmin-custom-{tag}"
        assert pkg["version"] == "99"

    def test_update_rename_rejected(self, client, org, pkg):
        resp = client.post("package_update", id=pkg["id"], name=f"renamed-{uid()}")
        assert not resp.json()["success"]

    def test_update_base_change_rejected(self, client, org, pkg):
        resp = client.post(
            "package_update",
            id=pkg["id"],
            extras=[{"key": "base_name", "value": "other-base"}],
        )
        assert not resp.json()["success"]

    def test_update_partial_ok(self, client, org, pkg):
        updated = client.update_package(pkg["id"], notes="Updated notes.")
        assert updated["notes"] == "Updated notes."


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class TestSearch:
    def test_search_returns_results(self, client, org):
        tag = uid()
        client.publish(
            client.create_package(org["id"], author=TEST_USER_EMAIL, title=f"Searchable {tag}")[
                "id"
            ]
        )
        assert client.action("package_search", q=tag)["count"] >= 1


class TestSpatialSearch:
    """Bounding-box spatial search via the ckanext-spatial solr-bbox backend."""

    # Polygon covering lon 10..35, lat 74..81 (Svalbard)
    SVALBARD_POLYGON = (
        '{"type": "Polygon", "coordinates": [[[10, 74], [35, 74], [35, 81], [10, 81], [10, 74]]]}'
    )

    def _create_spatial_dataset(self, client, org):
        pkg = client.create_package(
            org["id"],
            author=TEST_USER_EMAIL,
            extras=[{"key": "spatial", "value": self.SVALBARD_POLYGON}],
        )
        return client.publish(pkg["id"])

    def test_bbox_search_returns_contained_dataset(self, client, org):
        pkg = self._create_spatial_dataset(client, org)
        result = client.action("package_search", extras={"ext_bbox": "0,70,40,85"})
        ids = {r["id"] for r in result["results"]}
        assert pkg["id"] in ids

    def test_bbox_search_excludes_distant_dataset(self, client, org):
        pkg = self._create_spatial_dataset(client, org)
        result = client.action("package_search", extras={"ext_bbox": "-20,-30,20,30"})
        ids = {r["id"] for r in result["results"]}
        assert pkg["id"] not in ids


class TestOrganizationSearchErrors:
    """Malformed Solr queries render an error page, not a 500."""

    @pytest.mark.parametrize("params", [{"tags": 'x"))))'}, {"q": '"'}])
    def test_malformed_query_does_not_crash_org_page(self, org, params):
        resp = requests.get(f"{BASE}/organization/{org['name']}", params=params, timeout=30)
        assert resp.status_code == 200, resp.text[:500]


class TestSearchFacets:
    """Faceting on the tokenized locations/scientific_names Solr fields."""

    def test_locations_and_scientific_names_facets(self, client, org):
        tag = uid()
        pkg = client.create_package(
            org["id"],
            author=TEST_USER_EMAIL,
            title=f"Facet Test {tag}",
            location="Svalbard",
            scientific_name="Lemmus lemmus",
        )
        client.publish(pkg["id"])
        result = client.action(
            "package_search",
            q=tag,
            **{"facet.field": ["locations", "scientific_names"]},
        )
        facets = result["facets"]
        assert "Svalbard" in facets["locations"]
        assert "Lemmus lemmus" in facets["scientific_names"]


class TestSpatialRecompute:
    def test_update_same_location_without_spatial_restores_it(self, client, org):
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, location="Finnmark")
        assert "spatial" in extras(pkg)
        payload = {
            k: v
            for k, v in pkg.items()
            if not k.startswith("metadata_") and k not in ("organization", "tracking_summary")
        }
        payload["notes"] = f"spatial recompute {uid()}"
        payload["extras"] = [e for e in pkg["extras"] if e["key"] != "spatial"]
        updated = client.action("package_update", **payload)
        assert "spatial" in extras(updated)

    def test_update_same_location_without_extras_restores_spatial(self, client, org):
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, location="Finnmark")
        payload = {
            k: v
            for k, v in pkg.items()
            if not k.startswith("metadata_") and k not in ("organization", "tracking_summary")
        }
        payload["notes"] = f"spatial recompute {uid()}"
        del payload["extras"]
        updated = client.action("package_update", **payload)
        assert "spatial" in extras(updated)


# ---------------------------------------------------------------------------
# Anonymous access
# ---------------------------------------------------------------------------


class TestAnonymousAccess:
    def test_can_view_public(self, anon, pub):
        assert anon.action("package_show", id=pub["id"])["id"] == pub["id"]

    def test_cannot_view_private(self, anon, pkg):
        assert not anon.post("package_show", id=pkg["id"]).json()["success"]

    def test_cannot_create(self, anon, org):
        resp = anon.post(
            "package_create",
            **{
                **PKG_DEFAULTS,
                "title": "Anon Fail",
                "owner_org": org["id"],
                "private": True,
                "author": TEST_USER_NAME,
            },
        )
        assert not resp.json()["success"]


# ---------------------------------------------------------------------------
# State variable — citations
# ---------------------------------------------------------------------------


class TestAuthorEmailDerivation:
    @staticmethod
    def _search_until_indexed(client, query, package_id, timeout=30):
        """Poll package_search until the package surfaces; Solr indexes async."""
        deadline = datetime.now() + timedelta(seconds=timeout)
        result = {"count": 0, "results": []}
        while datetime.now() < deadline:
            result = client.action("package_search", q=query)
            if any(item["id"] == package_id for item in result["results"]):
                return result
            time.sleep(1)
        return result

    def test_author_autocomplete_anonymous_returns_no_suggestions(self):
        """Anonymous users get no author suggestions, hence no emails (QA audit B1)."""
        resp = requests.get(
            f"{BASE}/scheming/api/util/author/autocomplete",
            params={"incomplete": ""},
            timeout=30,
        )
        assert resp.status_code == 200
        results = resp.json()["ResultSet"]["Result"]
        assert results == [], f"Expected no anonymous author suggestions, got: {results}"
        assert TEST_USER_EMAIL not in resp.text

    def test_author_autocomplete_logged_in_omits_emails(self, client):
        """Logged-in suggestions carry names only, never email addresses (QA audit B1)."""
        resp = client.session.get(
            f"{BASE}/scheming/api/util/author/autocomplete",
            params={"incomplete": ""},
            timeout=30,
        )
        assert resp.status_code == 200
        names = [item["Name"] for item in resp.json()["ResultSet"]["Result"]]
        assert TEST_USER_NAME in names
        assert TEST_USER_FULLNAME in names
        assert TEST_USER_EMAIL not in resp.text

    def test_dataset_author_email_is_string(self, client, org, pkg):
        """A dataset's author_email is derived from author as a plain string."""
        shown = client.action("package_show", id=pkg["id"])
        assert shown.get("author_email") == TEST_USER_EMAIL, (
            f"Expected author_email == author, got: {shown.get('author_email')!r}"
        )

    def test_sv_author_email_is_list(self, client, org, pkg):
        """A state variable's author_email is derived as a list of emails."""
        sv = client.create_sv(org["id"], pkg["name"])
        author_email = sv.get("author_email")
        assert isinstance(author_email, list), (
            f"Expected author_email to be a list, got: {author_email!r}"
        )
        assert author_email == [TEST_USER_EMAIL], (
            f"Expected [{{TEST_USER_EMAIL}}], got: {author_email!r}"
        )

    def test_sv_author_email_drops_non_email_tokens(self, client, org, pkg):
        """Non-email author tokens (e.g. legacy full names) are dropped from author_email."""
        sv = client.create_sv(org["id"], pkg["name"])
        updated = client.update_package(sv["id"], author=f"{TEST_USER_EMAIL},Jane Doe")
        shown = client.action("package_show", id=updated["id"])
        assert shown.get("author_email") == [TEST_USER_EMAIL], (
            f"Expected email-only list, got: {shown.get('author_email')!r}"
        )

    def test_publisher_derived_from_author_domain(self, client, org, pkg):
        """publisher is derived from the contact person's email domain."""
        shown = client.action("package_show", id=pkg["id"])
        assert shown.get("publisher") == "UiT", (
            f"Expected publisher 'UiT' derived from {TEST_USER_EMAIL!r}, "
            f"got: {shown.get('publisher')!r}"
        )

    def test_publisher_empty_for_unknown_domain(self, client, org, pkg):
        """An email domain outside the mapping yields an empty publisher."""
        user = make_user()
        p = client.create_package(org["id"], author=user["email"])
        shown = client.action("package_show", id=p["id"])
        assert shown.get("publisher") in (None, ""), (
            f"Expected empty publisher for {user['email']!r}, got: {shown.get('publisher')!r}"
        )

    def test_dataset_author_email_resolves_username(self, client, org):
        """A username in author resolves to the user's email, not the name."""
        p = client.create_package(org["id"], author=TEST_USER_NAME)
        shown = client.action("package_show", id=p["id"])
        assert shown.get("author_email") == TEST_USER_EMAIL, (
            f"Expected author_email to resolve username to {TEST_USER_EMAIL!r}, "
            f"got: {shown.get('author_email')!r}"
        )

    def test_dataset_author_email_parses_name_and_email(self, client, org):
        """A 'Name <email>' author token yields the email as author_email."""
        p = client.create_package(
            org["id"],
            author=f"Test User <{TEST_USER_EMAIL}>",
        )
        shown = client.action("package_show", id=p["id"])
        assert shown.get("author_email") == TEST_USER_EMAIL, (
            f"Expected author_email from name-email token, got: {shown.get('author_email')!r}"
        )

    def test_dmp_author_email_derived_from_username(self, client, org):
        """DMP author_email is derived from author (username -> email)."""
        dmp = client.create_dmp(org["id"], author=TEST_USER_NAME)
        shown = client.action("package_show", id=dmp["id"])
        assert shown.get("author_email") == TEST_USER_EMAIL, (
            f"Expected DMP author_email resolved from username, got: {shown.get('author_email')!r}"
        )

    def test_sv_author_email_parses_mixed_tokens(self, client, org, pkg):
        """SV author_email is a list of emails from mixed name-email and plain tokens."""
        sv = client.create_sv(org["id"], pkg["name"])
        updated = client.update_package(
            sv["id"],
            author=f"Test User <{TEST_USER_EMAIL}>,Some Name",
        )
        shown = client.action("package_show", id=updated["id"])
        assert shown.get("author_email") == [TEST_USER_EMAIL], (
            f"Expected email-only list from mixed tokens, got: {shown.get('author_email')!r}"
        )

    def test_sv_manual_author_not_overwritten_by_linked_dataset(self, client, org, pkg):
        """A manually set SV author is kept even when linked to datasets."""
        custom = "Custom Author <custom.author@nina.no>"
        sv = client.create_sv(org["id"], pkg["name"], author=custom)
        assert sv.get("author") == custom, (
            f"Expected manual author to be preserved, got: {sv.get('author')!r}"
        )

    def test_sv_author_merged_from_linked_dataset_when_empty(self, client, org, pkg):
        """An empty SV author is auto-filled from the linked dataset's author."""
        sv = client.create_sv(org["id"], pkg["name"], author="")
        assert sv.get("author") == TEST_USER_EMAIL, (
            f"Expected author merged from linked dataset, got: {sv.get('author')!r}"
        )

    def test_search_index_has_no_derived_fields(self, client, org, pkg):
        """Derived fields are not stored in the Solr index (search results)."""
        client.update_package(pkg["id"], private=False)
        shown = client.action("package_show", id=pkg["id"])
        # Query by name: a random tag token matches hundreds of packages, so
        # the dataset can fall outside the default result window.
        result = self._search_until_indexed(client, f"name:{shown['name']}", pkg["id"])
        assert result["count"] == 1, f"Expected exactly one hit, got {result['count']}"
        found = False
        for item in result["results"]:
            if item["id"] != pkg["id"]:
                continue
            found = True
            for field in ("author_email", "publisher", "resource_citations"):
                assert field not in item, (
                    f"Expected {field} to be absent from search result, got: {item.get(field)!r}"
                )
        assert found, f"Expected package {pkg['id']!r} in search results"

    def test_show_has_derived_fields(self, client, org, pkg):
        """package_show recomputes the derived fields."""
        shown = client.action("package_show", id=pkg["id"])
        assert shown.get("author_email") == TEST_USER_EMAIL
        assert shown.get("publisher") == "UiT"
        assert shown.get("resource_citations"), "resource_citations is empty"


# ---------------------------------------------------------------------------
# State variable — external datasets
# ---------------------------------------------------------------------------


class TestStateVariableCitation:
    def test_citation_populated(self, client, org, pkg):
        """resource_citations resolves the author's fullname and contains the SV name."""
        sv = client.create_sv(org["id"], pkg["name"])
        citation = sv.get("resource_citations", "")
        assert citation, "resource_citations is empty"
        assert sv["name"] in citation
        assert TEST_USER_FULLNAME in citation, (
            f"Expected {TEST_USER_FULLNAME!r} in citation, got: {citation!r}"
        )

    def test_citation_no_fullname_fallback(self, client, org):
        """Author without a fullname falls back to username — no raw email in citation."""
        user = make_user()
        pkg = client.create_package(org["id"], author=user["name"])
        sv = client.create_sv(org["id"], pkg["name"])
        citation = sv.get("resource_citations", "")
        assert citation, "resource_citations is empty"
        assert "@" not in citation, f"Citation leaks raw email: {citation!r}"
        assert user["name"] in citation

    def test_citation_multiple_authors_et_al(self, client, org):
        """Two datasets with different authors produce 'First Author et al.'"""
        user2 = make_user(fullname=f"Second Author {uid()}")
        pkg1 = client.create_package(org["id"], author=TEST_USER_EMAIL)
        pkg2 = client.create_package(org["id"], author=user2["name"])
        sv = client.create_sv(org["id"], pkg1["name"], pkg2["name"])
        citation = sv.get("resource_citations", "")
        assert "et al." in citation, f"Expected 'et al.' in citation, got: {citation!r}"
        first_author = citation.split(" et al.")[0]
        assert first_author in {TEST_USER_FULLNAME, user2["fullname"]}


# ---------------------------------------------------------------------------
# State variable — external datasets
# ---------------------------------------------------------------------------


class TestStateVariableExternalDatasets:
    def test_external_datasets_stored_and_returned(self, client, org, pkg):
        """external_datasets entries are stored and returned on package_show."""
        url = "https://example.com/external-dataset"
        sv = client.create_sv(org["id"], pkg["name"], external_datasets=[{"url": url}])
        ext = sv.get("external_datasets")
        assert isinstance(ext, list) and len(ext) == 1 and ext[0]["url"] == url, (
            f"Expected [{{url: {url!r}}}], got: {ext!r}"
        )

    def test_external_datasets_optional(self, client, org, pkg):
        """State variable can be created without external_datasets."""
        assert not client.create_sv(org["id"], pkg["name"]).get("external_datasets")


# ---------------------------------------------------------------------------
# State variable — create-only merge and manual overrides
# ---------------------------------------------------------------------------


class TestStateVariableMergeFields:
    def test_fields_merged_on_create(self, client, org, pkg):
        """author is merged from linked datasets; publisher is derived from the email domain."""
        sv = client.create_sv(org["id"], pkg["name"])
        assert TEST_USER_EMAIL in sv.get("author", ""), (
            f"Expected author to contain {TEST_USER_EMAIL!r}, got: {sv.get('author')!r}"
        )
        assert sv.get("publisher") == "UiT", (
            f"Expected publisher to be derived as 'UiT' from {TEST_USER_EMAIL!r}, "
            f"got: {sv.get('publisher')!r}"
        )

    def test_manual_author_override_preserved_on_update(self, client, org, pkg):
        """Manually set author on update is preserved; publisher follows the author domain."""
        sv = client.create_sv(org["id"], pkg["name"])
        updated = client.update_package(sv["id"], author=TEST_USER_EMAIL)
        shown = client.action("package_show", id=updated["id"])
        assert shown.get("author") == TEST_USER_EMAIL
        assert shown.get("publisher") == "UiT"


# ---------------------------------------------------------------------------
# State variable — scientific_name manual editing
# ---------------------------------------------------------------------------


class TestStateVariableScientificName:
    def test_scientific_name_merged_on_create(self, client, org):
        """scientific_name is auto-merged from the linked dataset on SV creation."""
        species = "Lemmus lemmus"
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, scientific_name=species)
        sv = client.create_sv(org["id"], pkg["name"])
        assert species in sv.get("scientific_name", ""), (
            f"Expected {species!r} in scientific_name, got: {sv.get('scientific_name')!r}"
        )

    def test_scientific_name_manual_override_preserved(self, client, org):
        """Manually set scientific_name on update is not overwritten by merge."""
        pkg = client.create_package(
            org["id"], author=TEST_USER_EMAIL, scientific_name="Rangifer tarandus"
        )
        sv = client.create_sv(org["id"], pkg["name"])
        updated = client.update_package(sv["id"], scientific_name="Lemmus lemmus")
        assert client.action("package_show", id=updated["id"])["scientific_name"] == "Lemmus lemmus"


# ---------------------------------------------------------------------------
# Bulk download
# ---------------------------------------------------------------------------


class TestBulkDownload:
    def test_anon_bulk_download_allowed(self, client, org):
        """Public non-embargoed data is downloadable without logging in.

        Pins the endpoint to the UI: the read page shows the Download-all
        button and zip badge to anonymous visitors, so the endpoint must
        serve them too.
        """
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL)
        client.action(
            "resource_create",
            package_id=pkg["id"],
            name="data.csv",
            url=f"{BASE}/api/3/action/status_show",
        )
        client.publish(pkg["id"])
        resp = requests.get(f"{BASE}/dataset/{pkg['name']}/download_all", timeout=120)
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        assert resp.headers["content-type"] == "application/zip"

    def test_zip_download(self, client, org):
        """Legacy /zip URL redirects to downloadall and yields a valid archive."""
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL)
        client.action(
            "resource_create",
            package_id=pkg["id"],
            name="data.csv",
            url=f"{BASE}/api/3/action/status_show",
        )
        client.publish(pkg["id"])
        resp = requests.get(f"{BASE}/dataset/{pkg['name']}/zip", timeout=120)
        assert [r.status_code for r in resp.history] == [302]
        assert "download_all" in resp.history[0].headers["location"]
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        assert resp.headers["content-type"] == "application/zip"
        zf = zipfile.ZipFile(BytesIO(resp.content))
        assert zf.namelist()

    def test_embargoed_bulk_download_refused(self, client, org):
        """Embargoed datasets get a clean 403, not a mid-stream failure."""
        embargo = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        pkg = client.create_package(org["id"], author=TEST_USER_EMAIL, embargo=embargo)
        client.action(
            "resource_create",
            package_id=pkg["id"],
            name="data.csv",
            url=f"{BASE}/api/3/action/status_show",
        )
        client.publish(pkg["id"])
        for url in (
            f"{BASE}/dataset/{pkg['name']}/download_all",
            f"{BASE}/dataset/{pkg['name']}/zip",
        ):
            resp = requests.get(url, timeout=60)
            assert resp.status_code == 403, f"{url}: expected 403, got {resp.status_code}"


class TestPycsw:
    """Smoke tests for the pycsw CSW endpoint."""

    PYCSW_URL = os.environ.get("PYCSW_URL", f"{BASE}/pycsw/csw")

    def test_get_capabilities(self):
        """CSW GetCapabilities returns an OWS service description."""
        resp = requests.get(
            self.PYCSW_URL,
            params={
                "service": "CSW",
                "request": "GetCapabilities",
                "version": "2.0.2",
            },
            timeout=10,
        )
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        assert resp.headers["content-type"].startswith("application/xml")
        assert b"GetCapabilities" in resp.content
        assert b"GetRecords" in resp.content
        assert b"ServiceIdentification" in resp.content

    def test_get_records_returns_xml(self):
        """CSW GetRecords returns a valid csw:GetRecordsResponse."""
        resp = requests.get(
            self.PYCSW_URL,
            params={
                "service": "CSW",
                "request": "GetRecords",
                "version": "2.0.2",
                "typeNames": "csw:Record",
                "resultType": "results",
                "elementsetname": "full",
                "maxRecords": "10",
            },
            timeout=10,
        )
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        assert resp.headers["content-type"].startswith("application/xml")
        assert b"GetRecordsResponse" in resp.content


# ---------------------------------------------------------------------------
# Contact display (ClickUp 86c9f0j0a)
# ---------------------------------------------------------------------------


class TestContactDisplayWithoutBullets:
    """Contact/Organization/Persons render as plain text, not bullet lists."""

    SNIPPETS = (
        Path(__file__).resolve().parent.parent
        / "ckanext"
        / "ckanext-coatcustom"
        / "ckanext"
        / "coatcustom"
        / "templates"
        / "scheming"
        / "display_snippets"
    )
    SV_SCHEMA = (
        Path(__file__).resolve().parent.parent
        / "ckanext"
        / "ckanext-coatcustom"
        / "ckanext"
        / "coatcustom"
        / "coat_statevariable_schema.json"
    )

    def test_plain_list_renders_values_without_bullets(self):
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(self.SNIPPETS)), autoescape=True
        )
        html = env.get_template("plain_list.html").render(
            data={"publisher": "UiT, NINA"}, field={"field_name": "publisher"}
        )
        assert "UiT, NINA" in html
        assert "<ul>" not in html and "<li>" not in html

    def test_sv_schema_wiring(self):
        schema = json.loads(self.SV_SCHEMA.read_text())
        by_name = {f["field_name"]: f for f in schema["dataset_fields"]}
        assert by_name["publisher"]["display_snippet"] == "plain_list.html"
        assert by_name["persons"]["display_snippet"] == "plain_list.html"
