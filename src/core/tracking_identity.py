"""Shared offline URL grammar and derived candidate bucket names.

Buckets select witnesses only; the intake matcher still decides identity.
"""
from __future__ import annotations

import functools
import hashlib


@functools.lru_cache(maxsize=1)
def _offline_tld_extract():  # noqa: ANN202
    """One extractor over the bundled offline public suffix list.

    Building a TLDExtract parses the whole suffix list into a trie (about 45 ms).
    apply-role resolves the stored URL of every custom-host row through
    `_manual_role_identity`, so a new extractor per call cost about 45 s of
    CPU per request. The configuration is fixed, so one instance gives the
    same answers.
    """
    import tldextract

    return tldextract.TLDExtract(suffix_list_urls=(), extra_suffixes=("test", "example"))


def _manual_role_identity(url: str) -> dict | None:
    """Closed URL/tenant/posting grammar for manual row identity, not a reader."""
    import hashlib
    import re
    from urllib.parse import parse_qsl, urlsplit

    token = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
    try:
        u = urlsplit(url)
        host = (u.hostname or "").lower().rstrip(".")
        if (u.scheme not in {"http", "https"} or not host or not
                re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host
                or u.username is not None or u.password is not None
                or u.port not in (None, 80 if u.scheme == "http" else 443)
                or "\\" in u.path or "%" in u.path or "//" in u.path):
            return None
        parts = [part for part in u.path.split("/") if part]
        query = parse_qsl(u.query, keep_blank_values=True)
    except ValueError:
        return None

    # Only explicit LinkedIn *job* identifiers are aliases. trackingId, generic
    # numbers and arbitrary jobId query parameters do not prove an alias.
    aliases = [v for k, v in query if k.lower().replace("-", "_")
               in {"linkedin_job_id", "linkedinjobid", "li_job_id"}]
    if any(not re.fullmatch(r"[0-9]{6,20}", value) for value in aliases):
        return None
    linkedin_id = aliases[0] if aliases else ""
    if any(value != linkedin_id for value in aliases):
        return None

    ats, tenant, posting, context = "custom", "", "", ""
    if host in {"linkedin.com", "www.linkedin.com"}:
        if len(parts) != 3 or parts[:2] != ["jobs", "view"] or not re.fullmatch(
                r"[0-9]{6,20}", parts[2]):
            return None
        if linkedin_id and linkedin_id != parts[2]:
            return None
        return {"ats": "linkedin", "company": "", "job_id": "",
                "linkedin_id": parts[2]}

    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io",
                "job-boards.eu.greenhouse.io"}:
        ats = "greenhouse"
        if len(parts) != 3 or parts[1] != "jobs":
            return None
        tenant, posting = parts[0], parts[2]
    elif host in {"jobs.ashbyhq.com", "jobs.lever.co", "jobs.eu.lever.co"}:
        ats = "ashby" if host == "jobs.ashbyhq.com" else "lever"
        if len(parts) != 2:
            return None
        tenant, posting = parts
    elif host == "apply.workable.com":
        ats = "workable"
        if len(parts) != 3 or parts[1] != "j":
            return None
        tenant, posting = parts[0], parts[2]
    elif host == "jobs.smartrecruiters.com":
        ats = "smartrecruiters"
        if len(parts) != 2:
            return None
        tenant, posting = parts[0], parts[1].split("-", 1)[0]
    else:
        workday = re.fullmatch(r"([a-z0-9_-]+)\.(wd[0-9]+)\.myworkdayjobs\.com", host)
        eightfold = re.fullmatch(r"([a-z0-9_-]+)\.eightfold\.ai", host)
        personio = re.fullmatch(r"([a-z0-9_-]+)\.jobs\.personio\.(?:de|com)", host)
        if workday:
            ats, tenant = "workday", workday[1]
            if len(parts) in (4, 5) and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
                parts = parts[1:]
            if len(parts) not in (3, 4) or parts[1] != "job":
                return None
            context = parts[0]
            posting = "/".join(parts[2:])
        elif eightfold:
            ats, tenant = "eightfold", eightfold[1]
            if len(parts) != 3 or parts[:2] != ["careers", "job"]:
                return None
            posting = parts[2]
        elif personio:
            ats, tenant = "personio", personio[1]
            if len(parts) != 2 or parts[0] != "job" or not parts[1].isdigit():
                return None
            posting = parts[1]

    if ats != "custom":
        # An Ashby org slug may be a registered domain (jobs.ashbyhq.com/example.com/...):
        # the API serves exactly that slug, so refusing the dot made the row unresolvable.
        tenant_token = (re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
                        if ats == "ashby" else token)
        if (not tenant_token.fullmatch(tenant) or tenant.endswith((".", "-"))
                or ".." in tenant
                or any(not token.fullmatch(p) for p in posting.split("/"))
                or (context and not token.fullmatch(context))):
            return None
        # The tenant (not the vendor hostname or body-supplied company) owns
        # the readable employer. Freeze this component in the storage pk.
        label = tenant.split(".")[0] if "." in tenant else tenant
        # A Workday posting can contain path segments. The separator is
        # outside the accepted token alphabet, so replacing '/' is bijective.
        identity_id = f"{ats}:{tenant.lower()}:{context.lower()}:{posting.replace('/', '.')}"
    else:
        # Keep the exact hostname/path posting identity. Resolve a conservative
        # employer hint with the bundled offline public suffix list (com.vn).
        registered = _offline_tld_extract()(host)
        if not registered.suffix or not registered.domain or not parts:
            return None
        label = registered.domain
        if not token.fullmatch(label):
            return None
        meaningful = sorted((k, v) for k, v in query
                            if not k.lower().startswith("utm_")
                            and k.lower() not in {"trackingid", "fbclid", "gclid"}
                            and k.lower().replace("-", "_") not in {
                                "linkedin_job_id", "linkedinjobid", "li_job_id"})
        signature = repr((host, u.path.rstrip("/"), meaningful))
        identity_id = "custom:" + hashlib.sha256(signature.encode()).hexdigest()[:24]

    generic = {"company", "unknown", "jobs", "job", "careers", "apply",
               "greenhouse", "ashby", "ashbyhq", "lever", "linkedin",
               "workday", "workable", "personio", "smartrecruiters",
               "breezy", "homerun", "phenom", "eightfold", "jobvite",
               "myworkdayjobs", "teamtailor", "recruitee"}
    # Shared applicant-tracking domains: the host (or its tenant subdomain) names
    # the vendor or the tenant slug, never a verified employer.
    shared_ats_domains = (
        "bamboohr.com", "breezy.hr", "homerun.co", "grnh.se", "greenhouse.io",
        "recruitee.com", "teamtailor.com", "applytojob.com", "jobvite.com",
        "workable.com", "ashbyhq.com", "lever.co", "smartrecruiters.com",
        "myworkdayjobs.com", "eightfold.ai", "personio.com", "personio.de",
        "pinpointhq.com", "comeet.co", "icims.com", "taleo.net", "jazz.co",
        "hire.jazzhr.com", "ripplingjobs.com", "rippling.com", "join.com",
        "freshteam.com", "hirehive.com", "dayforcehiring.com", "paylocity.com",
        "ultipro.com", "oraclecloud.com", "successfactors.com", "phenompeople.com",
    )
    provider_host = any(host == d or host.endswith("." + d) for d in shared_ats_domains)
    # A glued careers/jobs label (pmicareers, acmejobs) names a careers site,
    # not the employer; the page supplies the employer.
    generic_label = (label.lower() in generic
                     or re.search(r"(?:^|[-_])(?:careers|jobs|recruiting)$",
                                  label, re.I) is not None
                     or (ats == "custom" and re.search(
                         r"(?:careers|jobs|recruiting|hiring)$", label, re.I) is not None
                         and label.lower() not in {"careers", "jobs"}))
    if ats != "custom" and generic_label:
        return None
    # Known ATS paths expose an independent employer-bearing tenant; unknown
    # shared-provider hosts do not. Keep posting identity for the page read.
    company = ("" if ats == "custom" and (provider_host or generic_label) else
               " ".join(p for p in re.split(r"[-_]+", label) if p).title())
    return {"ats": ats, "company": company, "job_id": identity_id,
            "linkedin_id": linkedin_id}


def _bucket(kind: str, *parts: str) -> str:
    # A collision can only add candidates; the authoritative matcher rechecks
    # the exact parsed identity and source evidence.
    return "tracking:index:v1:" + kind + ":" + hashlib.sha256(
        repr(parts).encode("utf-8")).hexdigest()


def candidate_buckets(identity: dict, greenhouse_record: dict | None = None) -> set[str]:
    if identity["ats"] == "linkedin":
        return {_bucket("linkedin", identity["linkedin_id"])}
    keys = {_bucket("identity", identity["ats"], identity["job_id"])}
    if greenhouse_record and identity["ats"] == "greenhouse":
        keys.add(_bucket("source", greenhouse_record["greenhouse_custom_url"]))
    return keys


def row_buckets(row: dict) -> set[str]:
    url = row.get("jd_url")
    if not isinstance(url, str) or not url:
        return set()
    # Exact record-owned evidence must survive even malformed stored identity,
    # so do not condition source membership on a successful parse or valid PK.
    keys = {_bucket("source", url)} if row.get("ats") == "greenhouse" else set()
    parsed = _manual_role_identity(url)
    if parsed:
        if parsed["ats"] != "linkedin":
            keys.add(_bucket("identity", parsed["ats"], parsed["job_id"]))
        if parsed["linkedin_id"]:
            keys.add(_bucket("linkedin", parsed["linkedin_id"]))
    return keys
