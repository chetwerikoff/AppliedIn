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
    ("caribou-breezy.html",
     "https://caribou.breezy.hr/p/cc01a3937d39-senior-product-manager-ai",
     "Senior Product Manager, AI", "Caribou"),
    ("mozaik-homerun.html", "https://mozaik.homerun.co/delivery-manager-ai/en_GB",
     "Delivery Manager AI", "Mozaik"),
    ("pmi-phenom.html",
     "https://join.pmicareers.com/gb/en/job/PMIPMIGB35450EXTERNALENGB/"
     "Senior-Manager-Digital-AI-Agentic-Operations-Center",
     "Senior Manager Digital & AI (Agentic Operations Center)",
     "Philip Morris International"),
    ("mckesson-phenom.html",
     "https://careers.mckesson.com/en/job/-/-/733/103554483312?source=rd_linkedin",
     "Director, AI Automation & Agentic Solutions", "MCKESSON"),
    ("michaelpage-vn.html",
     "https://www.michaelpage.com.vn/job-detail/head-customer-delivery-ai-platform/"
     "ref/jn-112026-7147061",
     "Head of Customer Delivery (AI Platform)", "Michael Page Vietnam"),
    ("ashby-taxfix-hosted.html",
     "https://jobs.ashbyhq.com/taxfix.com/0ddec5b3-a847-4bd1-aedf-b7a2a466f7e8",
     "Head of Product, UK SME", "Taxfix"),
])
def test_page_metadata_prefers_posting_title_and_employer(fixture, url, title, company):
    meta = jd._posting_page_metadata(_html(fixture), url)
    assert meta == {"title": title, "company": company}


def test_hero_tagline_is_not_the_title_when_json_ld_has_one():
    html = _html("mckesson-phenom.html")
    assert "Tomorrow" in html  # the fixture really carries the hero tagline
    meta = jd._posting_page_metadata(
        html, "https://careers.mckesson.com/en/job/-/-/733/103554483312")
    assert "Tomorrow" not in meta["title"]
    assert meta["title"] == "Director, AI Automation & Agentic Solutions"


def test_role_summary_section_heading_is_not_the_title():
    html = _html("caribou-breezy.html")
    assert "Role Summary" in html
    meta = jd._posting_page_metadata(
        html, "https://caribou.breezy.hr/p/cc01a3937d39-senior-product-manager-ai")
    assert meta["title"] != "Role Summary"


def test_vendor_site_name_is_never_the_employer():
    html = ('<html><head><meta property="og:type" content="job"/>'
            '<meta property="og:title" content="Chief Product Officer"/>'
            '<meta property="og:site_name" content="BambooHR"/></head>'
            '<body><h1>Chief Product Officer</h1></body></html>')
    meta = jd._posting_page_metadata(html, "https://umo.bamboohr.com/careers/114")
    assert meta["company"] == ""
    assert meta["title"] == "Chief Product Officer"


@pytest.mark.parametrize(("name", "brand", "vendor"), [
    ("BambooHR", "bamboohr", True), ("Homerun Hiring Platform", "homerun", True),
    ("Breezy HR", "breezy", True), ("Pinpoint Games", "pinpointhq", False),
    ("UMO", "bamboohr", False), ("Mozaik", "homerun", False),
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
    url = "https://umo.bamboohr.com/careers/114"
    web.apis["https://umo.bamboohr.com/careers/114/detail"] = _json(
        "umo-bamboohr-114-detail.json")
    web.pages[url] = _html("umo-bamboohr-114.html")
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Chief Product Officer"
    assert meta["company"] == "UMO"
    assert meta["source_kind"] == "ats_html" and meta["source_url"] == url
    assert jd.matched_source_witness({"jd_url": url}, meta)


def test_bamboohr_read_never_names_the_vendor_as_employer(web):
    url = "https://umo.bamboohr.com/careers/114"
    web.apis["https://umo.bamboohr.com/careers/114/detail"] = _json(
        "umo-bamboohr-114-detail.json")
    web.pages[url] = ('<html><head><meta property="og:site_name" content="BambooHR"/>'
                      '</head><body></body></html>')
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Chief Product Officer"
    assert "company" not in meta


def test_bamboohr_closed_or_foreign_opening_is_not_accepted(web):
    url = "https://umo.bamboohr.com/careers/114"
    payload = _json("umo-bamboohr-114-detail.json")
    payload["result"]["jobOpening"]["jobOpeningShareUrl"] = "https://umo.bamboohr.com/careers/9"
    web.apis["https://umo.bamboohr.com/careers/114/detail"] = payload
    assert jd._from_new_ats(url) is None
    payload["result"]["jobOpening"]["jobOpeningShareUrl"] = url
    payload["result"]["jobOpening"]["jobOpeningStatus"] = "Closed"
    assert jd._from_new_ats(url) is None


def test_greenhouse_gh_jid_embed_resolves_job_title_and_employer(web):
    url = "https://www.dtone.com/careers/apply?gh_jid=8034456003"
    web.pages[url] = _html("dtone-careers-apply.html")
    web.apis["https://boards-api.greenhouse.io/v1/boards/dtone1/jobs/8034456003"] = _json(
        "greenhouse-dtone1-8034456003.json")
    meta = jd.fetch_jd_meta(url)
    assert meta["title"] == "Data Engineer Lead"  # not the page's "Job Application"
    assert meta["api_company"] == "DT One"
    assert meta["source_url"] == url and meta["source_kind"] == "ats_html"
    assert jd.employer_for(url, meta) == "DT One"
    assert jd.matched_source_witness({"jd_url": url}, meta)


def test_gh_jid_with_a_board_that_lacks_the_job_falls_back_to_the_page(web):
    url = "https://www.dtone.com/careers/apply?gh_jid=8210346003"  # closed job: API 404
    web.pages[url] = _html("dtone-careers-apply.html")
    meta = jd.fetch_jd_meta(url)
    assert meta["source_kind"] == "http_html"
    assert "api_company" not in meta


def test_gh_jid_on_a_page_that_names_no_board_makes_no_api_call(web):
    url = "https://www.example-co.com/careers/apply?gh_jid=8034456003"
    web.pages[url] = "<html><head></head><body><h1>Apply</h1></body></html>"
    jd.fetch_jd_meta(url)
    assert not any("greenhouse.io" in called for called in web.http.requested)


def test_ashby_custom_domain_resolves_org_slug_from_the_api(web):
    url = "https://careers.datasnipper.com/job-listing?ashby_jid=7eb3169a-0851-4531-a9bf-57d302a3aafd"
    web.pages[url] = _html("datasnipper-ashby-embed.html")
    # The page also embeds the domain-shaped slug: only the API-known org matches.
    web.apis["https://api.ashbyhq.com/posting-api/job-board/datasnipper"] = _json(
        "ashby-api-datasnipper.json")
    meta = jd.fetch_jd_meta(url)
    expected = _json("ashby-api-datasnipper.json")["jobs"][0]["title"]
    assert meta["title"] == expected
    assert meta["source_url"] == url
    assert meta["ashby_hosted_url"].startswith("https://jobs.ashbyhq.com/datasnipper/")
    assert "_ashby_metadata" not in meta and "_ashby_body_length" not in meta
    assert jd.matched_source_witness({"jd_url": url}, meta)


def test_ashby_employer_comes_from_the_hosted_page_json_ld(web):
    url = "https://jobs.ashbyhq.com/taxfix.com/0ddec5b3-a847-4bd1-aedf-b7a2a466f7e8"
    web.pages[url] = _html("ashby-taxfix-hosted.html")
    assert jd.employer_for(url, {}) == "Taxfix"
    assert jd.employer_for("https://jobs.lever.co/example-co/role-17", {}) == ""


def test_ashby_api_serves_the_dotted_org_slug(web):
    url = "https://jobs.ashbyhq.com/taxfix.com/0ddec5b3-a847-4bd1-aedf-b7a2a466f7e8"
    web.apis["https://api.ashbyhq.com/posting-api/job-board/taxfix.com"] = _json(
        "ashby-api-taxfix.com.json")
    meta = jd._from_ats(url)
    assert meta and meta["title"] == "Head of Product, UK SME"


def test_greenhouse_api_names_the_employer_apart_from_company(web):
    url = "https://job-boards.greenhouse.io/fanaticsinc/jobs/4457595009"
    web.apis["https://boards-api.greenhouse.io/v1/boards/fanaticsinc/jobs/4457595009"] = _json(
        "greenhouse-fanaticsinc-4457595009.json")
    meta = jd._from_ats(url)
    assert meta["api_company"] == "Fanatics Inc."
    assert "company" not in meta  # never re-judged against a tracked row


# --- identity: a shared ATS host never yields a company --------------------------

@pytest.mark.parametrize("url", [
    "https://umo.bamboohr.com/careers/114",
    "https://caribou.breezy.hr/p/cc01a3937d39-senior-product-manager-ai",
    "https://mozaik.homerun.co/delivery-manager-ai/en_GB",
    "https://grnh.se/abc123",
    "https://join.pmicareers.com/gb/en/job/PMIPMIGB35450EXTERNALENGB/Senior-Manager",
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
    ("https://www.michaelpage.com.vn/job-detail/x/ref/jn-1", "Michaelpage"),
    ("https://www.acme.co.uk/jobs/1", "Acme"),
    ("https://careers.mckesson.com/en/job/-/-/733/103554483312", "Mckesson"),
])
def test_employer_domain_hint_survives_multi_part_cctlds(url, company):
    identity = server._manual_role_identity(url)
    assert identity["company"] == company != "Com"


def test_ashby_org_slug_may_be_a_registered_domain():
    identity = server._manual_role_identity(
        "https://jobs.ashbyhq.com/taxfix.com/6e6c9d27-c276-4800-a636-2ba319590782")
    assert identity["ats"] == "ashby"
    assert identity["company"] == "Taxfix"
    assert identity["job_id"] == "ashby:taxfix.com::6e6c9d27-c276-4800-a636-2ba319590782"
    for bad in ("https://jobs.ashbyhq.com/.evil/6e6c9d27", "https://jobs.ashbyhq.com/a..b/1",
                "https://jobs.ashbyhq.com/taxfix./1"):
        assert server._manual_role_identity(bad) is None
