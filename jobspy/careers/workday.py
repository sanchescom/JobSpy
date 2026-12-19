from __future__ import annotations

import logging
import re
import time
from datetime import date
from urllib.parse import parse_qs, urlparse

from jobspy.careers.base import BaseATSParser
from jobspy.model import JobPost, Location
from jobspy.util import create_session, markdown_converter, extract_emails_from_text, extract_job_type

logger = logging.getLogger("JobSpy:careers:workday")

# Workday's own career-site JSON (what the SPA calls), no auth:
#   POST https://{tenant}.wdN.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs   20 a page
#   GET  .../wday/cxs/{tenant}/{site}{externalPath}                            one posting
# Cloudflare in front answers ~half of the requests with 429 from a datacenter IP (12-2026),
# so the caller passes a rotating proxy and every request gets a few tries on fresh connections.
# `?q=Canada` on the career URL narrows a big tenant to one country (its search matches locations).
PAGE = 20
# ponytail: one GET per posting for the description, so big tenants are capped.
MAX_JOBS = 100
TRIES = 8  # ponytail: at ~20-50% pass rate 8 tries get most postings; a proxy pool with browser fingerprints if it drops further
_LOCALE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")


def parse_workday_url(career_url: str) -> tuple[str, str, str, str]:
    """(host, tenant, site, search) from https://resmed.wd3.myworkdayjobs.com/en-US/ResMed_External_Careers?q=Canada"""
    parsed = urlparse(career_url)
    host = parsed.hostname or ""
    parts = [p for p in parsed.path.split("/") if p]
    if parts and _LOCALE.match(parts[0]):
        parts = parts[1:]
    if not parts:
        raise ValueError(f"no Workday site in {career_url!r}")
    return host, host.split(".")[0], parts[0], parse_qs(parsed.query).get("q", [""])[0]


class WorkdayParser(BaseATSParser):
    platform = "workday"

    def __init__(self, proxies=None, ca_cert=None):
        super().__init__(proxies=proxies, ca_cert=ca_cert)
        # Our own 429 loop below; the base session's urllib3 retry would sleep and then raise instead.
        self.session = create_session(proxies=proxies, ca_cert=ca_cert, is_tls=False)
        # Cloudflare turns away the default python-requests agent outright.
        self.session.headers["User-Agent"] = "Mozilla/5.0 (compatible; ApplyWave/1.0; +https://applywave.app)"

    def _call(self, method: str, url: str, **kw):
        """One request, retried on 429 with a new connection (a new proxy exit IP)."""
        for attempt in range(TRIES):
            resp = self.session.request(method, url, timeout=25, **kw)
            if resp.status_code != 429:
                return resp
            self.session.close()  # drop the keep-alive tunnel so the next try exits from another IP
            time.sleep(2)
        return resp

    def fetch_jobs(self, career_url: str, company_name: str) -> list[JobPost]:
        host, tenant, site, search = parse_workday_url(career_url)
        api = f"https://{host}/wday/cxs/{tenant}/{site}"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}

        paths: list[str] = []
        offset, total = 0, None
        while offset < MAX_JOBS and (total is None or offset < total):
            resp = self._call("POST", f"{api}/jobs", headers=headers,
                              json={"appliedFacets": {}, "limit": PAGE, "offset": offset, "searchText": search})
            if not resp.ok:
                logger.warning("Workday list %d for %s/%s (offset %d)", resp.status_code, tenant, site, offset)
                break
            data = resp.json()
            if total is None:
                total = data.get("total") or 0  # only the first page carries the real total
            batch = data.get("jobPostings") or []
            paths += [j["externalPath"] for j in batch if j.get("externalPath")]
            if len(batch) < PAGE:
                break
            offset += PAGE

        results, failed = [], 0
        for path in dict.fromkeys(paths):
            try:
                resp = self._call("GET", f"{api}{path}", headers=headers)
                if resp.ok:
                    results.append(parse_workday_posting(resp.json(), host, site, company_name))
                else:
                    failed += 1
            except Exception as e:
                failed += 1
                logger.debug("Workday posting %s failed: %s", path, e)
        logger.info("Workday: %d jobs from %s/%s (total %s, %d failed)", len(results), tenant, site, total, failed)
        return results


def parse_workday_posting(data: dict, host: str, site: str, company_name: str) -> JobPost:
    info = data["jobPostingInfo"]
    req_loc = info.get("jobRequisitionLocation") or {}
    country = (req_loc.get("country") or {}).get("alpha2Code") or (info.get("country") or {}).get("descriptor")
    loc_text = info.get("location") or ""
    city = loc_text.split(",")[0].strip() if "," in loc_text else None
    description = markdown_converter(info.get("jobDescription") or "")
    posted = None
    if info.get("startDate"):
        try:
            posted = date.fromisoformat(info["startDate"][:10])
        except ValueError:
            pass
    req_id = info.get("jobReqId") or info.get("jobPostingId") or info.get("id")
    return JobPost(
        id=f"workday:{host.split('.')[0]}:{req_id}",
        title=info.get("title") or "",
        company_name=company_name,
        job_url=info.get("externalUrl") or f"https://{host}/{site}",
        location=Location(city=city, country=country),
        description=description,
        emails=extract_emails_from_text(description) if description else None,
        job_type=extract_job_type(description) if description else None,
        is_remote="remote" in f"{info.get('title', '')} {loc_text}".lower(),
        date_posted=posted,
    )
