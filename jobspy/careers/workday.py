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
TRIES = 8  # 429 retries per request on average; the board gets TRIES * (pages + postings) / 4 in all
# ponytail: at ~20-50% pass rate this gets most postings; a proxy pool with browser fingerprints if it drops further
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
        """One request, retried on 429 with a new connection (a new proxy exit IP).

        Tries come from one budget for the whole board, so a throttled board stops
        early instead of spending TRIES on every posting.
        """
        while True:
            resp = self.session.request(method, url, timeout=25, **kw)
            if resp.status_code != 429:
                return resp
            self.budget -= 1
            if self.budget <= 0:
                return resp
            self.session.close()  # drop the keep-alive tunnel so the next try exits from another IP
            retry_after = str(resp.headers.get("Retry-After", "") or "")
            if retry_after.isdigit() and int(retry_after) > 10:
                return resp  # a long ban: don't retry before the server's deadline
            time.sleep(int(retry_after) if retry_after.isdigit() else 2)

    def fetch_jobs(self, career_url: str, company_name: str) -> list[JobPost]:
        host, tenant, site, search = parse_workday_url(career_url)
        api = f"https://{host}/wday/cxs/{tenant}/{site}"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}

        listed: dict[str, dict] = {}  # externalPath -> list entry
        offset, total = 0, None
        self.budget = TRIES * 4
        while offset < MAX_JOBS and (total is None or offset < total):
            try:
                resp = self._call("POST", f"{api}/jobs", headers=headers,
                                  json={"appliedFacets": {}, "limit": PAGE, "offset": offset, "searchText": search})
                data = resp.json() if resp.ok else None
            except Exception as e:  # keep the pages already listed
                if not listed:
                    raise
                logger.warning("Workday list failed for %s/%s (offset %d): %s", tenant, site, offset, e)
                break
            if data is None:
                logger.warning("Workday list %d for %s/%s (offset %d)", resp.status_code, tenant, site, offset)
                break
            if total is None:
                total = data.get("total") or 0  # only the first page carries the real total
            batch = data.get("jobPostings") or []
            listed.update((j["externalPath"], j) for j in batch if j.get("externalPath"))
            if len(batch) < PAGE:
                break
            offset += PAGE
        self.budget = max(self.budget, 0) + TRIES * len(listed) // 4

        results, failed = [], 0
        for path, entry in listed.items():
            post = None
            if self.budget > 0:
                try:
                    resp = self._call("GET", f"{api}{path}", headers=headers)
                    if resp.ok:
                        post = parse_workday_posting(resp.json(), host, site, company_name, path)
                except Exception as e:
                    logger.debug("Workday posting %s failed: %s", path, e)
            if post is None:
                failed += 1
                post = workday_listing_post(entry, host, site, company_name, path)
            if post:
                results.append(post)
        logger.info("Workday: %d jobs from %s/%s (total %s, %d without details)", len(results), tenant, site, total, failed)
        return results


def workday_listing_post(entry: dict, host: str, site: str, company_name: str, path: str) -> JobPost | None:
    """A posting from its list entry alone, when its detail request failed. Needs the req id."""
    req_id = next(iter(entry.get("bulletFields") or []), None)
    if not req_id or not entry.get("title"):
        return None
    loc_text = entry.get("locationsText") or ""
    city = None if re.fullmatch(r"\d+ Locations?", loc_text) else loc_text.split(",")[0].strip() or None
    return JobPost(
        id=f"workday:{host.split('.')[0]}:{req_id}",
        title=entry["title"],
        company_name=company_name,
        job_url=f"https://{host}/{site}{path}",
        location=Location(city=city),
        is_remote="remote" in f"{entry['title']} {loc_text}".lower(),
    )


def parse_workday_posting(data: dict, host: str, site: str, company_name: str, path: str = "") -> JobPost:
    info = data["jobPostingInfo"]
    req_loc = info.get("jobRequisitionLocation") or {}
    country = (req_loc.get("country") or {}).get("alpha2Code") or (info.get("country") or {}).get("descriptor")
    loc_text = info.get("location") or ""
    city = loc_text.split(",")[0].strip() or None
    description = markdown_converter(info.get("jobDescription") or "")
    posted = None
    if info.get("startDate"):
        try:
            posted = date.fromisoformat(info["startDate"][:10])
        except ValueError:
            pass
    req_id = info.get("jobReqId") or info.get("jobPostingId") or info.get("id")
    remote_type = str(info.get("remoteType") or "").strip().lower()
    return JobPost(
        id=f"workday:{host.split('.')[0]}:{req_id}",
        title=info.get("title") or "",
        company_name=company_name,
        job_url=info.get("externalUrl") or f"https://{host}/{site}{path}",
        location=Location(city=city, country=country),
        description=description,
        emails=extract_emails_from_text(description) if description else None,
        job_type=list(dict.fromkeys((extract_job_type(info.get("timeType") or "") or [])
                                    + ((extract_job_type(description) if description else None) or []))) or None,
        is_remote=True if "remote" in remote_type else (False if remote_type else
                                                        "remote" in f"{info.get('title', '')} {loc_text}".lower()),
        date_posted=posted,
    )
