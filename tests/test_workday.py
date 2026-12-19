"""Workday: tenant/site/search from the career URL, posting JSON → JobPost, 429 retried."""
from types import SimpleNamespace

from jobspy.careers import detect_platform, get_parser
from jobspy.careers.workday import WorkdayParser, parse_workday_posting, parse_workday_url


def test_workday_url_and_posting():
    url = "https://resmed.wd3.myworkdayjobs.com/en-US/ResMed_External_Careers?q=Canada"
    assert detect_platform(url) == "workday" and isinstance(get_parser(url), WorkdayParser)
    assert parse_workday_url(url) == ("resmed.wd3.myworkdayjobs.com", "resmed", "ResMed_External_Careers", "Canada")
    assert parse_workday_url("https://x.wd1.myworkdayjobs.com/Site/job/a")[2:] == ("Site", "")
    post = parse_workday_posting({"jobPostingInfo": {
        "title": "Software Engineer", "jobDescription": "<p>Build &amp; ship</p>",
        "location": "Halifax, Canada", "startDate": "2026-11-18", "jobReqId": "JR_055285",
        "externalUrl": "https://resmed.wd3.myworkdayjobs.com/ResMed_External_Careers/job/x",
        "jobRequisitionLocation": {"country": {"alpha2Code": "CA"}},
    }}, "resmed.wd3.myworkdayjobs.com", "ResMed_External_Careers", "ResMed")
    assert post.id == "workday:resmed:JR_055285" and post.location.city == "Halifax"
    assert post.location.country == "CA" and post.date_posted.day == 18 and "Build & ship" in post.description


def test_workday_retries_429(monkeypatch):
    import jobspy.careers.workday as wd
    monkeypatch.setattr(wd.time, "sleep", lambda s: None)
    codes = iter([429, 429, 200])
    p = WorkdayParser()
    p.budget = 5
    p.session.request = lambda *a, **k: SimpleNamespace(status_code=next(codes), headers={})
    assert p._call("GET", "https://x").status_code == 200 and p.budget == 3
    p.budget, codes = 1, iter([429, 200])
    assert p._call("GET", "https://x").status_code == 429  # budget spent: give up, no extra sleep


def test_workday_listing_fallback_and_structured_fields():
    from jobspy.careers.workday import workday_listing_post
    entry = {"title": "Software Engineer", "locationsText": "Halifax", "bulletFields": ["JR_1"]}
    post = workday_listing_post(entry, "r.wd3.myworkdayjobs.com", "Ext", "R", "/job/Halifax/SE_JR_1")
    assert post.id == "workday:r:JR_1" and post.location.city == "Halifax"
    assert post.job_url == "https://r.wd3.myworkdayjobs.com/Ext/job/Halifax/SE_JR_1"
    assert workday_listing_post({"title": "x"}, "r.wd3", "Ext", "R", "/p") is None
    assert workday_listing_post({**entry, "locationsText": "2 Locations"}, "r.wd3", "Ext", "R", "/p").location.city is None
    full = parse_workday_posting({"jobPostingInfo": {"title": "Remote Sensing Engineer", "location": "London",
                                                     "jobReqId": "J2", "timeType": "Part time", "remoteType": "On-site"}},
                                 "r.wd3.myworkdayjobs.com", "Ext", "R", "/job/x")
    assert full.location.city == "London" and full.is_remote is False
    assert full.job_url == "https://r.wd3.myworkdayjobs.com/Ext/job/x" and full.job_type
    fr = parse_workday_posting({"jobPostingInfo": {"title": "SE", "jobReqId": "J3", "remoteType": "Fully Remote"}},
                               "r.wd3.myworkdayjobs.com", "Ext", "R")
    assert fr.is_remote is True
