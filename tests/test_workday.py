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
    p.session.request = lambda *a, **k: SimpleNamespace(status_code=next(codes))
    assert p._call("GET", "https://x").status_code == 200
