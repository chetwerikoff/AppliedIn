"""Read a posting: its title, and the text the tailor works from."""

from __future__ import annotations

import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx
import tldextract

from core.logging import get_logger
from tools import posting_guard as pg

log = get_logger(__name__)

_OFFLINE_TLD = tldextract.TLDExtract(suffix_list_urls=())


class PostingReadUnavailable(RuntimeError):
    """The reader failed before it could establish what is on the page."""


class BrowserPostingBatchReport(dict):
    """In-process BrowserSkill evidence, not a model-generated JSON report."""


# The one list of failures local to a single page. Each has the three-attempt
# limit; a shared outage (daemon, extension, configuration, quota) stays out.
_NAMED_POSTING_READ_FAILURES = frozenset({
    "BrowserSkill operation unavailable: posting text was truncated",
    "BrowserSkill operation unavailable: posting did not finish loading",
    "BrowserSkill operation unavailable: posting source changed",
    "Browser posting source changed",
    "BrowserSkill posting observation changed; retry this posting",
    "BrowserSkill operation unavailable: Workday JD container is empty",
})


def named_posting_read_failure(reason: str) -> bool:
    return reason in _NAMED_POSTING_READ_FAILURES


def persisted_named_posting_read_failure(detail: object) -> bool:
    # Older rows persisted the exact adapter reason inside this fixed envelope.
    return isinstance(detail, str) and any(
        detail.startswith(f"Posting reader unavailable: {reason}. Attempt ")
        for reason in _NAMED_POSTING_READ_FAILURES)


_JD_FLOOR = 80
_JD_NOISE = ("something went wrong", "page not found", "access denied", "enable javascript")


def _unreadable(jd_text: str) -> bool:
    """Too little to tailor from: a transient read, never a terminal JD.

    The floor is intentionally low so legitimate short postings still pass.
    """
    t = " ".join((jd_text or "").lower().split())
    if len(t) < _JD_FLOOR:
        return True
    return any(n in t for n in _JD_NOISE) and len(t) < 400


# A shared CLI outage must not launch another session for every row in a sweep.
# HTTP/ATS reads still run; only the browser reader backs off for five minutes.
_browser_retry: tuple[float, str] = (0, "")


def _check_browser_reader() -> None:
    if _browser_retry[0] > time.monotonic():
        raise PostingReadUnavailable(_browser_retry[1])


def _note_browser_problem(problem: str) -> None:
    from tools.browser_runtime import is_infrastructure

    global _browser_retry
    # Only a shared CLI/daemon/profile/configuration fault can pause other
    # postings. A structured page race is classified at the adapter; generic
    # operation failures, malformed reports and unreadable JDs prove no outage.
    shared_browser = problem.startswith((
        "BrowserSkill unavailable:", "BrowserSkill configuration unavailable:",
        "Browser configuration unavailable:",
    )) or problem in {
        "BrowserSkill operation unavailable: daemon_unavailable",
        "BrowserSkill operation unavailable: daemon_disconnected",
    }
    other_engine = (not problem.startswith(("BrowserSkill", "Browser configuration"))
                    and is_infrastructure(problem))
    if shared_browser or other_engine:
        _browser_retry = (time.monotonic() + 300, problem)

_TAG_RX = re.compile(r"<(script|style|noscript)\b.*?</\1>", re.S | re.I)
_H1_RX = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
_SPLIT_RX = re.compile(r"\s[|\-–—]\s|\s+at\s+")
_ATS_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
_WORKABLE_LOCK = threading.Lock()
_WORKABLE_NEXT_START = 0.0
_WORKABLE_CLOCK = time.monotonic
_WORKABLE_SLEEP = time.sleep
_WORKABLE_WALL_CLOCK = time.time


def _stop_on_challenge(response) -> None:
    """A Workday bot check ends the intake: no further request, no browser."""
    if response.headers.get("cf-mitigated") == "challenge":
        raise PostingReadUnavailable("Workday answered with a challenge check")


def _api_url(url: str):
    """Return only a fixed, vendor-derived API destination for known posting shapes."""
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        if (p.scheme != "https" or p.username is not None or p.password is not None
                or p.port not in (None, 443)
                or "%" in p.path or "\\" in p.path or "//" in p.path):
            return None
        parts = p.path.strip("/").split("/")
        if any(not token or token in {".", ".."} for token in parts):
            return None
        if host.endswith(".myworkdayjobs.com"):
            # Workday links often carry tracking queries or anchors; the
            # fixed CXS endpoint never receives them and keeps the source URL.
            tenant, dot, region = host.partition(".")
            if not dot or not re.fullmatch(r"wd\d+", region.removesuffix(".myworkdayjobs.com")):
                return None
            region = host[len(tenant) + 1:].removesuffix(".myworkdayjobs.com")
            locale = None
            if len(parts) in (4, 5) and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
                locale, parts = parts[0], parts[1:]
            if (len(parts) not in (3, 4) or parts[1] != "job" or
                    not all(_ATS_TOKEN.fullmatch(x) for x in [tenant, *parts])):
                return None
            site = parts[0]
            external = "/" + "/".join(parts)
            return ("workday", url, external,
                    (f"https://{tenant}.{region}.myworkdayjobs.com/"
                     f"wday/cxs/{tenant}/{site}/job/" + "/".join(parts[2:])),
                    {"tenant": tenant, "site": site, "external": external, "locale": locale})
        if p.query or p.fragment:
            return None
        if host.endswith(".bamboohr.com") and host.count(".") == 2:
            tenant = host.removesuffix(".bamboohr.com")
            if (not _ATS_TOKEN.fullmatch(tenant) or len(parts) != 2
                    or parts[0] != "careers" or not parts[1].isdigit()):
                return None
            return ("bamboohr", url, "", f"https://{host}/careers/{parts[1]}/detail",
                    {"tenant": tenant, "id": parts[1]})
        if host == "apply.workable.com":
            if (len(parts) != 3 or parts[1] != "j"
                    or not all(_ATS_TOKEN.fullmatch(x) for x in parts)):
                return None
            account, _, code = parts
            return ("workable", url, "", "https://apply.workable.com/api/v1/widget/accounts/"
                    f"{account}?details=true", {"account": account, "code": code})
        if host.endswith(".eightfold.ai"):
            tenant = host.removesuffix(".eightfold.ai")
            if (not _ATS_TOKEN.fullmatch(tenant) or len(parts) != 3
                    or parts[:2] != ["careers", "job"] or not _ATS_TOKEN.fullmatch(parts[2])):
                return None
            return ("eightfold", url, "", f"https://{host}/api/apply/v2/jobs/{parts[2]}",
                    {"tenant": tenant, "id": parts[2]})
        for suffix in (".jobs.personio.de", ".jobs.personio.com"):
            if host.endswith(suffix):
                org = host[:-len(suffix)]
                if (not _ATS_TOKEN.fullmatch(org) or len(parts) != 2 or parts[0] != "job"
                        or not parts[1].isdigit()):
                    return None
                return ("personio", url, "", f"https://{host}/xml",
                        {"org": org, "id": parts[1]})
        if host == "jobs.smartrecruiters.com":
            if len(parts) != 2 or not _ATS_TOKEN.fullmatch(parts[0]):
                return None
            posting_id = parts[1].split("-", 1)[0]
            if not _ATS_TOKEN.fullmatch(posting_id):
                return None
            company = parts[0]
            return ("smartrecruiters", url, "",
                    f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{posting_id}",
                    {"company": company, "id": posting_id})
    except (ValueError, IndexError):
        return None
    return None


def _workday_external_url_binds(candidate: object, requested: str,
                                external: str) -> bool:
    """An externalUrl may bind only the requested Workday posting."""
    if not isinstance(candidate, str) or not _valid_reader_url(candidate):
        return False
    parsed = _api_url(candidate)
    if parsed is None or parsed[0] != "workday":
        return False
    try:
        if ((urlsplit(candidate).hostname or "").lower()
                != (urlsplit(requested).hostname or "").lower()):
            return False
    except ValueError:
        return False
    candidate_parts = parsed[2].strip("/").split("/")
    requested_parts = external.strip("/").split("/")
    return (bool(candidate_parts) and bool(requested_parts)
            and len(candidate_parts) == len(requested_parts)
            and candidate_parts[0].casefold() == requested_parts[0].casefold()
            and candidate_parts[1:] == requested_parts[1:])


def _workable_start(deadline: float) -> bool:
    """Serialize only Workable start reservations; queued calls share the caller budget."""
    global _WORKABLE_NEXT_START
    remaining = deadline - _WORKABLE_CLOCK()
    if remaining <= 0 or not _WORKABLE_LOCK.acquire(timeout=remaining):
        return False
    try:
        now = _WORKABLE_CLOCK()
        start = max(now, _WORKABLE_NEXT_START)
        delay = start - now
        if start >= deadline:
            return False
        if delay:
            _WORKABLE_SLEEP(delay)
        now = _WORKABLE_CLOCK()
        if now >= deadline:
            return False
        _WORKABLE_NEXT_START = now + 1.5
        return True
    finally:
        _WORKABLE_LOCK.release()


def _retry_after(value: str | None, now: float) -> float:
    if value is None:
        return 2.0
    if re.fullmatch(r"\d+(?:\.\d+)?", value.strip()):
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return 2.0
        return max(0.0, (date - datetime.fromtimestamp(now, UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 2.0


def _workable_request(endpoint: str):
    deadline = _WORKABLE_CLOCK() + 15.0
    for attempt in range(2):
        if not _workable_start(deadline):
            return None
        remaining = deadline - _WORKABLE_CLOCK()
        if remaining <= 0:
            return None
        try:
            with httpx.Client(timeout=min(8.0, remaining), follow_redirects=False) as client:
                response = client.get(endpoint)
        except (httpx.HTTPError, TimeoutError):
            return None
        if response.status_code == 429 and attempt == 0:
            delay = _retry_after(response.headers.get("Retry-After"), _WORKABLE_WALL_CLOCK())
            if delay > 4 or _WORKABLE_CLOCK() + delay >= deadline:
                return None
            _WORKABLE_SLEEP(delay)
            continue
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except (ValueError, TypeError):
            return None
    return None


def _html_piece(value: object) -> bool:
    return isinstance(value, str) and bool(re.search(r"<[a-z][^>]*>", value, re.I))


def _api_incomplete(value: object) -> bool:
    """An API's own partial-content evidence cannot become a complete HTML witness."""
    if isinstance(value, list):
        return any(_api_incomplete(item) for item in value)
    if not isinstance(value, dict):
        return False
    for raw_key, field in value.items():
        if not isinstance(raw_key, str):
            continue
        key = raw_key.replace("_", "").replace("-", "").lower()
        if key in {"truncated", "istruncated", "partial", "ispartial",
                   "incomplete", "isincomplete", "hasmore", "hasnext",
                   "hasnextpage", "hasmorepages", "hasmoresections"} and field:
            return True
        if key in {"complete", "iscomplete", "responsecomplete", "sectionscomplete",
                   "descriptioncomplete", "contentcomplete"} and field is False:
            return True
        if key in {"pagination", "paging", "pageinfo", "nextpage", "nextcursor",
                   "nextpagetoken", "continuationtoken", "missingsections",
                   "missingrequiredsections", "omittedsections"} and field:
            return True
    required = value.get("requiredSections", value.get("required_sections"))
    if isinstance(required, list) and required:
        sections = value.get("sections")
        if not isinstance(sections, dict):
            return True
        for name in required:
            section = sections.get(name) if isinstance(name, str) else None
            content = section.get("text") if isinstance(section, dict) else section
            if not _html_piece(content):
                return True
    return any(_api_incomplete(item) for item in value.values())


def _api_meta(url: str, title: str, fragments: list[str], *, company: object = None) -> dict | None:
    """Accept only complete native HTML; the normal guard owns all safety decisions."""
    if not title or not fragments or not all(_html_piece(x) for x in fragments):
        return None
    text = "\n".join(_text(fragment) for fragment in fragments if fragment.strip())
    if not text.strip():
        return None
    result = _guarded(title, text, html_variants=fragments, source_required=True,
                      source_complete=True)
    result.update(source_kind="ats_html", source_url=url)
    if employer := _employer_name(company):
        result["company"] = employer
    if (not pg.valid(result["text"], result["posting_guard"])
            or result["posting_guard"].get("source_verified") is not True
            or "source_html_unavailable" in result["posting_guard"].get("reasons", [])
            or not matched_source_witness({"jd_url": url}, result)):
        return None
    return result


def _workable_candidate_matches(candidate: object, account: str, code: str) -> bool:
    """A supplied link may be the account form or Workable's tenantless shortlink."""
    try:
        p = urlsplit(str(candidate))
        if p.scheme != "https" or p.hostname != "apply.workable.com":
            return False
        path = p.path.rstrip("/")
        return path in {f"/{account}/j/{code}", f"/j/{code}"}
    except ValueError:
        return False


def _workable_detail_fallback(url: str) -> dict | None:
    """Read a complete bound detail only for manual intake after a widget miss."""
    parsed = _api_url(url)
    if not parsed or parsed[0] != "workable":
        return None
    account, code = parsed[4]["account"], parsed[4]["code"]
    root = "https://apply.workable.com/api"
    account_record = _workable_request(f"{root}/v1/accounts/{account}")
    if not isinstance(account_record, dict):
        return None
    uid, name = account_record.get("uid"), account_record.get("name")
    if (not isinstance(uid, str) or not uid
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uid)
            or not isinstance(name, str) or not _employer_name(name)):
        return None
    job = _workable_request(f"{root}/v2/accounts/{account}/jobs/{code}")
    if (not isinstance(job, dict) or _api_incomplete(job)
            or job.get("accountUid") != uid or job.get("shortcode") != code
            or not isinstance(job.get("title"), str) or not job["title"].strip()
            or not isinstance(job.get("description"), str)):
        return None
    for field in ("url", "application_url", "shortlink", "applicationUrl"):
        candidate = job.get(field)
        if candidate is not None and candidate != "":
            if (not isinstance(candidate, str) or not _valid_reader_url(candidate)
                    or not _workable_candidate_matches(candidate, account, code)):
                return None
    result = _api_meta(url, job["title"], [job["description"]], company=name)
    if result is None:
        return None
    guard = result["posting_guard"]
    # A valid guard is not sufficient for native identity: hidden retained
    # content must not authorize intake. Let the independent page reader try.
    if (guard.get("source_verified") is not True
            or "hidden_text_retained" in guard.get("reasons", [])):
        return None
    # Keep verified removals terminal at the existing server check, but a
    # loading/error shell must not preempt an independently readable page.
    if _unreadable(result["text"]) and not is_removal_notice(result["text"]):
        return None
    result["native_record_identity"] = {
        "source_url": url, "company": _employer_name(name), "title": job["title"],
        "workable_detail_fallback": True,
    }
    return result


def _workable_intake_identity(url: str, meta: dict) -> dict:
    """Bind the optional account/job pair to a guarded native widget read.

    Ordinary JD reads stay single-request; missing identity is not a read
    failure. The fixed endpoints and no-redirect transport bind the tenant.
    """
    parsed = _api_url(url)
    guard = meta.get("posting_guard")
    if (not parsed or parsed[0] != "workable"
            or meta.get("source_kind") != "ats_html"
            or not isinstance(guard, dict)
            or guard.get("source_verified") is not True
            or "hidden_text_retained" in guard.get("reasons", [])
            or not matched_source_witness({"jd_url": url}, meta)):
        return {}
    account, code = parsed[4]["account"], parsed[4]["code"]
    root = "https://apply.workable.com/api"
    account_record = _workable_request(f"{root}/v1/accounts/{account}")
    if not isinstance(account_record, dict):
        return {}
    uid, name = account_record.get("uid"), account_record.get("name")
    if (not isinstance(uid, str) or not uid
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uid)
            or not isinstance(name, str) or not _employer_name(name)):
        return {}
    job = _workable_request(f"{root}/v2/accounts/{account}/jobs/{code}")
    if (not isinstance(job, dict) or job.get("accountUid") != uid
            or job.get("shortcode") != code
            or not isinstance(job.get("title"), str) or not job["title"].strip()):
        return {}
    for field in ("url", "application_url", "shortlink", "applicationUrl"):
        candidate = job.get(field)
        if candidate is not None and candidate != "":
            if (not isinstance(candidate, str) or not _valid_reader_url(candidate)
                    or not _workable_candidate_matches(candidate, account, code)):
                return {}
    return {"source_url": url, "company": _employer_name(name), "title": job["title"]}


def _site_name_of(url: str) -> str:
    """The page's own og:site_name, unless it only brands the ATS vendor."""
    read = _get(url, {})
    # A redirect to another page is not this posting's employer evidence.
    if read is None or not _same_posting_url(url, read[1]):
        return ""
    parser = _JobHTMLIdentity()
    try:
        parser.feed(read[0])
        parser.close()
    except (ValueError, AssertionError):
        return ""
    name = _employer_name(parser.meta.get("og:site_name"))
    return "" if _vendor_site_name(name, _OFFLINE_TLD(urlsplit(url).hostname or "").domain.casefold()) else name


def _smartrecruiters_oneclick_parts(url: str) -> tuple[str, str] | None:
    """Parse only the exact one-click publication-link shape; ignore tracking query."""
    try:
        p = urlsplit(url)
        if (p.scheme != "https" or p.hostname != "jobs.smartrecruiters.com"
                or p.username is not None or p.password is not None
                or p.port not in (None, 443) or p.fragment
                or "%" in p.path or "\\" in p.path or "//" in p.path):
            return None
        path = p.path.strip("/")
        parts = path.split("/") if path else []
        if (len(parts) not in (5, 6)
                or parts[:2] != ["oneclick-ui", "company"]
                or parts[3] != "publication"
                or not _ATS_TOKEN.fullmatch(parts[2])
                or not re.fullmatch(
                    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                    parts[4])
                or (len(parts) == 6 and parts[5] != "screening")):
            return None
    except ValueError:
        return None
    return parts[2], parts[4]


def _smartrecruiters_record(payload: object, company: str, *,
                            record_id: str = "",
                            publication_uuid: str = "") -> dict | None:
    """Validate record-owned identity independent of URL slug or caller input."""
    if not isinstance(payload, dict):
        return None
    raw_id = payload.get("id")
    if (isinstance(raw_id, bool) or not isinstance(raw_id, (str, int))
            or not _ATS_TOKEN.fullmatch(str(raw_id))):
        return None
    rid = str(raw_id)
    if record_id and rid != record_id:
        return None
    if publication_uuid:
        uuid = payload.get("uuid")
        if not isinstance(uuid, str) or uuid != publication_uuid:
            return None
    if payload.get("active") is not True:
        return None
    company_record = payload.get("company")
    if (not isinstance(company_record, dict)
            or company_record.get("identifier") != company):
        return None
    company_name, title = _posting_identity_pair(
        company_record.get("name"), payload.get("name"))
    if not company_name or not title:
        return None
    canonical = payload.get("postingUrl")
    if not isinstance(canonical, str):
        return None
    parsed = _api_url(canonical)
    if (not parsed or parsed[0] != "smartrecruiters"
            or parsed[4].get("company") != company
            or parsed[4].get("id") != rid):
        return None
    return {"id": rid, "company": company_name, "title": title,
            "posting_url": canonical}


def _smartrecruiters_canonical_url(url: str) -> str:
    """Resolve a one-click publication link before any existing-role lookup."""
    oneclick = _smartrecruiters_oneclick_parts(url)
    if oneclick is None:
        return url
    company, publication = oneclick
    endpoint = (f"https://api.smartrecruiters.com/v1/companies/{company}"
                f"/postings/{publication}")
    try:
        with httpx.Client(timeout=8, follow_redirects=False) as client:
            response = client.get(endpoint)
        if response.status_code != 200:
            return url
        try:
            bound = _same_posting_url(endpoint, str(response.url))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            bound = False
        if not bound:
            return url
        payload = response.json()
    except (httpx.HTTPError, ValueError, TypeError):
        return url
    if _api_incomplete(payload):
        return url
    record = _smartrecruiters_record(payload, company,
                                     publication_uuid=publication)
    if record is None:
        return url
    return record["posting_url"]


def _from_new_ats(url: str, *, manual_intake: bool = False) -> dict | None:
    parsed = _api_url(url)
    if parsed is None:
        return None
    vendor, original, external, endpoint, identity = parsed
    if vendor == "workable":
        payload = _workable_request(endpoint)
    else:
        try:
            with httpx.Client(timeout=8, follow_redirects=False) as client:
                response = client.get(endpoint)
            if manual_intake and vendor == "workday":
                _stop_on_challenge(response)
            if response.status_code != 200:
                return None
            payload = response.json() if vendor != "personio" else response.text
        except (httpx.HTTPError, ValueError, TypeError):
            return None
    try:
        # The native detail/widget must not declare missing, truncated, or paginated
        # role material before its HTML can be marked as verified source.
        if vendor != "personio" and _api_incomplete(payload):
            return None
        if vendor == "workday":
            info = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
            if not isinstance(info, dict):
                return None
            external_path = info.get("externalPath")
            external_url = info.get("externalUrl")
            if external_path is None and external_url is None:
                return None
            if external_path is not None and external_path != external:
                return None
            if (external_url is not None
                    and not _workday_external_url_binds(external_url, original, external)):
                return None
            body = info.get("jobDescription")
            fragments = [body] if isinstance(body, str) else []
            # The fixed endpoint plus a matching externalPath or externalUrl
            # binds the record. A Workday URL's slug is not necessarily its
            # separate jobReqId. The current URL grammar exposes no independent
            # requisition ID.
            try:
                bound = str(response.url) == endpoint
            except (AttributeError, RuntimeError, TypeError, ValueError):
                bound = False
            if manual_intake and not bound:
                # A stamped request URL cannot verify a foreign detail body.
                return None
            top_employer = payload.get("hiringOrganization")
            top_company = (top_employer.get("name")
                           if isinstance(top_employer, dict) else None)
            if not isinstance(top_company, str):
                top_company = None
            candidates = (info.get("hiringOrganization"), info.get("companyName"),
                          top_company)
            company = next((name for value in candidates
                            if (name := _employer_name(value))), "")
            result = _api_meta(original, str(info.get("title") or ""), fragments,
                               company=company)
            if (result is not None and bound
                    and "hidden_text_retained" not in result["posting_guard"].get("reasons", [])
                    and not _unreadable(result["text"])
                    and not is_removal_notice(result["text"])):
                # Posting-owned fields, including the top-level employer.
                # Contradictory usable employer names are not a complete witness.
                pairs = [_posting_identity_pair(value, info.get("title"))
                         for value in candidates]
                pairs = [pair for pair in pairs if all(pair)]
                if pairs and all(pair[0].casefold() == pairs[0][0].casefold()
                                 for pair in pairs):
                    company_name, title = pairs[0]
                    result["native_record_identity"] = {
                        "source_url": original, "company": company_name, "title": title}
            return result
        if vendor == "bamboohr":
            opening = ((payload.get("result") or {}).get("jobOpening")
                       if isinstance(payload, dict) else None)
            if not isinstance(opening, dict):
                return None
            share = urlsplit(str(opening.get("jobOpeningShareUrl") or ""))
            if (opening.get("jobOpeningStatus") != "Open" or share.scheme != "https"
                    or share.hostname != urlsplit(original).hostname
                    or share.path.rstrip("/") != f"/careers/{identity['id']}"):
                return None
            body = opening.get("description")
            # The detail JSON names the role, never the employer: that comes from
            # the careers page's own og:site_name, read once for a verified body.
            return _api_meta(original, str(opening.get("jobOpeningName") or ""),
                             [body] if isinstance(body, str) else [],
                             company=_site_name_of(original))
        if vendor == "workable":
            jobs = payload.get("jobs") if isinstance(payload, dict) else None
            matches = [j for j in jobs or [] if isinstance(j, dict)
                       and str(j.get("shortcode") or "") == identity["code"]]
            if len(matches) != 1:
                return None
            job = matches[0]
            for candidate in (job.get("url"), job.get("application_url"), job.get("shortlink")):
                if candidate and not _workable_candidate_matches(
                        candidate, identity["account"], identity["code"]):
                    return None
            description = job.get("description")
            return _api_meta(original, str(job.get("title") or ""),
                             [description] if isinstance(description, str) else [],
                             company=job.get("company"))
        if vendor == "eightfold":
            if not isinstance(payload, dict) or str(payload.get("id") or "") != identity["id"]:
                return None
            canonical = payload.get("canonicalPositionUrl")
            if canonical:
                p = urlsplit(str(canonical))
                expected_host = f"{identity['tenant']}.eightfold.ai"
                expected_path = f"/careers/job/{identity['id']}"
                if (p.scheme != "https" or p.hostname != expected_host
                        or p.path.rstrip("/") != expected_path):
                    return None
            description = payload.get("job_description")
            return _api_meta(original, str(payload.get("title") or ""),
                             [description] if isinstance(description, str) else [],
                             company=payload.get("hiringOrganization"))
        if vendor == "personio":
            root = ET.fromstring(payload or "")
            if root.tag != "workzag-jobs":
                return None
            positions = root.findall("position")
            matches = [p for p in positions
                       if (p.get("id") or p.findtext("id") or "").strip() == identity["id"]]
            if len(matches) != 1:
                return None
            position = matches[0]
            # A flat <description> may be a shared intro; without the declared
            # jobDescriptions list its completeness is unobservable, so miss.
            sections = position.findall(".//jobDescriptions/*")
            fragments = [x.text if x.text and x.text.strip() else
                         next((child.text for child in x if child.text), "")
                         for x in sections]
            return _api_meta(original, position.findtext("name") or "", fragments)
        if vendor == "smartrecruiters":
            record = _smartrecruiters_record(payload, identity["company"],
                                             record_id=identity["id"])
            if record is None:
                return None
            try:
                bound = _same_posting_url(endpoint, str(response.url))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                bound = False
            if not bound:
                return None
            sections = payload.get("jobAd", {}).get("sections", {})
            required = sections.get("jobDescription", {}).get("text")
            if not _html_piece(required):
                return None
            fragments = [required]
            for key in ("qualifications", "additionalInformation"):
                value = sections.get(key, {}).get("text")
                if value:
                    fragments.append(value)
            result = _api_meta(original, record["title"], fragments,
                               company=payload.get("company"))
            if result is None:
                return None
            guard = result["posting_guard"]
            if (guard.get("source_verified") is True
                    and "hidden_text_retained" not in guard.get("reasons", [])):
                result["native_record_identity"] = {
                    "source_url": original,
                    "company": record["company"],
                    "title": record["title"],
                }
            return result
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, ET.ParseError):
        return None
    return None


def _text(html: str) -> str:
    """Visible text, near enough for a language model to read."""
    html = _TAG_RX.sub(" ", html)
    html = re.sub(r"<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
                .replace("&quot;", '"'))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _guarded(title: str, text: str, *, html_variants=(),
             source_required: bool = False, normalize_terminal: bool = False,
             source_complete: bool = True) -> dict:
    # Source-aware ATS/HTTP metadata has always been normalized. Keep the
    # normalization inside the analyzer so its generation binds exact bytes.
    inspected = pg.analyze(text, html_variants=html_variants,
                           source_required=source_required,
                           strip_trailing=source_required or normalize_terminal,
                           source_complete=source_complete)
    cleaned_title = pg.analyze(title)["text"][:90]
    return {"title": cleaned_title, **inspected}


def _valid_reader_url(value: object) -> bool:
    """Only complete, non-ambiguous HTTP(S) addresses may reach a reader."""
    if (not isinstance(value, str) or not value
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127
                   or ch == "\\" for ch in value)):
        return False
    try:
        p = urlsplit(value)
        return (p.scheme in {"http", "https"} and bool(p.netloc)
                and bool(p.hostname) and p.username is None
                and p.password is None and p.port != 0
                and not p.hostname.endswith(".")
                and not any(ch in p.hostname for ch in "%<>^`{|}"))
    except ValueError:
        return False


_BANNER_HINT = re.compile(
    r"(?:^|[\s_-])(?:hero|banner|masthead|site-header)(?:$|[\s_-])", re.I,
)
_HTML_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _JobHTMLIdentity(HTMLParser):
    """Capture only HTML-authored canonical and JobPosting JSON-LD witnesses."""

    def __init__(self) -> None:
        super().__init__()
        self.canonicals: list[str] = []
        self.page_witnesses: list[str] = []
        self.structured: list[str] = []
        self.page_structured: list[str] = []
        self._ld: list[str] | None = None
        self._ld_in_template = False
        self._template_depth = 0
        self.title = ""
        self._title: list[str] | None = None
        self.meta: dict[str, str] = {}
        self.headings: list[tuple[str, str, str, bool]] = []
        self._heading: list[str] | None = None
        self._heading_tag = ""
        self._heading_hint = ""
        self._heading_in_banner = False
        self._ancestors: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "template":
            self._template_depth += 1
        if tag == "link" and "canonical" in (fields.get("rel") or "").lower().split():
            href = fields.get("href") or ""
            self.canonicals.append(href)
            if href and not self._template_depth:
                self.page_witnesses.append(href)
        if tag == "script" and (fields.get("type") or "").lower() == "application/ld+json":
            self._ld = []
            self._ld_in_template = self._template_depth > 0
        if tag == "title" and self._title is None and not self.title:
            self._title = []
        if tag == "meta":
            key = (fields.get("property") or fields.get("name") or "").lower()
            if key == "og:url":
                content = fields.get("content") or ""
                if content and not self._template_depth:
                    self.page_witnesses.append(content)
            if key in {"og:title", "og:site_name", "og:type"}:
                self.meta[key] = fields.get("content") or ""
        if tag in {"h1", "h2", "h3"} and self._heading is None:
            self._heading = []
            self._heading_tag = tag
            self._heading_hint = (fields.get("class") or "") + " " + (fields.get("id") or "")
            self._heading_in_banner = any(marked for _, marked in self._ancestors)
        if tag not in _HTML_VOID_TAGS:
            hint = (fields.get("class") or "") + " " + (fields.get("id") or "")
            self._ancestors.append((tag, bool(_BANNER_HINT.search(hint))))

    def handle_data(self, data: str) -> None:
        if self._ld is not None:
            self._ld.append(data)
        if self._title is not None:
            self._title.append(data)
        if self._heading is not None:
            self._heading.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._ld is not None:
            raw = "".join(self._ld)
            self.structured.append(raw)
            if not self._ld_in_template:
                self.page_structured.append(raw)
            self._ld = None
            self._ld_in_template = False
        if tag == "template" and self._template_depth > 0:
            self._template_depth -= 1
        if tag == "title" and self._title is not None:
            self.title = " ".join("".join(self._title).split())
            self._title = None
        if tag == self._heading_tag and self._heading is not None:
            self.headings.append((tag, unescape("".join(self._heading)).strip(),
                                  self._heading_hint, self._heading_in_banner))
            self._heading = None
            self._heading_tag = ""
            self._heading_hint = ""
            self._heading_in_banner = False
        # Restore the actual ancestor scope when a marked section/header ends.
        for index in range(len(self._ancestors) - 1, -1, -1):
            if self._ancestors[index][0] == tag:
                del self._ancestors[index:]
                break



# These are hosting/generic labels, not source-evidenced employers.
_GENERIC_EMPLOYERS = {
    "company", "unknown", "jobs", "job", "careers", "apply", "recruiting",
    "greenhouse", "ashby", "ashbyhq", "lever", "linkedin", "workday",
    "myworkdayjobs", "workable", "smartrecruiters", "personio", "breezy",
    "homerun", "breezy hr", "homerun jobs", "phenom", "phenom people",
    "eightfold", "teamtailor", "jobvite", "recruitee",
    "recruitee hiring platform",
}
_GENERIC_HEADING = re.compile(
    r"^(?:welcome|join (?:our|the) team|build your future|"
    r"discover (?:your|our)|explore (?:our|your)|"
    r"careers(?: at .*)?|jobs(?: at .*)?|work with us|"
    r"about (?:us|our team)|our (?:culture|mission)|job openings)(?:\b|$)", re.I,
)
_ROLE_HINT = re.compile(
    r"(?:^|[\s_-])(?:job|posting|position|role|vacancy)[\s_-]*title"
    r"|(?:^|[\s_-])title[\s_-]*(?:job|posting|position|role)(?:$|[\s_-])",
    re.I,
)


# Provider brands without punctuation: an og:site_name equal to one of these
# names the applicant-tracking vendor, never the hiring employer.
_VENDOR_LABELS = frozenset({
    "bamboohr", "breezyhr", "breezy", "homerun", "greenhouse", "greenhouseio",
    "ashby", "ashbyhq", "lever", "workable", "recruitee", "teamtailor",
    "smartrecruiters", "personio", "jobvite", "icims", "taleo", "workday",
    "myworkdayjobs", "phenom", "phenompeople", "eightfold", "pinpoint",
    "applytojob", "jazzhr", "comeet", "rippling", "dayforce", "paylocity",
    "ultipro", "successfactors", "oraclecloud",
})

# Query keys that decorate a posting URL without selecting another posting.
_TRACKING_QUERY = re.compile(
    r"(?:utm_.*|source|src|ref|referrer|gh_src|lever-source.*|fbclid|gclid|"
    r"trackingid|li_.*|linkedin_.*|mc_.*|campaign|medium)\Z", re.I)


def _vendor_site_name(name: str, host_brand: str = "") -> bool:
    """An og:site_name that brands the ATS vendor or the host, not an employer.

    Exact vendor labels and the host's own brand always count. A vendor word plus
    product filler ("Homerun Hiring Platform") counts too; a vendor word alone
    inside a longer name ("Pinpoint Games") does not.
    """
    words = re.findall(r"[a-z0-9]+", name.casefold())
    compact = "".join(words)
    if compact in _VENDOR_LABELS or (host_brand and compact == host_brand):
        return True
    filler = {"hiring", "platform", "jobs", "careers", "career", "recruiting",
              "recruitment", "ats", "software", "hr", "talent", "apply", "hire"}
    vendor_words = _VENDOR_LABELS | ({host_brand} if host_brand else set())
    return any(w in vendor_words for w in words) and any(w in filler for w in words)


def _same_posting_identity(expected: str, effective: str) -> bool:
    """The same posting, tolerating tracking decoration and a rewritten title slug.

    Same origin (scheme upgrade allowed) and the same query apart from tracking
    keys, then either the same path or the same route shape: equal segment
    count, equal first two and last two segments (route, organization id and
    posting id), and only the title-slug segments between them different
    (Phenom serves `/en/job/-/-/700/<id>` and names the slug in its JSON-LD).
    Equal trailing ids under another tenant or board path never match.
    """
    if _same_posting_url(expected, effective):
        return True
    try:
        from urllib.parse import parse_qsl

        a, b = urlsplit(expected), urlsplit(effective)
        if (a.scheme not in {"http", "https"} or b.scheme not in {"http", "https"}
                or not a.hostname or a.hostname != b.hostname
                or a.username or b.username or a.password or b.password):
            return False
        upgraded = (a.scheme == "http" and b.scheme == "https"
                    and a.port in (None, 80) and b.port in (None, 443))
        if not ((a.scheme == b.scheme and a.port == b.port) or upgraded):
            return False

        def keep(query: str) -> list[tuple[str, str]]:
            return sorted((k, v) for k, v in parse_qsl(query, keep_blank_values=True)
                          if not _TRACKING_QUERY.fullmatch(k))

        path_a = [x for x in a.path.split("/") if x]
        path_b = [x for x in b.path.split("/") if x]
        if keep(a.query) != keep(b.query) or not path_a or not path_b:
            return False
        if path_a == path_b:
            return True
        return (len(path_a) == len(path_b) and len(path_a) >= 5
                and path_a[:2] == path_b[:2] and path_a[-2:] == path_b[-2:]
                and len(path_a[-1]) >= 6 and any(ch.isdigit() for ch in path_a[-1]))
    except ValueError:
        return False


def _employer_name(value: object) -> str:
    """Sanitize a human-readable company, excluding common provider labels."""
    if isinstance(value, dict):
        value = value.get("name")
    if not isinstance(value, str):
        return ""
    name = " ".join(unescape(re.sub(r"<[^>]*>", "", value)).split()).strip(" #")
    if (not name or len(name) > 120 or "#" in name
            or name.casefold() in _GENERIC_EMPLOYERS
            or re.search(r"(?:^|[\s_-])(?:careers|jobs|recruiting)$", name, re.I)):
        return ""
    return pg.analyze(name)["text"][:120].strip()


def _posting_identity_pair(company: object, title: object) -> tuple[str, str]:
    """Validate both posting-owned fields identically for either witness."""
    company = _employer_name(company)
    if not isinstance(title, str):
        return "", ""
    title = " ".join(pg.analyze(title)["text"].split())
    # Genuine General Application and Talent Pool postings have a
    # job-specific title; generic form/navigation labels do not.
    if (not company or _vendor_site_name(company)
            or not title or len(title) > 120 or _GENERIC_HEADING.match(title)
            or re.fullmatch(r"(?:apply(?: now| for this job| for this role)?|"
                            r"application(?: form)?|job application(?: form)?|"
                            r"submit(?: your)? (?:application|cv|resume))",
                            title, re.I)):
        return "", ""
    return company, title


def _job_posting_witnesses(item: dict) -> list:
    """Every explicit URL witness owned by one JobPosting object."""
    page = item.get("mainEntityOfPage")
    if isinstance(page, dict):
        page = page.get("@id") or page.get("url")
    return [value for value in (item.get("url"), page)
            if value is not None and value != ""]


def _bound_job_posting(scripts: list[str], same_witness) -> dict | None:
    """Select exactly one JobPosting with all explicit URL witnesses bound."""
    matches = []
    for raw in scripts:
        queue = [json.loads(raw)]
        while queue:
            item = queue.pop()
            if isinstance(item, list):
                queue.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("@graph"), list):
                queue.extend(item["@graph"])
            kind = item.get("@type")
            if "JobPosting" not in (kind if isinstance(kind, list) else [kind]):
                continue
            witnesses = _job_posting_witnesses(item)
            if witnesses and all(same_witness(value) for value in witnesses):
                matches.append(item)
    return matches[0] if len(matches) == 1 else None


_SCHEMA_JOB_POSTING_TYPES = frozenset({
    "JobPosting",
    "http://schema.org/JobPosting",
    "https://schema.org/JobPosting",
})


def _all_job_postings(scripts: list[str]) -> list[dict]:
    """Every JobPosting object at any JSON-LD depth."""
    postings = []
    for raw in scripts:
        queue = [json.loads(raw)]
        while queue:
            item = queue.pop()
            if isinstance(item, list):
                queue.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                kinds = kind if isinstance(kind, list) else [kind]
                if any(value in _SCHEMA_JOB_POSTING_TYPES for value in kinds):
                    postings.append(item)
                queue.extend(item.values())
    return postings


def _page_bound_job_posting(scripts: list[str], page_witnesses: list[str],
                            same_witness) -> dict | None:
    """Bind a sole URL-less JobPosting through page-level canonical/og:url links.

    Only custom sources call this with witnesses parsed from the same HTML
    response as the scripts. Every non-empty page witness must name the
    requested posting, and the page must hold exactly one JobPosting at any
    JSON-LD depth; a posting with its own URL witness keeps the explicit rule.
    """
    if not page_witnesses or not all(same_witness(value) for value in page_witnesses):
        return None
    postings = _all_job_postings(scripts)
    if len(postings) != 1 or _job_posting_witnesses(postings[0]):
        return None
    return postings[0]


def _posting_witness(url: str, source_identity: dict):
    """Predicate: does a page-declared URL name the requested posting?"""
    from core.tracking_identity import _manual_role_identity

    def same_witness(value: object) -> bool:
        if not isinstance(value, str) or not _same_posting_identity(url, value):
            return False
        witness = _manual_role_identity(value)
        # The reader's generic slug rewrite can hide a different middle
        # path context. Require the intake grammar's independent identity
        # too, rather than using matching tail segments as authority.
        return bool(witness
                    and witness["ats"] == source_identity["ats"]
                    and witness["job_id"] == source_identity["job_id"]
                    and (not witness["linkedin_id"] or not source_identity["linkedin_id"]
                         or witness["linkedin_id"] == source_identity["linkedin_id"]))

    return same_witness


def _custom_job_posting(url: str, page: _JobHTMLIdentity) -> dict | None:
    """The bound JSON-LD JobPosting of a `custom` page, from one HTML response.

    The single binding rule for both the posting text and the intake identity.
    Any other source has no binding here.
    """
    from core.tracking_identity import _manual_role_identity

    identity = _manual_role_identity(url)
    if not identity or identity["ats"] != "custom":
        return None
    same_witness = _posting_witness(url, identity)
    posting = _bound_job_posting(page.structured, same_witness)
    if posting is None and page.page_witnesses:
        posting = _page_bound_job_posting(
            page.page_structured, page.page_witnesses, same_witness)
    return posting


class _MicrodataJobPostings(HTMLParser):
    """Own string properties of every microdata JobPosting outside <template>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # One entry per JobPosting element: {property: [values]}, or None
        # when the element cannot hold its own properties.
        self.postings: list[dict | None] = []
        # Open elements: (tag, item scope the element starts, text capture).
        self._stack: list[tuple[str, dict | None, list | None]] = []
        self._template_depth = 0
        # An item closed without its own end tag: HTML may have ended it
        # earlier than this stack did, so property ownership is unknown.
        self.uncertain = False

    def close(self) -> None:
        super().close()
        self._drop_from(0)

    def _drop_from(self, index: int, *, closed: int = 0) -> None:
        """Pop to `index`; `closed` entries there ended with their own tag."""
        if any(scope is not None for _, scope, _ in self._stack[index + closed:]):
            self.uncertain = True
        del self._stack[index:]

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        # HTML ignores the slash outside foreign content: `<div/>` stays open.
        if tag in {"svg", "math"} or any(name in {"svg", "math"}
                                         for name, _, _ in self._stack):
            self.handle_endtag(tag)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self._template_depth += 1
        if self._template_depth and tag != "template":
            return
        fields = dict(attrs)
        owner = next((scope for _, scope, _ in reversed(self._stack)
                      if scope is not None), None)
        capture = None
        for name in (fields.get("itemprop") or "").split():
            if owner is None or "props" not in owner:
                continue
            values = owner["props"].setdefault(name, [])
            if "itemscope" in fields:
                values.append(None)  # a nested item is not a string value
            elif "content" in fields:
                values.append(fields["content"] or "")
            elif name == "title" and tag not in _HTML_VOID_TAGS:
                capture = []
                values.append(capture)
            else:
                values.append(None)
        scope = None
        types = (fields.get("itemtype") or "").split()
        is_posting = any(value in _SCHEMA_JOB_POSTING_TYPES for value in types)
        if "itemscope" in fields:
            scope = {}
            if is_posting and "itemref" not in fields:
                scope["props"] = {}
        if is_posting:
            self.postings.append(scope.get("props") if scope is not None else None)
        if tag not in _HTML_VOID_TAGS:
            self._stack.append((tag, scope, capture))

    def handle_data(self, data: str) -> None:
        if self._template_depth or (self._stack and self._stack[-1][0] in {"script", "style"}):
            return
        for _, _, capture in self._stack:
            if capture is not None:
                capture.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "template" and self._template_depth:
            self._template_depth -= 1
        elif self._template_depth:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                self._drop_from(index, closed=1)
                break


def _microdata_job_posting(url: str, html: str, page: _JobHTMLIdentity,
                           source_identity: dict) -> dict | None:
    """Identity-only evidence for a `custom` page without JSON-LD JobPosting.

    The sole microdata JobPosting is bound by the page-level links, and the
    employer is only the `content` of its own `hiringOrganization`.
    """
    same_witness = _posting_witness(url, source_identity)
    if (_all_job_postings(page.structured) or not page.page_witnesses
            or not all(same_witness(value) for value in page.page_witnesses)):
        return None
    parser = _MicrodataJobPostings()
    parser.feed(html)
    parser.close()
    if parser.uncertain or len(parser.postings) != 1 or parser.postings[0] is None:
        return None
    props = parser.postings[0]
    if "url" in props or "mainEntityOfPage" in props:
        return None
    titles = props.get("title", [])
    employers = props.get("hiringOrganization", [])
    if len(titles) != 1 or len(employers) != 1:
        return None
    title, employer = titles[0], employers[0]
    if isinstance(title, list):
        title = " ".join("".join(title).split())
    if not isinstance(employer, str):
        return None
    return {"title": title, "hiringOrganization": employer}


_TAG_OPENER_RX = re.compile(r"</?[a-z]", re.I)


def _custom_page_description(url: str, html: str, hit: dict) -> dict | None:
    """Guarded posting text from a script-rendered page's own bound JobPosting."""
    if is_removal_notice(hit["text"]):
        return None
    try:
        page = _JobHTMLIdentity()
        page.feed(html)
        page.close()
        posting = _custom_job_posting(url, page)
        if posting is None:
            return None
        description = posting.get("description")
        if not isinstance(description, str):
            return None
        # The guard sees hidden elements only in real markup. References may
        # be named, numeric or nested, so compare what decoding reveals.
        decoded = description
        while (again := unescape(decoded)) != decoded:
            decoded = again
        if len(_TAG_OPENER_RX.findall(decoded)) > len(_TAG_OPENER_RX.findall(description)):
            description = decoded
        title = posting.get("title")
        recovered = _guarded(hit["title"] or (title if isinstance(title, str) else ""),
                             description, html_variants=[description, html],
                             source_required=True, source_complete=True)
    except (ValueError, TypeError, AssertionError, RecursionError):
        return None
    if (not pg.valid(recovered["text"], recovered["posting_guard"])
            or len(recovered["text"]) < 400):
        return None
    return {**hit, **recovered}


def _ashby_page_posting(url: str, scripts: list[str], same_witness) -> dict | None:
    """Bind a sole identifier-bearing JobPosting on the exact native page.

    The caller validates the native intake URL and observed same-posting
    page context. URL-only evidence retains the existing explicit binder.
    """
    postings = []
    for raw in scripts:
        queue = [json.loads(raw)]
        while queue:
            item = queue.pop()
            if isinstance(item, list):
                queue.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                if "JobPosting" in (kind if isinstance(kind, list) else [kind]):
                    postings.append(item)
                queue.extend(item.values())

    if not any("identifier" in posting for posting in postings):
        return _bound_job_posting(scripts, same_witness)
    # Do not let the explicit URL binder rescue ambiguous or contradictory
    # identifier-bearing evidence.
    if len(postings) != 1 or not _valid_reader_url(url):
        return None
    source = urlsplit(url)
    parts = source.path.strip("/").split("/")
    if (source.hostname != "jobs.ashbyhq.com" or len(parts) != 2
            or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                                parts[1])):
        return None
    posting = postings[0]
    identifier = posting.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else None
    if not isinstance(value, str) or value != parts[1]:
        return None

    page = posting.get("mainEntityOfPage")
    witnesses = [posting.get("url")]
    if isinstance(page, dict):
        witnesses.extend([page.get("@id"), page.get("url")])
    else:
        witnesses.append(page)
    for witness in witnesses:
        if witness is None or witness == "":
            continue
        if not _valid_reader_url(witness) or not same_witness(witness):
            return None
    employer = posting.get("hiringOrganization")
    if (not isinstance(employer, dict) or not isinstance(employer.get("name"), str)
            or not all(_posting_identity_pair(employer["name"], posting.get("title")))):
        return None
    return posting


def _workday_page_posting(url: str, scripts: list[str]) -> dict | None:
    """r02/A2: bind the sole JobPosting to the requested requisition, not its slug.

    Callers must establish the actual same-posting HTTP response first.
    The page need not carry a URL in JSON-LD, but explicit conflicting URL
    witnesses still cannot establish the requested posting.
    """
    segment = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    _, separator, token = segment.rpartition("_")
    if not separator or not token:
        return None
    # A numeric tail can belong to the requisition itself or be a URL suffix.
    # Only the two exact, nonempty forms are evidence; never strip repeatedly.
    tokens = {token.casefold(), re.sub(r"-[0-9]+$", "", token, count=1).casefold()} - {""}
    postings = []
    for raw in scripts:
        queue = [json.loads(raw)]
        while queue:
            item = queue.pop()
            if isinstance(item, list):
                queue.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                if "JobPosting" in (kind if isinstance(kind, list) else [kind]):
                    postings.append(item)
                    if len(postings) > 1:
                        return None
                queue.extend(item.values())
    if len(postings) != 1:
        return None
    posting = postings[0]
    identifier = posting.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else None
    if not isinstance(value, str) or value.strip().casefold() not in tokens:
        return None
    page = posting.get("mainEntityOfPage")
    witnesses = [posting.get("url")]
    if isinstance(page, dict):
        witnesses.extend([page.get("@id"), page.get("url")])
    else:
        witnesses.append(page)
    for witness in witnesses:
        if witness is None or witness == "":
            continue
        if (not _valid_reader_url(witness) or not _same_posting_identity(url, witness)
                or urlsplit(url).path.rstrip("/") != urlsplit(witness).path.rstrip("/")):
            return None
    employer = posting.get("hiringOrganization")
    if (not isinstance(employer, dict) or not isinstance(employer.get("name"), str)
            or not all(_posting_identity_pair(employer["name"], posting.get("title")))):
        return None
    return posting


def _posting_page_metadata(html: str, url: str) -> dict:
    """JobPosting, then job-specific OG, then role heading on this HTTP page."""
    parser = _JobHTMLIdentity()
    parser.feed(html)
    parser.close()
    entries: list[dict] = []
    for raw in parser.structured:
        try:
            queue = [json.loads(raw)]
        except (TypeError, ValueError):
            continue
        while queue:
            item = queue.pop()
            if isinstance(item, list):
                queue.extend(item)
            elif isinstance(item, dict):
                graph = item.get("@graph")
                if isinstance(graph, list):
                    queue.extend(graph)
                kind = item.get("@type", "")
                if "JobPosting" in (kind if isinstance(kind, list) else [kind]):
                    entries.append(item)

    headings = [(tag, " ".join(label.split()), hint, in_banner)
                for tag, label, hint, in_banner in parser.headings
                if label and len(label) <= 120 and not _GENERIC_HEADING.match(label)]
    candidates = []
    for index, (tag, label, hint, in_banner) in enumerate(headings):
        if _BANNER_HINT.search(hint):
            continue
        # A slogan H1 inside a marked ancestor is not the posting's H1 when
        # a following role H2/H3 (or explicitly marked heading) is outside it.
        following_role = any(
            not later_banner and not _BANNER_HINT.search(later_hint)
            and (later_tag in {"h2", "h3"} or _ROLE_HINT.search(later_hint))
            for later_tag, _, later_hint, later_banner in headings[index + 1:]
        )
        if tag == "h1" and in_banner and following_role:
            continue
        candidates.append((tag, label, hint))
    marked = [label for _, label, hint in candidates if _ROLE_HINT.search(hint)]
    heading = (marked[0] if marked else
               next((label for tag, label, _ in candidates if tag == "h1"), "")
               or next((label for tag, label, _ in candidates if tag == "h2"), "")
               or (candidates[0][1] if candidates else ""))

    matching = [item for item in entries if isinstance(item.get("url"), str)
                and _same_posting_identity(url, item["url"])]
    # Equal titles never bind a URL-less recommendation to this source.
    # A sole URL-less JobPosting additionally needs its own explicit URL-valued
    # mainEntityOfPage witness AND the page's visible role heading, or the
    # page's own OG title naming that same role.
    candidate = entries[0] if len(entries) == 1 and not entries[0].get("url") else {}
    source_page = candidate.get("mainEntityOfPage")
    if isinstance(source_page, dict):
        source_page = source_page.get("@id") or source_page.get("url")
    json_candidate = candidate.get("title") if isinstance(candidate.get("title"), str) else ""
    normalized_heading = re.sub(r"[\W_]+", " ", heading.casefold()).strip()
    normalized_json = re.sub(r"[\W_]+", " ", json_candidate.casefold()).strip()
    og_title = " ".join(unescape(parser.meta.get("og:title", "")).split())
    normalized_og = re.sub(r"[\W_]+", " ", og_title.casefold()).strip()
    same_role = bool(normalized_heading and normalized_json == normalized_heading)
    og_names_role = bool(len(normalized_json) >= 8 and normalized_json in normalized_og)
    bound_page = (isinstance(source_page, str)
                  and _same_posting_url(url, source_page))
    # An explicit mainEntityOfPage naming another posting is a contradicting
    # witness: the OG-title fallback never overrides it.
    contradicted = isinstance(source_page, str) and bool(source_page) and not bound_page \
        and not _same_posting_identity(url, source_page)
    selected = matching if matching else (
        [candidate] if (same_role and bound_page)
        or (candidate and og_names_role and not contradicted) else [])
    posting = selected[0] if len(selected) == 1 else {}
    json_title = posting.get("title") if isinstance(posting.get("title"), str) else ""
    company = _employer_name(posting.get("hiringOrganization"))

    og_kind = parser.meta.get("og:type", "").lower()
    # OG site branding and hero slogans alone don't prove a posting.
    title_match = bool(heading and heading.casefold() in og_title.casefold())
    og_specific = bool(og_title and not _GENERIC_HEADING.match(og_title)
                       and (title_match or og_kind in {"job", "jobposting"}
                            or og_kind.endswith(":job") or bool(json_title)))
    # A shared ATS host's site_name may brand the provider instead of the
    # employer: reject a provider or host label, never the whole host (Homerun
    # and Breezy pages carry the employer's own site_name).
    host = urlsplit(url).hostname or ""
    host_brand = _OFFLINE_TLD(host).domain.casefold()
    site_name = _employer_name(parser.meta.get("og:site_name"))
    if (not company and og_specific and site_name
            and not _vendor_site_name(site_name, host_brand)):
        company = site_name
    # A vendor/site suffix in OG title should not be stored as the role name.
    role_og = og_title if og_specific and og_title.casefold() != heading.casefold() else ""
    if role_og and heading and role_og.casefold().startswith(heading.casefold()):
        suffix = role_og[len(heading):]
        if re.match(r"^\s*[|–—-]\s*", suffix):
            role_og = heading
    return {"title": json_title or role_og or heading, "company": company}


def _html_source_identity(html: str) -> dict:
    """Independent job ID and posting URL from fetched HTML, never a model echo."""
    try:
        parser = _JobHTMLIdentity()
        parser.feed(html)
        parser.close()
        canonical = set(parser.canonicals)
        ids: set[str] = set()
        posting_urls: set[str] = set()
        for raw in parser.structured:
            document = json.loads(raw)
            queue = [document]
            while queue:
                item = queue.pop()
                if isinstance(item, list):
                    queue.extend(item)
                    continue
                if not isinstance(item, dict):
                    continue
                queue.extend(item.get("@graph", []) if isinstance(item.get("@graph"), list) else [])
                kind = item.get("@type", "")
                kinds = kind if isinstance(kind, list) else [kind]
                if "JobPosting" not in kinds:
                    continue
                identifier = item.get("identifier")
                if isinstance(identifier, dict):
                    identifier = identifier.get("value")
                if isinstance(identifier, (str, int)) and str(identifier):
                    ids.add(str(identifier))
                if isinstance(item.get("url"), str):
                    posting_urls.add(item["url"])
        if (len(canonical) != 1 or len(ids) != 1 or len(posting_urls) != 1
                or canonical != posting_urls):
            return {}
        url = next(iter(canonical))
        return {"canonical_url": url, "job_id": next(iter(ids))} if _valid_reader_url(url) else {}
    except (ValueError, TypeError, RecursionError):
        return {}


def _same_posting_url(expected: str, effective: str) -> bool:
    """A redirect proves original HTML only for the same posting identity."""
    try:
        a, b = urlsplit(expected), urlsplit(effective)
        if (a.scheme not in {"http", "https"} or b.scheme not in {"http", "https"}
                or not a.hostname or not b.hostname or a.hostname != b.hostname
                or a.username or b.username or a.password or b.password):
            return False
        same_scheme = a.scheme == b.scheme and a.port == b.port
        upgraded = (a.scheme == "http" and b.scheme == "https"
                    and a.port in (None, 80) and b.port in (None, 443))
        return (same_scheme or upgraded) and (
            (a.path.rstrip("/") or "/") == (b.path.rstrip("/") or "/")
            and a.query == b.query)
    except ValueError:
        return False

def matched_source_witness(row: dict, meta: dict) -> bool:
    """Only the same posting's inspected source can clear missing-HTML evidence.

    Network-directory Career Ops rows need the original ATS API HTML, not a
    flattened posting webpage; ordinary feed/crawler HTTP pages are valid
    witnesses when their fetched HTML belongs to the exact tracked URL.
    """
    guard = meta.get("posting_guard")
    kind = meta.get("source_kind")
    if not isinstance(guard, dict) or guard.get("source_verified") is not True:
        return False
    original = row.get("jd_url") or ""
    if not _valid_reader_url(original):
        # The operational URL is not a historical source witness. Require a
        # *separate* canonical and job ID parsed from actual HTTP HTML, plus
        # exact effective-response identity and the original persisted job ID.
        target = meta.get("reader_effective_url") or ""
        identity = meta.get("source_identity")
        return (kind == "http_html"
                and row.get("discovery_source") != "career_ops"
                and isinstance(identity, dict)
                and bool(row.get("job_id"))
                and identity.get("job_id") == str(row["job_id"])
                and _valid_reader_url(target)
                and _same_posting_url(target, identity.get("canonical_url") or "")
                and _same_posting_url(target, meta.get("source_url") or ""))
    return (_same_posting_url(original, meta.get("source_url") or "")
            and (kind == "ats_html"
                 or (kind == "http_html"
                     and row.get("discovery_source") != "career_ops")))


def _native_record_identity(url: str, response, endpoint: str, record: dict,
                            job_id: str, url_field: str, title: object,
                            result: dict, *, company: object = None) -> dict:
    """Optional posting-owned proof, independent of the shared reader metadata.

    The effective API endpoint and every available posting identifier must
    agree; a stamped source_url alone does not establish record provenance.
    """
    try:
        from urllib.parse import parse_qsl

        if (result["posting_guard"].get("source_verified") is not True
                or "hidden_text_retained" in result["posting_guard"].get("reasons", [])
                or not _same_posting_url(endpoint, str(response.url))):
            return {}
        source = urlsplit(url)
        if any(key.lower() in {"gh_jid", "ashby_jid"} and value != job_id
               for key, value in parse_qsl(source.query, keep_blank_values=True)):
            return {}
        record_id = record.get("id")
        hosted = record.get(url_field)
        if record_id is not None and str(record_id) != job_id:
            return {}
        greenhouse_record = {}
        if hosted:
            if not isinstance(hosted, str) or not _valid_reader_url(hosted):
                return {}
            target = urlsplit(hosted)
            # The two US Greenhouse hosted names are alternate board URLs.
            us_boards = {"boards.greenhouse.io", "job-boards.greenhouse.io"}
            same_host = (source.hostname == target.hostname
                         or {source.hostname, target.hostname} <= us_boards)
            if target.scheme != "https" or target.port not in (None, 443):
                return {}
            greenhouse_hosts = us_boards | {"job-boards.eu.greenhouse.io"}
            custom_greenhouse = (
                source.hostname in greenhouse_hosts
                and url_field == "absolute_url"
                and target.hostname != "greenhouse.io"
                and not target.hostname.endswith(".greenhouse.io"))
            if custom_greenhouse:
                # The exact boards detail response owns this custom URL. Unlike
                # native URLs it cannot independently bind the requested ID.
                if record_id is None or not re.fullmatch(r"[0-9]+", job_id):
                    return {}
                greenhouse_record = {
                    "greenhouse_board": source.path.split("/")[1],
                    "greenhouse_job_id": job_id,
                    "greenhouse_custom_url": hosted,
                }
            elif not same_host or source.path.rstrip("/") != target.path.rstrip("/"):
                return {}
            if any(key.lower() in {"gh_jid", "ashby_jid"} and value != job_id
                   for key, value in parse_qsl(target.query, keep_blank_values=True)):
                return {}
        elif record_id is None:
            return {}
        if not isinstance(title, str):
            return {}
        return {"source_url": url, "company": _employer_name(company), "title": title,
                **greenhouse_record}
    except (ValueError, TypeError, AttributeError, RuntimeError):
        # Ineligible identity evidence must not change reader availability.
        return {}


def _native_page_identity(url: str, proof: dict, html: str) -> None:
    """Use an ATS page title only when it names the selected API role verbatim."""
    try:
        parser = _JobHTMLIdentity()
        parser.feed(html)
        parser.close()
        proof["page_scripts"] = parser.structured

        if not parser.title:
            return
        page_title = parser.title
        api_title = proof.get("title")
        if not isinstance(api_title, str) or not api_title:
            return
        host = (urlsplit(url).hostname or "").lower()
        if host == "jobs.ashbyhq.com":
            role_title, separator, company = page_title.partition(" @ ")
            # The API can retain whitespace already collapsed by the HTML parser.
            role_title = " ".join(role_title.split())
            api_title = " ".join(api_title.split())
        elif host in {"jobs.lever.co", "jobs.eu.lever.co"}:
            page_title = " ".join(page_title.split())
            api_title = " ".join(api_title.split()).casefold()
            if not api_title:
                return
            # The role may itself contain " - ". Match the entire suffix at
            # an original-string boundary: casefold can change string lengths.
            boundary = page_title.find(" - ")
            while boundary != -1:
                if page_title[boundary + 3:].casefold() == api_title:
                    proof["company"] = _employer_name(page_title[:boundary])
                    return
                boundary = page_title.find(" - ", boundary + 1)
            return
        else:
            return
        if separator and role_title.casefold() == api_title.casefold():
            proof["company"] = _employer_name(company)
    except (AssertionError, TypeError, ValueError):
        return


def _from_ats(url: str) -> dict | None:
    """Match an exact ATS posting and inspect all exposed HTML variants."""
    from urllib.parse import urlparse

    try:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        if (u.scheme != "https" or u.username or u.password
                or u.port not in (None, 443)):
            return None
    except ValueError:
        return None
    ashby = host == "jobs.ashbyhq.com"
    greenhouse = host in {"boards.greenhouse.io", "job-boards.greenhouse.io",
                          "job-boards.eu.greenhouse.io"}
    lever = host in {"jobs.lever.co", "jobs.eu.lever.co"}
    if not (ashby or greenhouse or lever):
        return None

    seg = [part for part in u.path.split("/") if part]
    if ((greenhouse and (len(seg) != 3 or seg[1] != "jobs"))
            or (not greenhouse and len(seg) != 2)):
        return None
    org, job_id = seg[0], seg[-1]
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as c:
            if ashby:
                from discovery.adapters.ashby import ashby_jd_text, ashby_location_metadata

                endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{org}"
                r = c.get(endpoint)
                r.raise_for_status()
                for j in r.json().get("jobs", []):
                    target_raw = str(j.get("jobUrl") or "")
                    target = urlparse(target_raw)
                    target_seg = [part for part in target.path.split("/") if part]
                    if target_raw and (target.scheme != "https"
                                       or target.hostname != host
                                       or len(target_seg) != 2
                                       or target_seg[0] != org):
                        continue
                    if (job_id == str(j.get("id", "")) or
                            (target_seg and target_seg[-1] == job_id)):
                        html = j.get("descriptionHtml")
                        description = str(j.get("descriptionPlain") or html or "")
                        metadata = ashby_location_metadata(j)
                        result = _guarded(
                            str(j.get("title", "")),
                            ashby_jd_text(j, description),
                            html_variants=[html] if html else [],
                            source_required=True)
                        # Internal reconciliation fields are removed before
                        # any fetch_jd_meta result reaches its caller.
                        result.update(source_kind="ats_html", source_url=url,
                                      _ashby_metadata=metadata,
                                      _ashby_body_length=len(pg.analyze(description)["text"]))
                        proof = _native_record_identity(
                            url, r, endpoint, j, job_id, "jobUrl", j.get("title"),
                            result)
                        if proof:
                            result["native_record_identity"] = proof
                        return result
            elif greenhouse:
                endpoint = f"https://boards-api.greenhouse.io/v1/boards/{org}/jobs/{job_id}"
                r = c.get(endpoint, params={"content": "true"})
                r.raise_for_status()
                j = r.json()
                if not isinstance(j, dict) or (
                        j.get("id") is not None and str(j["id"]) != job_id):
                    return None
                html = j.get("content")
                result = _guarded(str(j.get("title", "")), str(html or ""),
                                  html_variants=[html] if html else [],
                                  source_required=True)
                result.update(source_kind="ats_html", source_url=url)
                # The board's own employer name; kept apart from "company" so a
                # tracked row's stored name is never re-judged against it.
                if employer := _employer_name(j.get("company_name")):
                    result["api_company"] = employer
                proof = _native_record_identity(
                    url, r, endpoint + "?content=true", j, job_id, "absolute_url",
                    j.get("title"), result, company=j.get("company_name"))
                if proof:
                    result["native_record_identity"] = proof
                return result
            elif lever:
                api_host = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
                endpoint = f"https://{api_host}/v0/postings/{org}/{job_id}"
                r = c.get(endpoint)
                r.raise_for_status()
                j = r.json()
                hosted = str(j.get("hostedUrl") or "")
                hosted_parts = urlparse(hosted)
                if ((j.get("id") is not None and str(j["id"]) != job_id)
                        or (hosted and (
                            hosted_parts.scheme != "https"
                            or hosted_parts.hostname != host
                            or hosted_parts.path.rstrip("/") != f"/{org}/{job_id}"))):
                    return None
                html = j.get("description")
                variants = [html] if html else []
                # List fragments remain diagnostic, but cannot substitute for
                # Lever's primary description HTML as source completeness proof.
                for section in j.get("lists") or []:
                    if isinstance(section, dict) and section.get("content"):
                        variants.append(section["content"])
                result = _guarded(str(j.get("text", "")),
                                  str(j.get("descriptionPlain") or html or ""),
                                  html_variants=variants, source_required=True,
                                  source_complete=bool(html))
                result.update(source_kind="ats_html", source_url=url)
                proof = _native_record_identity(
                    url, r, endpoint, j, job_id, "hostedUrl", j.get("text"),
                    result)
                if proof:
                    result["native_record_identity"] = proof
                return result
    except Exception as exc:  # noqa: BLE001 — fail closed to other readers
        log.debug("board API miss for %s: %s", url, exc)
    return None


def _from_embedded_ats(url: str, html: str) -> dict | None:
    """A careers page that embeds a Greenhouse or Ashby board names the job by
    query id (`gh_jid`, `ashby_jid`) and the board in its own embed script. The
    board's public API then supplies the real title, text and employer.

    The id binds to the board token parsed from this same fetched HTML; a page
    that names no board, or a board without that job, yields nothing.
    """
    from urllib.parse import parse_qsl

    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        query = dict(parse_qsl(p.query))
    except ValueError:
        return None
    if p.scheme != "https" or host.endswith((".greenhouse.io", ".ashbyhq.com")):
        return None
    gh_jid = query.get("gh_jid", "")
    if re.fullmatch(r"\d{4,15}", gh_jid):
        tokens = list(dict.fromkeys(re.findall(
            r"greenhouse\.io/embed/job_(?:board(?:/js)?|app)\?(?:[^\"'<>\s]*?[?&;])?for=([A-Za-z0-9_-]{1,100})",
            html)))
        for token in tokens[:3]:
            hit = _from_ats(f"https://boards.greenhouse.io/{token}/jobs/{gh_jid}")
            if hit and hit["posting_guard"].get("source_verified") is True:
                hit.pop("native_record_identity", None)
                hit.update(source_url=url)
                return hit
    ashby_jid = query.get("ashby_jid", "")
    if re.fullmatch(r"[0-9a-fA-F-]{36}", ashby_jid):
        slugs = list(dict.fromkeys(re.findall(
            r"jobs\.ashbyhq\.com/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/embed", html)))
        for slug in slugs[:4]:
            hosted = f"https://jobs.ashbyhq.com/{slug}/{ashby_jid}"
            hit = _from_ats(hosted)
            if hit and hit.get("_ashby_body_length", len(hit["text"])) > 200:
                hit.pop("native_record_identity", None)
                hit.update(source_url=url, ashby_hosted_url=hosted)
                return hit
    return None


def employer_for(url: str, meta: dict) -> str:
    """The employer a verified read names beyond its page: Greenhouse's
    `company_name`, or the hosted Ashby page's JobPosting organization.

    Only a new row uses this. A tracked row keeps its stored company, so these
    names never trigger `employer_identity_conflict` against historic rows.
    """
    name = _employer_name(meta.get("api_company"))
    if name:
        return name
    hosted = meta.get("ashby_hosted_url") or (
        url if urlsplit(url).hostname == "jobs.ashbyhq.com" else "")
    if hosted:
        try:
            read = _get(hosted, {})
            if read is not None and _same_posting_url(hosted, read[1]):
                return _posting_page_metadata(read[0], hosted).get("company", "")
        except Exception as exc:  # noqa: BLE001 — an unread employer stays unverified
            log.debug("hosted employer read failed for %s: %s", hosted, exc)
    return ""


def _ashby_selected_text(text: str, ats: dict | None, url: str) -> str:
    """Reconcile metadata only from the URL-matched Ashby API posting."""
    if (not ats or ats.get("source_kind") != "ats_html" or
            ats.get("source_url") != url or
            not pg.valid(ats.get("text", ""), ats.get("posting_guard"))):
        return text
    metadata = ats.get("_ashby_metadata")
    if not isinstance(metadata, str) or not metadata:
        return text
    return metadata + "\n" + text


def _public_ats(meta: dict | None) -> dict | None:
    if meta is not None:
        meta.pop("_ashby_metadata", None)
        meta.pop("_ashby_body_length", None)
    return meta


def _usable_ats_fallback(url: str, ats: dict | None) -> bool:
    return bool(ats and not _unreadable(ats.get("text", ""))
                and pg.valid(ats["text"], ats.get("posting_guard"))
                and matched_source_witness({"jd_url": url}, ats))


def _workday_page_description(url: str, html: str, hit: dict) -> dict | None:
    """Recover only a guarded description from the exact page's own JobPosting.

    A client-rendered shell can carry its description in JSON-LD. The script
    itself is not visible JD text: inspect the description as a separate HTML
    variant, without using unrelated structured data or the rejected CXS body.
    """
    if (not pg.valid(hit["text"], hit["posting_guard"])
            or not matched_source_witness({"jd_url": url}, hit)
            or "hidden_text_retained" in hit["posting_guard"]["reasons"]
            or not _unreadable(hit["text"]) or is_removal_notice(hit["text"])):
        return None
    try:
        proof = {"page_scripts": []}
        _native_page_identity(url, proof, html)
        posting = _workday_page_posting(url, proof["page_scripts"])
        if posting is None or _api_incomplete(posting):
            return None
        company, title = _posting_identity_pair(
            posting.get("hiringOrganization"), posting.get("title"))
        description = posting.get("description")
        if not company or not title or not _html_piece(description):
            return None
        text = _text(description)
        if not text.strip():
            return None
        recovered = _guarded(title, text, html_variants=[html, description],
                             source_required=True, source_complete=True)
        guard = recovered["posting_guard"]
        if (not pg.valid(recovered["text"], guard)
                or guard.get("source_verified") is not True
                or "hidden_text_retained" in guard.get("reasons", [])
                or _unreadable(recovered["text"])
                or is_removal_notice(recovered["text"])):
            return None
        return {**hit, **recovered, "company": company,
                "native_record_identity": proof}
    except (ValueError, TypeError, AssertionError, RecursionError):
        return None


def _workday_intake_page(url: str) -> dict | None:
    """An independent HTTP page can recover a detail that cannot prove intake."""
    read = _workday_http_page(url)
    if read is None:
        return None
    html, effective, same_source = read
    if not same_source:
        return None
    posting = _posting_page_metadata(html, url)
    hit = _guarded(posting.get("title", ""), html, html_variants=[html],
                   source_required=True, source_complete=True)
    hit.update(source_kind="http_html", source_url=effective,
               source_identity=_html_source_identity(html))
    if posting.get("company"):
        hit["company"] = posting["company"]
    if (not pg.valid(hit["text"], hit["posting_guard"])
            or not matched_source_witness({"jd_url": url}, hit)):
        return None
    if _unreadable(hit["text"]) and not is_removal_notice(hit["text"]):
        recovered = _workday_page_description(url, html, hit)
        if recovered is not None:
            return recovered
    # A shell without readable text may still carry independent identity.
    # The caller may retain it only alongside a qualifying CXS description.
    # The strict intake selector consumes only scripts from this actual read.
    proof = {"page_scripts": []}
    _native_page_identity(url, proof, html)
    hit["native_record_identity"] = proof
    return hit


def fetch_jd_meta(url: str, kind: str = "jd") -> dict:
    """Guarded title, text, posting_guard and provenance for a posting."""
    if not _valid_reader_url(url):
        return _guarded("", "", source_required=True)
    api_vendor = _api_url(url)
    workday_intake = bool(
        kind == "manual_intake" and api_vendor and api_vendor[0] == "workday")
    api_ats = (_from_new_ats(url, manual_intake=True) if workday_intake
               else _from_new_ats(url))
    smartrecruiters_record_required = bool(
        api_vendor and api_vendor[0] == "smartrecruiters" and api_ats is None)

    def keep_refusal(meta: dict) -> dict:
        if smartrecruiters_record_required:
            meta["_smartrecruiters_native_record_required"] = True
        return meta

    if api_ats is not None:
        if (workday_intake and not api_ats.get("native_record_identity")
                and not is_removal_notice(api_ats["text"])):
            # Never let a non-removal loading shell preempt valid page proof.
            # No new browser read on a previously successful CXS reader path.
            page = _workday_intake_page(url)
            proof = {"page_scripts": []}
            if page is not None:
                if not _unreadable(page["text"]) or is_removal_notice(page["text"]):
                    return page
                # The already-readable CXS body need not be replaced by the
                # hosted shell to use that page's independently bound pair.
                if (_usable_ats_fallback(url, api_ats)
                        and "hidden_text_retained" not in api_ats["posting_guard"]["reasons"]
                        and "hidden_text_retained" not in page["posting_guard"]["reasons"]):
                    proof = page["native_record_identity"]
            # Never re-fetch a failed or unbound page just to obtain identity.
            # Preserve the original CXS text, guard and source witness.
            api_ats["native_record_identity"] = proof
        return api_ats
    if kind == "manual_intake":
        detail = _workable_detail_fallback(url)
        if detail is not None:
            return keep_refusal(detail)
        # Intake selects optional HTTP evidence, not a new browser session
        # kind. Preserve JD read-race handling and Stop-session cleanup.
        kind = "jd"
    ats = _from_ats(url)
    if ats and ats.get("_ashby_body_length", len(ats["text"])) > 200:
        proof = ats.get("native_record_identity")
        if isinstance(proof, dict) and not proof.get("company"):
            page_read = _get(url, {})
            if page_read is not None and _same_posting_url(url, page_read[1]):
                _native_page_identity(url, proof, page_read[0])
        return keep_refusal(_public_ats(ats))
    from discovery.resolver import BROWSER_HEADERS

    workday_page = _workday_http_page(url) if workday_intake else None
    if workday_intake:
        html_read = workday_page[:2] if workday_page is not None else None
    else:
        html_read = _get(url, BROWSER_HEADERS)
        if html_read is None:
            html_read = _get(url, {})
    if html_read is None:
        try:
            seen = _from_chrome(url, kind)
        except PostingReadUnavailable as exc:
            if named_posting_read_failure(str(exc)) and not _usable_ats_fallback(url, ats):
                raise
            # A newly flagged short ATS read must not be dropped just
            # because the slower fallback failed to fetch a longer JD.
            if ats:
                return keep_refusal(_public_ats(ats))
            raise
        if seen is None:
            return keep_refusal(
                _public_ats(ats) or _guarded("", "", source_required=True))
        if ats:
            selected = _ashby_selected_text(seen["text"], ats, url)
            merged = pg.merge(selected, seen["posting_guard"], ats["posting_guard"])
            seen.update(merged)
            if ats.get("native_record_identity"):
                seen["native_record_identity"] = ats["native_record_identity"]
        return keep_refusal(seen)

    # _get supplies the effective URL after redirects. Legacy synthetic
    # fetch stubs returning only HTML represent an exact URL response.
    html, effective_url = (html_read if isinstance(html_read, tuple)
                           else (html_read, url))
    same_source = (_same_posting_url(url, effective_url)
                   and (not workday_intake or workday_page[2]))
    if same_source and ats and ats.get("native_record_identity"):
        # Keep only the structured page input needed for intake's strict
        # existing JobPosting validator. A short-page fallback must not lose
        # an already observed conflicting witness.
        _native_page_identity(url, ats["native_record_identity"], html)
    if same_source and not ats:
        embedded = _from_embedded_ats(url, html)
        if embedded is not None:
            return keep_refusal(_public_ats(embedded))
    posting = _posting_page_metadata(html, url) if same_source else {}
    hit = _guarded(posting.get("title", ""), html, html_variants=[html], source_required=True,
                   source_complete=same_source)
    # A redirect to a different posting is not original-HTML evidence even
    # when that page returns HTTP 200 and its visible text looks clean.
    hit.update(source_kind="http_html", source_url=effective_url,
               source_identity=_html_source_identity(html) if same_source else {})
    if posting.get("company"):
        hit["company"] = posting["company"]
    # An actual HTTP 200 at the original posting route can independently
    # confirm removal. Do not invoke the browser for this short terminal notice:
    # a browser outage must not turn proven removal into perpetual deferral.
    if (is_removal_notice(hit["text"])
            and matched_source_witness({"jd_url": url}, hit)):
        return keep_refusal(hit)
    if workday_intake and same_source:
        recovered = _workday_page_description(url, html, hit)
        if recovered is not None:
            return keep_refusal(recovered)
    described = (_custom_page_description(url, html, hit)
                 if same_source and len(hit["text"]) < 400 else None)
    if described is not None:
        hit = described
    elif len(hit["text"]) < 400:
        try:
            seen = _from_chrome(url, kind)
        except PostingReadUnavailable as exc:
            if named_posting_read_failure(str(exc)):
                if _usable_ats_fallback(url, ats):
                    return _public_ats(ats)
                raise
            # Workday and Workable answer HTTP with a near-empty script shell.
            # Without an ATS read, a browser outage here is an outage, exactly
            # as when HTTP fails above, not an unreadable posting (no_jd).
            if not ats:
                raise
            seen = None
        if seen and len(seen.get("text", "")) > len(hit["text"]):
            combined = pg.merge(seen["text"], seen["posting_guard"],
                                hit["posting_guard"])
            seen.update(combined)
            # Chrome supplies longer text, not independent original-job identity.
            # Retain only the canonical/JobPosting proof parsed from the HTTP HTML.
            hit = {**seen, "source_kind": "http_html",
                   "source_url": effective_url,
                   "source_identity": hit["source_identity"] if same_source else {},
                   "title": hit["title"] or seen.get("title", "")}
            if same_source and posting.get("company"):
                hit["company"] = posting["company"]
    if ats:
        complete_ats = bool(ats["posting_guard"].get("source_verified"))
        # Never substitute another redirected page's JD for an ATS posting.
        selected_text = (_ashby_selected_text(hit["text"], ats, url)
                         if same_source else ats["text"])
        combined = pg.merge(selected_text, hit["posting_guard"],
                            ats["posting_guard"], source_witness=complete_ats)
        hit.update(combined)
        if complete_ats and ats.get("source_url") == url:
            if ats.get("native_record_identity"):
                hit["native_record_identity"] = ats["native_record_identity"]
            hit.update(source_kind="ats_html", source_url=url)
            if not same_source:
                hit.pop("company", None)
            if ats.get("company"):
                hit["company"] = ats["company"]
    if workday_intake:
        proof = {"page_scripts": []}
        if same_source and "hidden_text_retained" not in hit["posting_guard"]["reasons"]:
            _native_page_identity(url, proof, html)
        hit["native_record_identity"] = proof
    return keep_refusal(hit)


def _workday_http_page(url: str) -> tuple[str, str, bool] | None:
    """Keep the effective posting and the actual redirect chain for page proof."""
    from discovery.resolver import BROWSER_HEADERS

    redirect_hosts: list[str | None] = []
    read = _get(url, BROWSER_HEADERS, redirect_hosts=redirect_hosts)
    if read is None:
        redirect_hosts.clear()
        read = _get(url, {}, redirect_hosts=redirect_hosts)
    if read is None:
        return None
    html, effective = read
    same_source = (_same_posting_url(url, effective)
                   and all(host == urlsplit(url).hostname for host in redirect_hosts))
    return html, effective, same_source


def _get(url: str, headers: dict, *,
         redirect_hosts: list[str | None] | None = None) -> tuple[str, str] | None:
    """The page, or None when the server refused or the request failed.

    A non-2xx response used to be returned as if it were the posting. Meta's
    400 page — "Sorry, something went wrong" — came back as 126 characters of
    job description, nothing downstream objected, and the tailor would have
    written a résumé against it. A refusal is not a page.
    """
    if not _valid_reader_url(url):
        return None
    try:
        with httpx.Client(headers=headers, follow_redirects=True, timeout=25) as client:
            r = client.get(url)
    except httpx.HTTPError as exc:
        log.error("JD fetch failed for %s: %s", url, exc)
        return None
    # Only the Workday intake read tracks redirect hosts.
    if redirect_hosts is not None:
        _stop_on_challenge(r)
    if not 200 <= r.status_code < 300:
        log.warning("JD fetch refused for %s: HTTP %s", url, r.status_code)
        return None
    if redirect_hosts is not None:
        redirect_hosts.extend(urlsplit(str(response.url)).hostname
                              for response in r.history)
    return r.text, str(r.url)


def read_postings(urls: list[str], *, batch: int = 6, kind: str = "jd_sweep",
                  with_gone: bool = False, with_meta: bool = False,
                  failures: dict[str, str] | None = None):
    """Read several browser-only postings per session. {url: description}.

    Meta's postings cannot be read over HTTP at all, so each needs a real browser.
    Read one per session that cost ~5 minutes × 55 rows, serialised, each session
    waiting on any application in flight. The cost is session start-up, not page
    reads, so one session reads a handful.

    Two rules keep a batch honest. An entry is accepted only if its URL is one we
    asked for: a session that attributes one posting's text to another's URL is
    worse than one that fails, and it is the failure mode a batch invites. And a
    batch that comes back malformed loses only itself — the sweep carries on.
    """
    from tools.browser_runtime import TAB_HYGIENE

    urls = list(dict.fromkeys(url for url in urls if _valid_reader_url(url)))
    if not urls:
        return ({}, set()) if with_gone else {}
    _check_browser_reader()
    ok, why = available()
    if not ok:
        _note_browser_problem(why)
        raise PostingReadUnavailable(why)

    out: dict = {}
    gone: set[str] = set()
    for i in range(0, len(urls), batch):
        chunk = urls[i:i + batch]
        listing = "\n".join(f"- {u}" for u in chunk)
        task = (f"Read these {len(chunk)} job postings, one at a time. For each: open the "
                f"URL, wait for it to load, read the whole posting — responsibilities, "
                f"requirements, everything — then close its tab.\n\n{listing}\n\n"
                f"{TAB_HYGIENE}\n"
                "Write this JSON to the file you are told about and repeat it in your "
                "reply, with one entry per URL EXACTLY as given above. If a posting has "
                "been removed — the page says the job is no longer available, or "
                "redirects to a not-available page — set \"gone\": true for it and "
                "leave its description empty:\n"
                '{"postings": [{"url": "<the url, verbatim>", "title": "<role title>", '
                '"gone": false, "description": "<the full posting text, verbatim>"}]}')
        try:
            report, problem = _run(run_task(task, report_key="postings",
                                            timeout_s=120 * len(chunk), kind=kind, urls=chunk))
        except Exception as exc:  # noqa: BLE001 — one bad batch must not stop the sweep
            log.warning("posting batch failed: %s", exc)
            continue
        wanted = set(chunk)
        # Only the adapter's explicit, named outcomes charge an attempted member.
        # A missing member (including after a shared outage) is not such evidence.
        trusted = isinstance(report, BrowserPostingBatchReport)
        reported_failures = report.get("posting_failures") if trusted else None
        if failures is not None and isinstance(reported_failures, dict):
            for u, reason in reported_failures.items():
                if u in wanted and isinstance(reason, str) and named_posting_read_failure(reason):
                    failures[u] = reason
        if problem:
            _note_browser_problem(problem)
        entries = report.get("postings") if isinstance(report, dict) else None
        # Only the BrowserSkill partial-report shape witnesses completed members
        # when a later operation failed. Preserve legacy malformed-report behavior.
        if not isinstance(entries, list) or (problem and not isinstance(reported_failures, dict)):
            log.warning("posting batch returned nothing usable: %s", problem or "no list")
            if _browser_retry[0] > time.monotonic():
                break
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            u = str(entry.get("url") or "").strip()
            text = str(entry.get("description") or "").strip()
            if u not in wanted:
                log.warning("posting batch returned a URL that was not asked for: %s", u[:80])
                continue
            observed_url = entry.get("source_url", u)
            if not isinstance(observed_url, str) or not _same_posting_url(u, observed_url):
                # A reported requested URL does not witness where the browser landed.
                if trusted and failures is not None:
                    failures[u] = "Browser posting source changed"
                continue
            if entry.get("gone") is True or is_removal_notice(text):
                gone.add(u)
                continue
            if len(text) < 400:
                continue
            guarded = _guarded(str(entry.get("title") or ""), text)
            out[u] = guarded if with_meta else guarded["text"]
        if _browser_retry[0] > time.monotonic():
            break
    return (out, gone) if with_gone else out


_GONE_RX = re.compile(r"no longer available|position[- ]not[- ]available|has been removed|"
                      r"job (?:posting )?(?:is )?closed", re.I)

# A dedicated removal notice names THIS posting as unavailable and is not a
# full job description. A phrase about another role or option ("The previous
# position is no longer available", "Remote work is no longer available") on
# an otherwise open page is not a notice.
_REMOVAL_NOTICE_RX = re.compile(
    r"\b(?:this|the)\s+(?:job|posting|position|role|vacancy|listing|opening|page)"
    r"(?:\s+posting)?\b[^.\n]{0,40}?"
    r"\b(?:no longer available|has been removed|(?:is|has been) closed|not available)"
    r"|position[- ]not[- ]available|job (?:posting )?(?:is )?closed", re.I)
_REMOVAL_NOTICE_MAX_CHARS = 1200


def is_removal_notice(text: object) -> bool:
    """True only for a short page whose opening states this posting is gone."""
    if not isinstance(text, str):
        return False
    body = text.strip()
    if len(body) >= _REMOVAL_NOTICE_MAX_CHARS:
        return False
    return bool(_REMOVAL_NOTICE_RX.search(body[:400]))


def run_task(*args, **kwargs):
    from tools.browser_runtime import run_task as _rt

    return _rt(*args, **kwargs)


def available():
    from tools.browser_runtime import available as _av

    return _av()


def _run(coro):
    import asyncio

    try:
        return asyncio.run(coro)
    except RuntimeError:  # already inside a loop
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(coro)).result()


def _from_chrome(url: str, kind: str = "jd") -> dict | None:
    """Read the posting in the owner's own browser. Last resort, and slow."""
    import asyncio

    from tools.browser_runtime import available, configuration, run_task

    if not _valid_reader_url(url):
        return None
    _check_browser_reader()
    ok, why = available()
    if not ok:
        _note_browser_problem(why)
        raise PostingReadUnavailable(why)
    from tools.browser_runtime import TAB_HYGIENE

    task = (f"Open {url}, wait for it to load, and read the job posting.\n\n"
            f"{TAB_HYGIENE}\n"
            "Close the tab, then write this JSON to the file you are told about "
            "and repeat it in your reply:\n"
            '{"title": "<the role title>", "description": "<the full posting text, '
            'verbatim: responsibilities, requirements, everything>"}')
    try:
        report, problem = asyncio.run(
            run_task(task, report_key="description", timeout_s=300, kind=kind, urls=[url]))
    except RuntimeError:  # already inside a loop
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            report, problem = pool.submit(
                lambda: asyncio.run(run_task(task, report_key="description",
                                             timeout_s=300, kind=kind, urls=[url]))).result()
    if problem or not report:
        log.warning("could not read %s in the browser: %s", url, problem)
        why = problem or "The browser reader returned no posting report. Try reading it again."
        _note_browser_problem(why)
        raise PostingReadUnavailable(why)
    # BrowserSkill binds source_url to the actual PAGE inventory. Never let a
    # redirected report claim it read the requested posting. Legacy Chrome
    # reports have no observed URL, hence no source witness of their own.
    observed_url = report.get("source_url")
    if observed_url is not None and (
            not isinstance(observed_url, str)
            or not _same_posting_url(url, observed_url)):
        raise PostingReadUnavailable("Browser posting source changed")
    # Browser prose is *not* independent source HTML even at the same URL.
    # Do not promote the existing source_verified flag using its text alone.
    meta = _guarded(str(report.get("title", "")), str(report.get("description", "")),
                    normalize_terminal=configuration()["engine"] == "browser_skill")
    if observed_url is not None:
        meta["source_url"] = observed_url
    return meta


def fetch_jd(url: str, kind: str = "jd") -> str:
    """Just the text. `kind` says whether a browser read may wait for a live
    application ("jd_sweep") or is part of one ("jd")."""
    return fetch_jd_meta(url, kind=kind).get("text", "")
