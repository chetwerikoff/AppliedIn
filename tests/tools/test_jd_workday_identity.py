"""Offline Workday detail binding for the live externalUrl and top-level employer shape."""

from __future__ import annotations

import pytest

from tools import jd

TITLE = "Synthetic Platform Engineer"
EMPLOYER = "Example Co"
OTHER_EMPLOYER = "Other Synthetic Co"
ROOT = "https://synthetic-tenant.wd3.myworkdayjobs.com"
URL = ROOT + "/External/job/Role_R-123456-1"
ENDPOINT = ROOT + "/wday/cxs/synthetic-tenant/External/job/Role_R-123456-1"
EXTERNAL = "/External/job/Role_R-123456-1"
US_URL = ROOT + "/External/job/US/Role_R-123456-1"
US_EXTERNAL = "/External/job/US/Role_R-123456-1"
US_ENDPOINT = ROOT + "/wday/cxs/synthetic-tenant/External/job/US/Role_R-123456-1"
TEXT = (
    "Build synthetic integrations, check independent posting records, and "
    "review offline identity evidence across example workflows. "
) * 4
HTML = f"<section><h2>Responsibilities</h2><p>{TEXT}</p></section>"

_UNSET = object()


class Response:
    def __init__(self, payload, url):
        self.payload = payload
        self.text = payload if isinstance(payload, str) else ""
        self.status_code = 200
        self.headers = {}
        self.url = url

    def json(self):
        return self.payload


class Client:
    def __init__(self, payload, seen, *, response_url=None):
        self.payload = payload
        self.seen = seen
        self.response_url = response_url

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def get(self, url):
        self.seen.append(url)
        response_url = url if self.response_url is None else self.response_url
        return Response(self.payload, str(response_url))


def live_payload(*, external_url=_UNSET, external_path=_UNSET, title=TITLE,
                 body=HTML, info_employer=_UNSET, company_name=_UNSET,
                 top_employer=_UNSET):
    record = {"jobReqId": "SYNTHETIC-REQ-9", "title": title,
              "jobDescription": body}
    for key, value in (
        ("externalUrl", external_url),
        ("externalPath", external_path),
        ("hiringOrganization", info_employer),
        ("companyName", company_name),
    ):
        if value is not _UNSET:
            record[key] = value
    payload = {"jobPostingInfo": record}
    if top_employer is not _UNSET:
        payload["hiringOrganization"] = top_employer
    return payload


def patch_api(monkeypatch, payload, *, response_url=None):
    seen = []
    monkeypatch.setattr(
        jd.httpx, "Client",
        lambda **_: Client(payload, seen, response_url=response_url))
    return seen


def forbid_page_and_browser(monkeypatch):
    monkeypatch.setattr(
        jd, "_get",
        lambda *_: pytest.fail("detail API read fell back to the HTML page"))
    monkeypatch.setattr(
        jd, "_from_chrome",
        lambda *_: pytest.fail("detail API read used the browser"))


def test_workday_external_url_only_live_shape_reads_detail_api(monkeypatch):
    payload = live_payload(external_url=URL,
                           top_employer={"name": EMPLOYER})
    seen = patch_api(monkeypatch, payload)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(URL)

    assert seen == [ENDPOINT]
    assert result["source_kind"] == "ats_html"
    assert result["source_url"] == URL
    assert result["title"] == TITLE
    assert "Build synthetic integrations" in result["text"]
    assert result["company"] == EMPLOYER
    assert result["native_record_identity"] == {
        "source_url": URL, "company": EMPLOYER, "title": TITLE}
    assert jd.pg.valid(result["text"], result["posting_guard"])
    assert jd.matched_source_witness({"jd_url": URL}, result)


@pytest.mark.parametrize(("request_url", "external_url", "endpoint"), [
    pytest.param(URL, ROOT + "/external/job/Role_R-123456-1", ENDPOINT,
                 id="site-letter-case"),
    pytest.param(ROOT + "/en-US/External/job/Role_R-123456-1", URL, ENDPOINT,
                 id="localized-request"),
    pytest.param(ROOT + "/en-US/External/job/Role_R-123456-1",
                 ROOT + "/en-US/External/job/Role_R-123456-1", ENDPOINT,
                 id="localized-both"),
    pytest.param(URL, ROOT + "/en-US/external/job/Role_R-123456-1", ENDPOINT,
                 id="localized-external-url"),
    pytest.param(URL, ROOT + ":443/External/job/Role_R-123456-1", ENDPOINT,
                 id="explicit-https-port"),
    pytest.param(US_URL, US_URL, US_ENDPOINT, id="location-segment"),
    pytest.param(URL + "?source=LinkedIn", URL, ENDPOINT, id="request-query"),
    pytest.param(URL + "#apply", URL, ENDPOINT, id="request-fragment"),
    pytest.param(URL + "?source=LinkedIn#apply",
                 ROOT + "/en-US/external/job/Role_R-123456-1?utm_source=synthetic",
                 ENDPOINT, id="request-query-and-fragment"),
])
def test_workday_external_url_binds_case_locale_query_fragment(
        monkeypatch, request_url, external_url, endpoint):
    payload = live_payload(external_url=external_url,
                           top_employer={"name": EMPLOYER})
    seen = patch_api(monkeypatch, payload)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(request_url)

    assert seen == [endpoint]
    assert result["source_url"] == request_url
    assert result["title"] == TITLE
    assert result["company"] == EMPLOYER
    assert result["native_record_identity"] == {
        "source_url": request_url, "company": EMPLOYER, "title": TITLE}
    assert jd.matched_source_witness({"jd_url": request_url}, result)


@pytest.mark.parametrize("with_path", [
    pytest.param(False, id="url-only"),
    pytest.param(True, id="next-to-matching-external-path"),
])
@pytest.mark.parametrize(("request_url", "request_external", "bad_url"), [
    pytest.param(
        URL, EXTERNAL,
        "https://other-synthetic-tenant.wd3.myworkdayjobs.com"
        "/External/job/Role_R-123456-1",
        id="other-host"),
    pytest.param(
        URL, EXTERNAL,
        ROOT + "/OtherSite/job/Role_R-123456-1",
        id="other-site"),
    pytest.param(
        US_URL, US_EXTERNAL,
        ROOT + "/External/job/CA/Role_R-123456-1",
        id="other-location"),
    pytest.param(
        URL, EXTERNAL,
        ROOT + "/External/job/OTHER-1",
        id="other-job-segment"),
    pytest.param(
        URL, EXTERNAL,
        "http://synthetic-tenant.wd3.myworkdayjobs.com/External/job/Role_R-123456-1",
        id="not-https"),
    pytest.param(
        URL, EXTERNAL,
        "https://user:pass@synthetic-tenant.wd3.myworkdayjobs.com"
        "/External/job/Role_R-123456-1",
        id="credentials"),
    pytest.param(
        URL, EXTERNAL,
        ROOT + ":444/External/job/Role_R-123456-1",
        id="other-port"),
    pytest.param(URL, EXTERNAL, "not a posting URL", id="malformed-text"),
    pytest.param(URL, EXTERNAL, "", id="malformed-empty"),
    pytest.param(
        URL, EXTERNAL,
        ROOT + "/External/job/Role_R-\t123456-1",
        id="malformed-embedded-tab"),
    pytest.param(
        URL, EXTERNAL,
        ROOT + "/External/job/../../Role_R-123456-1",
        id="malformed-traversal"),
    pytest.param(URL, EXTERNAL, ROOT + "/External/job", id="malformed-path"),
    pytest.param(URL, EXTERNAL, 123, id="malformed-non-string"),
])
def test_workday_rejects_foreign_or_malformed_external_url(
        monkeypatch, with_path, request_url, request_external, bad_url):
    payload = live_payload(
        external_url=bad_url,
        external_path=request_external if with_path else _UNSET,
        top_employer={"name": EMPLOYER})
    seen = patch_api(monkeypatch, payload)

    assert jd._from_new_ats(request_url) is None
    assert seen == [ROOT + "/wday/cxs/synthetic-tenant" + request_external]


@pytest.mark.parametrize(("external_path", "external_url"), [
    pytest.param("/External/job/OTHER-1", URL,
                 id="wrong-path-matching-url"),
    pytest.param("/external/job/Role_R-123456-1", URL,
                 id="path-case-mismatch-matching-url"),
    pytest.param(EXTERNAL, URL,
                 id="matching-both"),
])
def test_workday_external_path_and_external_url_must_both_bind(
        monkeypatch, external_path, external_url):
    payload = live_payload(external_path=external_path,
                           external_url=external_url,
                           top_employer={"name": EMPLOYER})
    seen = patch_api(monkeypatch, payload)

    result = jd._from_new_ats(URL)

    assert seen == [ENDPOINT]
    if external_path == EXTERNAL:
        assert result is not None
        assert result["native_record_identity"] == {
            "source_url": URL, "company": EMPLOYER, "title": TITLE}
    else:
        assert result is None


@pytest.mark.parametrize("fields", [
    {},
    {"externalPath": None},
    {"externalUrl": None},
    {"externalPath": None, "externalUrl": None},
])
def test_workday_rejects_missing_external_binding_fields(monkeypatch, fields):
    payload = live_payload(top_employer={"name": EMPLOYER})
    payload["jobPostingInfo"].update(fields)
    seen = patch_api(monkeypatch, payload)

    assert jd._from_new_ats(URL) is None
    assert seen == [ENDPOINT]


@pytest.mark.parametrize("fields", [
    {"external_url": URL},
    {"external_path": EXTERNAL},
])
def test_workday_wrong_response_endpoint_has_no_native_identity(monkeypatch, fields):
    payload = live_payload(top_employer={"name": EMPLOYER}, **fields)
    wrong_endpoint = ENDPOINT.replace("/External/", "/OtherSite/")
    seen = patch_api(monkeypatch, payload, response_url=wrong_endpoint)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(URL)

    assert seen == [ENDPOINT]
    assert result["source_kind"] == "ats_html"
    assert result["source_url"] == URL
    assert result["title"] == TITLE
    assert "Build synthetic integrations" in result["text"]
    assert "native_record_identity" not in result
    seen.clear()
    assert jd._from_new_ats(URL, manual_intake=True) is None
    assert seen == [ENDPOINT]


def test_workday_matching_external_path_accepts_top_level_employer(monkeypatch):
    payload = live_payload(external_path=EXTERNAL,
                           top_employer={"name": EMPLOYER})
    seen = patch_api(monkeypatch, payload)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(URL)

    assert seen == [ENDPOINT]
    assert result["title"] == TITLE
    assert result["company"] == EMPLOYER
    assert result["native_record_identity"] == {
        "source_url": URL, "company": EMPLOYER, "title": TITLE}


@pytest.mark.parametrize("fields", [
    pytest.param({"external_url": URL, "info_employer": {"name": EMPLOYER},
                  "top_employer": {"name": EMPLOYER}}, id="info-and-top-agree"),
    pytest.param({"external_url": URL, "info_employer": {"name": EMPLOYER},
                  "company_name": EMPLOYER,
                  "top_employer": {"name": EMPLOYER}}, id="all-fields-agree"),
    pytest.param({"external_path": EXTERNAL, "company_name": EMPLOYER,
                  "top_employer": {"name": EMPLOYER}}, id="path-and-company-name"),
])
def test_workday_agreeing_employer_fields_give_native_identity(monkeypatch, fields):
    payload = live_payload(**fields)
    seen = patch_api(monkeypatch, payload)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(URL)

    assert seen == [ENDPOINT]
    assert result["company"] == EMPLOYER
    assert result["native_record_identity"] == {
        "source_url": URL, "company": EMPLOYER, "title": TITLE}


@pytest.mark.parametrize("fields", [
    pytest.param({"external_url": URL, "info_employer": {"name": EMPLOYER},
                  "top_employer": {"name": OTHER_EMPLOYER}},
                 id="top-contradicts-info"),
    pytest.param({"external_url": URL, "info_employer": {"name": EMPLOYER},
                  "company_name": OTHER_EMPLOYER,
                  "top_employer": {"name": EMPLOYER}},
                 id="company-name-contradicts"),
    pytest.param({"external_url": URL, "info_employer": {"name": EMPLOYER},
                  "company_name": OTHER_EMPLOYER,
                  "top_employer": {"name": OTHER_EMPLOYER}},
                 id="top-and-company-contradict-info"),
    pytest.param({"external_url": URL, "info_employer": {"name": EMPLOYER},
                  "company_name": EMPLOYER,
                  "top_employer": {"name": OTHER_EMPLOYER}},
                 id="top-contradicts-two-matching"),
])
def test_workday_contradicting_employer_names_give_no_native_identity(
        monkeypatch, fields):
    payload = live_payload(**fields)
    seen = patch_api(monkeypatch, payload)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(URL)

    assert seen == [ENDPOINT]
    assert result["source_kind"] == "ats_html"
    assert result["title"] == TITLE
    assert "Build synthetic integrations" in result["text"]
    assert "native_record_identity" not in result


@pytest.mark.parametrize("fields", [
    pytest.param({"external_url": URL}, id="no-employer-field"),
    pytest.param({"external_url": URL, "top_employer": None},
                 id="null-top-employer"),
    pytest.param({"external_url": URL, "top_employer": {"name": ""}},
                 id="empty-top-employer"),
    pytest.param({"external_url": URL, "top_employer": "Example Co"},
                 id="top-employer-not-an-object"),
    pytest.param(
        {"external_url": URL, "top_employer": {"name": {"name": EMPLOYER}}},
        id="nested-object-top-employer"),
    pytest.param({"external_url": URL, "info_employer": None},
                 id="null-info-employer"),
    pytest.param({"external_path": EXTERNAL},
                 id="path-without-employer"),
])
def test_workday_missing_usable_employer_gives_no_native_identity(monkeypatch, fields):
    payload = live_payload(**fields)
    seen = patch_api(monkeypatch, payload)
    forbid_page_and_browser(monkeypatch)

    result = jd.fetch_jd_meta(URL)

    assert seen == [ENDPOINT]
    assert result["source_kind"] == "ats_html"
    assert result["title"] == TITLE
    assert "Build synthetic integrations" in result["text"]
    assert "native_record_identity" not in result


@pytest.mark.parametrize("url", [
    "https://apply.workable.com/example-co/j/ABC123?x=1",
    "https://example-co.eightfold.ai/careers/job/123#frag",
    "https://example-co.jobs.personio.com/job/123?x=1",
    "https://jobs.smartrecruiters.com/example-co/123-role#frag",
    "https://example-co.bamboohr.com/careers/7?x=1",
])
def test_other_vendors_still_reject_query_and_fragment(url):
    assert jd._api_url(url) is None
