"""Issue #438: the employer and the title come from the posting, never the host.

Fixtures in tests/fixtures/posting_identity are trimmed copies of live reads
(2026-11-30) of the postings and ATS API payloads named in the Issue. Nothing
here touches the network: pages and APIs are served from those files.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import server
from tools import jd

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "posting_identity"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text()


def _json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class _Response:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeHttp:
    """Serve ATS API URLs from fixture files; any other URL is a 404."""

    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.requested: list[str] = []

    def __call__(self, **kwargs):
        owner = self

        class Client:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, url, params=None, **kw):
                owner.requested.append(url)
                if url in owner.routes:
                    return _Response(owner.routes[url])
                return _Response({}, status=404)

        return Client()


@pytest.fixture
def web(monkeypatch):
    """Patch page reads (jd._get) and API reads (httpx.Client) to fixtures."""
    pages: dict[str, str] = {}
    apis: dict[str, object] = {}
    fake = _FakeHttp(apis)
    monkeypatch.setattr(jd.httpx, "Client", fake)
    monkeypatch.setattr(jd, "_get",
                        lambda url, headers: (pages[url], url) if url in pages else None)
    monkeypatch.setattr(jd, "_from_chrome", lambda url, kind: None)
    return SimpleNamespace(pages=pages, apis=apis, http=fake)


# --- page metadata: JSON-LD, then OG site name, never a banner or the host ----

@pytest.mark.parametrize(("fixture", "url", "title", "company"), [
    ("example-breezy.html",
     "https://example-labs.breezy.hr/p/0a1b2c3d4e5f-senior-platform-engineer",
     "Senior Platform Engineer", "Example Labs"),
    ("example-homerun.html", "https://example-works.homerun.co/platform-engineer/en_GB",
     "Platform Engineer", "Example Works"),
    ("example-phenom-glued-host.html",
     "https://join.examplecareers.com/gb/en/job/EXAMPLEGB00001EXTERNALENGB/"
     "Senior-Manager-Operations",
     "Senior Manager Operations (Operations Center)",
     "Example Holdings International"),
    ("example-talentbrew-hero.html",
     "https://careers.example-health.com/en/job/-/-/700/100000000001?source=rd_linkedin",
     "Director, Automation Solutions", "EXAMPLEHEALTH"),
    ("example-staffing-cctld.html",
     "https://www.example-staffing.com.vn/job-detail/head-customer-operations-platform/"
     "ref/jn-000000-0000001",
     "Head of Customer Operations (Platform)", "Example Staffing Vietnam"),
    ("ashby-example-tax-hosted.html",
     "https://jobs.ashbyhq.com/example-tax.com/11111111-2222-4333-8444-555555555555",
     "Head of Product, Regional Teams", "Example Tax"),
])
def test_page_metadata_prefers_posting_title_and_employer(fixture, url, title, company):
    meta = jd._posting_page_metadata(_html(fixture), url)
    assert meta == {"title": title, "company": company}


def test_hero_tagline_is_not_the_title_when_json_ld_has_one():
    html = _html("example-talentbrew-hero.html")
    assert "Tomorrow" in html  # the fixture really carries the hero tagline
    meta = jd._posting_page_metadata(
        html, "https://careers.example-health.com/en/job/-/-/700/100000000001")
    assert "Tomorrow" not in meta["title"]
    assert meta["title"] == "Director, Automation Solutions"


def test_role_summary_section_heading_is_not_the_title():
    html = _html("example-breezy.html")
    assert "Role Summary" in html
    meta = jd._posting_page_metadata(
        html, "https://example-labs.breezy.hr/p/0a1b2c3d4e5f-senior-platform-engineer")
    assert meta["title"] != "Role Summary"


def test_vendor_site_name_is_never_the_employer():
    html = ('<html><head><meta property="og:type" content="job"/>'
            '<meta property="og:title" content="Staff Platform Engineer"/>'
            '<meta property="og:site_name" content="BambooHR"/></head>'
            '<body><h1>Staff Platform Engineer</h1></body></html>')
    meta = jd._posting_page_metadata(html, "https://example-co.bamboohr.com/careers/7")
    assert meta["company"] == ""
    assert meta["title"] == "Staff Platform Engineer"


@pytest.mark.parametrize(("name", "brand", "vendor"), [
    ("BambooHR", "bamboohr", True), ("Homerun Hiring Platform", "homerun", True),
    ("Breezy HR", "breezy", True), ("Pinpoint Games", "pinpointhq", False),
    ("Example Co", "bamboohr", False), ("Example Works", "homerun", False),
])
def test_vendor_site_name_detection(name, brand, vendor):
    assert jd._vendor_site_name(name, brand) is vendor


def test_unrelated_url_less_json_ld_is_not_bound_to_the_page():
    # A recommendation block naming another role must not set this page's identity.
    html = ('<html><head><meta property="og:title" content="Team page"/>'
            '<script type="application/ld+json">{"@type":"JobPosting",'
            '"title":"Staff Accountant","hiringOrganization":{"name":"Other Co"}}'
            '</script></head><body><h1>Careers hub</h1></body></html>')
    meta = jd._posting_page_metadata(html, "https://careers.example.com/jobs/1")
    assert meta["company"] == ""
    assert meta["title"] != "Staff Accountant"


def test_tracking_query_and_slug_rewrite_are_the_same_posting_but_not_other_ids():
    same = jd._same_posting_identity
    assert same("https://x.com/p/abc?utm_source=a", "https://x.com/p/abc?source=GoogleJobs")
    assert same("https://c.example.com/en/job/-/-/733/103554483312",
                "https://c.example.com/en/job/cork/role/733/103554483312")
    assert not same("https://c.example.com/en/job/a/733/103554483312",
                    "https://c.example.com/en/job/a/733/103554483999")
    assert not same("https://x.com/p/abc?id=1", "https://x.com/p/abc?id=2")
    assert not same("https://x.com/p/abc", "https://evil.test/p/abc")


# --- reads: ATS APIs and embeds -------------------------------------------------

def test_bamboohr_read_takes_title_from_api_and_employer_from_site_name(web):
    url = "https://example-co.bamboohr.com/careers/7"
    web.apis["https://example-co.bamboohr.com/careers/7/detail"] = _json(
        "example-bamboohr-7-detail.json")
    web.pages[url] = _html("example-bamboohr-7.html")
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Staff Platform Engineer"
    assert meta["company"] == "Example Co"
    assert meta["source_kind"] == "ats_html" and meta["source_url"] == url
    assert jd.matched_source_witness({"jd_url": url}, meta)


def test_bamboohr_read_never_names_the_vendor_as_employer(web):
    url = "https://example-co.bamboohr.com/careers/7"
    web.apis["https://example-co.bamboohr.com/careers/7/detail"] = _json(
        "example-bamboohr-7-detail.json")
    web.pages[url] = ('<html><head><meta property="og:site_name" content="BambooHR"/>'
                      '</head><body></body></html>')
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Staff Platform Engineer"
    assert "company" not in meta


def test_bamboohr_closed_or_foreign_opening_is_not_accepted(web):
    url = "https://example-co.bamboohr.com/careers/7"
    payload = _json("example-bamboohr-7-detail.json")
    payload["result"]["jobOpening"]["jobOpeningShareUrl"] = "https://example-co.bamboohr.com/careers/9"
    web.apis["https://example-co.bamboohr.com/careers/7/detail"] = payload
    assert jd._from_new_ats(url) is None
    payload["result"]["jobOpening"]["jobOpeningShareUrl"] = url
    payload["result"]["jobOpening"]["jobOpeningStatus"] = "Closed"
    assert jd._from_new_ats(url) is None


def test_greenhouse_gh_jid_embed_resolves_job_title_and_employer(web):
    url = "https://www.example-telecom.com/careers/apply?gh_jid=4400000001"
    web.pages[url] = _html("example-telecom-gh-embed.html")
    web.apis["https://boards-api.greenhouse.io/v1/boards/exampletelecom1/jobs/4400000001"] = _json(
        "greenhouse-exampletelecom1-4400000001.json")
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Data Platform Lead"  # not the page's "Job Application"
    assert meta["api_company"] == "Example Telecom"
    assert meta["source_url"] == url and meta["source_kind"] == "ats_html"
    assert jd.employer_for(url, meta) == "Example Telecom"
    assert jd.matched_source_witness({"jd_url": url}, meta)


def test_gh_jid_with_a_board_that_lacks_the_job_falls_back_to_the_page(web):
    url = "https://www.example-telecom.com/careers/apply?gh_jid=4400000009"  # closed job: API 404
    web.pages[url] = _html("example-telecom-gh-embed.html")
    meta = jd.fetch_jd_meta(url)
    assert meta["source_kind"] == "http_html"
    assert "api_company" not in meta


def test_gh_jid_on_a_page_that_names_no_board_makes_no_api_call(web):
    url = "https://www.example-co.com/careers/apply?gh_jid=4400000001"
    web.pages[url] = "<html><head></head><body><h1>Apply</h1></body></html>"
    jd.fetch_jd_meta(url)
    assert not any("greenhouse.io" in called for called in web.http.requested)


def test_ashby_custom_domain_resolves_org_slug_from_the_api(web):
    url = "https://careers.example-audit.com/job-listing?ashby_jid=66666666-7777-4888-8999-000000000000"
    web.pages[url] = _html("example-audit-ashby-embed.html")
    # The page also embeds the domain-shaped slug: only the API-known org matches.
    web.apis["https://api.ashbyhq.com/posting-api/job-board/example-audit"] = _json(
        "ashby-api-example-audit.json")
    meta = jd.fetch_jd_meta(url)
    expected = _json("ashby-api-example-audit.json")["jobs"][0]["title"]
    assert meta["title"] == expected
    assert meta["source_url"] == url
    assert meta["ashby_hosted_url"].startswith("https://jobs.ashbyhq.com/example-audit/")
    assert "_ashby_metadata" not in meta and "_ashby_body_length" not in meta
    assert jd.matched_source_witness({"jd_url": url}, meta)


def test_ashby_employer_comes_from_the_hosted_page_json_ld(web):
    url = "https://jobs.ashbyhq.com/example-tax.com/11111111-2222-4333-8444-555555555555"
    web.pages[url] = _html("ashby-example-tax-hosted.html")
    assert jd.employer_for(url, {}) == "Example Tax"
    assert jd.employer_for("https://jobs.lever.co/example-co/role-17", {}) == ""


def test_ashby_api_serves_the_dotted_org_slug(web):
    url = "https://jobs.ashbyhq.com/example-tax.com/11111111-2222-4333-8444-555555555555"
    web.apis["https://api.ashbyhq.com/posting-api/job-board/example-tax.com"] = _json(
        "ashby-api-example-tax.com.json")
    meta = jd._from_ats(url)
    assert meta and meta["title"] == "Head of Product, Regional Teams"


def test_greenhouse_api_names_the_employer_apart_from_company(web):
    url = "https://job-boards.greenhouse.io/examplesports/jobs/4400000002"
    web.apis["https://boards-api.greenhouse.io/v1/boards/examplesports/jobs/4400000002"] = _json(
        "greenhouse-examplesports-4400000002.json")
    meta = jd._from_ats(url)
    assert meta["api_company"] == "Example Sports Inc."
    assert "company" not in meta  # never re-judged against a tracked row


# --- identity: a shared ATS host never yields a company --------------------------

@pytest.mark.parametrize("url", [
    "https://example-co.bamboohr.com/careers/7",
    "https://example-labs.breezy.hr/p/0a1b2c3d4e5f-senior-platform-engineer",
    "https://example-works.homerun.co/platform-engineer/en_GB",
    "https://grnh.se/abc123",
    "https://join.examplecareers.com/gb/en/job/EXAMPLEGB00001EXTERNALENGB/Senior-Manager",
    "https://acme.teamtailor.com/jobs/12345-role",
    "https://acme.applytojob.com/apply/AbCdEf/Role",
    "https://acme.pinpointhq.com/postings/1",
])
def test_shared_ats_hosts_have_no_host_company(url):
    identity = server._manual_role_identity(url)
    assert identity is not None and identity["ats"] == "custom"
    assert identity["company"] == ""
    assert identity["job_id"].startswith("custom:")


@pytest.mark.parametrize(("url", "company"), [
    ("https://www.example-staffing.com.vn/job-detail/x/ref/jn-1", "Example Staffing"),
    ("https://www.acme.co.uk/jobs/1", "Acme"),
    ("https://careers.example-health.com/en/job/-/-/700/100000000001", "Example Health"),
])
def test_employer_domain_hint_survives_multi_part_cctlds(url, company):
    identity = server._manual_role_identity(url)
    assert identity["company"] == company != "Com"


def test_ashby_org_slug_may_be_a_registered_domain():
    identity = server._manual_role_identity(
        "https://jobs.ashbyhq.com/example-tax.com/33333333-2222-4333-8444-555555555555")
    assert identity["ats"] == "ashby"
    assert identity["company"] == "Example Tax"
    assert identity["job_id"] == "ashby:example-tax.com::33333333-2222-4333-8444-555555555555"
    for bad in ("https://jobs.ashbyhq.com/.evil/33333333", "https://jobs.ashbyhq.com/a..b/1",
                "https://jobs.ashbyhq.com/example-tax./1"):
        assert server._manual_role_identity(bad) is None


# --- review round 1: contradicting witnesses and redirected employer reads -----

def test_same_trailing_id_under_another_tenant_or_board_is_another_posting():
    same = jd._same_posting_identity
    assert not same("https://jobs.example.com/tenant-a/jobs/123456",
                    "https://jobs.example.com/tenant-b/jobs/123456")
    assert not same("https://jobs.example.com/en/job/a/700/100000000001",
                    "https://jobs.example.com/en/job/a/701/100000000001")
    assert not same("https://jobs.example.com/en/job/-/-/700/100000000001",
                    "https://jobs.example.com/fr/job/x/y/700/100000000001")
    assert not same("https://jobs.example.com:8443/en/job/-/-/700/100000000001",
                    "https://jobs.example.com/en/job/x/y/700/100000000001")
    assert same("https://jobs.example.com/en/job/-/-/700/100000000001?utm_medium=x",
                "https://jobs.example.com/en/job/x/y/700/100000000001")


def test_url_less_json_ld_does_not_bind_when_main_entity_points_elsewhere():
    html = ('<html><head><meta property="og:title" content="Senior Platform Engineer at Example Co"/>'
            '<script type="application/ld+json">{"@type":"JobPosting",'
            '"title":"Senior Platform Engineer","mainEntityOfPage":"https://jobs.example.com/p/other-9",'
            '"hiringOrganization":{"name":"Other Co"}}</script></head>'
            '<body><h1>Careers hub</h1></body></html>')
    meta = jd._posting_page_metadata(html, "https://jobs.example.com/p/this-1")
    assert meta["company"] != "Other Co"
    assert meta["title"] != "Senior Platform Engineer"


def test_bamboohr_employer_read_that_redirects_elsewhere_names_no_employer(web, monkeypatch):
    url = "https://example-co.bamboohr.com/careers/7"
    web.pages[url] = _html("example-bamboohr-7.html")
    web.apis["https://example-co.bamboohr.com/careers/7/detail"] = _json(
        "example-bamboohr-7-detail.json")
    # Same fetch, but the page redirected to another tenant's careers page.
    monkeypatch.setattr(jd, "_get", lambda u, headers: (
        _html("example-bamboohr-7.html"), "https://other-co.bamboohr.com/careers/7"))
    assert jd._site_name_of(url) == ""
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Staff Platform Engineer"
    assert "company" not in meta


def test_ashby_hosted_employer_read_that_redirects_elsewhere_names_no_employer(web, monkeypatch):
    url = "https://jobs.ashbyhq.com/example-tax.com/11111111-2222-4333-8444-555555555555"
    monkeypatch.setattr(jd, "_get", lambda u, headers: (
        _html("ashby-example-tax-hosted.html"),
        "https://jobs.ashbyhq.com/other-org/11111111-2222-4333-8444-555555555555"))
    assert jd.employer_for(url, {}) == ""
