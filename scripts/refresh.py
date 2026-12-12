#!/usr/bin/env python3
"""Refresh the public job ledger (state/jobs.json) and render index.html.

Python 3.10+ standard library only.

Safety rules the code enforces:

* Only HTTPS requests to hosts listed in config/public_sources.json with
  ``"fetch": true``. Redirects must stay on the same host. Responses are
  size-capped, requests are sequential with per-host delays, and robots.txt
  is honoured where configured. Hosts with ``"fetch": false`` are link-only:
  the page may point at them (job links, the employers' own site icons used
  as card logos) but this script never requests them.
* A failed, blocked, partial, or ambiguous source keeps that company's
  last-known-good rows. Rows are removed only on an explicit closed signal
  (HTTP 410, a "no longer available"/"filled" page where the adapter trusts one,
  a closed Workday flag (GE HealthCare also needs the job absent from its complete listing),
  an empty Oracle detail for an unlisted job), a passed closing date, the 30-day
  age-out, or two absences from complete listings in consecutive healthy runs
  (some adapters also require exact 404/410 evidence each time). A failed run, or an
  ambiguous observation in a run that reads a listing, resets the absence streak; a run that looks at no listing
  (Siemens between daily discoveries) and a removal-guard hold leave it unchanged. Search absence alone never
  removes a row at once. A run that would remove most of a company's rows is held,
  and the removal is applied only when a second complete healthy run at least one
  cadence later sees the same removal.
* Source budgets must sum to at most RUN_BUDGET_S, so every source gets its own
  budget inside the workflow timeout.
* Reports contain counts, public job IDs, and reason codes only; fetched
  payloads are never logged.
* Private exclusions come from the EXCLUDED_PUBLIC_IDS_JSON environment
  variable or the git-ignored config/excluded_public_ids.local.json. They are
  never written to a tracked file or named in reports; bad input fails closed.

Usage (run from anywhere; paths resolve against the repository root):
  python scripts/refresh.py refresh [--now ISO] [--offline] [--dry-run]
                                    [--fixtures FILE] [--github-output FILE] [--summary FILE]
                                    [--outcome FILE]
  python scripts/refresh.py render [--out PATH]
  python scripts/refresh.py alert --outcome FILE --out PATH --ledger-url URL
  python scripts/refresh.py alert-verify PATH
  python scripts/refresh.py check
  python scripts/refresh.py scan [ROOT]
  python scripts/refresh.py seed --from-html PATH --as-of YYYY-MM-DD
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime as dt
import email.utils
import hashlib
import html
import http.client
import json
import os
import random
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zlib
from typing import Callable, Iterable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = "state/jobs.json"
TEMPLATE_PATH = "templates/index.template.html"
INDEX_PATH = "index.html"
CONFIG_PATH = "config/public_sources.json"
# Private exclusions are never published: CI passes them in this environment variable (a repository
# secret); local runs may use the git-ignored file instead. Missing or malformed input fails closed.
EXCLUDED_ENV = "EXCLUDED_PUBLIC_IDS_JSON"
EXCLUDED_LOCAL_PATH = "config/excluded_public_ids.local.json"
MAX_EXCLUDED_BYTES = 65_536

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")  # Asia/Kolkata has no DST
MON = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
BANDS = ("n", "1", "2")
LIVENESS = ("live", "unconfirmed", "absent")
COMPANY_STATUSES = ("seed", "ok", "stale", "static")

USER_AGENT = "job-openings-ledger-refresh/2 (public job-ledger bot; low-rate, sequential)"
ROBOTS_TOKEN = "job-openings-ledger-refresh"
HTML_ACCEPT = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"
JSON_ACCEPT = "application/json"

MAX_BYTES = 4_000_000          # decoded body cap
MAX_ROBOTS_BYTES = 500_000
REQUEST_TIMEOUT_S = 25.0       # per socket operation
REQUEST_WALL_S = 60.0          # whole response, so a slow-drip server cannot hold a request open
MAX_ATTEMPTS = 3               # per request, transient failures only
MAX_RETRY_AFTER_S = 60.0
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 3
BLOCK_TRIP = 3                 # consecutive blocked page checks before a source stops probing
REMOVAL_GUARD_MIN = 3          # a run may not remove >= this many rows AND more than half
REMOVAL_DETAIL = "removal guard"
REFRESH_CADENCE = dt.timedelta(hours=6)   # a held removal needs a re-check this much later (two schedule slots)
MAX_HOLD_IDS = 2000
SHRINK_MIN_PRIOR = 10          # listing-size shrink guard applies once a listing had this many
SHRINK_DETAIL = "suspicious listing shrink"
DRIFT_DETAIL = "listing changed during pagination"   # the total moved mid-walk: a posting arrived or left
SCREENED_TTL_DAYS = 45
# screened[id] = "YYYY-MM-DD" (day screened) or "YYYY-MM-DD#<fingerprint>" when the source record is
# fingerprinted; a changed fingerprint means the record changed and the ID is screened again.
SCREENED_VALUE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:#([0-9a-f]{12}))?")
ABSENCES_TO_REMOVE = 2

# --------------------------------------------------------------------------- company specs
# Endpoints live in code; config only selects a mode and tunes caps/delays.


@dataclasses.dataclass(frozen=True)
class CompanySpec:
    url_re: re.Pattern
    modes: frozenset
    hosts: frozenset          # hosts the company's links and fetches may use
    logo: str                 # the employer's own site icon; the visitor's browser loads it, this script never does
    apply: str                # the posting's apply page: a template over {url} (the posting) and {id} (its job ID)

    @property
    def logo_host(self) -> str:
        return urllib.parse.urlsplit(self.logo).hostname or ""

    @property
    def apply_host(self) -> str:
        return urllib.parse.urlsplit(self.apply.format(url="https://x.invalid/", id="0")).hostname or ""


def _spec(url_re: str, modes: Iterable[str], hosts: Iterable[str], logo: str, apply: str = "{url}") -> CompanySpec:
    return CompanySpec(re.compile(url_re), frozenset(modes) | {"static"}, frozenset(hosts), logo, apply)


# Where each portal's apply flow starts, checked in a browser on 4 Nov 2026. Workday: the posting's own path plus
# /apply (sign-in, then the form; the slug is ignored, only the ID matters). Oracle Recruiting: /apply/email.
# Avature (Siemens): the ApplicationMethods page. Jibe (ZS, AMD): the iCIMS sign-in the portal's own Apply button
# opens. Eightfold (Qualcomm): /careers/apply?pid=. Accenture: mycareer.accenture.com with the requisition ID.
# D. E. Shaw: one application form for every role. AstraZeneca's Apply button opens an Eightfold page whose ID is
# not derivable from the posting, so its button opens the posting itself (the default).
APPLY_WORKDAY = "{url}/apply"
APPLY_ORACLE = "{url}/apply/email"


# Card logos are the icons the employers publish for their own sites (favicon / apple-touch-icon), referenced
# by URL and loaded by the reader's browser with no referrer; nothing is downloaded or stored here. Each is the
# largest icon the employer publishes on its own hosts (vector where one exists); every URL was checked to load in
# Chromium and WebKit on 2 Nov 2026, and one that stops loading falls back to the company's initials.
COMPANY_SPECS = {
    "Siemens": _spec(r"https://jobs\.siemens\.com/en_US/externaljobs/JobDetail/(\d{5,7})",
                     {"siemens_avature_html"}, {"jobs.siemens.com"}, "https://www.siemens.com/_static/favicon.svg",
                     "https://jobs.siemens.com/en_US/externaljobs/ApplicationMethods?folderId={id}"),
    "GE Vernova": _spec(r"https://careers\.gevernova\.com/[a-z0-9]+(?:-[a-z0-9]+)*/job/(R\d{6,8})",
                        {"gevernova_paradox_api"}, {"careers.gevernova.com"},
                        "https://careers.gevernova.com/favicon-192x192.png",
                        "https://gevernova.wd5.myworkdayjobs.com/Vernova_ExternalSite/job/Bengaluru/Apply_{id}/apply"),
    "IQVIA": _spec(r"https://jobs\.iqvia\.com/en/jobs/(R\d{6,8})-0",
                   {"iqvia_workday_cxs"}, {"jobs.iqvia.com", "iqvia.wd1.myworkdayjobs.com"},
                   "https://www.iqvia.com/Content/Shotgun/img/favicon/apple-icon-precomposed.png?v=4",
                   "https://iqvia.wd1.myworkdayjobs.com/IQVIA/job/Bengaluru/Apply_{id}/apply"),
    "JPMorganChase": _spec(r"https://jpmc\.fa\.oraclecloud\.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/(\d{6,12})",
                           {"jpm_oracle_ce"}, {"jpmc.fa.oraclecloud.com"},
                           "https://www.jpmorganchase.com/etc.clientlibs/cws/clientlibs/clientlib-base/resources/jpmc/images/"
                           "jpmc-favicon-152.png", APPLY_ORACLE),
    "GE HealthCare": _spec(r"https://gehc\.wd5\.myworkdayjobs\.com/GEHC_ExternalSite/job/[A-Za-z0-9-]+/"
                           r"[A-Za-z0-9-]+_(R\d{6,8})(?:-\d{1,3})?",
                           {"gehc_workday_cxs"}, {"gehc.wd5.myworkdayjobs.com"},
                           "https://www.gehealthcare.com/etc.clientlibs/gehealthcare/clientlibs/clientlib-site/resources/favicons/"
                           "favicon-512x512.png", APPLY_WORKDAY),
    # zs.com publishes its mark as the Organization logo of its home page; its favicons are 32 px bitmaps.
    "ZS": _spec(r"https://jobs\.zs\.com/jobs/(\d{3,8})", {"zs_jibe_api"}, {"jobs.zs.com"},
                "https://www.zs.com/media_1b8724fe009e8982e66a149bbca1eb3e1e1d909e9.svg",
                "https://incareers-zs.icims.com/jobs/{id}/login"),
    "Accenture": _spec(r"https://www\.accenture\.com/in-en/careers/jobdetails\?id=([A-Za-z0-9-]{6,40})_en",
                       {"accenture_findjobs_api"}, {"www.accenture.com"},
                       "https://www.accenture.com/content/dam/accenture/final/images/icons/symbol/Acc_GT_Dimensional_RGB.svg",
                       "https://mycareer.accenture.com/?source=careers&JRID={id}"),
    "Lilly": _spec(r"https://lilly\.wd115\.myworkdayjobs\.com/LLY/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+"
                   r"_(R-\d{5,7})(?:-\d{1,3})?", {"workday_cxs"}, {"lilly.wd115.myworkdayjobs.com"},
                   "https://www.lilly.com/apple-touch-icon.png", APPLY_WORKDAY),
    "AstraZeneca": _spec(r"https://careers\.astrazeneca\.com/job/[^/\s\"]+/[^/\s\"]+/\d{3,6}/(\d{6,14})",
                         {"astrazeneca_talentbrew_html"}, {"careers.astrazeneca.com"},
                         "https://www.astrazeneca.com/etc/designs/az/img/favicons/icon-apple-touch-icon-152x152.png"),
    "Shell": _spec(r"https://shell\.wd3\.myworkdayjobs\.com/ShellCareers/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+"
                   r"_(R\d{5,8})(?:-\d{1,3})?", {"workday_cxs"}, {"shell.wd3.myworkdayjobs.com"},
                   "https://www.shell.com/etc.clientlibs/amidala/clientlibs/theme-base/resources/favicon/favicon.svg",
                   APPLY_WORKDAY),
    "GE Aerospace": _spec(r"https://geaerospace\.wd5\.myworkdayjobs\.com/GE_ExternalSite/job/(?:[A-Za-z0-9._~%-]+/)?"
                          r"[A-Za-z0-9._~%-]+_(R\d{6,9})(?:-\d{1,3})?", {"workday_cxs"}, {"geaerospace.wd5.myworkdayjobs.com"},
                          "https://www.geaerospace.com/themes/custom/aero_sub_theme/favicon.ico", APPLY_WORKDAY),
    # fractal.ai declares its icon on the Framer asset CDN that hosts its site; there is no copy on fractal.ai.
    "Fractal": _spec(r"https://fractal\.wd1\.myworkdayjobs\.com/Careers/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+"
                     r"_(SR-\d{4,7})(?:-\d{1,3})?", {"workday_cxs"}, {"fractal.wd1.myworkdayjobs.com"},
                     "https://framerusercontent.com/images/2NEvcDMv0ErqoXzQe3A9Z2TJgiE.png", APPLY_WORKDAY),
    "D. E. Shaw India": _spec(r"https://www\.deshawindia\.com/careers/[A-Za-z0-9-]+-(\d{3,7})",
                              {"deshaw_nextdata_html"}, {"www.deshawindia.com"}, "https://www.deshawindia.com/favicon.ico",
                              "https://www.apply.deshawindia.com/ApplicationPage1.html?entity=DESIS"),
    "Honeywell": _spec(r"https://careers\.honeywell\.com/en/sites/Honeywell/job/(\d{5,8})", {"oracle_ce"},
                       {"careers.honeywell.com", "ibqbjb.fa.ocs.oraclecloud.com"},
                       "https://www.honeywell.com/content/dam/honcorp/us-en/common-assets/logos/"
                       "hon-honeywell-technologies-logo-mini.svg", APPLY_ORACLE),
    # careers.amd.com names amd.com's header mark as its hiring-organisation logo. amd.com was unreachable from the
    # checking network on 2 Nov 2026, so this one is unverified; a card whose icon fails to load shows the initials.
    "AMD": _spec(r"https://careers\.amd\.com/jobs/(\d{4,7})", {"jibe_api"}, {"careers.amd.com"},
                 "https://www.amd.com/content/dam/code/images/header/amd-header-logo.svg",
                 "https://global-external-amd.icims.com/jobs/{id}/login"),
    # The careers site's own icon is a 1044 px PNG served under the favicon.ico name; qualcomm.com has 32 px bitmaps.
    "Qualcomm": _spec(r"https://careers\.qualcomm\.com/careers/job/(\d{9,15})", {"eightfold_pcsx_api"},
                      {"careers.qualcomm.com"}, "https://careers.qualcomm.com/favicon.ico",
                      "https://careers.qualcomm.com/careers/apply?pid={id}"),
    # Deloitte India, Sri Lanka and Mauritius hire through one SAP SuccessFactors career site. Its icon is the
    # SuccessFactors-hosted PNG the site declares; deloitte.com's own favicons are 32 px bitmaps. The apply flow is
    # the site's own /talentcommunity/apply/{id}/ page (robots-disallowed for crawlers, fine for a reader's tap).
    "Deloitte": _spec(r"https://southasiacareers\.deloitte\.com/job/[A-Za-z]+/(\d{6,10})/", {"sf_csb_html"},
                      {"southasiacareers.deloitte.com"},
                      "https://rmkcdn.successfactors.com/2cbbbe22/7149328e-85fa-4cd9-adeb-7.png",
                      "https://southasiacareers.deloitte.com/talentcommunity/apply/{id}/?locale=en_US"),
    # EY (incl. GDS India: Kochi, Thiruvananthapuram, Bengaluru) hires through one global SuccessFactors site whose
    # paths carry an /ey prefix. Its icon is the SuccessFactors-hosted ICO the site declares (careers.ey.com's own
    # favicon is a 16 px bitmap). Postings list several cities; the ID-only /ey/job/India/{id}/ slug is served.
    "EY": _spec(r"https://careers\.ey\.com/ey/job/[A-Za-z]+/(\d{8,12})/", {"sf_csb_html"}, {"careers.ey.com"},
                "https://rmkcdn.successfactors.com/bcfdbc8a/013850a8-6899-42b9-89b8-9.ico",
                "https://careers.ey.com/ey/talentcommunity/apply/{id}/?locale=en_US"),
    # amazon.jobs: the public posting page /en/jobs/{id_icims}/{slug}. Its icon is the site's own favicon.ico (a
    # multi-size ICO, checked 11 Nov 2026). The Apply button is the posting itself: the apply flow lives on another
    # host (account.amazon.jobs) that the ledger does not list.
    "Amazon": _spec(r"https://www\.amazon\.jobs/en/jobs/(\d{6,10})/[a-z0-9]+(?:-[a-z0-9]+)*", {"amazon_jobs_api"},
                    {"www.amazon.jobs"}, "https://www.amazon.jobs/favicon.ico"),
    # Tesco (Tesco India, Bengaluru) hires through an Avature portal. The ID-only JobDetail/{id} address is served
    # (the slug is optional); its icon is the portal's own favicon.ico; Apply is the portal's ApplicationMethods page.
    "Tesco": _spec(r"https://careers\.tesco\.com/en_GB/careers/JobDetail/(\d{5,7})", {"tesco_avature_html"},
                   {"careers.tesco.com"}, "https://careers.tesco.com/portal/21/favicon.ico",
                   "https://careers.tesco.com/en_GB/careers/ApplicationMethods?jobId={id}"),
    # Novotech (clinical CRO) runs Oracle Recruiting CE (site CX_1) on a shared Oracle host. Its icon is the
    # apple-touch-icon novotech-cro.com declares (checked 18 Nov 2026).
    "Novotech": _spec(r"https://fa-euzi-saasfaprod1\.fa\.ocs\.oraclecloud\.com/hcmUI/CandidateExperience/en/sites/CX_1/"
                      r"job/(\d{3,7})", {"oracle_ce"}, {"fa-euzi-saasfaprod1.fa.ocs.oraclecloud.com"},
                      "https://novotech-cro.com/themes/novotech2022/images/apple-touch-icon.png", APPLY_ORACLE),
    # S&P Global hires through Workday (SPGI_Careers). Its icon is the PNG its careers site (careers.spglobal.com)
    # declares on its CDN; www.spglobal.com refuses non-browser requests for its own favicon (checked 18 Nov 2026).
    "S&P Global": _spec(r"https://spgi\.wd5\.myworkdayjobs\.com/SPGI_Careers/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+"
                        r"_(\d{6,7})(?:-\d{1,3})?", {"workday_cxs"},
                        {"spgi.wd5.myworkdayjobs.com"},
                        "https://cms.jibecdn.com/prod/spglobal/assets/FAVICON-en-us-1606120655925.png", APPLY_WORKDAY),
    # Emerson runs Oracle Recruiting CE (site CX_1) on a shared Oracle host; its icon is emerson.com's favicon.ico.
    "Emerson": _spec(r"https://hdjq\.fa\.us2\.oraclecloud\.com/hcmUI/CandidateExperience/en/sites/CX_1/job/(\d{6,10})",
                     {"oracle_ce"}, {"hdjq.fa.us2.oraclecloud.com"}, "https://www.emerson.com/favicon.ico", APPLY_ORACLE),
    # HSBC hires through an Eightfold site whose own icon is a 16 px PNG; hsbc.com publishes a 180 px touch icon.
    "HSBC": _spec(r"https://portal\.careers\.hsbc\.com/careers/job/(\d{9,15})", {"eightfold_pcsx_api"},
                  {"portal.careers.hsbc.com"}, "https://www.hsbc.com/apple-touch-icon.png",
                  "https://portal.careers.hsbc.com/careers/apply?pid={id}&domain=hsbc.com"),
}
JOB_ID_RE = {
    "Siemens": re.compile(r"\d{5,7}"), "GE Vernova": re.compile(r"R\d{6,8}"),
    "IQVIA": re.compile(r"R\d{6,8}"), "JPMorganChase": re.compile(r"\d{6,12}"),
    "GE HealthCare": re.compile(r"R\d{6,8}"), "ZS": re.compile(r"\d{3,8}"),
    "Accenture": re.compile(r"(?:AIOC-S\d{6,10}|ATCI-\d{5,9}-S\d{5,9}|R\d{6,10}|\d{6,10})"),
    "Lilly": re.compile(r"R-\d{5,7}"), "AstraZeneca": re.compile(r"\d{6,14}"), "Shell": re.compile(r"R\d{5,8}"),
    "GE Aerospace": re.compile(r"R\d{6,9}"), "Fractal": re.compile(r"SR-\d{4,7}"),
    "D. E. Shaw India": re.compile(r"\d{3,7}"), "Honeywell": re.compile(r"\d{5,8}"), "AMD": re.compile(r"\d{4,7}"),
    "Qualcomm": re.compile(r"\d{9,15}"),
    "Deloitte": re.compile(r"\d{6,10}"), "EY": re.compile(r"\d{8,12}"),
    "Amazon": re.compile(r"\d{6,10}"),
    "Tesco": re.compile(r"\d{5,7}"), "Novotech": re.compile(r"\d{3,7}"), "S&P Global": re.compile(r"\d{6,7}"),
    "Emerson": re.compile(r"\d{6,10}"), "HSBC": re.compile(r"\d{9,15}"),
}

# Target regions. A posting qualifies when any of its locations names one of these terms; the two region
# keys are what the config and the page speak of, the terms are how employers actually write the places
# (Kerala postings mostly name the city, so the state's cities are listed too).
# Kerala cities with the aliases and IT campuses employers write for them; the page's location filter lists a
# city under its first name once a posting names any of its terms.
KERALA_CITIES = (
    ("Kochi", ("kochi", "cochin", "ernakulam", "kakkanad", "infopark")),
    ("Thiruvananthapuram", ("thiruvananthapuram", "trivandrum", "technopark")),
    ("Kozhikode", ("kozhikode", "calicut")),
    ("Thrissur", ("thrissur",)), ("Kollam", ("kollam",)), ("Kannur", ("kannur",)), ("Palakkad", ("palakkad",)),
    ("Alappuzha", ("alappuzha",)), ("Kottayam", ("kottayam",)), ("Malappuram", ("malappuram",)),
)
REGION_TERMS = {
    "bengaluru": ("bengaluru", "bangalore"),
    "kerala": ("kerala",) + tuple(term for _name, terms in KERALA_CITIES for term in terms),
}
REGION_LABELS = {"bengaluru": "Bengaluru", "kerala": "Kerala"}

SIEMENS_BASE = "https://jobs.siemens.com"
SIEMENS_SEARCH = SIEMENS_BASE + "/en_US/externaljobs/SearchJobs"
# Newest posted first. The sort is a request parameter, not session state: the portal's sort form POST
# answers with a sorted page, but the following listing GETs fall back to relevance order (verified
# 1 Nov 2026), which made discovery stop early or screen stale roles. Every listing page carries the sort.
SIEMENS_LIST = (SIEMENS_SEARCH + "/?folderRecordsPerPage=6&folderOffset={offset}&search={search}"
                "&folderSort=postedDate&folderSortDirection=DESC")
SIEMENS_DETAIL = SIEMENS_BASE + "/en_US/externaljobs/JobDetail/{id}"
SIEMENS_PAGE_SIZE = 6              # the portal ignores other folderRecordsPerPage values
SIEMENS_CARD = re.compile(
    r'article__header__text__title[^"]*"[^>]*>\s*<a[^>]*href="[^"]*JobDetail/(?:[^"/?#]+/)?(\d{5,7})"[^>]*>(.*?)</a>',
    re.S)
SIEMENS_FIELD = re.compile(
    r'article__content__view__field__label"[^>]*>(.*?)</div>\s*'
    r'<div[^>]*article__content__view__field__value"[^>]*>(.*?)</div>', re.S)

IQVIA_API = "https://iqvia.wd1.myworkdayjobs.com/wday/cxs/iqvia/IQVIA"
IQVIA_FRONT = "https://jobs.iqvia.com/en/jobs/{id}-0"
WD_PATH = re.compile(r"/job/[A-Za-z0-9._~%-]+/[A-Za-z0-9._~%-]+_(R\d{6,8})(?:-\d{1,3})?")
WD_PAGE = 20

GE_BASE = "https://careers.gevernova.com"
GE_BOOT = GE_BASE + "/jobs"
GE_LIST = (GE_BASE + "/api/get-jobs?radius=15&filter%5Bcity%5D%5B0%5D={city}"
           "&enable_kilometers=false&page_size=20&page_number={page}")
GE_LIST_BODY = {"disable_switch_search_mode": False, "site_available_languages": ["de", "fr", "en", "en-us"]}
GE_PATH = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*/job/(R\d{6,8})")
GE_PAGE = 20

# Oracle Recruiting Candidate Experience (public, unauthenticated REST). Keyword search matches text,
# not location, so target roles are found through the LOCATIONS facet: an unfiltered search names the
# facet IDs, then each target-city facet is paginated in full (TotalJobsCount sits in items[0]).
JPM_REST = "https://jpmc.fa.oraclecloud.com/hcmRestApi/resources/latest/"
JPM_SEARCH = (JPM_REST + "recruitingCEJobRequisitions?onlyData=true"
              "&expand=requisitionList.secondaryLocations,locationsFacet"
              "&finder=findReqs;siteNumber=CX_1001,facetsList=LOCATIONS,limit=25,offset={offset},"
              "sortBy=POSTING_DATES_DESC{facet}")
JPM_FACET = ",selectedLocationsFacet={id}"
JPM_DETAIL = (JPM_REST + "recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
              "&finder=ById;Id=%22{id}%22,siteNumber=CX_1001")
JPM_FRONT = "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/{id}"
JPM_PAGE = 25
JPM_COUNT_SLACK = 1     # a facet may list one requisition fewer than it counts (see _jpm_listing)
# Section headings such as "Required qualifications, capabilities, and skills:" may be followed by the
# requirements on the same line or on the next lines; the heading words themselves are not content.
JPM_REQUIRED_HEAD = re.compile(r"required qualifications(?:\s*(?:,|&|\band\b|\bcapabilities\b|\bskills\b))*\s*[:\-–—]?",
                               re.I)
JPM_PREFERRED_HEAD = re.compile(r"preferred qualifications", re.I)
# Other Oracle Recruiting CE tenants read exactly like JPMorganChase: (REST base, site number, public job URL).
# Their search and detail URLs are the JPM templates with those two values swapped in (_oracle_urls).
ORACLE_SITES = {
    "JPMorganChase": (JPM_REST, "CX_1001", JPM_FRONT),
    "Honeywell": ("https://ibqbjb.fa.ocs.oraclecloud.com/hcmRestApi/resources/latest/", "CX_1",
                  "https://careers.honeywell.com/en/sites/Honeywell/job/{id}"),
    "Novotech": ("https://fa-euzi-saasfaprod1.fa.ocs.oraclecloud.com/hcmRestApi/resources/latest/", "CX_1",
                 "https://fa-euzi-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/{id}"),
    "Emerson": ("https://hdjq.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/", "CX_1",
                "https://hdjq.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/{id}"),
}
# Tenants whose LOCATIONS facet stops at the country ("India", no cities): that country's facet is paginated in
# full, and each posting's city is read from its detail record's workLocation (TownOrCity) before screening.
ORACLE_COUNTRY_FACETS = {"Novotech": "india"}

# Tesco: Avature search pages within 200 km of Bengaluru, newest first, 10 a page (other page sizes are ignored),
# with "N results" on every page; each job page carries JobPosting JSON-LD. An unpublished job redirects to the
# portal's Error page on the same host.
TESCO_BASE = "https://careers.tesco.com/en_GB/careers"
TESCO_LIST = (TESCO_BASE + "/SearchJobs/?748_location_place=Bengaluru%2C%20Karnataka%2C%20India&748_location_radius=200"
              "&748_location_coordinates=%5B12.98%2C77.59%5D&listFilterMode=1&jobSort=postedDate&jobSortDirection=DESC"
              "&jobRecordsPerPage=10&jobOffset={offset}")
TESCO_DETAIL = TESCO_BASE + "/JobDetail/{id}"
TESCO_PAGE = 10
TESCO_TOTAL = re.compile(r"([\d,]+) results?\b")
TESCO_LINK = re.compile(r'href="https://careers\.tesco\.com/en_GB/careers/JobDetail/[^"/?#]+/(\d{5,7})"')

GEHC_FRONT = "https://gehc.wd5.myworkdayjobs.com/GEHC_ExternalSite"
GEHC_API = "https://gehc.wd5.myworkdayjobs.com/wday/cxs/gehc/GEHC_ExternalSite"
WD_MULTI = re.compile(r"\d{1,3} Locations?", re.I)     # Workday listing text for multi-location postings
# Workday site names: '<country code><site>-<building>-<City>[-<campus>]', e.g. 'IND19-01-Bengaluru-EPIP 122'.
WD_SITE_CODE = re.compile(r"[A-Z]{2,4}\d{1,3}\b")
WD_SITE = re.compile(r"[A-Z]{2,4}\d{1,3}(?:-\d{1,3})*-([A-Za-z][^-]*?)(?:\s*-.*)?")

# Jibe: the India listing is 10 per page with totalCount on every page; /api/jobs/{id} does not exist,
# so the exact detail check is the public job page (404 when the posting is gone).
ZS_LIST = ("https://jobs.zs.com/api/jobs?page={page}&location=India&sortBy=relevance"
           "&descending=false&internal=false")
ZS_FRONT = "https://jobs.zs.com/jobs/{id}"
ZS_DETAIL = ZS_FRONT + "?lang=en-us"
ZS_PAGE = 10
ZS_MIN_DELAY_S = 5.0       # jobs.zs.com robots.txt: crawl-delay: 5
# Other Jibe career sites read like ZS: (listing URL with {page}, public job URL with {id}, detail page URL with
# {id}, the job fields that hold the requirements, first non-empty one assessed). careers.amd.com lists its
# Bengaluru roles under one location search, asks for a 5 s crawl delay, and fills "qualifications" with benefits
# boilerplate while the requirements ("PREFERRED EXPERIENCE: 13+ years") sit in "description".
JIBE_SITES = {
    "ZS": (ZS_LIST, ZS_FRONT, ZS_DETAIL, ("qualifications", "description")),
    "AMD": ("https://careers.amd.com/api/jobs?page={page}&location=Bengaluru&sortBy=posted_date&descending=true"
            "&internal=false", "https://careers.amd.com/jobs/{id}", "https://careers.amd.com/jobs/{id}?lang=en-us",
            ("description",)),
}
JIBE_MIN_DELAY_S = {"jobs.zs.com": ZS_MIN_DELAY_S, "careers.amd.com": 5.0}     # each robots.txt: crawl-delay: 5

# Eightfold career sites (Qualcomm, HSBC): the site's own search lists 10 positions a page with the count on every
# page, newest postedTs first; the job record is the applicant API's job object (404 "not found" once a posting is
# gone). Each robots.txt disallows everything except a short list that includes /api/pcsx and /api/apply.
# HSBC's tenant answers /api/pcsx with 403 "PCSX is not enabled", so it is searched through the applicant API's
# own job list (EF_APPLY_SEARCH: count and positions at the top level, creation time as t_create, order unstable
# between calls, so only the unique-ID check of a complete walk is trusted).
EIGHTFOLD_SITES = {"Qualcomm": ("https://careers.qualcomm.com", "qualcomm.com"),
                   "HSBC": ("https://portal.careers.hsbc.com", "hsbc.com")}
EF_SEARCH = "{base}/api/pcsx/search?domain={domain}&query=&location={location}&start={start}&num=10&sort_by=timestamp"
EF_APPLY_SEARCH = "{base}/api/apply/v2/jobs?domain={domain}&location={location}&start={start}&num=10&sort_by=timestamp"
EF_APPLY_LISTING = frozenset({"HSBC"})
EF_JOB = "{base}/api/apply/v2/jobs/{id}?domain={domain}"
EF_FRONT = "{base}/careers/job/{id}"
EF_PAGE = 10

# Other Workday tenants read through the same CXS API as IQVIA and GE HealthCare: (API base, public site base,
# externalPath pattern). Each site's robots.txt allows its site folder and disallows only /refreshFacet/.
WORKDAY_SITES = {
    "Lilly": ("https://lilly.wd115.myworkdayjobs.com/wday/cxs/lilly/LLY", "https://lilly.wd115.myworkdayjobs.com/LLY",
              re.compile(r"/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+_(R-\d{5,7})(?:-\d{1,3})?")),
    "Shell": ("https://shell.wd3.myworkdayjobs.com/wday/cxs/shell/ShellCareers",
              "https://shell.wd3.myworkdayjobs.com/ShellCareers",
              re.compile(r"/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+_(R\d{5,8})(?:-\d{1,3})?")),
    "GE Aerospace": ("https://geaerospace.wd5.myworkdayjobs.com/wday/cxs/geaerospace/GE_ExternalSite",
                     "https://geaerospace.wd5.myworkdayjobs.com/GE_ExternalSite",
                     re.compile(r"/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+_(R\d{6,9})(?:-\d{1,3})?")),
    "Fractal": ("https://fractal.wd1.myworkdayjobs.com/wday/cxs/fractal/Careers", "https://fractal.wd1.myworkdayjobs.com/Careers",
                re.compile(r"/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+_(SR-\d{4,7})(?:-\d{1,3})?")),
    "S&P Global": ("https://spgi.wd5.myworkdayjobs.com/wday/cxs/spgi/SPGI_Careers",
                   "https://spgi.wd5.myworkdayjobs.com/SPGI_Careers",
                   re.compile(r"/job/(?:[A-Za-z0-9._~%-]+/)?[A-Za-z0-9._~%-]+_(\d{6,7})(?:-\d{1,3})?")),
}

# AstraZeneca: TalentBrew, server-rendered. The India search (location facet 1269750) lists 15 postings a page
# with the total in its heading; each job page carries a schema.org JobPosting with the exact posting date.
AZ_BASE = "https://careers.astrazeneca.com"
AZ_LIST = AZ_BASE + "/search-jobs?l=India&lp=1269750&lt=2"
AZ_PAGE = 15
AZ_TOTAL = re.compile(r"([\d,]+) results? for your search")
AZ_LINK = re.compile(r'href="(/job/[^"/\s]+/[^"/\s]+/\d{3,6}/(\d{6,14}))"')
AZ_LD = re.compile(r'<script\s+type="application/ld\+json">(.*?)</script>', re.I | re.S)

# Accenture: the careers site's own search service (form-encoded POST, newest first, 100 a page, exact total
# with an over-cap flag). Records carry the requisition ID, title, cities, the portal's experience bucket and
# a day-resolution posting age, so a new row needs no further request. The location facet names the cities
# the portal uses; the ones inside the target regions are selected at run time.
ACN_API = "https://www.accenture.com/api/accenture/elastic/findjobs"
ACN_FRONT = "https://www.accenture.com/in-en/careers/jobdetails?id={id}_en"
ACN_PAGE = 100
ACN_EXPERIENCE = "Experience: 0-2 years"     # the portal's own entry-level bucket (see refresh_accenture)
ACN_POSTED = re.compile(r"posted\s+(?:(today)|(yesterday|1 day ago)|(\d{1,3})\s+days?\s+ago)", re.I)

# D. E. Shaw India: the careers page embeds its whole catalogue (Next.js page data). No posting date is
# published, so rows from this source are dated from the day the ledger first sees them (SEEN_BASIS_MODES).
DESHAW_PAGE = "https://www.deshawindia.com/careers"
DESHAW_FRONT = "https://www.deshawindia.com/careers/{slug}"
DESHAW_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
SEEN_BASIS_MODES = frozenset({"deshaw_nextdata_html"})

# Deloitte: SAP SuccessFactors Career Site Builder, server-rendered. One search per target place (its location
# search matches the city as written), newest first, 25 rows a page with "Results 1 – 25 of N" in the pagination
# label; each job page carries schema.org itemprops (datePosted, validThrough, streetAddress) and the description.
SF_BASE = "https://southasiacareers.deloitte.com"
# Every SuccessFactors tenant reads the same way: (site base, path prefix such as "/ey" or "", the slug segment the
# ID-only canonical URL uses). Search and job URLs are the templates below with those values swapped in (_sf_urls).
SF_SITES = {
    "Deloitte": (SF_BASE, "", "Bengaluru"),
    "EY": ("https://careers.ey.com", "/ey", "India"),
}
SF_SEARCH = SF_BASE + "/search/?q=&locationsearch={place}&sortColumn=referencedate&sortDirection=desc&startrow={start}"
SF_PAGE = 25
SF_COUNT_SLACK = 5      # pages of one search may disagree on the total by this much (see _sf_listing)
SF_TOTAL = re.compile(r"Results\s*<b>\s*\d+\s*[–-]\s*\d+\s*</b>\s*of\s*<b>\s*(\d+)", re.S)
SF_ROW = re.compile(r'<tr class="data-row">(.*?)</tr>', re.S)
SF_LINK = re.compile(r'<a\b(?=[^>]*class="jobTitle-link")[^>]*href="((?:/[a-z]+)?/job/[^"/]+/(\d{6,12})/)"[^>]*>([^<]*)<')   # either attribute order
SF_EMPTY = re.compile(r"There are currently no open positions matching")   # a zero-result search has no pagination label
SF_FRONT = SF_BASE + "/job/Bengaluru/{id}/"      # the site serves a posting under any slug; this one is URL-safe
SF_META = re.compile(r'<meta itemprop="([A-Za-z]+)" content="([^"]*)"')
SF_PLACE_META = ("streetAddress", "addressLocality")   # Deloitte names cities in one streetAddress; EY one addressLocality each
SF_DESC = re.compile(r'<span class="jobdescription">(.*?)</span>\s*(?:</div>|<div)', re.S)
SF_DATE = re.compile(r"[A-Z][a-z]{2} ([A-Z][a-z]{2}) (\d{1,2}) \d{2}:\d{2}:\d{2} [A-Z]{3,4} (\d{4})")   # Wed Nov 04 02:00:00 UTC 2026

# Amazon: the public amazon.jobs search service (GET, no credentials, 100 a page, `hits` on every page). It is
# first-party but undocumented, so every page is checked strictly and anything unexpected holds the cached rows.
# One search per configured region (Bengaluru by city, Kerala by region); sort=recent is not strictly ordered by
# posted_date, so every reported hit is paged. Records are complete (title, path, date, locations and the basic
# qualifications), so a new row needs no further request. The public ID is id_icims, never the UUID `id`.
AMZ_BASE = "https://www.amazon.jobs"
AMZ_SEARCH = (AMZ_BASE + "/en/search.json?base_query=&loc_query=&country=IND{place}&result_limit=100&sort=recent"
              "&offset={offset}")
AMZ_PLACES = {"bengaluru": "&city=Bengaluru&region=Karnataka", "kerala": "&region=Kerala"}
AMZ_PAGE = 100
AMZ_PATH = re.compile(r"/en/jobs/(\d{6,10})/([a-z0-9]+(?:-[a-z0-9]+)*)")
AMZ_MAX_SLUG = 200

# Wall-clock cap for one whole refresh run, so the nineteen sources together stay inside the 46 minutes
# the workflow's 75-minute job timeout leaves after its 20-minute schedule lead; the unit tests, render,
# commit and push need the rest (tests alone take up to 3.5 min in CI). load_config rejects source budgets
# that sum to more than this.
# A source that would start with less than the floor is held.
RUN_BUDGET_S = 2760.0
MIN_SOURCE_BUDGET_S = 30.0  # default floor; source_floor() uses each mode's own schema minimum

# --------------------------------------------------------------------------- public boundary
# Character classes keep this file from matching itself during the scan.
FORBIDDEN_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r"a[t]oz",
    r"a[2]z\.com",
    # Amazon is a public employer on the page (www.amazon.jobs postings); its internal-only hosts and phrases are not.
    r"\b(?:[a-z0-9-]+\.)*(?:corp|aka|integ|desktop)\.am[a]zon\.com\b",
    r"\b(?:w|wiki|code|sim|issues|t|tt|phonetool|quip-am[a]zon|mid[w]ay-auth|pipelines|apollo|brazil|builderhub|"
    r"permissions|ldap|kiro)\.am[a]zon\.com\b",
    r"\bam[a]zon\.dev\b",
    r"\baws\.dev\b",
    r"\bam[a]zon\.jobs/(?:[a-z]{2}(?:-[a-z]{2})?/)?internal\b",
    r"\bam[a]zon[ _-]?internal\b|\binternal[ _-]am[a]zon\b",
    r"\bam[a]zonian",
    r"\bmid[w]ay\b",
    r"employee[ _-]?i[d]\b",
    r"intern[a]l[ _-]?transfer",
    r"\bset-co[o]kie\s*:",
    r"(?:^|[\s\"'])co[o]kie\s*:",
    r"authori[z]ation\s*:\s*(?:bearer|basic)\s+[A-Za-z0-9+/=._~-]{16,}",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}",
    r"\bgithub_p[a]t_",
    r"\bAK[I]A[0-9A-Z]{16}\b",
    r"-----BEG[I]N [A-Z ]*PRIVATE KEY",
    r"[A-Za-z]:(?:\\{1,2}|/)[U]sers(?:\\{1,2}|/)",
    r"/(?:home|U[s]ers)/[A-Za-z0-9_.-]+/",
    r"applic[a]tions\.csv",
    r"skil[l]s\.yaml",
    r"HONESTY_[N]OTE",
    r"NOT_[C]LAIMED",
    r"\bjeev[a]n",
    r"\bdivy[a]",
    r"tr[a]cker\.py",
    r"ats_[s]core",
    r"\.k[i]ro\b",
    r"[A-Za-z0-9._%+-]+@(?!users\.noreply\.github\.com\b)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
))

ALLOWED_FILES = frozenset({
    ".gitignore",
    ".github/workflows/push-test.yml",
    ".github/workflows/refresh.yml",
    "README.md",
    "index.html",
    "manifest.webmanifest",
    "config/public_sources.json",
    "scripts/island.mjs",
    "scripts/island.test.mjs",
    "scripts/push.mjs",
    "scripts/push.test.mjs",
    "scripts/refresh.py",
    "state/jobs.json",
    "templates/index.template.html",
    "tests/test_refresh.py",
    "widget/k9-widget.js",
})
ALLOWED_FIXTURE = re.compile(r"tests/fixtures/[a-z0-9_.-]+\.(?:html|json)")
# The only binary files: the Home Screen icons, plain PNGs of exactly these sizes (png_problem checks them).
ALLOWED_PNG = {"icon-180.png": 180, "icon-192.png": 192, "icon-512.png": 512}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_CHUNKS = frozenset({b"IHDR", b"PLTE", b"tRNS", b"sRGB", b"gAMA", b"pHYs", b"IDAT", b"IEND"})
PNG_MAX_BYTES = 65536

CHALLENGE_TITLES = ("just a moment", "attention required", "access denied", "request rejected",
                    "pardon our interruption", "security check", "are you a robot")
CHALLENGE_MARKERS = ("cf-chl", "challenge-platform", "/cdn-cgi/challenge", "captcha-delivery", "px-captcha")
MAINTENANCE_PHRASES = ("scheduled maintenance", "down for maintenance", "under maintenance",
                       "temporarily unavailable", "service unavailable")
CLOSED_PHRASES = (
    "this role is no longer available", "this job is no longer available",
    "this position is no longer available", "job is no longer available",
    "no longer accepting applications", "position has been filled", "job has been filled",
    "this job is closed", "job posting has expired", "this posting has expired",
)

SENIOR_TITLE = re.compile(
    r"\b(?:senior|sr|lead|manager|principal|staff|architect|director|head|vp|vice president)\b", re.I)
_WORD_NUM = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
_N = r"(\d{1,2}(?:\.\d+)?|" + "|".join(_WORD_NUM) + r")"
YEARS_RE = re.compile(rf"\b{_N}\s*\+?\s*(?:(?:-|–|—|to)\s*{_N}\s*\+?\s*)?(?:years?|yrs?)\b", re.I)
EXPERIENCE_CUE = re.compile(
    r"experience|experienced|background|working|work|relevant|industry|hands-on|minimum|at least|proven", re.I)
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")


class ConfigError(ValueError):
    pass


# --------------------------------------------------------------------------- text and dates

def label_for(day: dt.date) -> str:
    return f"{MON[day.month - 1]} {day.day}"


def long_date(day: dt.date) -> str:
    return f"{day.day} {MON[day.month - 1]} {day.year}"


_MONTHS = {m.lower(): i + 1 for i, m in enumerate(MON)}


def parse_any_date(value: object) -> dt.date | None:
    """ISO (YYYY-MM-DD[...]), 30-Oct-2026, 30 October 2026, or Oct 30, 2026."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    try:
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:$|[T ])", s)
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"(\d{1,2})[- ]([A-Za-z]{3,9})\.?[- ,]+(\d{4})", s)
        if m and m.group(2)[:3].lower() in _MONTHS:
            return dt.date(int(m.group(3)), _MONTHS[m.group(2)[:3].lower()], int(m.group(1)))
        m = re.fullmatch(r"([A-Za-z]{3,9})\.? (\d{1,2}),? (\d{4})", s)
        if m and m.group(1)[:3].lower() in _MONTHS:
            return dt.date(int(m.group(3)), _MONTHS[m.group(1)[:3].lower()], int(m.group(2)))
    except ValueError:
        return None
    return None


def iso_date(value: object) -> dt.date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def iso_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?[+-]\d{2}:\d{2}", value):
        return None
    try:
        return dt.datetime.fromisoformat(value)
    except ValueError:
        return None


def stamp(now: dt.datetime) -> str:
    return now.astimezone(IST).isoformat(timespec="minutes")


def days_since(day: str, as_of: dt.date) -> int:
    """Whole days from an ISO date to as_of, never negative (a run dated before a row's date counts as 0)."""
    return max(0, (as_of - dt.date.fromisoformat(day)).days)


def workday_closing(end_date: object) -> str | None:
    """Workday endDate is exclusive (the posting stops at the start of that day)."""
    d = parse_any_date(end_date)
    return (d - dt.timedelta(days=1)).isoformat() if d else None


def generic_closing(value: object) -> str | None:
    """Closing/end dates published as an inclusive last day."""
    d = parse_any_date(value)
    return d.isoformat() if d else None


def clean_text(value: object, limit: int = 200) -> str:
    text = html.unescape(str(value or ""))
    text = CONTROL_CHARS.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def strip_html(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1\s*>", " ", markup or "")
    markup = re.sub(r"(?i)<br\s*/?>|</(?:p|li|h\d|div|tr)>", "\n", markup)
    markup = re.sub(r"<[^>]+>", " ", markup)
    markup = html.unescape(markup).replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", markup)


def find_forbidden(text: str) -> list[str]:
    """Pattern sources that hit; never the matched text, so reports cannot echo content."""
    return [p.pattern for p in FORBIDDEN_PATTERNS if p.search(text or "")]


def png_problem(raw: bytes, side: int) -> str | None:
    """None when raw is a small PNG of side x side pixels made only of plain image chunks (no text, time or
    other metadata chunks, which could carry anything); otherwise the rule that failed, never the content."""
    if raw[:8] != PNG_SIGNATURE or len(raw) > PNG_MAX_BYTES:
        return "not a small PNG"
    pos, kinds = 8, []
    while pos + 12 <= len(raw):
        length = int.from_bytes(raw[pos:pos + 4], "big")
        kind = raw[pos + 4:pos + 8]
        if kind not in PNG_CHUNKS:
            return "unexpected PNG chunk"
        if kind == b"IHDR" and (length != 13 or int.from_bytes(raw[pos + 8:pos + 12], "big") != side
                                or int.from_bytes(raw[pos + 12:pos + 16], "big") != side):
            return f"PNG is not {side}x{side}"
        kinds.append(kind)
        pos += 12 + length
    if pos != len(raw) or kinds[:1] != [b"IHDR"] or kinds[-1:] != [b"IEND"]:
        return "PNG structure"
    return None


def js_json(value: object) -> str:
    """JSON that is inert inside an inline <script>: no '<' or '>' and no JS line terminators."""
    out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (out.replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def join_places(places: Iterable[str], limit: int = 5) -> str:
    uniq: list[str] = []
    for p in places:
        p = clean_text(p, 40)
        if p and p not in uniq:
            uniq.append(p)
    if len(uniq) > limit:
        return f"{', '.join(uniq[:limit])}, and {len(uniq) - limit} other cities"
    if len(uniq) <= 2:
        return " and ".join(uniq)
    return ", ".join(uniq[:-1]) + ", and " + uniq[-1]


# --------------------------------------------------------------------------- config

@dataclasses.dataclass(frozen=True)
class HostPolicy:
    fetch: bool
    robots: bool
    min_delay_s: float


@dataclasses.dataclass(frozen=True)
class Config:
    max_age_days: int
    max_years: float
    regions: tuple            # REGION_TERMS keys, in config order
    cities: tuple             # every place term of those regions, lower case
    hosts: dict
    companies: tuple          # ordered company names (page order)
    sources: dict             # company -> dict (mode + tunables)
    vapid_public_key: str     # the page's Web Push application server key (base64url P-256 point)
    register_url: str         # where the page registers a device's push subscription (the ledger's own Worker)

    @property
    def fetch_hosts(self) -> frozenset:
        return frozenset(h for h, p in self.hosts.items() if p.fetch)

    @property
    def link_hosts(self) -> frozenset:
        return frozenset(self.hosts)


_TERM = re.compile(r"[A-Za-z][A-Za-z ]{2,29}")
_TUNABLES = {
    "siemens_avature_html": {"budget_s": (60, 900), "search_text": "term", "discovery_interval_h": (24, 168),
                             "max_list_pages": (1, 80), "probe_every_pages": (1, 10), "max_new_details": (0, 40)},
    "iqvia_workday_cxs": {"budget_s": (30, 600), "search_terms": "terms", "max_total": (20, 1000),
                          "max_new_details": (0, 60)},
    "gevernova_paradox_api": {"budget_s": (30, 600), "city": "term", "max_total": (20, 1000),
                              "max_new_checks": (0, 40)},
    "jpm_oracle_ce": {"budget_s": (30, 600), "max_total": (25, 1000), "max_new_details": (0, 40)},
    "gehc_workday_cxs": {"budget_s": (30, 600), "max_total": (20, 3000), "max_new_details": (0, 60)},
    # ZS: robots.txt crawl-delay 5s means even robots + one listing page + one job page take > 15s
    # (with jitter); 60s is the floor that still covers a small listing.
    "zs_jibe_api": {"budget_s": (60, 600), "max_total": (10, 500), "max_new_checks": (0, 20)},
    # Other Workday tenants (WORKDAY_SITES). A search term of "*" means the whole site, paginated in full.
    "workday_cxs": {"budget_s": (30, 600), "search_terms": "terms", "max_total": (20, 3000), "max_new_details": (0, 60)},
    "astrazeneca_talentbrew_html": {"budget_s": (30, 600), "max_total": (10, 500), "max_new_details": (0, 40)},
    "tesco_avature_html": {"budget_s": (30, 600), "max_total": (10, 500), "max_new_details": (0, 40)},
    "accenture_findjobs_api": {"budget_s": (30, 600), "max_total": (50, 5000), "max_new_rows": (0, 500)},
    "deshaw_nextdata_html": {"budget_s": (30, 600), "max_total": (10, 1000)},
    "oracle_ce": {"budget_s": (30, 600), "max_total": (25, 1000), "max_new_details": (0, 40)},
    "jibe_api": {"budget_s": (60, 600), "max_total": (10, 500), "max_new_checks": (0, 20)},
    "eightfold_pcsx_api": {"budget_s": (30, 600), "location": "term", "max_total": (10, 2000), "max_new_details": (0, 60)},
    "sf_csb_html": {"budget_s": (30, 600), "search_terms": "terms", "max_total": (25, 2000), "max_new_details": (0, 60)},
    # Amazon: max_total caps the hits summed over the region searches (100 a page, so at most 50 pages).
    "amazon_jobs_api": {"budget_s": (30, 600), "max_total": (100, 5000)},
    "static": {},
}
SIEMENS_MIN_DELAY_S = 2.0


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# P-256 (secp256r1): the field prime and the curve constant b, to check a published key is a real point.
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
VAPID_PUBLIC_KEY_RE = re.compile(r"[A-Za-z0-9_-]{87}")      # 65 bytes, base64url without padding
# The push-subscription registry: the /subscriptions route of a Worker on the ledger's own Cloudflare account.
REGISTER_URL_RE = re.compile(r"https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev/subscriptions")


def check_vapid_public_key(value: object) -> str:
    """The page's Web Push application server key (RFC 8292): an uncompressed P-256 point that lies on the
    curve, base64url. The matching private key is a repository secret the sender (scripts/push.mjs) uses."""
    _check(isinstance(value, str) and VAPID_PUBLIC_KEY_RE.fullmatch(value) is not None, "config: push.vapid_public_key")
    raw = base64.urlsafe_b64decode(value + "=")
    _check(len(raw) == 65 and raw[0] == 4, "config: push.vapid_public_key is not an uncompressed point")
    x, y = int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:], "big")
    _check(0 < x < _P256_P and 0 < y < _P256_P and (y * y - (x * x * x - 3 * x + _P256_B)) % _P256_P == 0,
           "config: push.vapid_public_key is not on P-256")
    return value


def load_config(data: dict) -> Config:
    _check(isinstance(data, dict) and data.get("schema") == 1, "config: schema must be 1")
    _check(set(data) == {"schema", "timezone", "filters", "hosts", "companies", "push"}, "config: unexpected keys")
    _check(data["timezone"] == "Asia/Kolkata", "config: timezone must be Asia/Kolkata")
    f = data["filters"]
    _check(isinstance(f, dict) and set(f) == {"max_age_days", "max_years", "regions"}, "config: bad filters")
    _check(isinstance(f["max_age_days"], int) and 1 <= f["max_age_days"] <= 60, "config: max_age_days")
    _check(_num(f["max_years"]) and 0 <= f["max_years"] <= 10, "config: max_years")
    _check(isinstance(f["regions"], list) and f["regions"] and len(set(f["regions"])) == len(f["regions"]) and
           all(isinstance(r, str) and r in REGION_TERMS for r in f["regions"]), "config: regions")
    cities = tuple(dict.fromkeys(term for r in f["regions"] for term in REGION_TERMS[r]))
    push = data["push"]
    _check(isinstance(push, dict) and set(push) == {"vapid_public_key", "register_url"},
           "config: push must be exactly {vapid_public_key, register_url}")
    vapid_public_key = check_vapid_public_key(push["vapid_public_key"])
    register_url = push["register_url"]
    _check(isinstance(register_url, str) and REGISTER_URL_RE.fullmatch(register_url) is not None, "config: push.register_url")
    register_host = urllib.parse.urlsplit(register_url).hostname or ""

    hosts: dict[str, HostPolicy] = {}
    _check(isinstance(data["hosts"], dict), "config: hosts")
    for host, pol in data["hosts"].items():
        _check(isinstance(host, str) and re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z]{2,}", host) is not None,
               f"config: bad host {host!r}")
        _check(isinstance(pol, dict) and set(pol) == {"fetch", "robots", "min_delay_s"}, f"config: host {host}")
        _check(isinstance(pol["fetch"], bool) and isinstance(pol["robots"], bool), f"config: host {host} flags")
        _check(_num(pol["min_delay_s"]) and 0.5 <= pol["min_delay_s"] <= 10, f"config: host {host} delay")
        hosts[host] = HostPolicy(pol["fetch"], pol["robots"], float(pol["min_delay_s"]))

    companies: list[str] = []
    sources: dict[str, dict] = {}
    _check(isinstance(data["companies"], list) and data["companies"], "config: companies")
    needed_fetch: set[str] = set()
    needed_link: set[str] = set()
    for entry in data["companies"]:
        _check(isinstance(entry, dict), "config: company entry")
        name, mode = entry.get("company"), entry.get("mode")
        _check(name in COMPANY_SPECS and name not in sources, f"config: unknown or duplicate company {name!r}")
        spec = COMPANY_SPECS[name]
        _check(mode in spec.modes, f"config: mode {mode!r} not allowed for {name}")
        allowed = _TUNABLES[mode]
        _check(set(entry) == {"company", "mode", *allowed}, f"config: {name} keys must be exactly {sorted(allowed)}")
        for key, rule in allowed.items():
            v = entry[key]
            if rule == "term":
                _check(isinstance(v, str) and _TERM.fullmatch(v) is not None, f"config: {name}.{key}")
            elif rule == "terms":
                _check(isinstance(v, list) and 1 <= len(v) <= 5 and len(set(v)) == len(v) and
                       all(isinstance(t, str) and (t == "*" or _TERM.fullmatch(t)) for t in v), f"config: {name}.{key}")
            else:
                lo, hi = rule
                _check(isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi, f"config: {name}.{key}")
        # The logo and apply hosts are link-only unless a source also fetches them; an apply template over {url}
        # alone stays on the posting's own host, which the spec already lists.
        needed_link |= spec.hosts | {spec.logo_host} | ({spec.apply_host} if "{url}" not in spec.apply else set())
        if mode != "static":
            needed_fetch |= spec.hosts
        companies.append(name)
        sources[name] = dict(entry)
    needed_link.add(register_host)                    # the page posts a device's subscription there; link-only here
    needed_link.add("k9-resume." + register_host.split(".", 1)[1])   # the owner's resume service; link-only
    _check(set(hosts) == needed_link, "config: hosts must be exactly the hosts the configured companies use")
    _check({h for h, p in hosts.items() if p.fetch} == needed_fetch,
           "config: fetch must be true exactly for hosts of non-static sources")
    if "jobs.siemens.com" in needed_fetch:
        _check(hosts["jobs.siemens.com"].min_delay_s >= SIEMENS_MIN_DELAY_S, "config: Siemens delay must be >= 2s")
    for host, delay in JIBE_MIN_DELAY_S.items():
        if host in needed_fetch:
            _check(hosts[host].min_delay_s >= delay and hosts[host].robots,
                   f"config: {host} needs robots and a delay >= {delay:g}s (robots.txt crawl-delay)")
    # Budgets must not oversubscribe the run, or late sources would always be cut short.
    _check(sum(s["budget_s"] for s in sources.values() if s["mode"] != "static") <= RUN_BUDGET_S,
           "config: source budgets must sum to at most the run budget")
    return Config(f["max_age_days"], float(f["max_years"]), tuple(f["regions"]), cities, hosts, tuple(companies), sources,
                  vapid_public_key, register_url)


def load_excluded(data: dict, config: Config) -> dict[str, frozenset]:
    """Validate {"schema": 1, "ids": {company: [id, ...]}}. Errors never echo the private input."""
    _check(isinstance(data, dict) and set(data) == {"schema", "ids"} and data["schema"] == 1, "excluded: schema")
    _check(isinstance(data["ids"], dict), "excluded: ids")
    out: dict[str, frozenset] = {c: frozenset() for c in config.companies}
    for company, ids in data["ids"].items():
        _check(company in config.companies, "excluded: unknown company")
        _check(isinstance(ids, list) and all(isinstance(i, str) and JOB_ID_RE[company].fullmatch(i) for i in ids),
               f"excluded: bad IDs for {company}")
        out[company] = frozenset(ids)
    return out


def read_excluded(root: str, config: Config, environ: dict | None = None) -> dict[str, frozenset]:
    """Private exclusions from EXCLUDED_PUBLIC_IDS_JSON, else the git-ignored local file.

    A set-but-empty variable (an unset GitHub secret) is an error, as is having neither source,
    so a missing secret can never publish rows that should be hidden.
    """
    environ = os.environ if environ is None else environ
    if EXCLUDED_ENV in environ:
        raw, where = environ[EXCLUDED_ENV], EXCLUDED_ENV
        _check(raw.strip() != "", f"excluded: {where} is empty")
    else:
        where = EXCLUDED_LOCAL_PATH
        try:
            raw = read_text(os.path.join(root, EXCLUDED_LOCAL_PATH))
        except FileNotFoundError:
            raise ConfigError(f"excluded: set {EXCLUDED_ENV} or create {EXCLUDED_LOCAL_PATH}") from None
    _check(len(raw.encode("utf-8")) <= MAX_EXCLUDED_BYTES, f"excluded: {where} is too large")
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConfigError(f"excluded: {where} is not valid JSON") from None
    return load_excluded(data, config)


# --------------------------------------------------------------------------- state

ROW_FIELDS = ("company", "job_id", "title", "experience_text", "experience_band", "location", "canonical_url",
              "posted_date", "closing_date", "first_seen", "last_seen", "liveness", "absent_runs")
COMPANY_FIELDS = ("status", "detail", "last_success", "last_attempt", "stale_since", "listing_total",
                  "last_discovery_attempt", "screened", "removal_hold", "pulls")
PRE_PULLS_COMPANY_FIELDS = COMPANY_FIELDS[:-1]  # state written before pulls existed (seeded on load)
LEGACY_COMPANY_FIELDS = COMPANY_FIELDS[:-2]     # state written before removal_hold existed
# Per-source pull history: the newest MAX_PULLS refresh attempts, oldest first. Each entry holds only
# the attempt time, its ATTEMPT_TEXT key, three counts and how many seconds the pull took; never detail,
# URLs, hosts or job IDs.
MAX_PULLS = 6
PULL_FIELDS = ("at", "result", "published", "added", "removed", "took")
LEGACY_PULL_FIELDS = PULL_FIELDS[:-1]          # entries written before pulls were timed
PULL_RESULTS = ("accepted", "held", "first_snapshot", "first_empty")


@dataclasses.dataclass(frozen=True)
class Row:
    company: str
    job_id: str
    title: str
    experience_text: str
    experience_band: str
    location: str
    canonical_url: str
    posted_date: str
    closing_date: str | None
    first_seen: str
    last_seen: str
    liveness: str = "live"
    absent_runs: int = 0

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ROW_FIELDS}

    def js_row(self, as_of: dt.date) -> list:
        posted = dt.date.fromisoformat(self.posted_date)
        return [self.company, self.job_id, self.title, self.experience_text, label_for(posted),
                max(0, (as_of - posted).days), self.location, self.canonical_url, self.experience_band,
                self.closing_date]


@dataclasses.dataclass
class CompanyState:
    status: str
    detail: str
    last_success: str | None = None
    last_attempt: str | None = None
    stale_since: str | None = None
    listing_total: int | None = None
    last_discovery_attempt: str | None = None
    screened: dict = dataclasses.field(default_factory=dict)
    # A large removal seen once by a complete healthy run: {"at": ISO time, "ids": [sorted IDs]}.
    removal_hold: dict | None = None
    # Newest MAX_PULLS refresh attempts, oldest first; each a dict with exactly PULL_FIELDS.
    pulls: list = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in COMPANY_FIELDS}
        d["screened"] = dict(sorted(self.screened.items()))
        d["pulls"] = [dict(p) for p in self.pulls]
        return d


def screened_entry(day: dt.date, fingerprint: str | None = None) -> str:
    return day.isoformat() + (f"#{fingerprint}" if fingerprint else "")


def screened_parts(value: object) -> tuple[str, str | None] | None:
    """(ISO day, fingerprint or None) for a valid screened value, else None."""
    m = SCREENED_VALUE.fullmatch(value) if isinstance(value, str) else None
    return (m.group(1), m.group(2)) if m and iso_date(m.group(1)) else None


def valid_hold(hold: object, company: str) -> bool:
    return (isinstance(hold, dict) and set(hold) == {"at", "ids"} and iso_time(hold["at"]) is not None
            and isinstance(hold["ids"], list) and 0 < len(hold["ids"]) <= MAX_HOLD_IDS
            and hold["ids"] == sorted(set(hold["ids"]))
            and all(isinstance(i, str) and JOB_ID_RE[company].fullmatch(i) for i in hold["ids"]))


@dataclasses.dataclass
class State:
    as_of: dt.date
    checked_at: str | None
    companies: dict
    empty_companies: list
    jobs: list

    def to_json(self) -> str:
        data = {
            "schema": 1,
            "as_of": self.as_of.isoformat(),
            "checked_at": self.checked_at,
            "companies": {c: s.to_dict() for c, s in self.companies.items()},
            "empty_companies": [list(e) for e in self.empty_companies],
            "jobs": [r.to_dict() for r in self.jobs],
        }
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def validate_row(row: Row, config: Config) -> None:
    c = row.company
    if c not in config.companies:
        raise ValueError(f"row {row.job_id!r}: company not configured")
    if not JOB_ID_RE[c].fullmatch(row.job_id):
        raise ValueError(f"row {row.job_id!r}: invalid {c} job ID")
    m = COMPANY_SPECS[c].url_re.fullmatch(row.canonical_url)
    if not m or m.group(1) != row.job_id:
        raise ValueError(f"row {row.job_id}: non-canonical URL")
    if check_url(row.canonical_url, config.link_hosts):
        raise ValueError(f"row {row.job_id}: URL host not allowlisted")
    if row.experience_band not in BANDS or row.liveness not in LIVENESS:
        raise ValueError(f"row {row.job_id}: invalid band or liveness")
    if not isinstance(row.absent_runs, int) or isinstance(row.absent_runs, bool) or \
            not 0 <= row.absent_runs < ABSENCES_TO_REMOVE:
        raise ValueError(f"row {row.job_id}: invalid absent_runs")
    for d in (row.posted_date, row.first_seen, row.last_seen):
        if iso_date(d) is None:
            raise ValueError(f"row {row.job_id}: invalid date")
    if row.closing_date is not None and iso_date(row.closing_date) is None:
        raise ValueError(f"row {row.job_id}: invalid closing date")
    for text, limit in ((row.title, 160), (row.experience_text, 300), (row.location, 120)):
        if not isinstance(text, str) or not text or len(text) > limit or CONTROL_CHARS.search(text):
            raise ValueError(f"row {row.job_id}: invalid text field")
        if find_forbidden(text):
            raise ValueError(f"row {row.job_id}: forbidden content")


def load_state(data: dict, config: Config) -> State:
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ValueError("state: schema must be 1")
    if set(data) != {"schema", "as_of", "checked_at", "companies", "empty_companies", "jobs"}:
        raise ValueError("state: unexpected keys")
    as_of = iso_date(data["as_of"])
    if as_of is None:
        raise ValueError("state: invalid as_of")
    if data["checked_at"] is not None and iso_time(data["checked_at"]) is None:
        raise ValueError("state: invalid checked_at")
    comps = data["companies"]
    if not isinstance(comps, dict) or list(comps) != list(config.companies):
        raise ValueError("state: companies must match config order")
    companies: dict[str, CompanyState] = {}
    unseeded: list[str] = []          # companies written before pulls existed; seeded once rows are loaded
    for name, raw in comps.items():
        if not isinstance(raw, dict) or tuple(raw) not in (COMPANY_FIELDS, PRE_PULLS_COMPANY_FIELDS,
                                                           LEGACY_COMPANY_FIELDS):
            raise ValueError(f"state: {name} fields")
        cs = CompanyState(**raw)
        if "pulls" in raw:
            if not valid_pulls(cs.pulls):
                raise ValueError(f"state: {name} pulls")
            cs.pulls = [pull_entry(*(p[k] for k in LEGACY_PULL_FIELDS), p.get("took")) for p in cs.pulls]
        else:
            unseeded.append(name)
        if cs.removal_hold is not None and not valid_hold(cs.removal_hold, name):
            raise ValueError(f"state: {name} removal_hold")
        if cs.status not in COMPANY_STATUSES or not isinstance(cs.detail, str) or len(cs.detail) > 120:
            raise ValueError(f"state: {name} status")
        if (cs.status == "static") != (config.sources[name]["mode"] == "static"):
            raise ValueError(f"state: {name} static status must match its mode")
        for t in (cs.last_success, cs.last_attempt, cs.stale_since, cs.last_discovery_attempt):
            if t is not None and iso_time(t) is None:
                raise ValueError(f"state: {name} timestamp")
        if cs.listing_total is not None and (not isinstance(cs.listing_total, int) or cs.listing_total < 0):
            raise ValueError(f"state: {name} listing_total")
        if not isinstance(cs.screened, dict) or not all(
                isinstance(k, str) and JOB_ID_RE[name].fullmatch(k) and screened_parts(v)
                for k, v in cs.screened.items()):
            raise ValueError(f"state: {name} screened")
        if find_forbidden(cs.detail):
            raise ValueError(f"state: {name} detail")
        companies[name] = cs
    empty = data["empty_companies"]
    if not isinstance(empty, list) or not all(
            isinstance(e, list) and len(e) == 2 and all(isinstance(x, str) and 0 < len(x) <= 160 for x in e)
            and not find_forbidden(" ".join(e)) for e in empty):
        raise ValueError("state: empty_companies")
    if not isinstance(data["jobs"], list):
        raise ValueError("state: jobs")
    jobs = []
    for raw in data["jobs"]:
        if not isinstance(raw, dict) or tuple(raw) != ROW_FIELDS:
            raise ValueError("state: job fields")
        row = Row(**raw)
        validate_row(row, config)
        jobs.append(row)
    keys = [(r.company, r.job_id) for r in jobs]
    if len(set(keys)) != len(keys):
        raise ValueError("state: duplicate rows")
    state = State(as_of, data["checked_at"], companies, [tuple(e) for e in empty], jobs)
    if unseeded:
        counts = published_counts(state, config)
        for name in unseeded:
            cs = companies[name]
            result = attempt_outcome(cs.status, cs.last_success, cs.last_attempt, counts[name])
            # The one attempt older state recorded; its added/removed counts were never kept.
            cs.pulls = ([pull_entry(cs.last_attempt, result, counts[name], None, None)]
                        if cs.last_attempt is not None and result in PULL_RESULTS else [])
    return state


def pull_entry(at: str, result: str, published: int, added: int | None, removed: int | None,
               took: int | None = None) -> dict:
    return dict(zip(PULL_FIELDS, (at, result, published, added, removed, took)))


def valid_pulls(pulls: object) -> bool:
    """A list of at most MAX_PULLS entries, each exactly PULL_FIELDS (or the untimed legacy fields) in order,
    in ascending `at` order."""
    if not isinstance(pulls, list) or len(pulls) > MAX_PULLS:
        return False

    def count(v: object, nullable: bool) -> bool:
        return (v is None and nullable) or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)

    times = []
    for p in pulls:
        if not isinstance(p, dict) or tuple(p) not in (PULL_FIELDS, LEGACY_PULL_FIELDS):
            return False
        at = iso_time(p["at"])
        if at is None or p["result"] not in PULL_RESULTS or not count(p["published"], False) \
                or not count(p["added"], True) or not count(p["removed"], True) \
                or not count(p.get("took"), True):
            return False
        times.append(at)
    return all(a <= b for a, b in zip(times, times[1:]))


def sort_rows(rows: Iterable[Row], config: Config) -> list[Row]:
    """Config company order, newest posted first; ties keep their existing (stable) order."""
    return sorted(rows, key=lambda r: (config.companies.index(r.company),
                                       -dt.date.fromisoformat(r.posted_date).toordinal()))


# --------------------------------------------------------------------------- render

COMPANY_LABELS = {"degraded": "cached data", "failed": "automated check unverified",
                  "unchecked": "not auto-checked"}


def stale_labels(state: State, config: Config) -> dict[str, str]:
    """Per-company group label, from the same classification and reference time as the health panel.

    Fixed wording only. A LIVE source gets no label; fresh held data is neutral "cached data"; only data
    older than FRESHNESS_THRESHOLD is called stale. Labels describe this ledger's checks, never the employer.
    """
    out = {}
    for h in source_health(state, config, health_reference(state)):
        if h.state == "live":
            continue
        if h.state == "stale":
            out[h.company] = STALE_PREFIX + label_for(h.success_at.astimezone(IST).date())
        elif h.state == "unknown" and state.companies[h.company].status in ("seed", "static"):
            out[h.company] = COMPANY_LABELS["unchecked"]      # seed snapshot or static source
        else:
            out[h.company] = COMPANY_LABELS["degraded" if h.state == "degraded" else "failed"]
    return out


def checked_text(state: State) -> str:
    when = iso_time(state.checked_at)
    if not when:
        return "Auto-check pending"
    when = when.astimezone(IST)
    return f"Checked {when.day} {MON[when.month - 1]} {when:%H:%M} IST"


def checked_html(state: State) -> str:
    """The search-panel LED label. The leading word is wrapped so phones can hide it (it is still read out)
    and the stamp fits on the heading's line."""
    text = html.escape(checked_text(state))
    if text.startswith("Checked "):
        return '<span class="ck-w">Checked </span>' + text[len("Checked "):]
    return text


# --------------------------------------------------------------------------- source health
# The public health panel is a positive-allowlist projection. It reads only CompanyState.status,
# last_success and last_attempt, plus the count of published rows, the configured mode's fixed
# CONNECTOR_LABELS name (never a URL or host) and each pull's PULL_FIELDS. detail, screened, removal_hold,
# listing_total, stale_since and last_discovery_attempt never reach the page.

# The refresh is scheduled every three hours, twice as often as the freshness window needs: GitHub's
# scheduler runs cron slots hours late at busy times and sometimes drops them outright (two of the four
# six-hourly slots on 1 Nov 2026 never ran). A run that finds nothing new is cheap and says "no change".
FRESHNESS_THRESHOLD = dt.timedelta(hours=6, minutes=30)   # two schedule slots plus slack: one dropped slot never goes stale
# The refresh slots are on the hour in IST (minute 30 UTC, UTC+5:30), every three hours. A run dispatched
# within SCHEDULE_LEAD of a slot waits inside the run and starts the crawl on the slot's exact second. An
# external clock (a Cloudflare Worker with a cron trigger and a Durable Object alarm) dispatches such a run
# 15 minutes before every slot. GitHub's own scheduler is best-effort (ticks fired 45 min late and not at all
# on 2 Nov 2026), so its cron is only the fallback: a tick 10 minutes before a slot arms it if the clock did
# not, and a tick 5 minutes after serves a slot whose check is still unpublished (slot_due).
SCHEDULE_CRON = "20,35 0,3,6,9,12,15,18,21 * * *"   # UTC; must match .github/workflows/refresh.yml
SCHEDULE_UTC_MINUTE = 30
SCHEDULE_UTC_HOURS = (0, 3, 6, 9, 12, 15, 18, 21)   # refresh slots: 00:00, 03:00, 06:00, ... 21:00 IST
SCHEDULE_LEAD = dt.timedelta(minutes=20)             # a run this close to the next slot waits for it
HEALTH_STATES = ("live", "degraded", "stale", "failed", "unknown")     # display order
HEALTH_SEVERITY = ("live", "degraded", "unknown", "stale", "failed")   # least to most severe
HEALTH_LABELS = {"live": "LIVE", "degraded": "DEGRADED/CACHED", "stale": "STALE", "failed": "FAILED",
                 "unknown": "UNKNOWN/UNCHECKED"}
HEALTH_GLYPHS = {"live": "■", "degraded": "▲", "stale": "◷", "failed": "×", "unknown": "◇"}
ATTEMPT_TEXT = {"accepted": "Successful refresh", "held": "Refresh held, cached data kept",
                "first_snapshot": "No successful automated refresh yet, snapshot shown",
                "first_empty": "No successful automated refresh yet", "unrecorded": "Outcome not recorded",
                "none": "No attempt recorded"}
# Latest-refresh rollup buckets for the summary: an accepted run, a held run with earlier good data,
# a held run with no good data ever (failed), and no recorded outcome (pending).
ROLLUP_KEYS = ("accepted", "held", "failed", "pending")
ROLLUP_OF = {"accepted": "accepted", "held": "held", "first_snapshot": "failed", "first_empty": "failed",
             "unrecorded": "pending", "none": "pending"}
ROLLUP_LABELS = {"accepted": "accepted", "held": "held", "failed": "failed", "pending": "pending"}
# Public connector names, keyed by config mode. A positive allowlist: no URL, host, or endpoint path
# reaches the page, and a mode without an entry fails the render.
CONNECTOR_LABELS = {
    "siemens_avature_html": "Avature HTML",
    "jpm_oracle_ce": "Oracle Careers API",
    "gehc_workday_cxs": "Workday CXS API",
    "iqvia_workday_cxs": "Workday CXS API",
    "gevernova_paradox_api": "Paradox Jobs API",
    "zs_jibe_api": "Jibe Jobs API",
    "workday_cxs": "Workday CXS API",
    "astrazeneca_talentbrew_html": "TalentBrew HTML",
    "tesco_avature_html": "Avature HTML",
    "accenture_findjobs_api": "Careers search API",
    "deshaw_nextdata_html": "Careers page data",
    "oracle_ce": "Oracle Careers API",
    "jibe_api": "Jibe Jobs API",
    "eightfold_pcsx_api": "Eightfold search API",
    "sf_csb_html": "SuccessFactors HTML",
    "amazon_jobs_api": "Amazon Jobs search API",
    "static": "Static snapshot",
}
# Plain-language meaning of each freshness state; {limit} is the freshness threshold.
HEALTH_MEANINGS = {
    "live": "Refresh succeeded; data under {limit} old.",
    "degraded": "Refresh held; cached data under {limit} old.",
    "stale": "Good data older than {limit}.",
    "failed": "No successful refresh yet.",
    "unknown": "No automated check yet (snapshot or static source).",
}
LATE_TEXT = " · update not yet published, retrying"      # next slot + grace passed with no newer page
STALE_PREFIX = "stale since "                  # company label once cached data passes the threshold
_DATETIME_ATTR = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+05:30")


@dataclasses.dataclass(frozen=True)
class SourceHealth:
    company: str
    state: str                       # one of HEALTH_STATES
    published: int                   # rows rendered on the page, never listing_total
    attempt_at: dt.datetime | None
    attempt: str                     # key of ATTEMPT_TEXT
    success_at: dt.datetime | None
    age: dt.timedelta | None         # reference - success_at, clamped at zero


def classify_source(status: str, last_success: str | None, last_attempt: str | None,
                    reference: dt.datetime | None) -> str:
    """Health state from persisted status and timestamps; exactly FRESHNESS_THRESHOLD old is fresh."""
    success, attempt = iso_time(last_success), iso_time(last_attempt)
    if success is None:
        return "failed" if attempt is not None and status == "stale" else "unknown"
    if status not in ("ok", "stale") or reference is None:
        return "unknown"
    if reference - success > FRESHNESS_THRESHOLD:     # a future success counts as fresh
        return "stale"
    return "live" if status == "ok" else "degraded"


def outcome_html(key: str) -> str:
    """An attempt outcome for the terminal. A success is a tick (its wording stays for screen readers); every
    other outcome keeps its words, because those are the ones that need explaining."""
    text = ATTEMPT_TEXT[key]
    if key == "accepted":
        text = f'<span aria-hidden="true">✓</span><span class="vh">{text}</span>'
    return f'<span class="oc" data-o="{ROLLUP_OF[key]}">{text}</span>'


def attempt_outcome(status: str, last_success: str | None, last_attempt: str | None, published: int) -> str:
    """Key of ATTEMPT_TEXT. Only status and timestamps are read; a held run's reason never reaches the page."""
    if iso_time(last_attempt) is None:
        return "none"
    if status == "ok":
        return "accepted"
    if status == "stale":
        if iso_time(last_success):
            return "held"
        return "first_snapshot" if published else "first_empty"
    return "unrecorded"


def health_reference(state: State) -> dt.datetime | None:
    """The run time the page describes: checked_at, else the newest recorded source timestamp."""
    ref = iso_time(state.checked_at)
    if ref:
        return ref
    times = [t for cs in state.companies.values()
             for t in (iso_time(cs.last_success), iso_time(cs.last_attempt)) if t]
    return max(times) if times else None


def published_counts(state: State, config: Config) -> dict[str, int]:
    """Rows the page renders by default (same age rule as render), per company."""
    counts = {c: 0 for c in config.companies}
    for r in state.jobs:
        if max(0, (state.as_of - dt.date.fromisoformat(r.posted_date)).days) <= config.max_age_days:
            counts[r.company] += 1
    return counts


def source_health(state: State, config: Config, reference: dt.datetime | None) -> list[SourceHealth]:
    counts = published_counts(state, config)
    out = []
    for c in config.companies:
        cs = state.companies[c]
        status, success, attempt = cs.status, cs.last_success, cs.last_attempt
        success_at = iso_time(success)
        age = max(dt.timedelta(0), reference - success_at) if success_at and reference else None
        out.append(SourceHealth(c, classify_source(status, success, attempt, reference), counts[c],
                                iso_time(attempt), attempt_outcome(status, success, attempt, counts[c]),
                                success_at, age))
    return out


def worst_state(states: Iterable[str]) -> str:
    states = list(states)
    return max(states, key=HEALTH_SEVERITY.index) if states else "unknown"


def next_scheduled(reference: dt.datetime) -> dt.datetime:
    """First cron slot strictly after reference, in IST. A schedule, not a guarantee."""
    u = reference.astimezone(dt.timezone.utc)
    for offset in (0, 1):
        day = u.date() + dt.timedelta(days=offset)
        for hour in SCHEDULE_UTC_HOURS:
            slot = dt.datetime.combine(day, dt.time(hour, SCHEDULE_UTC_MINUTE), dt.timezone.utc)
            if slot > u:
                return slot.astimezone(IST)
    raise AssertionError("unreachable: a slot exists within one day")


def latest_slot(now: dt.datetime) -> dt.datetime:
    """The most recent refresh slot at or before now, in IST."""
    u = now.astimezone(dt.timezone.utc)
    for offset in (0, -1):
        day = u.date() + dt.timedelta(days=offset)
        for hour in reversed(SCHEDULE_UTC_HOURS):
            slot = dt.datetime.combine(day, dt.time(hour, SCHEDULE_UTC_MINUTE), dt.timezone.utc)
            if slot <= u:
                return slot.astimezone(IST)
    raise AssertionError("unreachable: a slot exists within one day")


def slot_due(state: State, now: dt.datetime, active: int = 0) -> tuple[bool, dt.datetime | None, str]:
    """What a scheduled tick should do: (refresh?, wait until this slot first, reason naming times only).

    An older run that is still active (armed and waiting, or crawling) already serves the slot, so a later
    tick does nothing. Otherwise a slot whose check is still unpublished is refreshed at once (the tick
    after a slot catches one the scheduler delayed past it or dropped), a tick within SCHEDULE_LEAD of
    the next slot refreshes at that slot's exact time, waiting inside the run, and any other tick does
    nothing."""
    latest, nxt = latest_slot(now), next_scheduled(now)
    if active:
        return False, None, (f"{active} older run{'' if active == 1 else 's'} still active; "
                             f"next slot {nxt:%d %b %H:%M} IST")
    ref = iso_time(state.checked_at)
    if ref is None or ref < latest:
        last = "no check published yet" if ref is None else f"last published check {ref.astimezone(IST):%d %b %H:%M} IST"
        return True, None, f"slot {latest:%d %b %H:%M} IST unpublished ({last}): refreshing now"
    if nxt - now <= SCHEDULE_LEAD:
        minutes = int((nxt - now).total_seconds() // 60)
        return True, nxt, f"slot {nxt:%d %b %H:%M} IST in {minutes} min: waiting for it"
    return False, None, (f"slot {latest:%d %b %H:%M} IST already published ({ref.astimezone(IST):%d %b %H:%M} IST); "
                         f"next slot {nxt:%d %b %H:%M} IST")


def wait_until(until: dt.datetime, now: Callable[[], dt.datetime], sleep: Callable[[float], None],
               log: Callable[[str], None] = print) -> int:
    """Sleep until `until` (at most SCHEDULE_LEAD plus slack), logging every five minutes; returns seconds waited."""
    remaining = (until - now()).total_seconds()
    if remaining > (SCHEDULE_LEAD + dt.timedelta(minutes=5)).total_seconds():
        raise ValueError("wait: the slot is further ahead than the schedule lead")
    waited = 0
    while remaining > 0:
        log(f"wait: slot {until.astimezone(IST):%H:%M} IST in {int(remaining // 60)} min {int(remaining % 60)} s")
        step = min(remaining, 300.0)
        sleep(step)
        waited += step
        remaining = (until - now()).total_seconds()
    return int(waited)


def age_text(age: dt.timedelta) -> str:
    minutes = max(0, int(age.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 48 * 60:
        return f"{minutes // 60}h {minutes % 60}m ago"
    return f"{minutes // 1440}d ago"


def took_text(seconds: int) -> str:
    """Roughly how long a pull took: exact under 10 s, then to 5 s, then to half a minute, then to a minute."""
    s = max(0, int(seconds))
    if s < 10:
        return f"{s} s"
    if s < 58:
        return f"~{int(s / 5 + 0.5) * 5} s"
    if s < 600:
        return f"~{int(s / 30 + 0.5) / 2:g} min"
    return f"~{int(s / 60 + 0.5)} min"


def took_html(took: object) -> str:
    """The time a pull took, after its outcome; nothing for untimed entries."""
    if not isinstance(took, int) or isinstance(took, bool):
        return ""
    return f' <span class="tk"><span class="vh">in </span>{took_text(took)}</span>'


def ist_text(when: dt.datetime) -> str:
    when = when.astimezone(IST)
    return f"{when.day} {MON[when.month - 1]} {when:%H:%M} IST"


def time_html(when: dt.datetime, attrs: str = "") -> str:
    value = when.astimezone(IST).isoformat(timespec="seconds")
    if not _DATETIME_ATTR.fullmatch(value):
        raise ValueError("render: invalid health timestamp")
    return f'<time{attrs} datetime="{value}">{ist_text(when)}</time>'


def badge_html(state: str) -> str:
    return (f'<span class="st st-{state}"><span class="g" aria-hidden="true">{HEALTH_GLYPHS[state]}</span> '
            f'{HEALTH_LABELS[state]}</span>')


METER_CELLS = 5      # decorative pixel meter per source channel; CSS lights cells from data-h


def connector_label(config: Config, company: str) -> str:
    """Public connector name for a company's configured mode; unknown modes fail closed."""
    mode = config.sources[company]["mode"]
    if mode not in CONNECTOR_LABELS:
        raise ValueError("render: no public connector label for a configured mode")
    return CONNECTOR_LABELS[mode]


def attempt_rollup(sources: Iterable[SourceHealth]) -> dict[str, int]:
    """Source counts per latest-refresh bucket (ROLLUP_KEYS order)."""
    out = {k: 0 for k in ROLLUP_KEYS}
    for h in sources:
        out[ROLLUP_OF[h.attempt]] += 1
    return out


def legend_html() -> str:
    """Status key list items: fixed glyph, label and meaning per freshness state."""
    limit = html.escape(age_text(FRESHNESS_THRESHOLD).removesuffix(" ago"))
    return "".join(f'<div data-s="{s}"><dt>{badge_html(s)}</dt><dd>{HEALTH_MEANINGS[s].format(limit=limit)}</dd></div>'
                   for s in HEALTH_STATES)


def health_html(state: State, config: Config) -> tuple[str, str, str]:
    """(data-ref attribute, summary line, channel list items) for the source array. Fixed wording only."""
    reference = health_reference(state)
    sources = source_health(state, config, reference)
    ref_attr = f' data-ref="{reference.astimezone(IST).isoformat(timespec="seconds")}"' if reference else ""
    total = sum(h.published for h in sources)
    # Summary: title and records only. Last refresh, result rollup, worst freshness and next run are
    # shown once, in the status block (status_block_html); per-source states live in the rows below.
    parts = [f'<span class="hs-t"><span class="sl" aria-hidden="true">// </span>{len(sources)} source{"" if len(sources) == 1 else "s"}</span>',
             f'<span class="hs-r">{total} record{"" if total == 1 else "s"}</span>']
    rows = []
    meter = '<span class="ch-m" aria-hidden="true">' + "<i></i>" * METER_CELLS + "</span>"
    for n, h in enumerate(sources, 1):
        cs = state.companies[h.company]
        last = cs.pulls[-1] if cs.pulls and cs.pulls[-1]["at"] == cs.last_attempt else None
        # Outcome and how long the pull took; the attempt's clock time is the run's "Last refresh" above, and
        # the dated history sits under the row.
        attempt = outcome_html(h.attempt) + took_html(last["took"] if last else None)
        data = (f'{time_html(h.success_at)} <span class="age">{age_text(h.age)}</span>'
                if h.success_at and h.age is not None else "None yet")
        rows.append(f'<li class="ch" data-h="{h.state}"><span class="ch-n" aria-hidden="true">CH{n:02d}</span>'
                    f'<span class="ch-id"><strong class="ch-name">{html.escape(h.company)}</strong>'
                    f'<span class="ch-c"><span class="vh">, source connector </span>'
                    f'{html.escape(connector_label(config, h.company))}</span></span>{badge_html(h.state)}{meter}'
                    f'<dl class="ch-d"><div class="ch-p"><dt>Published</dt><dd class="num">{h.published}</dd></div>'
                    f'<div class="ch-a"><dt>Last pull</dt><dd>{attempt}</dd></div>'
                    f'<div class="h-data"><dt>Good data</dt><dd>{data}</dd></div></dl>'
                    f'{pulls_html(state.companies[h.company].pulls)}</li>')
    # Visual column header for the terminal's source grid; each row still labels its own fields with dt/dd.
    head = ('<div class="ch-head" aria-hidden="true">' + "".join(f"<span>{c}</span>" for c in CHANNEL_COLUMNS)
            + "</div>")
    return ref_attr, "".join(parts), head + \
        '\n<ol class="ch-list" aria-label="Automated source connectors">\n' + "\n".join(rows) + "\n</ol>"


CHANNEL_COLUMNS = ("CH", "Source / connector", "Freshness", "Published", "Last pull", "Good data")


def pulls_html(pulls: list) -> str:
    """A source's pull history, newest first. Reads only PULL_FIELDS; fixed wording only."""
    if not pulls:
        return '<p class="pulls-none">No pull history yet</p>'
    items = []
    for p in reversed(pulls):
        at = iso_time(p["at"])
        if at is None or p["result"] not in PULL_RESULTS:
            raise ValueError("render: invalid pull entry")
        added, removed = p["added"], p["removed"]
        # Lead with what changed, then the total. Zero counts are not spelled out: a run that changed
        # nothing says so once; a seeded entry (counts unknown) shows only the total.
        if isinstance(added, int) and isinstance(removed, int):
            parts = ([f'<b class="pa">+{int(added)} new</b>'] if added else []) + \
                    ([f'<span class="pr">−{int(removed)} removed</span>'] if removed else [])
            delta = f' · <span class="pd">{" · ".join(parts)}</span>' if parts else ' · <span class="nc">no change</span>'
        else:
            delta = ""
        items.append(f'<li>{time_html(at)} · {outcome_html(p["result"])}{took_html(p.get("took"))}{delta} · '
                     f'{int(p["published"])} total</li>')
    n = len(pulls)
    return (f'<details class="pulls"><summary><span class="tri" aria-hidden="true">▸</span>'
            f'last {n} pull{"" if n == 1 else "s"}</summary><ol class="pl-list">' + "".join(items) + "</ol></details>")


def status_block_html(state: State, config: Config) -> str:
    """`<div><dt>/<dd></div>` rows for the terminal's `<dl class="kvs">` status block. Fixed wording; only
    checked_at, source health, the attempt rollup, published counts, first_seen and the schedule are read."""
    reference = health_reference(state)
    sources = source_health(state, config, reference)
    roll = attempt_rollup(sources)
    checked = iso_time(state.checked_at)
    if checked:
        # The browser re-ages #st-age from #st-at; at render time it is measured against the reference.
        at = time_html(checked, ' id="st-at"')
        last = f'{at} <span class="age" id="st-age">{age_text(reference - checked)}</span>'
    else:
        last = "Auto-check pending"
    result = " · ".join([f'<b data-o="accepted">{roll["accepted"]}</b>/{len(sources)} <span aria-hidden="true">✓</span>'
                         f'<span class="vh">{ROLLUP_LABELS["accepted"]}</span>']
                        + [f'<span data-o="{k}"><b>{roll[k]}</b> {ROLLUP_LABELS[k]}</span>'
                           for k in ROLLUP_KEYS if k != "accepted" and roll[k]])
    published = sum(published_counts(state, config).values())
    # The same rule as the page's "New today" tile and the cards' New tag (row field 10 == 0).
    new_today = sum(1 for r in state.jobs if days_since(r.first_seen, state.as_of) == 0 and
                    days_since(r.posted_date, state.as_of) <= config.max_age_days)
    openings = f"<b>{published}</b> published · <b>{new_today}</b> new today"
    worst = badge_html(worst_state(h.state for h in sources))
    if reference:
        # #h-next and #h-late live once, here; the browser flags a late update.
        nxt = time_html(next_scheduled(reference), ' id="h-next"') + '<span id="h-late"></span>'
    else:
        nxt = schedule_slots_text()
    rows = (("Last refresh", last), ("Result", result), ("Openings", openings), ("Freshness", worst),
            ("Next run", f"{nxt} · approx."))
    return "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in rows)


def schedule_slots_text() -> str:
    """The daily cron slots in IST, in clock order, for pages with no reference time."""
    slots = sorted((dt.datetime(2000, 1, 1, h, SCHEDULE_UTC_MINUTE, tzinfo=dt.timezone.utc).astimezone(IST)
                    for h in SCHEDULE_UTC_HOURS), key=lambda s: (s.hour, s.minute))
    return ", ".join(f"{s:%H:%M}" for s in slots) + " IST"


def health_js() -> str:
    return js_json({"fresh_ms": int(FRESHNESS_THRESHOLD.total_seconds() * 1000),
                    "grace_ms": int((FRESHNESS_THRESHOLD - REFRESH_CADENCE).total_seconds() * 1000),
                    "severity": list(HEALTH_SEVERITY), "glyphs": HEALTH_GLYPHS, "labels": HEALTH_LABELS,
                    "late": LATE_TEXT, "stale": STALE_PREFIX})


# Fragments that carry element ids or script data: the template must use each exactly once.
ONCE_PLACEHOLDERS = frozenset({"JOBS_JS", "EMPTY_JS", "ORDER_JS", "STALE_JS", "AS_OF_JS", "HEALTH_JS", "HEALTH_REF",
                               "HEALTH_SUMMARY", "HEALTH_ROWS", "HEALTH_KEY", "CRON", "STATUS_BLOCK", "LOGOS_JS",
                               "VAPID_JS", "PUSH_URL_JS", "CITY_JS", "JD_URL_JS", "ROLES_JS", "SYNC_URL_JS",
                               "RESUME_URL_JS"})
LOGO_PATH = re.compile(r"/[A-Za-z0-9._~/-]*\.(?:png|ico|svg)(?:\?v=\d{1,4})?")   # a plain icon path, nothing else


def logo_urls(config: Config) -> dict[str, str]:
    """{company: icon URL} for the page's card avatars. Fails closed: every URL must be a plain https icon path on
    a host the config allowlists for links, so the public page can never point readers anywhere else."""
    out = {}
    for company in config.companies:
        url = COMPANY_SPECS[company].logo
        parts = urllib.parse.urlsplit(url)
        if check_url(url, config.link_hosts) or parts.fragment or not LOGO_PATH.fullmatch(
                parts.path + (f"?{parts.query}" if parts.query else "")):
            raise ValueError("render: a company logo URL is not an allowlisted icon path")
        out[company] = url
    return out


APPLY_URL = re.compile(r"https://[a-z0-9.-]+/[A-Za-z0-9._~/%-]*(?:\?[A-Za-z0-9._~%&=-]*)?")


def apply_url(row: Row, config: Config) -> str:
    """The card's Apply link for one posting. Fails closed like logo_urls: a plain https URL, no fragment, on a
    host the config allowlists for links, so the public page can never send a reader anywhere else."""
    url = COMPANY_SPECS[row.company].apply.format(url=row.canonical_url, id=row.job_id)
    if check_url(url, config.link_hosts) or not APPLY_URL.fullmatch(url):
        raise ValueError("render: a company apply URL is not an allowlisted plain URL")
    return url


def sync_url(config: Config) -> str:
    """The Worker's /sync route: the register URL's sibling, where a reader's marks meet their other devices."""
    return config.register_url.rsplit("/", 1)[0] + "/sync"


def resume_url(config: Config) -> str:
    """The owner's private resume service (Worker `k9-resume` on the same workers.dev account as the clock). The page
    only talks to it on a device the owner linked (a token in that browser's storage); everyone else sees no change."""
    host = urllib.parse.urlsplit(config.register_url).hostname or ""
    return "https://k9-resume." + host.split(".", 1)[1]
def jd_url(config: Config) -> str:
    """The Worker route that fetches one posting's description on demand: the push registry's sibling route
    (same Worker, same origin), so the config names the Worker once. Nothing about a posting is stored here."""
    return config.register_url.rsplit("/", 1)[0] + "/jd"


def city_filter(config: Config) -> dict[str, list]:
    """The page's location filter, in option order: {key: [label, place terms, always listed]}. Each configured
    region is always listed; a Kerala city is listed only while a posting names it (the page checks its rows)."""
    out = {}
    for region in config.regions:
        label = REGION_LABELS[region] + (" · any city" if region == "kerala" else "")
        out[region] = [label, list(REGION_TERMS[region]), 1]
        if region == "kerala":
            for name, terms in KERALA_CITIES:
                out[name.lower()] = [name, list(terms), 0]
    return out


# Role families: the page sorts every title into exactly one family by the FIRST pattern that matches (so a
# "Sales Engineer" is sales, a "Data Science Intern" is an internship, a "QA Automation Engineer" is QA and a
# Deloitte "Consultant | Cloud DevOps" is software). The reader hides whole families on their phone (the
# hide list lives in that browser only); the public page itself shows everything. Patterns are plain
# alternations with \b, valid for both Python's re and JavaScript's RegExp. ROLE_VIEW is the chip order.
ROLE_FAMILIES = (
    ("intern", "Intern", r"\binterns?\b|internship|trainee|apprentice|graduate|fresher|campus|early career|leadership program"),
    ("sales", "Sales", r"sales|marketing|marcom|business development|account (manager|executive)|inbound|outbound|revenue|"
                       r"pre-?sales|growth|advertis|brand|campaign|lead gen"),
    ("hr", "HR", r"\bhr\b|human resources|recruit|talent|learning (ops|operations|delivery)|people (ops|operations|partner)|"
                 r"payroll|workforce"),
    ("finance", "Finance", r"financ|accounting|\baccounts?\b|\btax\b|audit|treasury|payable|receivable|billing|order to cash|"
                           r"procure to pay|record to report|invoice|collections|reconcil|pricing|budget"),
    ("data", "Data/AI", r"\bdata\b|analytics|\bai\b|\bml\b|machine learning|deep learning|scientist|\bbi\b|power bi|tableau|"
                        r"statistic|gen ?ai|\bllm|\bnlp\b|computer vision"),
    ("qa", "QA", r"\bqa\b|quality|\btest(ing|er)?\b|validation|\bsdet\b|assurance"),
    ("software", "Software", r"software|develop|engineer|\bengr\b|devops|\bsre\b|cloud|full ?stack|front ?end|back ?end|"
                             r"\bjava\b|python|\.net\b|mulesoft|platform|programmer|architect|infrastructure|network|security|"
                             r"cyber|\bit\b|systems?\b|\bsap\b|oracle|salesforce|servicenow|automation|embedded|firmware|"
                             r"hardware|silicon|verification"),
    ("analyst", "Analyst", r"analyst|business|consult|strateg|research|product (manager|owner)|\brisk\b|compliance|regulatory"),
    ("support", "Support", r"support|customer|client|contact cent|help ?desk|service desk|advisor|trust|safety|moderat|"
                           r"success|\bcare\b"),
    ("ops", "Ops", r"operations?|\bops\b|program|project|process|supply|logistic|procure|coordinator|scheduler|planner|"
                   r"delivery|admin|facilities|specialist|associate"),
)
ROLE_VIEW = ("software", "data", "analyst", "qa", "ops", "support", "intern", "sales", "hr", "finance", "other")
ROLE_LABELS = {k: label for k, label, _p in ROLE_FAMILIES} | {"other": "Other"}
_ROLE_RX = tuple((k, re.compile(p, re.I)) for k, _l, p in ROLE_FAMILIES)


def role_of(title: str) -> str:
    """The family key for a title: the first family whose pattern matches, else 'other'."""
    for key, rx in _ROLE_RX:
        if rx.search(title):
            return key
    return "other"


def role_families() -> dict:
    """The page's role data: families in match order ([key, label, pattern]) and the chip order."""
    return {"match": [[k, label, p] for k, label, p in ROLE_FAMILIES], "view": list(ROLE_VIEW)}


def render(state: State, template: str, config: Config) -> str:
    for r in state.jobs:
        validate_row(r, config)
    # Row 10: days since the ledger first saw the posting (0 = new today). This is what the feed's "New today"
    # toggle, the New tag on cards and the terminal's "+N new" all mean; the posting's own date is row 5.
    # Row 11: 1 when the source publishes no posting date, so row 5 counts from first sight (SEEN_BASIS_MODES).
    # Row 12: where the employer's apply flow for this posting starts (apply_url).
    rows = [r.js_row(state.as_of) + [days_since(r.first_seen, state.as_of),
                                     int(config.sources[r.company]["mode"] in SEEN_BASIS_MODES),
                                     apply_url(r, config)] for r in state.jobs]
    visible = [r for r in rows if r[5] <= config.max_age_days]
    companies = len({r[0] for r in visible})
    day = long_date(state.as_of)
    health_ref, health_summary, health_rows = health_html(state, config)
    reference = health_reference(state)
    sources = source_health(state, config, reference)
    values = {
        "DAY": html.escape(day),
        "CHECKED": checked_html(state),
        "TOTAL": str(len(visible)),
        "COMPANIES_MATCHED": str(companies),
        "NEW_TODAY": str(sum(1 for r in visible if r[10] == 0)),
        "JOBS_JS": "[\n" + ",\n".join(js_json(r) for r in rows) + "\n]",
        "EMPTY_JS": "[\n" + ",\n".join(js_json(list(e)) for e in state.empty_companies) + "]",
        "ORDER_JS": js_json(list(config.companies)),
        "LOGOS_JS": js_json(logo_urls(config)),
        "CITY_JS": js_json(city_filter(config)),           # the location filter's options and their place terms
        "ROLES_JS": js_json(role_families()),              # the role families the page sorts titles into
        "VAPID_JS": js_json(config.vapid_public_key),      # the key the page subscribes with (push.mjs signs with its pair)
        "PUSH_URL_JS": js_json(config.register_url),       # where a Home Screen web app registers this device
        "JD_URL_JS": js_json(jd_url(config)),              # where the JD sheet fetches a posting's text from
        "SYNC_URL_JS": js_json(sync_url(config)),          # where paired devices meet (the Worker's /sync route)
        "RESUME_URL_JS": js_json(resume_url(config)),      # the owner's resume service (linked devices only)
        "STALE_JS": js_json(stale_labels(state, config)),
        "AS_OF_JS": js_json(state.as_of.isoformat()),
        "SOURCE_COUNT": str(sum(1 for c in config.companies if config.sources[c]["mode"] != "static")),
        "EMPTY_COUNT": str(len(state.empty_companies)),
        "EMPTY_NOUN": "company" if len(state.empty_companies) == 1 else "companies",
        "EMPTY_HIDDEN": "" if state.empty_companies else " hidden",
        "REGIONS": html.escape(" · ".join(REGION_LABELS[r] for r in config.regions)),
        "HEALTH_REF": health_ref,
        "HEALTH_SUMMARY": health_summary,
        "HEALTH_ROWS": health_rows,
        "HEALTH_KEY": legend_html(),
        "STATUS_BLOCK": status_block_html(state, config),
        "HEALTH_JS": health_js(),
        "CRON": html.escape(SCHEDULE_CRON),
        "FRESH_LIMIT": html.escape(age_text(FRESHNESS_THRESHOLD).removesuffix(" ago")),
        # Search-panel LED colour; the browser re-ages it alongside the terminal rows.
        "WORST_STATE": worst_state(h.state for h in sources),
    }
    used: dict[str, int] = {}

    def sub(m: re.Match) -> str:
        if m.group(1) not in values:
            raise ValueError(f"template: unknown placeholder {m.group(1)}")
        used[m.group(1)] = used.get(m.group(1), 0) + 1
        return values[m.group(1)]

    doc = PLACEHOLDER.sub(sub, template)   # single pass: substituted values are never re-scanned
    if set(used) != set(values):
        raise ValueError("template: missing placeholders " + ", ".join(sorted(set(values) - set(used))))
    repeated = sorted(k for k in ONCE_PLACEHOLDERS if used.get(k, 0) > 1)
    if repeated:
        raise ValueError("template: placeholders used more than once " + ", ".join(repeated))
    if doc.lower().count("</script") != template.lower().count("</script"):
        raise ValueError("render: script terminator count changed")
    hits = find_forbidden(doc)
    if hits:
        raise ValueError("render: forbidden content: " + ", ".join(hits))
    return doc


# --------------------------------------------------------------------------- HTTP

def check_url(url: str, allowed_hosts: Iterable[str]) -> str | None:
    """None when the URL may be used, otherwise a short reason code."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "bad-url"
    if parts.scheme != "https":
        return "scheme-not-allowed"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "userinfo-not-allowed"
    if port not in (None, 443):
        return "port-not-allowed"
    if (parts.hostname or "").lower() not in set(allowed_hosts):
        return "host-not-allowed"
    if any(ord(ch) < 33 for ch in url):
        return "bad-url"
    return None


@dataclasses.dataclass
class Resp:
    status: int | None
    url: str
    body: bytes = b""
    ctype: str = ""
    error: str | None = None
    headers: list = dataclasses.field(default_factory=list, repr=False)

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json_obj(self) -> object | None:
        if self.error or self.status != 200 or "json" not in self.ctype.lower():
            return None
        try:
            return json.loads(self.body)
        except ValueError:
            return None


Transport = Callable[[str, str, dict, "bytes | None", float], "tuple[int, list, bytes]"]


def https_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float):
    """One HTTPS exchange with certificate verification and no automatic redirects."""
    parts = urllib.parse.urlsplit(url)
    conn = http.client.HTTPSConnection(parts.hostname, 443, timeout=timeout,
                                       context=ssl.create_default_context())
    try:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        deadline = time.monotonic() + REQUEST_WALL_S
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        chunks, size = [], 0
        while size <= MAX_BYTES:
            if time.monotonic() > deadline:
                raise TimeoutError("response exceeded wall-clock limit")
            chunk = r.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return r.status, r.getheaders(), b"".join(chunks)
    finally:
        conn.close()


def _header(headers: list, name: str) -> str | None:
    for k, v in headers:
        if k.lower() == name:
            return v
    return None


def _decode(raw: bytes, encoding: str | None) -> bytes | None:
    if len(raw) > MAX_BYTES:
        return None
    enc = (encoding or "").lower().strip()
    if enc in ("", "identity"):
        return raw
    if enc not in ("gzip", "deflate"):
        return None
    wbits = 16 + zlib.MAX_WBITS if enc == "gzip" else zlib.MAX_WBITS
    try:
        d = zlib.decompressobj(wbits)
        out = d.decompress(raw, MAX_BYTES + 1)
    except zlib.error:
        return None
    return None if len(out) > MAX_BYTES or d.unconsumed_tail or not d.eof else out


def retry_after_s(value: str | None, now: dt.datetime | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return max(0.0, (when - now).total_seconds())


class RobotsRules:
    """RFC 9309 robots.txt matching: our group (else '*'), longest match wins, Allow wins ties."""

    def __init__(self, text: str, token: str):
        groups: list[tuple[set, list]] = []
        agents: set | None = None
        rules: list | None = None
        in_agents = False
        for raw in text.splitlines()[:5000]:
            line = raw.split("#", 1)[0].strip()
            key, sep, val = line.partition(":")
            if not sep:
                continue
            key, val = key.strip().lower(), val.strip()
            if key == "user-agent":
                if not in_agents:
                    agents, rules = set(), []
                    groups.append((agents, rules))
                agents.add(val.lower())
                in_agents = True
                continue
            in_agents = False
            if key in ("allow", "disallow") and rules is not None and val:
                rules.append((key == "allow", val))
        mine = [r for a, r in groups if token.lower() in a] or [r for a, r in groups if "*" in a]
        self.rules = [rule for group in mine for rule in group]

    @staticmethod
    def _matches(pattern: str, path: str) -> bool:
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
        return re.match(regex + ("$" if anchored else ""), path) is not None

    def allows(self, path: str) -> bool:
        if path == "/robots.txt":
            return True
        best: tuple[int, bool] | None = None
        for allow, pattern in self.rules:
            if self._matches(pattern, path):
                key = (len(pattern), allow)
                if best is None or key > best:
                    best = key
        return True if best is None else best[1]


class Fetcher:
    """Allowlisted, sequential HTTPS client with polite delays, bounded retries, and robots.txt."""

    def __init__(self, config: Config, budget_s: float, *, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[], float] = random.random, cookies: bool = False):
        self._hosts = {h: p for h, p in config.hosts.items() if p.fetch}
        self._transport = transport or https_transport
        self._sleep, self._clock, self._rand = sleep, clock, rand
        self._deadline = clock() + budget_s
        self._next_ok: dict[str, float] = {}
        self._robots: dict[str, object] = {}
        self._cookies: dict[str, dict[str, str]] = {} if cookies else None  # type: ignore[assignment]
        self.requests = 0

    # -- helpers
    def _wait_turn(self, host: str) -> None:
        delay = self._next_ok.get(host, 0.0) - self._clock()
        if delay > 0:
            self._sleep(delay)

    def _done(self, host: str) -> None:
        base = self._hosts[host].min_delay_s
        self._next_ok[host] = self._clock() + base + self._rand() * base * 0.25

    def _store_cookies(self, host: str, headers: list) -> None:
        if self._cookies is None:
            return
        jar = self._cookies.setdefault(host, {})
        for k, v in headers:
            if k.lower() == "set-cookie":
                pair = v.split(";", 1)[0].strip()
                name, sep, val = pair.partition("=")
                if sep and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) and len(val) <= 4096:
                    jar[name] = val

    def _exchange(self, method: str, url: str, headers: dict, body: bytes | None) -> Resp:
        """One logical request with up to MAX_ATTEMPTS tries on transient failures."""
        host = urllib.parse.urlsplit(url).hostname.lower()
        hdrs = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip", **headers}
        jar = (self._cookies or {}).get(host)
        if jar:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in sorted(jar.items()))
        last = Resp(None, url, error="network")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self._clock() > self._deadline:
                return Resp(None, url, error="deadline")
            self._wait_turn(host)
            self.requests += 1
            try:
                status, rh, raw = self._transport(method, url, hdrs,
                                                  body, REQUEST_TIMEOUT_S)
            except (socket.timeout, TimeoutError):
                last = Resp(None, url, error="timeout")
                status = None
            except (OSError, http.client.HTTPException, ssl.SSLError, ValueError):
                last = Resp(None, url, error="network")
                status = None
            finally:
                self._done(host)
            if status is not None:
                self._store_cookies(host, rh)
                decoded = _decode(raw, _header(rh, "content-encoding"))
                if decoded is None:
                    return Resp(status, url, error="too-large-or-bad-encoding")
                last = Resp(status, url, decoded, _header(rh, "content-type") or "", headers=list(rh))
                if status not in RETRY_STATUSES:
                    return last
                wait = retry_after_s(_header(rh, "retry-after"))
                if wait is not None and wait > MAX_RETRY_AFTER_S:
                    return last
            else:
                wait = None
            if attempt == MAX_ATTEMPTS:
                break
            backoff = wait if wait is not None else min(30.0, 2.0 ** attempt)
            self._sleep(backoff + self._rand())
        return last

    def _robots_allows(self, url: str) -> bool:
        host = urllib.parse.urlsplit(url).hostname.lower()
        if host not in self._robots:
            r = self.request(f"https://{host}/robots.txt", accept="text", _robots=False)
            if r.status == 200 and not r.error and len(r.body) <= MAX_ROBOTS_BYTES:
                # An HTML/challenge page served as robots.txt is not a rule set: do not crawl.
                looks_html = "html" in r.ctype.lower() or is_challenge(r)
                self._robots[host] = "deny" if looks_html else RobotsRules(r.text(), ROBOTS_TOKEN)
            elif r.status is not None and 400 <= r.status < 500 and r.status != 429:
                self._robots[host] = "allow"      # RFC 9309: unavailable robots.txt means no rules
            else:
                self._robots[host] = "deny"       # unreachable: assume complete disallow
        rule = self._robots[host]
        if rule == "allow":
            return True
        if rule == "deny":
            return False
        parts = urllib.parse.urlsplit(url)
        return rule.allows((parts.path or "/") + ("?" + parts.query if parts.query else ""))  # type: ignore[union-attr]

    # -- public
    def request(self, url: str, method: str = "GET", *, body: bytes | None = None,
                headers: dict | None = None, accept: str = "html", _robots: bool = True) -> Resp:
        current = url
        hdrs = {"Accept": {"html": HTML_ACCEPT, "json": JSON_ACCEPT}.get(accept, "text/plain"), **(headers or {})}
        for _ in range(MAX_REDIRECTS + 1):
            reason = check_url(current, self._hosts)
            if reason:
                return Resp(None, current, error=reason)
            if self._clock() > self._deadline:
                return Resp(None, current, error="deadline")
            host = urllib.parse.urlsplit(current).hostname.lower()
            if _robots and self._hosts[host].robots and not self._robots_allows(current):
                return Resp(None, current, error="robots")
            resp = self._exchange(method, current, hdrs, body)
            location = _header(resp.headers, "location")
            if resp.status in REDIRECT_STATUSES and location:
                nxt = urllib.parse.urljoin(current, location)
                if check_url(nxt, self._hosts) or \
                        urllib.parse.urlsplit(nxt).hostname.lower() != host:
                    return Resp(resp.status, current, error="redirect-blocked")
                current = nxt
                if resp.status in (301, 302, 303):
                    method, body = "GET", None
                    hdrs.pop("Content-Type", None)
                continue
            return resp
        return Resp(None, current, error="too-many-redirects")


# --------------------------------------------------------------------------- classification

BLOCKING_ERRORS = frozenset({"timeout", "network", "deadline", "robots"})


def is_challenge(resp: Resp) -> bool:
    low = resp.text()[:20000].lower()
    m = re.search(r"<title[^>]*>(.*?)</title>", low, re.S)
    title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    return any(t in title for t in CHALLENGE_TITLES) or any(k in low for k in CHALLENGE_MARKERS)


def is_maintenance(resp: Resp) -> bool:
    low = resp.text()[:20000].lower()
    return any(p in low for p in MAINTENANCE_PHRASES)


def html_ok(resp: Resp) -> bool:
    return (resp.status == 200 and not resp.error and "html" in resp.ctype.lower()
            and not is_challenge(resp) and not is_maintenance(resp))


def classify_page(resp: Resp, job_id: str) -> str:
    """'live', 'closed', 'blocked' (outage/throttle/challenge) or 'unknown' (ambiguous)."""
    if resp.error in BLOCKING_ERRORS:
        return "blocked"
    if resp.error:
        return "unknown"
    if resp.status == 410:
        return "closed"
    if resp.status in (403, 429) or (resp.status or 0) >= 500:
        return "blocked"
    if resp.status != 200:
        return "unknown"            # includes 404: could be a moved URL, never a removal on its own
    if is_challenge(resp) or is_maintenance(resp):
        return "blocked"
    raw = resp.text()
    text = re.sub(r"\s+", " ", strip_html(raw)).lower()
    if any(p in text for p in CLOSED_PHRASES):
        return "closed"
    if job_id.lower() in raw.lower():
        return "live"
    return "unknown"


def check_pages(items: list[tuple[str, str]], fetcher: Fetcher) -> dict[str, str]:
    """Sequential page checks; stop probing after BLOCK_TRIP consecutive blocks."""
    out: dict[str, str] = {}
    streak = 0
    for jid, url in items:
        if streak >= BLOCK_TRIP:
            out[jid] = "skipped"
            continue
        state = classify_page(fetcher.request(url), jid)
        streak = streak + 1 if state == "blocked" else (0 if state in ("live", "closed") else streak)
        out[jid] = state
    return out


# --------------------------------------------------------------------------- experience filter

def _to_num(token: str) -> float:
    token = token.lower()
    return float(_WORD_NUM[token]) if token in _WORD_NUM else float(token)


def assess_experience(text: str, max_years: float, require_cue: bool = True,
                      ) -> tuple[bool, str, str, float | None]:
    """(qualifies, band, summary, max_years_found). Years count only near an experience cue, unless
    require_cue is False (the text is already a required-qualifications section)."""
    flat = re.sub(r"\s+", " ", text or "")
    mins: list[float] = []
    uppers: list[float] = []
    snippets: list[str] = []
    for m in YEARS_RE.finditer(flat):
        window = flat[max(0, m.start() - 60): m.end() + 60]
        if require_cue and not EXPERIENCE_CUE.search(window):
            continue
        lo = _to_num(m.group(1))
        hi = _to_num(m.group(2)) if m.group(2) else lo
        mins.append(lo)
        uppers.append(max(lo, hi))
        # The clause ends at a sentence or list break; a decimal point ("1.5 years") is not one.
        clause = clean_text(re.split(r"\.(?!\d)|[;\n•]", flat[m.start():m.start() + 200])[0].strip(), 140)
        if clause and clause not in snippets:
            snippets.append(clause)
    if not mins:
        if re.search(r"\bexperience\b", flat, re.I):
            return True, "n", "No number of years stated — see posting for required experience", None
        return True, "n", "Not stated", None
    band = "1" if max(uppers) <= 1 else "2"
    summary = "; ".join(snippets[:2])
    summary = summary[:1].upper() + summary[1:]
    return max(mins) <= max_years, band, clean_text(summary, 200), max(uppers)


def qualifies(title: str, description: str, posted: dt.date | None, places: Iterable[str],
              today: dt.date, config: Config, require_cue: bool = True) -> tuple[bool, str, str]:
    if posted is None or not 0 <= (today - posted).days <= config.max_age_days:
        return False, "", ""
    if not any(city in p.lower() for p in places for city in config.cities):
        return False, "", ""
    ok, band, summary, found = assess_experience(description, config.max_years, require_cue)
    if not ok:
        return False, "", ""
    if SENIOR_TITLE.search(title) and (found is None or found > config.max_years):
        return False, "", ""
    return True, band, summary


def make_row(company: str, jid: str, title: str, exp: str, location: str, url: str, band: str,
             closing: str | None, posted: dt.date, today: dt.date, config: Config) -> Row | None:
    row = Row(company=company, job_id=jid, title=clean_text(title, 160), experience_text=clean_text(exp, 300),
              experience_band=band, location=clean_text(location, 120) or "Not stated", canonical_url=url,
              posted_date=posted.isoformat(), closing_date=closing, first_seen=today.isoformat(),
              last_seen=today.isoformat())
    try:
        validate_row(row, config)
    except ValueError:
        return None
    return row


def _place_city(place: str, config: Config) -> str:
    """The city segment of a place: 'Bengaluru, Karnataka, India' (Oracle, Jibe), 'Bangalore - Karnataka - India'
    (Avature) and 'India, Bengaluru' (Lilly's Workday) all show as their city; other places show their first
    segment."""
    segments = [s.strip() for s in re.split(r",| - ", place) if s.strip()]
    for s in segments:
        if any(c in s.lower() for c in config.cities):
            return s
    return segments[0] if segments else place.strip()


def target_places(places: Iterable[str], config: Config) -> list[str]:
    hits = [p for p in places if any(c in p.lower() for c in config.cities)]
    rest = [p for p in places if p not in hits]
    return [_place_city(p, config) for p in hits + rest]


# --------------------------------------------------------------------------- sources

@dataclasses.dataclass
class SourceResult:
    company: str
    ok: bool
    detail: str
    live: set = dataclasses.field(default_factory=set)
    closed: set = dataclasses.field(default_factory=set)
    closing: dict = dataclasses.field(default_factory=dict)
    listing_complete: bool = False
    listed: set = dataclasses.field(default_factory=set)
    absence_scope: set | None = None     # IDs the complete listing must contain; None = every row
    # IDs whose own stable address answered an exact 404 this run (a source opts in when its URLs never
    # move). Counted like an authoritative absence: two consecutive healthy runs remove, one live answer
    # or one failed run resets, no listing needed.
    gone: set = dataclasses.field(default_factory=set)
    # False when this run did not look at a listing at all (Siemens between daily discoveries): such a
    # run neither counts nor breaks an absence streak for rows it has no evidence about.
    listing_observed: bool = True
    listing_total: int | None = None
    added: list = dataclasses.field(default_factory=list)
    discovery_attempted: bool = False
    screened: dict = dataclasses.field(default_factory=dict)
    counts: dict = dataclasses.field(default_factory=dict)


def held(company: str, detail: str, **kw) -> SourceResult:
    return SourceResult(company, False, detail, **kw)


def rewalk_once(listing: Callable) -> Callable:
    """A listing whose total moved while it was being paged (a posting published or withdrawn during the
    walk, routine on date-sorted APIs several times a day) is walked once more from the first page before
    the source is held. The source budget still bounds the second walk; any other verdict is final."""
    def run(*args, **kwargs):
        got = listing(*args, **kwargs)
        return listing(*args, **kwargs) if got == DRIFT_DETAIL else got
    run.__name__, run.__doc__, run.__wrapped__ = listing.__name__, listing.__doc__, listing
    return run


@dataclasses.dataclass
class SiemensDetail:
    state: str
    posted: dt.date | None = None
    places: tuple = ()
    description: str = ""


def siemens_detail(fetcher: Fetcher, jid: str, cache: dict) -> SiemensDetail:
    if jid in cache:
        return cache[jid]
    resp = fetcher.request(SIEMENS_DETAIL.format(id=jid))
    # Avature answers an exact 404 for a folder that has been unpublished (JobDetail/{id} is the one stable
    # address, never moved), so that is removal evidence here, unlike the generic classifier's view of 404.
    state = "gone" if resp.status == 404 and not resp.error else classify_page(resp, jid)
    info = SiemensDetail(state)
    if state == "live":
        raw = resp.text()
        fields: dict[str, str] = {}
        for m in SIEMENS_FIELD.finditer(raw):
            label = clean_text(strip_html(m.group(1)), 60)
            if label and label not in fields:
                fields[label] = strip_html(m.group(2))      # line breaks kept: list items become lines
        posted = parse_any_date(clean_text(fields.get("Posted since", ""), 400))
        # Several locations are a <ul> of 'City - State - Country' items, one per line after strip_html;
        # collapsing whitespace first would run them together into one place.
        places = tuple(p for p in (clean_text(x, 120) for x in re.split(r"[;|\n]", fields.get("Location(s)", "")))
                       if p)
        start = raw.find("article__content__view__field")
        body = strip_html(raw[start:] if start >= 0 else raw)[:40000]
        info = SiemensDetail(state, posted, places, body)
    cache[jid] = info
    return info


@dataclasses.dataclass
class Discovery:
    cards: list            # [(id, title)] in listing order
    authoritative: bool
    detail: str


def siemens_discover(cfg: dict, fetcher: Fetcher, today: dt.date, config: Config, cache: dict) -> Discovery:
    search = urllib.parse.quote(cfg["search_text"])
    cutoff = today - dt.timedelta(days=config.max_age_days)
    cards: list[tuple[str, str]] = []
    seen: set[str] = set()
    last_probe: dt.date | None = None
    for page in range(cfg["max_list_pages"]):
        resp = fetcher.request(SIEMENS_LIST.format(offset=page * SIEMENS_PAGE_SIZE, search=search))
        if not html_ok(resp):
            return Discovery(cards, False, "listing unavailable" if page == 0 else f"page {page} unavailable")
        found = [(m.group(1), clean_text(strip_html(m.group(2)), 160)) for m in SIEMENS_CARD.finditer(resp.text())]
        if not found:
            return Discovery(cards, False, "empty first page" if page == 0 else "list ended before window")
        for jid, title in found:
            if jid not in seen:
                seen.add(jid)
                cards.append((jid, title))
        last_page = len(found) < SIEMENS_PAGE_SIZE
        # Probe the page's oldest card every few pages, on a short final page, and on the last page the
        # cap allows, so a window that ends just inside the cap is still recognised as complete.
        if page % cfg["probe_every_pages"] == 0 or last_page or page == cfg["max_list_pages"] - 1:
            probe = siemens_detail(fetcher, found[-1][0], cache)
            if probe.posted is None:
                return Discovery(cards, False, "probe date unavailable")
            if last_probe and probe.posted > last_probe:
                return Discovery(cards, False, "listing not date-ordered")
            last_probe = probe.posted
            if probe.posted < cutoff:
                return Discovery(cards, True, f"window complete ({page + 1} pages)")
        if last_page:
            return Discovery(cards, False, "list ended before window")
    return Discovery(cards, False, "page cap reached")


def refresh_siemens(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                    excluded: frozenset, config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    cache: dict[str, SiemensDetail] = {}
    states: dict[str, str] = {}
    streak = 0
    for r in sorted(rows, key=lambda r: r.job_id, reverse=True):
        if streak >= BLOCK_TRIP:
            states[r.job_id] = "skipped"
            continue
        st = siemens_detail(fetcher, r.job_id, cache).state
        streak = streak + 1 if st == "blocked" else (0 if st in ("live", "closed", "gone") else streak)
        states[r.job_id] = st
    res = SourceResult("Siemens", True, "", listing_observed=False)
    res.live = {k for k, v in states.items() if v == "live"}
    res.closed = {k for k, v in states.items() if v == "closed"}
    res.gone = {k for k, v in states.items() if v == "gone"}      # 404 twice in a row removes (apply_result)
    notes = [f"liveness {len(res.live) + len(res.closed)}/{len(rows)}"]

    last = iso_time(cs.last_discovery_attempt)
    if last is None or now - last >= dt.timedelta(hours=cfg["discovery_interval_h"]):
        res.discovery_attempted = res.listing_observed = True
        disc = siemens_discover(cfg, fetcher, today, config, cache)
        notes.append("discovery " + disc.detail)
        existing = {r.job_id for r in rows}
        res.listed = {jid for jid, _ in disc.cards}
        res.listing_complete = disc.authoritative
        cutoff = today - dt.timedelta(days=config.max_age_days)
        term = cfg["search_text"].lower()
        res.absence_scope = {r.job_id for r in rows
                             if dt.date.fromisoformat(r.posted_date) > cutoff and term in r.location.lower()}
        res.live |= res.listed & existing
        res.closed -= res.live
        fresh = [(j, t) for j, t in disc.cards
                 if j not in existing and j not in excluded and j not in cs.screened]
        for jid, title in fresh[:cfg["max_new_details"]]:
            info = siemens_detail(fetcher, jid, cache)
            if info.state != "live" or info.posted is None:
                continue                      # ambiguous: retry on a later discovery
            ok, band, exp = qualifies(title, info.description, info.posted, info.places, today, config)
            row = make_row("Siemens", jid, title, exp, join_places(target_places(info.places, config)),
                           SIEMENS_DETAIL.format(id=jid), band, None, info.posted, today, config) if ok else None
            if row:
                res.added.append(row)
            else:
                res.screened[jid] = today.isoformat()
        res.counts["listed"] = len(res.listed)
        res.counts["new_checked"] = min(len(fresh), cfg["max_new_details"])
    res.counts.update({k: sum(1 for v in states.values() if v == k) for k in set(states.values())})
    if rows and not (res.live or res.closed):
        res.ok = False                   # every page blocked or ambiguous (a site-wide 404 included): keep all
        notes[0] = "detail pages unavailable"
    res.detail = "; ".join(notes)
    return res


def _wd_page(fetcher: Fetcher, term: str, offset: int, api: str = IQVIA_API) -> dict | None:
    body = json.dumps({"appliedFacets": {}, "limit": WD_PAGE, "offset": offset, "searchText": term}).encode()
    data = fetcher.request(api + "/jobs", "POST", body=body,
                           headers={"Content-Type": "application/json"}, accept="json").json_obj()
    if not isinstance(data, dict) or not isinstance(data.get("jobPostings"), list):
        return None
    return data


def _wd_search(fetcher: Fetcher, term: str, max_total: int, api: str = IQVIA_API) -> tuple[list, int] | None:
    """All postings for a search term ("" = the whole site), or None when incomplete or malformed."""
    first = _wd_page(fetcher, term, 0, api)
    if first is None:
        return None
    total = first.get("total")     # reliable on the first page only
    if not isinstance(total, int) or isinstance(total, bool) or not 0 <= total <= max_total:
        return None
    posts = list(first["jobPostings"])
    offset = WD_PAGE
    while offset < total:
        page = _wd_page(fetcher, term, offset, api)
        if page is None or not page["jobPostings"]:
            return None             # a throttled page looks like end-of-list: treat as partial
        posts += page["jobPostings"]
        offset += WD_PAGE
    # Unique postings: results shifting mid-pagination can duplicate one job and skip another.
    if len({str(p.get("externalPath")) for p in posts if isinstance(p, dict)}) < total:
        return None
    return posts, total


def _wd_id(posting: object, path_re: re.Pattern = WD_PATH) -> tuple[str, str] | None:
    path = posting.get("externalPath") if isinstance(posting, dict) else None
    m = path_re.fullmatch(path) if isinstance(path, str) else None
    return (m.group(1), path) if m else None


def _wd_fingerprint(posting: dict) -> str:
    """Stable digest of the listing fields that identify the role (not the daily "Posted N days ago")."""
    key = [str(posting.get(k) or "") for k in ("title", "externalPath", "locationsText")]
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def _wd_detail(fetcher: Fetcher, path: str, jid: str) -> tuple[str, dict | None]:
    resp = fetcher.request(IQVIA_API + path, accept="json")
    if resp.status == 410:
        return "closed", None
    if resp.error in BLOCKING_ERRORS or resp.status in (403, 429) or (resp.status or 0) >= 500:
        return "blocked", None
    data = resp.json_obj()
    info = data.get("jobPostingInfo") if isinstance(data, dict) else None
    if not isinstance(info, dict) or info.get("jobReqId") != jid:
        return "unknown", None
    if info.get("posted") is False or info.get("canApply") is False:
        return "closed", info
    return "live", info


def refresh_iqvia(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                  excluded: frozenset, config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    listing: dict[str, dict] = {}
    paths: dict[str, str] = {}
    total_sum = 0
    for term in cfg["search_terms"]:
        found = _wd_search(fetcher, term, cfg["max_total"])
        if found is None:
            return held("IQVIA", "workday listing incomplete or unavailable")
        posts, total = found
        total_sum += total
        for p in posts:
            ident = _wd_id(p)
            if ident:
                listing.setdefault(ident[0], p)
                paths.setdefault(*ident)
    existing = {r.job_id for r in rows}
    for jid in sorted(existing - set(paths)):
        page = _wd_page(fetcher, jid, 0)
        if page is None:
            return held("IQVIA", "workday ID search unavailable")
        for p in page["jobPostings"]:
            ident = _wd_id(p)
            if ident and ident[0] == jid:
                paths[jid] = ident[1]
                break
    res = SourceResult("IQVIA", True, "", listing_complete=True, listing_total=total_sum)
    res.listed = set(paths)
    for r in rows:
        if r.job_id in paths:
            res.live.add(r.job_id)            # present in an authoritative listing
            st, info = _wd_detail(fetcher, paths[r.job_id], r.job_id)
            if st == "closed":
                res.closed.add(r.job_id)
                res.live.discard(r.job_id)
            elif st == "live" and info is not None:
                end = workday_closing(info.get("endDate"))
                if end and end != r.closing_date:
                    res.closing[r.job_id] = end
        elif classify_page(fetcher.request(IQVIA_FRONT.format(id=r.job_id)), r.job_id) == "closed":
            res.closed.add(r.job_id)
    # Unscreened (or changed) candidates, newest ID first. Every definitive outcome is recorded in
    # res.screened, so non-qualifying top results cannot starve older candidates: each run spends at
    # most max_new_details detail requests (plus one page check per qualifying role) on the next batch.
    fresh: list[tuple[str, str]] = []
    for jid in sorted(listing, reverse=True):
        if jid in existing or jid in excluded or "30+" in str(listing[jid].get("postedOn", "")):
            continue
        fp = _wd_fingerprint(listing[jid])
        prior = screened_parts(cs.screened.get(jid))
        if prior and prior[1] in (None, fp):
            continue                          # screened before and the listing record is unchanged
        fresh.append((jid, fp))
    checked = 0
    for jid, fp in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, fp)
        st, info = _wd_detail(fetcher, paths[jid], jid)
        if st == "blocked":
            break                             # throttled: leave the rest for a later run
        if st == "closed":
            res.screened[jid] = mark
            continue
        if st != "live" or info is None:
            continue                          # unreadable (maybe a transient error page): retry later
        places = [str(info.get("location") or "")] + [str(x) for x in info.get("additionalLocations") or []]
        title = clean_text(info.get("title"), 160)
        ok, band, exp = qualifies(title, strip_html(str(info.get("jobDescription") or "")),
                                  parse_any_date(info.get("startDate")), places, today, config)
        row = make_row("IQVIA", jid, title, exp, join_places(target_places(
            [p for p in places if any(c in p.lower() for c in config.cities)], config)),
            IQVIA_FRONT.format(id=jid), band, workday_closing(info.get("endDate")),
            parse_any_date(info.get("startDate")), today, config) if ok else None
        if row is None:
            res.screened[jid] = mark          # does not qualify (or cannot form a valid row)
            continue
        page = classify_page(fetcher.request(row.canonical_url), jid)
        if page == "live":
            res.added.append(row)
        elif page == "closed":
            res.screened[jid] = mark
        elif page == "blocked":
            break
        # "unknown": ambiguous public page; retried on a later run
    res.counts = {"listed": len(listing), "live": len(res.live), "closed": len(res.closed),
                  "new_checked": checked, "unscreened": len(fresh)}
    res.detail = f"listing {total_sum} across {len(cfg['search_terms'])} searches"
    return res


def _ge_cf(job: dict, key: str) -> str | None:
    for f in job.get("customFields") or []:
        if isinstance(f, dict) and f.get("cfKey") == key and isinstance(f.get("value"), str):
            return f["value"]
    return None


def _ge_listing(cfg: dict, fetcher: Fetcher) -> tuple[dict, int] | str:
    boot = fetcher.request(GE_BOOT)
    if not html_ok(boot):
        return "boot page unavailable"
    headers = {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
               "Referer": GE_BOOT, "Origin": GE_BASE}
    body = json.dumps(GE_LIST_BODY).encode()
    city = urllib.parse.quote(cfg["city"])
    jobs: dict[str, dict] = {}
    unique: set[str] = set()
    received, total, page = 0, None, 1
    max_pages = cfg["max_total"] // GE_PAGE + 1
    while page <= max_pages:
        data = fetcher.request(GE_LIST.format(city=city, page=page), "POST", body=body,
                               headers=headers, accept="json").json_obj()
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return "listing unavailable or malformed"
        if total is None:
            total = data.get("totalJob")
            if not isinstance(total, int) or isinstance(total, bool) or not 0 <= total <= cfg["max_total"]:
                return "listing total invalid"
        if not data["jobs"] and received < total:
            return "partial pagination"
        for j in data["jobs"]:
            rid = j.get("requisitionID") if isinstance(j, dict) else None
            unique.add(str(rid))
            if isinstance(rid, str) and JOB_ID_RE["GE Vernova"].fullmatch(rid):
                jobs.setdefault(rid, j)
        received += len(data["jobs"])
        if page * GE_PAGE >= total:
            break
        page += 1
    else:
        return "page cap reached"
    if len(unique) < (total or 0):     # unique IDs, so a duplicated job cannot mask a skipped one
        return "partial pagination"
    return jobs, total or 0


def refresh_ge(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
               excluded: frozenset, config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    got = _ge_listing(cfg, fetcher)
    if isinstance(got, str):
        return held("GE Vernova", got)
    listing, total = got
    res = SourceResult("GE Vernova", True, f"listing {total}", listing_complete=True,
                       listing_total=total, listed=set(listing))
    existing = {r.job_id for r in rows}
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
            end = generic_closing(_ge_cf(listing[r.job_id], "cf_posting_end_date"))
            if end and end != r.closing_date:
                res.closing[r.job_id] = end
    absent = [(r.job_id, r.canonical_url) for r in rows if r.job_id not in listing]
    res.closed = {k for k, v in check_pages(absent, fetcher).items() if v == "closed"}
    candidates: list[Row] = []
    for rid in sorted(listing, reverse=True):
        raw = listing[rid]
        if rid in existing or rid in excluded:
            continue
        path = raw.get("originalURL")
        m = GE_PATH.fullmatch(path) if isinstance(path, str) else None
        if not m or m.group(1) != rid or not raw.get("description"):
            continue
        cities = [str(loc.get("city") or "") for loc in raw.get("locations") or [] if isinstance(loc, dict)]
        title = clean_text(raw.get("title"), 160)
        posted = parse_any_date(_ge_cf(raw, "cf_posting_start_date"))
        ok, band, exp = qualifies(title, strip_html(str(raw["description"])), posted, cities, today, config)
        if not ok:
            continue
        row = make_row("GE Vernova", rid, title, exp, join_places(target_places(cities, config)),
                       f"{GE_BASE}/{path}", band, generic_closing(_ge_cf(raw, "cf_posting_end_date")),
                       posted, today, config)
        if row:
            candidates.append(row)
    verify = check_pages([(c.job_id, c.canonical_url) for c in candidates[:cfg["max_new_checks"]]], fetcher)
    res.added = [c for c in candidates if verify.get(c.job_id) == "live"]
    res.counts = {"listed": len(listing), "live": len(res.live), "closed": len(res.closed),
                  "candidates": len(candidates)}
    return res


def _count(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _fingerprint(*fields: object) -> str:
    key = [str(f or "") for f in fields]
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def _is_blocked(resp: Resp) -> bool:
    return resp.error in BLOCKING_ERRORS or resp.status in (403, 429) or (resp.status or 0) >= 500


def _recent(posted: dt.date | None, today: dt.date, config: Config) -> bool:
    return posted is not None and 0 <= (today - posted).days <= config.max_age_days


def _unscreened(jid: str, fp: str, cs: CompanyState) -> bool:
    prior = screened_parts(cs.screened.get(jid))
    return not (prior and prior[1] in (None, fp))


def _with_invalid(detail: str, invalid: int) -> str:
    """Report qualifying roles that failed row validation as a count only (never their content)."""
    return f"{detail}; {invalid} invalid row{'' if invalid == 1 else 's'} held" if invalid else detail


# -- JPMorganChase: Oracle Recruiting Candidate Experience

def _oracle_urls(company: str) -> tuple[str, str, str]:
    """(search URL with {offset}/{facet}, detail URL with {id}, public job URL with {id}) of an Oracle CE tenant."""
    rest, site, front = ORACLE_SITES[company]
    return (JPM_SEARCH.replace(JPM_REST, rest).replace("CX_1001", site),
            JPM_DETAIL.replace(JPM_REST, rest).replace("CX_1001", site), front)


def _jpm_search(fetcher: Fetcher, facet_id: int | None, offset: int, company: str = "JPMorganChase") -> dict | None:
    """items[0] of one search page, or None when unavailable or malformed."""
    facet = JPM_FACET.format(id=facet_id) if facet_id is not None else ""
    data = fetcher.request(_oracle_urls(company)[0].format(offset=offset, facet=facet), accept="json").json_obj()
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    page = items[0]
    if not _count(page.get("TotalJobsCount")) or not isinstance(page.get("requisitionList"), list):
        return None
    return page


def _jpm_facets(page: dict, config: Config, company: str = "JPMorganChase") -> list[int] | None:
    """Location-facet IDs whose city (first part of 'Bengaluru, Karnataka, India') is a target city, or, for a
    tenant in ORACLE_COUNTRY_FACETS, the ID of its one country facet."""
    facets = page.get("locationsFacet")
    if not isinstance(facets, list):
        return None
    country = ORACLE_COUNTRY_FACETS.get(company)
    ids = {f["Id"] for f in facets if isinstance(f, dict) and _count(f.get("Id")) and isinstance(f.get("Name"), str)
           and (f["Name"].strip().lower() == country if country else
                f["Name"].split(",")[0].strip().lower() in config.cities)}
    return sorted(ids)


@rewalk_once
def _jpm_listing(cfg: dict, fetcher: Fetcher, config: Config, company: str = "JPMorganChase") -> tuple[dict, int] | str:
    boot = _jpm_search(fetcher, None, 0, company)
    if boot is None:
        return "search unavailable or malformed"
    facet_ids = _jpm_facets(boot, config, company)
    if facet_ids is None:
        return "location facets missing"
    if not facet_ids:                  # a truncated facet list looks the same as "no target roles"
        return "target location facet missing"
    listing: dict[str, dict] = {}
    for fid in facet_ids:
        first = _jpm_search(fetcher, fid, 0, company)
        if first is None:
            return "listing unavailable or malformed"
        total = first["TotalJobsCount"]
        if total > cfg["max_total"]:
            return "listing total invalid"
        reqs = list(first["requisitionList"])
        offset = JPM_PAGE
        while offset < total:
            page = _jpm_search(fetcher, fid, offset, company)
            if page is None or not page["requisitionList"]:
                return "partial pagination"
            if page["TotalJobsCount"] != total:
                return DRIFT_DETAIL
            reqs += page["requisitionList"]
            offset += JPM_PAGE
        found = {r["Id"]: r for r in reqs if isinstance(r, dict) and isinstance(r.get("Id"), str)
                 and JOB_ID_RE[company].fullmatch(r["Id"])}
        # Unique IDs: a shifted page cannot hide a skipped role, and a role that left mid-walk (same count, one
        # duplicate) is drift, walked again. One row short of the count is tolerated: a tenant facet can count a
        # requisition it never lists (one tenant counted 225 and returned 224 on every walk), and every unlisted
        # row is still checked on its own detail record before it can be removed.
        if len(found) < total - JPM_COUNT_SLACK:
            return DRIFT_DETAIL
        for jid, r in found.items():
            listing.setdefault(jid, r)
    # Each facet was proven complete above; a role in several target-city facets counts once, so the
    # shrink guard compares unique listings run to run.
    return listing, len(listing)


def _jpm_detail(fetcher: Fetcher, jid: str, company: str = "JPMorganChase") -> tuple[str, dict | None]:
    """'live' (exact ID returned), 'closed' (empty items), 'blocked', or 'unknown' (malformed)."""
    resp = fetcher.request(_oracle_urls(company)[1].format(id=jid), accept="json")
    if _is_blocked(resp):
        return "blocked", None
    data = resp.json_obj()
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return "unknown", None
    if not items:
        return ("closed", None) if data.get("count") == 0 else ("unknown", None)
    info = items[0]
    if len(items) != 1 or not isinstance(info, dict) or info.get("Id") != jid:
        return "unknown", None
    return "live", info


def _uncaps(place: str) -> str:
    """'BENGALURU, KARNATAKA, India' (some Oracle CE tenants shout their places) -> 'Bengaluru, Karnataka, India'."""
    return ", ".join(s.title() if s.isupper() else s for s in place.split(", "))


def _jpm_places(rec: dict, company: str = "JPMorganChase") -> list[str]:
    places = [_uncaps(str(rec.get("PrimaryLocation") or ""))]
    places += [_uncaps(str(s.get("Name") or "")) for s in rec.get("secondaryLocations") or [] if isinstance(s, dict)]
    if company in ORACLE_COUNTRY_FACETS:
        # The primary place is only the country here; the city is the work location's town ('Bangalore').
        towns = [_uncaps(str(w.get("TownOrCity") or "").strip()) for w in
                 (rec.get("workLocation") or []) + (rec.get("otherWorkLocations") or []) if isinstance(w, dict)]
        places = [t for t in towns if t] or places
    return [p for p in places if p]


def _drop_preferred(text: str) -> str:
    """Text without its 'Preferred qualifications' sections (each runs to the next required heading)."""
    out, pos = [], 0
    for m in JPM_PREFERRED_HEAD.finditer(text):
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        nxt = JPM_REQUIRED_HEAD.search(text, m.end())
        pos = nxt.start() if nxt else len(text)
    out.append(text[pos:])
    return "".join(out)


def _jpm_requirements(info: dict) -> tuple[str, bool]:
    """(text to assess, whether a year count needs an experience cue nearby).

    The 'Required qualifications' section is used on its own when it states a year count; when a
    preferred heading closes it, any count there is a requirement, so no cue is needed. When the
    section is missing or names no years, the
    whole posting except its preferred sections is assessed, so a "3+ years" stated elsewhere is never
    reported as "no number of years". Preferred qualifications never raise the requirement.
    """
    text = strip_html(str(info.get("ExternalDescriptionStr") or ""))
    # Some tenants state their requirements ("10 years of experience in FP&A") in the responsibilities field.
    extra = "\n".join(strip_html(str(info.get(k) or "")) for k in ("ExternalQualificationsStr", "ExternalResponsibilitiesStr"))
    head = JPM_REQUIRED_HEAD.search(text)
    if head:
        end = JPM_PREFERRED_HEAD.search(text, head.end())
        section = text[head.end(): end.start() if end else len(text)].strip()
        if YEARS_RE.search(section):
            # Without a closing heading the section may run into "About us" text, so keep the cue.
            return section, end is None
    return (_drop_preferred(text) + "\n" + _drop_preferred(extra)).strip(), True


def refresh_jpm(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                excluded: frozenset, config: Config) -> SourceResult:
    """Any Oracle Recruiting CE tenant in ORACLE_SITES (JPMorganChase, Honeywell, Novotech, Emerson)."""
    company = cfg["company"]
    front = _oracle_urls(company)[2]
    today = now.astimezone(IST).date()
    got = _jpm_listing(cfg, fetcher, config, company)
    if isinstance(got, str):
        return held(company, got)
    listing, total = got
    # Rows leave only on an exact-detail "closed" answer (or deadline/age-out), never on absence.
    res = SourceResult(company, True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(listing), absence_scope=set())
    states: dict[str, str] = {}
    streak = 0
    for r in rows:
        if streak >= BLOCK_TRIP:
            states[r.job_id] = "skipped"
            if r.job_id in listing:
                res.live.add(r.job_id)               # detail not tried, but listed in the complete listing
            continue
        st, info = _jpm_detail(fetcher, r.job_id, company)
        streak = streak + 1 if st == "blocked" else 0
        states[r.job_id] = st
        if st == "live" and info is not None:
            res.live.add(r.job_id)
            end = generic_closing(info.get("ExternalPostedEndDate"))   # inclusive calendar date
            if end and end != r.closing_date:
                res.closing[r.job_id] = end
        elif st == "closed" and r.job_id not in listing:
            res.closed.add(r.job_id)
        elif st != "closed" and r.job_id in listing:
            res.live.add(r.job_id)                   # listed in the complete target-city listing
    if rows and not any(v in ("live", "closed") for v in states.values()):
        return held(company, "detail endpoint unavailable")
    existing = {r.job_id for r in rows}
    fresh: list[tuple[dt.date, str, str]] = []
    for jid, rec in listing.items():
        posted = parse_any_date(rec.get("PostedDate"))
        if jid in existing or jid in excluded or not _recent(posted, today, config):
            continue
        fp = _fingerprint(rec.get("Title"), rec.get("PrimaryLocation"), rec.get("PostedDate"))
        if _unscreened(jid, fp, cs):
            fresh.append((posted, jid, fp))
    fresh.sort(reverse=True)                         # newest posting first
    checked = invalid = 0
    for posted, jid, fp in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, fp)
        st, info = _jpm_detail(fetcher, jid, company)
        if st == "blocked":
            break
        if st == "closed":
            res.screened[jid] = mark
            continue
        if st != "live" or info is None:
            continue                                 # malformed: retried on a later run
        places = _jpm_places(info, company) or _jpm_places(listing[jid], company)
        posted = parse_any_date(info.get("ExternalPostedStartDate")) or posted
        title = clean_text(info.get("Title") or listing[jid].get("Title"), 160)
        text, cue = _jpm_requirements(info)
        ok, band, exp = qualifies(title, text, posted, places, today, config, require_cue=cue)
        if not ok:
            res.screened[jid] = mark                 # definitive: does not qualify
            continue
        row = make_row(company, jid, title, exp, join_places(target_places(places, config)),
                       front.format(id=jid), band, generic_closing(info.get("ExternalPostedEndDate")),
                       posted, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1                             # qualifies but fails row validation: retried, not screened
    res.counts = {"listed": len(listing), "live": len(res.live), "closed": len(res.closed),
                  "new_checked": checked, "unscreened": len(fresh), "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- GE HealthCare: Workday CXS, whole-site listing filtered to target cities locally

def _gehc_detail(fetcher: Fetcher, path: str, jid: str) -> tuple[str, dict | None]:
    return _wd_posting(fetcher, GEHC_API, path, jid)


def _wd_posting(fetcher: Fetcher, api: str, path: str, jid: str) -> tuple[str, dict | None]:
    """'live' needs posted and canApply both true; 410 is 'gone'; explicit false is 'closed' (with the
    record); 404 is 'missing'; throttling, outages, maintenance and non-JSON pages are 'blocked';
    anything else is 'unknown'."""
    resp = fetcher.request(api + path, accept="json")
    if resp.status == 410:
        return "gone", None
    if _is_blocked(resp):
        return "blocked", None
    if resp.status == 404 and not resp.error:
        return "missing", None
    data = resp.json_obj()
    if data is None:
        return ("blocked", None) if resp.status == 200 else ("unknown", None)
    info = data.get("jobPostingInfo") if isinstance(data, dict) else None
    if not isinstance(info, dict) or info.get("jobReqId") != jid:
        return "unknown", None
    if info.get("posted") is False or info.get("canApply") is False:
        return "closed", info
    if info.get("posted") is True and info.get("canApply") is True:
        return "live", info
    return "unknown", info


def _gehc_place(place: str, config: Config) -> str:
    """Workday site names like 'IND19-01-Bengaluru-EPIP 122 (Phase II)' are shown as their city.

    Target cities map to the configured name; other site codes ('IND23-01-Pune-Hinjewadi') keep only
    the city segment. A value that is still a bare site code is dropped ('' is skipped by join_places).
    """
    low = place.lower()
    for city in config.cities:
        if city in low:
            return city.capitalize()
    m = WD_SITE.fullmatch(place.strip())
    city = re.sub(r"\s*\(.*", "", m.group(1)).strip() if m else place.split(",")[0].strip()
    return "" if WD_SITE_CODE.match(city) else city


def refresh_gehc(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                 excluded: frozenset, config: Config) -> SourceResult:
    return _refresh_workday("GE HealthCare", GEHC_API, GEHC_FRONT, WD_PATH, [""], cfg, rows, fetcher, now, cs,
                            excluded, config)


def refresh_workday(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                    excluded: frozenset, config: Config) -> SourceResult:
    """Any tenant in WORKDAY_SITES; the configured search terms are unioned ("*" is the whole site)."""
    api, front, path_re = WORKDAY_SITES[cfg["company"]]
    terms = ["" if term == "*" else term for term in cfg["search_terms"]]
    return _refresh_workday(cfg["company"], api, front, path_re, terms, cfg, rows, fetcher, now, cs, excluded, config)


def _refresh_workday(company: str, api: str, front: str, path_re: re.Pattern, terms: list, cfg: dict,
                     rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState, excluded: frozenset,
                     config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    listing: dict[str, dict] = {}
    paths: dict[str, str] = {}
    total = 0
    for term in terms:
        found = _wd_search(fetcher, term, cfg["max_total"], api)
        if found is None:
            return held(company, "workday listing incomplete or unavailable")
        posts, n = found
        total += n
        for p in posts:
            ident = _wd_id(p, path_re)
            if ident:
                listing.setdefault(ident[0], p)
                paths.setdefault(*ident)
    res = SourceResult(company, True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(paths), absence_scope=set())
    states: dict[str, str] = {}
    streak = contradictory = 0
    for r in rows:
        if streak >= BLOCK_TRIP:
            states[r.job_id] = "skipped"
            if r.job_id in paths:
                res.live.add(r.job_id)        # detail not tried, but listed in the complete listing
            continue
        path = paths.get(r.job_id) or r.canonical_url[len(front):]
        st, info = _wd_posting(fetcher, api, path, r.job_id)
        streak = streak + 1 if st == "blocked" else 0
        states[r.job_id] = st
        if st == "gone" or (st == "closed" and r.job_id not in paths):
            res.closed.add(r.job_id)          # 410, or explicit false flags and absent from the listing
        elif st == "closed":
            contradictory += 1                # false flags but still in the complete listing: unconfirmed
        elif st == "live" and info is not None:
            res.live.add(r.job_id)
            end = workday_closing(info.get("endDate"))       # Workday endDate is exclusive
            if end and end != r.closing_date:
                res.closing[r.job_id] = end
        elif r.job_id in paths:
            res.live.add(r.job_id)
        elif st == "missing":
            res.absence_scope.add(r.job_id)   # exact 404 and absent from the complete listing
    if rows and not any(v in ("live", "closed", "gone", "missing") for v in states.values()):
        return held(company, "detail endpoint unavailable")
    existing = {r.job_id for r in rows}
    fresh: list[tuple[bool, str, str]] = []
    for jid, p in listing.items():
        if jid in existing or jid in excluded or "30+" in str(p.get("postedOn", "")):
            continue
        loc = str(p.get("locationsText") or "")
        direct = any(c in loc.lower() for c in config.cities)
        if not direct and not WD_MULTI.fullmatch(loc.strip()) and loc.strip():
            continue                          # single non-target location (no text at all: ask the detail)
        fp = _wd_fingerprint(p)
        if _unscreened(jid, fp, cs):
            fresh.append((direct, jid, fp))
    fresh.sort(reverse=True)                  # target-city postings first, then newest ID
    checked = invalid = 0
    for _direct, jid, fp in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, fp)
        st, info = _wd_posting(fetcher, api, paths[jid], jid)
        if st == "blocked":
            break
        if st in ("closed", "gone", "missing"):
            res.screened[jid] = mark
            continue
        if st != "live" or info is None:
            continue
        places = [str(info.get("location") or "")] + [str(x) for x in info.get("additionalLocations") or []]
        title = clean_text(info.get("title"), 160)
        posted = parse_any_date(info.get("startDate"))
        ok, band, exp = qualifies(title, strip_html(str(info.get("jobDescription") or "")), posted, places,
                                  today, config)
        if not ok:
            res.screened[jid] = mark
            continue
        shown = [_gehc_place(p, config) for p in target_places(places, config)]
        row = make_row(company, jid, title, exp, join_places(shown), front + paths[jid], band,
                       workday_closing(info.get("endDate")), posted, today, config)
        if row:
            res.added.append(row)
        else:
            # Qualifies but cannot form a valid row (e.g. an unexpected URL shape or forbidden text): not
            # screened, so a later code fix picks it up instead of it being hidden for SCREENED_TTL_DAYS.
            invalid += 1
    res.counts = {"listed": len(listing), "live": len(res.live), "closed": len(res.closed),
                  "contradictory": contradictory, "new_checked": checked, "unscreened": len(fresh),
                  "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- AstraZeneca: TalentBrew search pages plus JobPosting JSON-LD on each job page

@rewalk_once
def _az_listing(cfg: dict, fetcher: Fetcher) -> tuple[dict, int] | str:
    """{job id: path} for every India posting, or why the listing cannot be trusted."""
    links: dict[str, str] = {}
    total: int | None = None
    page = 1
    while True:
        resp = fetcher.request(AZ_LIST + (f"&p={page}" if page > 1 else ""))
        if not html_ok(resp):
            return "search page unavailable"
        text = resp.text()
        m = AZ_TOTAL.search(text)
        if not m:
            return "search total not found"
        n = int(m.group(1).replace(",", ""))
        if n > cfg["max_total"]:
            return "listing total invalid"
        if total is None:
            total = n
        elif n != total:
            return DRIFT_DETAIL
        found = AZ_LINK.findall(text)
        if not found and len(links) < total:
            return "partial pagination"
        for path, jid in found:
            links.setdefault(jid, html.unescape(path))
        if page * AZ_PAGE >= total:
            break
        page += 1
    if len(links) < total:
        return "partial pagination"
    return links, total


def _ld_places(data: dict) -> list[str]:
    places = []
    for item in data.get("jobLocation") or []:
        address = item.get("address") if isinstance(item, dict) else None
        if isinstance(address, dict):
            parts = [str(address.get(k) or "").strip() for k in ("addressLocality", "addressRegion", "addressCountry")]
            place = ", ".join(p for p in parts if p)
            if place:
                places.append(place)
    return places


def _az_detail(fetcher: Fetcher, path: str, jid: str) -> tuple[str, dict | None]:
    """'live' with the JobPosting JSON-LD of a page that names the ID; 'gone' on an exact 404/410; 'blocked'
    for throttling, outages and challenges; otherwise 'unknown'."""
    resp = fetcher.request(AZ_BASE + path)
    if _is_blocked(resp) or is_challenge(resp) or is_maintenance(resp):
        return "blocked", None
    if resp.status in (404, 410) and not resp.error:
        return "gone", None
    if not html_ok(resp) or jid not in resp.text():
        return "unknown", None
    for m in AZ_LD.finditer(resp.text()):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return "live", data
    return "unknown", None


def refresh_astrazeneca(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                        excluded: frozenset, config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    got = _az_listing(cfg, fetcher)
    if isinstance(got, str):
        return held("AstraZeneca", got)
    listing, total = got
    res = SourceResult("AstraZeneca", True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(listing), absence_scope=set())
    streak = 0
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
            continue
        if streak >= BLOCK_TRIP:
            continue
        st, _data = _az_detail(fetcher, urllib.parse.urlsplit(r.canonical_url).path, r.job_id)
        streak = streak + 1 if st == "blocked" else 0
        if st == "gone":
            res.absence_scope.add(r.job_id)   # exact 404 and unlisted: counts toward removal
        # a readable page for an unlisted ID is ambiguous: the row stays, unconfirmed
    existing = {r.job_id for r in rows}
    fresh = [(jid, path) for jid, path in sorted(listing.items(), reverse=True)
             if jid not in existing and jid not in excluded and _unscreened(jid, _fingerprint(path), cs)]
    checked = invalid = 0
    for jid, path in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, _fingerprint(path))
        st, data = _az_detail(fetcher, path, jid)
        if st == "blocked":
            break
        if st == "gone":
            res.screened[jid] = mark
            continue
        if st != "live" or data is None:
            continue
        title = clean_text(data.get("title"), 160)
        places = _ld_places(data)
        posted = parse_any_date(data.get("datePosted"))
        ok, band, exp = qualifies(title, strip_html(str(data.get("description") or "")), posted, places, today, config)
        if not ok:
            res.screened[jid] = mark
            continue
        row = make_row("AstraZeneca", jid, title, exp, join_places(target_places(places, config)), AZ_BASE + path,
                       band, generic_closing(data.get("validThrough")), posted, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1
    res.counts = {"listed": len(listing), "live": len(res.live), "new_checked": checked, "unscreened": len(fresh),
                  "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- Tesco: Avature search pages near Bengaluru plus JobPosting JSON-LD on each job page

@rewalk_once
def _tesco_listing(cfg: dict, fetcher: Fetcher) -> tuple[dict, int] | str:
    """{job id: listing title} for every posting the Bengaluru search lists, or why it cannot be trusted."""
    titles: dict[str, str] = {}
    total: int | None = None
    offset = 0
    while True:
        resp = fetcher.request(TESCO_LIST.format(offset=offset))
        if not html_ok(resp):
            return "search page unavailable"
        text = resp.text()
        m = TESCO_TOTAL.search(text)
        if not m:
            return "search total not found"
        n = int(m.group(1).replace(",", ""))
        if n > cfg["max_total"]:
            return "listing total invalid"
        if total is None:
            total = n
        elif n != total:
            return DRIFT_DETAIL
        found = list(dict.fromkeys(TESCO_LINK.findall(text)))
        if not found and len(titles) < total:
            return "partial pagination"
        for jid in found:
            titles.setdefault(jid, "")
        offset += TESCO_PAGE
        if offset >= total:
            break
    if len(titles) < total:
        return DRIFT_DETAIL if len(titles) >= total - 1 else "partial pagination"
    return titles, total


def _tesco_detail(fetcher: Fetcher, jid: str) -> tuple[str, dict | None]:
    """'live' with the JobPosting JSON-LD naming the ID; 'gone' when the portal redirects the job to its Error
    page or answers an exact 404/410; 'blocked' for throttling, outages and challenges; otherwise 'unknown'."""
    resp = fetcher.request(TESCO_DETAIL.format(id=jid))
    if _is_blocked(resp) or is_challenge(resp) or is_maintenance(resp):
        return "blocked", None
    if (resp.status in (404, 410) and not resp.error) or \
            (resp.status == 200 and urllib.parse.urlsplit(resp.url).path.rstrip("/").endswith("/careers/Error")):
        return "gone", None
    if not html_ok(resp) or jid not in resp.text():
        return "unknown", None
    for m in AZ_LD.finditer(resp.text()):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            ident = data.get("identifier")
            if isinstance(ident, dict) and str(ident.get("value")) != jid:
                return "unknown", None
            return "live", data
    return "unknown", None


def _tesco_places(data: dict) -> list[str]:
    loc = data.get("jobLocation")
    places = _ld_places({"jobLocation": loc if isinstance(loc, list) else [loc] if isinstance(loc, dict) else []})
    return places


def refresh_tesco(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                  excluded: frozenset, config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    got = _tesco_listing(cfg, fetcher)
    if isinstance(got, str):
        return held("Tesco", got)
    listing, total = got
    res = SourceResult("Tesco", True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(listing), absence_scope=set())
    streak = 0
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
            continue
        if streak >= BLOCK_TRIP:
            continue
        st, _data = _tesco_detail(fetcher, r.job_id)
        streak = streak + 1 if st == "blocked" else 0
        if st == "gone":
            res.absence_scope.add(r.job_id)   # unpublished and unlisted: counts toward removal
        # a readable page for an unlisted ID is ambiguous (moved out of the search radius): the row stays
    existing = {r.job_id for r in rows}
    fresh = [jid for jid in sorted(listing, key=int, reverse=True)
             if jid not in existing and jid not in excluded and _unscreened(jid, _fingerprint(jid), cs)]
    checked = invalid = 0
    for jid in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, _fingerprint(jid))
        st, data = _tesco_detail(fetcher, jid)
        if st == "blocked":
            break
        if st == "gone":
            res.screened[jid] = mark
            continue
        if st != "live" or data is None:
            continue
        title = clean_text(html.unescape(str(data.get("title") or "")), 160)
        places = _tesco_places(data)
        posted = parse_any_date(data.get("datePosted"))
        ok, band, exp = qualifies(title, strip_html(html.unescape(str(data.get("description") or ""))), posted, places,
                                  today, config)
        if not ok:
            res.screened[jid] = mark
            continue
        row = make_row("Tesco", jid, title, exp, join_places(target_places(places, config)), TESCO_DETAIL.format(id=jid),
                       band, generic_closing(data.get("validThrough")), posted, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1
    res.counts = {"listed": len(listing), "live": len(res.live), "new_checked": checked, "unscreened": len(fresh),
                  "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- Accenture: the careers site's search service

def _acn_page(fetcher: Fetcher, filters: list, start: int, size: int = ACN_PAGE) -> dict | None:
    fields = [("startIndex", str(start)), ("maxResultSize", str(size)), ("jobKeyword", ""), ("jobCountry", "India"),
              ("jobLanguage", "en"), ("countrySite", "in-en"), ("sortBy", "1"), ("searchType", "vectorSearch"),
              ("enableQueryBoost", "true"), ("minScore", "0"), ("getFeedbackJudgmentEnabled", "true"),
              ("useCleanEmbedding", "true"), ("score", "true"), ("totalHits", "true"), ("debugQuery", "false"),
              ("jobFilters", json.dumps(filters))]
    data = fetcher.request(ACN_API, "POST", body=urllib.parse.urlencode(fields).encode(),
                           headers={"Content-Type": "application/x-www-form-urlencoded"}, accept="json").json_obj()
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return None
    return data


def _acn_total(data: dict) -> int | None:
    hits = data.get("totalHits")
    total = hits.get("total") if isinstance(hits, dict) else None
    if not _count(total) or str(hits.get("overMaxHits", "")).lower() == "true":
        return None
    return total


def _acn_cities(data: dict, config: Config) -> list[str]:
    """The portal's own city names, from its location facet, that fall inside the target regions."""
    for agg in data.get("aggregations") or []:
        if isinstance(agg, dict) and agg.get("fieldName") == "location.keyword":
            return sorted({str(i.get("term")) for i in agg.get("items") or [] if isinstance(i, dict)
                           and any(c in str(i.get("term") or "").lower() for c in config.cities)})
    return []


def _acn_posted(text: object, today: dt.date) -> dt.date | None:
    """A day-resolution posting date from 'Posted N days ago'; None for 'more than 1 month ago' and the rest."""
    m = ACN_POSTED.search(str(text or ""))
    if not m:
        return None
    if m.group(1):
        return today
    if m.group(2):
        return today - dt.timedelta(days=1)
    return today - dt.timedelta(days=int(m.group(3)))


@rewalk_once
def _acn_listing(cfg: dict, fetcher: Fetcher, config: Config) -> tuple[dict, int] | str:
    experience = [{"fieldName": "yearsOfExperience.keyword", "items": [ACN_EXPERIENCE], "multiSelect": False}]
    first = _acn_page(fetcher, experience, 0, 1)
    if first is None:
        return "search unavailable or malformed"
    cities = _acn_cities(first, config)
    if not cities:
        return "no target city in the location facet"
    filters = [{"fieldName": "location.keyword", "items": cities, "multiSelect": False}] + experience
    jobs: dict[str, dict] = {}
    unique: set[str] = set()
    total: int | None = None
    start = 0
    while True:
        page = _acn_page(fetcher, filters, start)
        if page is None:
            return "search unavailable or malformed"
        n = _acn_total(page)
        if n is None or n > cfg["max_total"]:
            return "listing total invalid"
        if total is None:
            total = n
        elif n != total:
            return DRIFT_DETAIL
        if not page["data"] and start < total:
            return "partial pagination"
        for j in page["data"]:
            rid = j.get("requisitionId") if isinstance(j, dict) else None
            unique.add(str(rid))
            if isinstance(rid, str) and JOB_ID_RE["Accenture"].fullmatch(rid):
                jobs.setdefault(rid, j)
        start += ACN_PAGE
        if start >= total:
            break
    if len(unique) < total:
        return "partial pagination"
    return jobs, total


def refresh_accenture(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                      excluded: frozenset, config: Config) -> SourceResult:
    """Accenture classifies every posting into an experience bucket; the ledger takes its 0-2 years bucket,
    which is the page's own headline, rather than reading thousands of near-identical descriptions."""
    today = now.astimezone(IST).date()
    got = _acn_listing(cfg, fetcher, config)
    if isinstance(got, str):
        return held("Accenture", got)
    listing, total = got
    # The listing is complete, so a row it no longer shows counts toward removal on its own (two runs).
    res = SourceResult("Accenture", True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(listing))
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
    existing = {r.job_id for r in rows}
    added = invalid = 0
    for rid, j in sorted(listing.items(), key=lambda kv: (str(kv[1].get("updateDate") or ""), kv[0]), reverse=True):
        if added >= cfg["max_new_rows"]:
            break
        if rid in existing or rid in excluded:
            continue
        loc = j.get("location")
        places = [str(p) for p in (loc if isinstance(loc, list) else [loc]) if p]
        fp = _fingerprint(j.get("title"), j.get("yearsOfExperience"), *places)
        if not _unscreened(rid, fp, cs):
            continue
        mark = screened_entry(today, fp)
        title = clean_text(j.get("title"), 160)
        posted = _acn_posted(j.get("postedDateText"), today)
        ok, band, exp = qualifies(title, clean_text(j.get("yearsOfExperience"), 60), posted, places, today, config)
        if not ok:
            res.screened[rid] = mark
            continue
        row = make_row("Accenture", rid, title, exp, join_places(target_places(places, config)),
                       ACN_FRONT.format(id=rid), band, None, posted, today, config)
        if row:
            res.added.append(row)
            added += 1
        else:
            invalid += 1
    res.counts = {"listed": len(listing), "live": len(res.live), "added": added, "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- D. E. Shaw India: the catalogue embedded in the careers page

def _deshaw_catalog(fetcher: Fetcher) -> list | str:
    resp = fetcher.request(DESHAW_PAGE)
    if not html_ok(resp):
        return "careers page unavailable"
    m = DESHAW_NEXT.search(resp.text())
    if not m:
        return "careers page data not found"
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return "careers page data malformed"
    props = data.get("props") if isinstance(data, dict) else None
    page = props.get("pageProps") if isinstance(props, dict) else None
    jobs = page.get("regularJobs") if isinstance(page, dict) else None
    if not isinstance(jobs, list):
        return "careers page data malformed"
    return jobs


def refresh_deshaw(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                   excluded: frozenset, config: Config) -> SourceResult:
    today = now.astimezone(IST).date()
    jobs = _deshaw_catalog(fetcher)
    if isinstance(jobs, str):
        return held("D. E. Shaw India", jobs)
    if len(jobs) > cfg["max_total"]:
        return held("D. E. Shaw India", "catalogue too large")
    listing: dict[str, dict] = {}
    for j in jobs:
        d = j.get("data") if isinstance(j, dict) else None
        jid = str(d.get("id")) if isinstance(d, dict) and _count(d.get("id")) else ""
        if JOB_ID_RE["D. E. Shaw India"].fullmatch(jid):
            listing.setdefault(jid, j)
    res = SourceResult("D. E. Shaw India", True, f"catalogue {len(listing)}", listing_complete=True,
                       listing_total=len(listing), listed=set(listing))
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
    existing = {r.job_id for r in rows}
    invalid = 0
    for jid, j in sorted(listing.items(), key=lambda kv: int(kv[0]), reverse=True):
        d = j["data"]
        meta = d.get("jobMetadata") if isinstance(d.get("jobMetadata"), dict) else {}
        if jid in existing or jid in excluded or meta.get("isExploratory") or d.get("activeOnJobsListing") is False:
            continue                          # "All positions in ..." entries collect applications, not a role
        places = [str(o.get("name") or "") for o in (j.get("office") or []) if isinstance(o, dict)]
        fp = _fingerprint(d.get("displayName"), d.get("jobUrl"), *places)
        if not _unscreened(jid, fp, cs):
            continue
        mark = screened_entry(today, fp)
        desc = d.get("jobDescription") if isinstance(d.get("jobDescription"), dict) else {}
        text = strip_html(" ".join(str(desc.get(k) or "")
                                   for k in ("websiteDescription", "responsibilities", "peopleWeAreLookingForStr")))
        title = clean_text(d.get("displayName") or j.get("displayName"), 160)
        # No posting date is published; the role is dated from today, the day the ledger first saw it.
        ok, band, exp = qualifies(title, text, today, places, today, config)
        if not ok:
            res.screened[jid] = mark
            continue
        row = make_row("D. E. Shaw India", jid, title, exp, join_places(target_places(places, config)),
                       DESHAW_FRONT.format(slug=str(d.get("jobUrl") or "")), band, None, today, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1
    res.counts = {"listed": len(listing), "live": len(res.live), "added": len(res.added), "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- ZS: Jibe public listing API

@rewalk_once
def _zs_listing(cfg: dict, fetcher: Fetcher, company: str = "ZS") -> tuple[dict, int] | str:
    jobs: dict[str, dict] = {}
    unique: set[str] = set()
    received, total, page = 0, None, 1
    max_pages = cfg["max_total"] // ZS_PAGE + 1
    while page <= max_pages:
        data = fetcher.request(JIBE_SITES[company][0].format(page=page), accept="json").json_obj()
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return "listing unavailable or malformed"
        count = data.get("totalCount")
        if not _count(count) or count > cfg["max_total"]:
            return "listing total invalid"
        if total is None:
            total = count
        elif count != total:
            return DRIFT_DETAIL
        if not data["jobs"] and received < total:
            return "partial pagination"
        for j in data["jobs"]:
            d = j.get("data") if isinstance(j, dict) else None
            rid = d.get("req_id") if isinstance(d, dict) else None
            unique.add(str(rid))
            if isinstance(rid, str) and JOB_ID_RE[company].fullmatch(rid):
                jobs.setdefault(rid, d)
        received += len(data["jobs"])
        if page * ZS_PAGE >= total:
            break
        page += 1
    else:
        return "page cap reached"
    if len(unique) < (total or 0):
        return "partial pagination"
    return jobs, total or 0


def _zs_open(d: dict) -> bool:
    return d.get("searchable") is True and d.get("applyable") is True


def _title_shown(resp: Resp, title: str | None) -> bool:
    """The page's own <title> names the listing's title: the job page rendered for this posting. careers.amd.com
    shows no ID in its page text but answers 404 for a posting that is gone, so its title is the live evidence."""
    if not title:
        return False
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", resp.text()[:200000])   # Jibe heads carry ~60 KB of inline assets
    norm = lambda s: re.sub(r"[^a-z0-9]+", " ", html.unescape(s).lower()).strip()      # noqa: E731
    return bool(m) and bool(norm(title)) and norm(title) in norm(m.group(1))


def _zs_detail(fetcher: Fetcher, jid: str, company: str = "ZS", title: str | None = None) -> str:
    """'gone' (exact 404 or 410 job page), 'blocked' (outage, throttle, challenge), 'live' (a 200 page
    whose visible text names the ID or whose <title> is the listing's title, with no closed phrase), or
    'unknown'. A closed-looking 200 page is 'unknown': Jibe can serve one shell page for every path, so its
    text is not exact evidence. Only new candidates use 'live'; an existing row is live only while the
    listing shows it open."""
    resp = fetcher.request(JIBE_SITES[company][2].format(id=jid))
    if resp.status == 404 and not resp.error and "html" in resp.ctype.lower() and not is_challenge(resp) \
            and not is_maintenance(resp):
        return "gone"
    st = classify_page(resp, jid)
    if st == "closed":
        return "gone" if resp.status == 410 else "unknown"
    if st == "live":
        # The ID must be visible page text, not only a canonical link, script data or an echoed
        # '/jobs/<id>' path, which a generic shell page also contains; a page whose own <title> is the
        # listing's title rendered for this posting even when it prints no ID (careers.amd.com).
        visible = strip_html(resp.text())
        if not re.search(rf"(?<![\w/=]){re.escape(jid)}(?!\w)", visible) and not _title_shown(resp, title):
            return "unknown"
    elif st == "unknown" and resp.status == 200 and not resp.error and _title_shown(resp, title):
        return "live"
    return st


def _zs_places(d: dict) -> list[str]:
    def place(x: dict) -> str:
        return ", ".join(str(x.get(k)) for k in ("city", "country") if x.get(k))
    places = [place(d)] + [place(x) for x in d.get("additional_locations") or [] if isinstance(x, dict)]
    return [p for p in places if p]


def refresh_zs(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
               excluded: frozenset, config: Config) -> SourceResult:
    """Any Jibe career site in JIBE_SITES (ZS, AMD)."""
    company = cfg["company"]
    front, fields = JIBE_SITES[company][1], JIBE_SITES[company][3]
    today = now.astimezone(IST).date()
    got = _zs_listing(cfg, fetcher, company)
    if isinstance(got, str):
        return held(company, got)
    listing, total = got
    open_ids = {k for k, d in listing.items() if _zs_open(d)}
    # Removal needs an exact 404/410 job page AND two consecutive complete listings without the ID, so
    # one page never removes a row, and a closed-looking 200 page never counts at all.
    res = SourceResult(company, True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(listing), absence_scope=set())
    for r in rows:
        if r.job_id in open_ids:
            res.live.add(r.job_id)               # present, searchable and applyable: the only live evidence
            continue
        st = _zs_detail(fetcher, r.job_id, company, r.title)
        if st == "blocked":
            return held(company, "detail page blocked")   # 403/challenge/edge block: keep every row
        if st == "gone" and r.job_id not in listing:
            res.absence_scope.add(r.job_id)      # exact 404/410 and unlisted: counts toward removal
        # Any 200 page (live-looking, closed-looking, a generic shell or one that echoes the URL) is
        # ambiguous without the listing, so the row is kept as unconfirmed and its absence streak resets.
    existing = {r.job_id for r in rows}
    candidates: list[tuple[Row, str]] = []
    for rid, d in sorted(listing.items(), key=lambda kv: (str(kv[1].get("posted_date")), kv[0]), reverse=True):
        if rid in existing or rid in excluded or rid not in open_ids or d.get("slug") != rid:
            continue
        fp = _fingerprint(d.get("title"), d.get("posted_date"), d.get("update_date"))
        if not _unscreened(rid, fp, cs):
            continue
        meta = d.get("meta_data")
        canon = meta.get("canonical_url") if isinstance(meta, dict) else None
        if canon is not None and str(canon).split("?")[0] != front.format(id=rid):
            continue
        places = _zs_places(d)
        posted = parse_any_date(d.get("posted_date"))
        title = clean_text(d.get("title"), 160)
        text = next((t for t in (strip_html(str(d.get(k) or "")) for k in fields) if t), "")
        ok, band, exp = qualifies(title, text, posted, places, today, config)
        row = make_row(company, rid, title, exp, join_places(target_places(places, config)), front.format(id=rid),
                       band, None, posted, today, config) if ok else None
        if row:
            candidates.append((row, fp))
    for row, fp in candidates[:cfg["max_new_checks"]]:
        st = _zs_detail(fetcher, row.job_id, company, row.title)      # exact job page must confirm a new row
        if st == "blocked":
            break
        if st == "live":
            res.added.append(row)
        elif st == "gone":
            res.screened[row.job_id] = screened_entry(today, fp)
        # a closed-looking or unclear 200 page: neither added nor screened; retried on a later run
    res.counts = {"listed": len(listing), "open": len(open_ids), "live": len(res.live),
                  "candidates": len(candidates)}
    return res


# -- Qualcomm, HSBC: Eightfold career-site search and job record

def _ef_page(fetcher: Fetcher, company: str, location: str, start: int) -> dict | None:
    """The data object of one search page (count, positions), or None when unavailable or malformed."""
    base, domain = EIGHTFOLD_SITES[company]
    apply_list = company in EF_APPLY_LISTING
    url = (EF_APPLY_SEARCH if apply_list else EF_SEARCH).format(
        base=base, domain=domain, location=urllib.parse.quote(location), start=start)
    data = fetcher.request(url, accept="json").json_obj()
    page = (data if apply_list else data.get("data")) if isinstance(data, dict) else None
    if not isinstance(page, dict) or not _count(page.get("count")) or not isinstance(page.get("positions"), list):
        return None
    return page


@rewalk_once
def _ef_listing(cfg: dict, fetcher: Fetcher, company: str) -> tuple[dict, int] | str:
    first = _ef_page(fetcher, company, cfg["location"], 0)
    if first is None:
        return "search unavailable or malformed"
    total = first["count"]
    if total > cfg["max_total"]:
        return "listing total invalid"
    positions = list(first["positions"])
    start = EF_PAGE
    while start < total:
        page = _ef_page(fetcher, company, cfg["location"], start)
        if page is None or not page["positions"]:
            return "partial pagination"
        if page["count"] != total:
            return DRIFT_DETAIL
        positions += page["positions"]
        start += EF_PAGE
    found = {str(x["id"]): x for x in positions if isinstance(x, dict) and _count(x.get("id"))
             and JOB_ID_RE[company].fullmatch(str(x["id"]))}
    if len(found) < total:               # unique IDs: a shifted page cannot hide a skipped role; a role that
        return DRIFT_DETAIL              # left mid-walk (same count, one duplicate) is drift too: walk again
    return found, total


def _ef_detail(fetcher: Fetcher, company: str, jid: str) -> tuple[str, dict | None]:
    """'live' (the job record with this ID), 'closed' (the site's own 404 "not found" answer), 'blocked', or
    'unknown' (anything else, including a non-JSON 404)."""
    base, domain = EIGHTFOLD_SITES[company]
    resp = fetcher.request(EF_JOB.format(base=base, domain=domain, id=jid), accept="json")
    if _is_blocked(resp):
        return "blocked", None
    if resp.status == 404 and not resp.error and "json" in resp.ctype.lower():
        try:
            message = json.loads(resp.text()).get("message", "")
        except (ValueError, AttributeError):
            message = ""
        return ("closed", None) if "not found" in str(message).lower() else ("unknown", None)
    data = resp.json_obj()
    if not isinstance(data, dict) or str(data.get("id")) != jid:
        return "unknown", None
    return "live", data


def _ef_date(ts: object) -> dt.date | None:
    """The calendar day (UTC) of a Unix timestamp the search publishes (postedTs, creationTs)."""
    if not _count(ts) or ts <= 0:
        return None
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()


def _ef_posted_ts(rec: dict) -> object:
    """The posting's timestamp: postedTs (PCSX search), else creationTs (PCSX), else t_create (applicant list)."""
    for key in ("postedTs", "creationTs", "t_create"):
        if _ef_date(rec.get(key)):
            return rec.get(key)
    return None


def _ef_places(rec: dict) -> list[str]:
    locs = rec.get("locations")
    return [x.strip() for x in locs if isinstance(x, str) and x.strip()] if isinstance(locs, list) else []


def refresh_eightfold(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                      excluded: frozenset, config: Config) -> SourceResult:
    """Any Eightfold career site in EIGHTFOLD_SITES (Qualcomm, HSBC)."""
    company = cfg["company"]
    base, _domain = EIGHTFOLD_SITES[company]
    today = now.astimezone(IST).date()
    got = _ef_listing(cfg, fetcher, company)
    if isinstance(got, str):
        return held(company, got)
    listing, total = got
    # Rows leave only on the job record's exact "not found" answer for an unlisted job (or deadline/age-out).
    res = SourceResult(company, True, f"listing {total}", listing_complete=True, listing_total=total,
                       listed=set(listing), absence_scope=set())
    streak = 0
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)               # listed by the complete search
            continue
        if streak >= BLOCK_TRIP:
            continue                             # unlisted and unchecked: kept, looked at again next run
        st, _info = _ef_detail(fetcher, company, r.job_id)
        streak = streak + 1 if st == "blocked" else 0
        if st == "live":
            res.live.add(r.job_id)               # the search lags the record: still open
        elif st == "closed":
            res.closed.add(r.job_id)
    existing = {r.job_id for r in rows}
    fresh: list[tuple[dt.date, str, str]] = []
    for jid, rec in listing.items():
        ts = _ef_posted_ts(rec)
        posted = _ef_date(ts)
        if jid in existing or jid in excluded or not _recent(posted, today, config):
            continue
        fp = _fingerprint(rec.get("name"), ts, *_ef_places(rec))
        if _unscreened(jid, fp, cs):
            fresh.append((posted, jid, fp))
    fresh.sort(reverse=True)                     # newest posting first
    checked = invalid = 0
    for posted, jid, fp in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, fp)
        st, info = _ef_detail(fetcher, company, jid)
        if st == "blocked":
            break
        if st == "closed":
            res.screened[jid] = mark
            continue
        if st != "live" or info is None:
            continue                             # malformed: retried on a later run
        places = _ef_places(info) or _ef_places(listing[jid])
        title = clean_text(info.get("name") or listing[jid].get("name"), 160)
        text = strip_html(str(info.get("job_description") or ""))
        ok, band, exp = qualifies(title, text, posted, places, today, config)
        if not ok:
            res.screened[jid] = mark             # definitive: does not qualify
            continue
        row = make_row(company, jid, title, exp, join_places(target_places(places, config)),
                       EF_FRONT.format(base=base, id=jid), band, None, posted, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1                         # qualifies but fails row validation: retried, not screened
    res.counts = {"listed": len(listing), "live": len(res.live), "closed": len(res.closed),
                  "new_checked": checked, "unscreened": len(fresh), "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- Deloitte: SAP SuccessFactors Career Site Builder search pages plus itemprops on each job page

def _sf_date(value: object) -> dt.date | None:
    """'Wed Nov 04 02:00:00 UTC 2026' (SuccessFactors' itemprop content) or any parse_any_date form."""
    m = SF_DATE.fullmatch(str(value or "").strip())
    if m and m.group(1).lower() in _MONTHS:
        try:
            return dt.date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
        except ValueError:
            return None
    return parse_any_date(value)


def _sf_urls(company: str) -> tuple[str, str, str]:
    """(site base, search URL with {place}/{start}, public job URL with {id}) of a SuccessFactors tenant."""
    base, prefix, slug = SF_SITES[company]
    return base, SF_SEARCH.replace(SF_BASE, base + prefix), SF_FRONT.replace(SF_BASE, base + prefix).replace("Bengaluru", slug)


@rewalk_once
def _sf_listing(cfg: dict, fetcher: Fetcher) -> tuple[dict, int] | str:
    """{job id: (path, title)} across every configured place search, or why the listing cannot be trusted."""
    links: dict[str, tuple[str, str]] = {}
    grand = 0
    search = _sf_urls(cfg["company"])[1]
    for place in cfg["search_terms"]:
        total: int | None = None
        start = 0
        while True:
            resp = fetcher.request(search.format(place=urllib.parse.quote(place), start=start))
            if not html_ok(resp):
                return "search page unavailable"
            text = resp.text()
            m = SF_TOTAL.search(text)
            if not m:
                if start == 0 and SF_EMPTY.search(text) and not SF_ROW.search(text):
                    break                                           # nothing in this place; the others still count
                return "search total not found"
            n = int(m.group(1))
            if grand + n > cfg["max_total"]:                           # max_total caps the sum over all places
                return "listing total invalid"
            if total is None:
                total = n
            elif abs(n - total) > SF_COUNT_SLACK:
                return DRIFT_DETAIL
            else:
                total = min(total, n)       # EY's first page counts a few more than its later pages (976 vs 974,
                                            # every walk); the smaller figure is the one the pages actually hold
            found = 0
            for row in SF_ROW.findall(text):
                lm = SF_LINK.search(row)
                if not lm:
                    continue
                found += 1
                links.setdefault(lm.group(2), (html.unescape(lm.group(1)), clean_text(lm.group(3), 160)))
            if found == 0 and start < total:
                return "partial pagination"
            start += SF_PAGE
            if start >= total:
                break
        grand += total or 0
    return links, grand


def _sf_detail(fetcher: Fetcher, base: str, path: str, jid: str) -> tuple[str, dict | None]:
    """'live' with {meta itemprops, description, places} of a page that names the ID; 'gone' on an exact 404/410
    or on the job's own page saying it is closed; 'blocked' for throttling, outages and challenges; otherwise
    'unknown'."""
    resp = fetcher.request(base + path)
    if _is_blocked(resp) or is_challenge(resp) or is_maintenance(resp):
        return "blocked", None
    if resp.status in (404, 410) and not resp.error:
        return "gone", None
    if not html_ok(resp) or jid not in resp.text():
        return "unknown", None
    text = resp.text()
    # A filled or withdrawn posting keeps its own URL and answers 200 with the job's ID and a closed notice
    # (EY "The job is no longer available.", Deloitte "Sorry, this position has been filled."); an unknown ID
    # redirects away instead, so the notice on a page that names this ID is exact evidence.
    if "datePosted" not in text and any(p in re.sub(r"\s+", " ", strip_html(text)).lower() for p in CLOSED_PHRASES):
        return "gone", None
    pairs = SF_META.findall(text)
    meta = dict(pairs)
    if "datePosted" not in meta:
        return "unknown", None
    dm = SF_DESC.search(text)
    meta["description"] = dm.group(1) if dm else ""
    # Every place the page names, in order: Deloitte writes "Bengaluru, IN; Kochi, IN" into one streetAddress, EY
    # one addressLocality meta per city.
    meta["places"] = [p.strip() for k, v in pairs if k in SF_PLACE_META for p in v.split(";") if p.strip()]
    return "live", meta


def refresh_successfactors(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                           excluded: frozenset, config: Config) -> SourceResult:
    """Any SuccessFactors Career Site Builder tenant in SF_SITES (Deloitte, EY)."""
    company = cfg["company"]
    base, _search, front = _sf_urls(company)
    today = now.astimezone(IST).date()
    got = _sf_listing(cfg, fetcher)
    if isinstance(got, str):
        return held(company, got)
    listing, total = got
    res = SourceResult(company, True, f"listing {total} across {len(cfg['search_terms'])} searches",
                       listing_complete=True, listing_total=total, listed=set(listing), absence_scope=set())
    streak = 0
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
            continue
        if streak >= BLOCK_TRIP:
            continue
        st, _data = _sf_detail(fetcher, base, urllib.parse.urlsplit(r.canonical_url).path, r.job_id)
        streak = streak + 1 if st == "blocked" else 0
        if st == "gone":
            res.absence_scope.add(r.job_id)   # exact 404 and unlisted: counts toward removal
    existing = {r.job_id for r in rows}
    fresh = [(jid, path, title) for jid, (path, title) in sorted(listing.items(), reverse=True)
             if jid not in existing and jid not in excluded and _unscreened(jid, _fingerprint(path, title), cs)]
    checked = invalid = 0
    for jid, path, title in fresh[:cfg["max_new_details"]]:
        checked += 1
        mark = screened_entry(today, _fingerprint(path, title))
        st, data = _sf_detail(fetcher, base, path, jid)
        if st == "blocked":
            break
        if st == "gone":
            res.screened[jid] = mark
            continue
        if st != "live" or data is None:
            continue
        posted = _sf_date(data.get("datePosted"))
        places = list(data.get("places") or [])
        ok, band, exp = qualifies(title, strip_html(data.get("description") or ""), posted, places, today, config)
        if not ok:
            res.screened[jid] = mark
            continue
        closing = _sf_date(data.get("validThrough"))
        row = make_row(company, jid, title, exp, join_places(target_places(places, config)), front.format(id=jid),
                       band, closing.isoformat() if closing else None, posted, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1
    res.counts = {"listed": len(listing), "live": len(res.live), "new_checked": checked, "unscreened": len(fresh),
                  "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


# -- Amazon: the public amazon.jobs search service

def _amz_page(fetcher: Fetcher, place: str, offset: int) -> dict | None:
    """One search page ({hits, jobs}), or None when unavailable or malformed."""
    data = fetcher.request(AMZ_SEARCH.format(place=place, offset=offset), accept="json").json_obj()
    if not isinstance(data, dict) or data.get("error") or not _count(data.get("hits")) \
            or not isinstance(data.get("jobs"), list) or len(data["jobs"]) > AMZ_PAGE:
        return None
    return data


def _amz_ident(job: object) -> tuple[str, str] | None:
    """(id_icims, job_path) of a well-formed record whose path carries its own ID, else None."""
    if not isinstance(job, dict):
        return None
    jid = job.get("id_icims")
    jid = str(jid) if isinstance(jid, int) and not isinstance(jid, bool) else jid
    path = job.get("job_path")
    if not isinstance(jid, str) or not JOB_ID_RE["Amazon"].fullmatch(jid) or not isinstance(path, str):
        return None
    m = AMZ_PATH.fullmatch(path)
    if not m or m.group(1) != jid or len(m.group(2)) > AMZ_MAX_SLUG:
        return None
    if not isinstance(job.get("title"), str) or not job["title"].strip():
        return None
    return jid, path


def _amz_posted(job: dict) -> dt.date | None:
    """posted_date such as 'November 11, 2026'; the service sometimes doubles the inner spaces."""
    value = job.get("posted_date")
    return parse_any_date(re.sub(r"\s+", " ", value).strip()) if isinstance(value, str) else None


def _amz_places(job: dict) -> list[str]:
    """Every place a record names. `locations` holds JSON-encoded objects, one per site (the target city can be a
    secondary one); normalized_location and location repeat the primary site in other spellings ('IN, KA,
    Bangalore'), so they are used only when no object decodes."""
    places: list[str] = []
    for raw in job.get("locations") if isinstance(job.get("locations"), list) else []:
        try:
            obj = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            obj = None
        if not isinstance(obj, dict):
            continue
        parts = [str(obj.get(k) or "").strip() for k in ("normalizedCityName", "normalizedStateName", "normalizedCountryName")]
        place = ", ".join(p for p in parts if p) or str(obj.get("normalizedLocation") or obj.get("location") or "").strip()
        if place:
            places.append(place)
    if not places:
        for key in ("normalized_location", "location"):
            if isinstance(job.get(key), str) and job[key].strip():
                places.append(job[key].strip())
    return list(dict.fromkeys(places))


def _amz_requirements(job: dict) -> str:
    """The basic qualifications, one '• ' clause per line ('- item<br/>- item' in the record), so a year count's
    summary ends at its own item instead of running into the next one."""
    lines = strip_html(str(job.get("basic_qualifications") or "")).splitlines()
    return "\n".join("• " + s for s in (ln.strip().lstrip("-•·* ").strip() for ln in lines) if s)


@rewalk_once
def _amz_listing(cfg: dict, fetcher: Fetcher, config: Config) -> tuple[dict, int] | str:
    """{id_icims: record} across every configured region search, or why the listing cannot be trusted. A role listed
    by two searches (a Bengaluru posting with a Kochi secondary site) counts once."""
    listing: dict[str, dict] = {}
    grand = 0
    for region in config.regions:
        place = AMZ_PLACES[region]
        ids: set[str] = set()
        total: int | None = None
        offset = 0
        while True:
            page = _amz_page(fetcher, place, offset)
            if page is None:
                return "search unavailable or malformed"
            n = page["hits"]
            if grand + n > cfg["max_total"]:                # max_total caps the sum over all regions
                return "listing total invalid"
            if total is None:
                total = n
            elif n != total:
                return DRIFT_DETAIL
            if not page["jobs"] and offset < total:
                return "partial pagination"
            for job in page["jobs"]:
                ident = _amz_ident(job)
                if ident is None:
                    return "malformed job record"
                ids.add(ident[0])
                listing.setdefault(ident[0], job)
            offset += AMZ_PAGE
            if offset >= total:
                break
        if len(ids) != total:                               # a shifted page duplicated one role and skipped another
            return DRIFT_DETAIL
        grand += total
    return listing, len(listing)


def refresh_amazon(cfg: dict, rows: list[Row], fetcher: Fetcher, now: dt.datetime, cs: CompanyState,
                   excluded: frozenset, config: Config) -> SourceResult:
    """Only the basic (required) qualifications are assessed; preferred qualifications never reject a posting."""
    today = now.astimezone(IST).date()
    got = _amz_listing(cfg, fetcher, config)
    if isinstance(got, str):
        return held("Amazon", got)
    listing, total = got
    # The listing is complete across every configured region, so a row it no longer shows counts toward removal.
    res = SourceResult("Amazon", True, f"listing {total} across {len(config.regions)} searches", listing_complete=True,
                       listing_total=total, listed=set(listing))
    for r in rows:
        if r.job_id in listing:
            res.live.add(r.job_id)
    existing = {r.job_id for r in rows}
    fresh: list[tuple[dt.date, str, str]] = []
    for jid, job in listing.items():
        posted = _amz_posted(job)
        if jid in existing or jid in excluded or not _recent(posted, today, config):
            continue
        fp = _fingerprint(job.get("title"), job.get("posted_date"), job.get("job_path"), job.get("basic_qualifications"),
                          *_amz_places(job))
        if _unscreened(jid, fp, cs):
            fresh.append((posted, jid, fp))
    fresh.sort(reverse=True)                                 # newest posting first
    invalid = 0
    for posted, jid, fp in fresh:
        job = listing[jid]
        mark = screened_entry(today, fp)
        title = clean_text(job.get("title"), 160)
        places = _amz_places(job)
        ok, band, exp = qualifies(title, _amz_requirements(job), posted, places, today, config, require_cue=False)
        if not ok:
            res.screened[jid] = mark                         # definitive: does not qualify
            continue
        row = make_row("Amazon", jid, title, exp, join_places(target_places(places, config)), AMZ_BASE + job["job_path"],
                       band, None, posted, today, config)
        if row:
            res.added.append(row)
        else:
            invalid += 1                                     # qualifies but fails row validation: retried, not screened
    res.counts = {"listed": len(listing), "live": len(res.live), "new_checked": len(fresh), "added": len(res.added),
                  "invalid_rows": invalid}
    res.detail = _with_invalid(res.detail, invalid)
    return res


RUNNERS = {
    "siemens_avature_html": refresh_siemens,
    "iqvia_workday_cxs": refresh_iqvia,
    "gevernova_paradox_api": refresh_ge,
    "jpm_oracle_ce": refresh_jpm,
    "gehc_workday_cxs": refresh_gehc,
    "zs_jibe_api": refresh_zs,
    "workday_cxs": refresh_workday,
    "astrazeneca_talentbrew_html": refresh_astrazeneca,
    "tesco_avature_html": refresh_tesco,
    "accenture_findjobs_api": refresh_accenture,
    "deshaw_nextdata_html": refresh_deshaw,
    "oracle_ce": refresh_jpm,
    "jibe_api": refresh_zs,
    "eightfold_pcsx_api": refresh_eightfold,
    "sf_csb_html": refresh_successfactors,
    "amazon_jobs_api": refresh_amazon,
}


# --------------------------------------------------------------------------- merge

@dataclasses.dataclass
class Outcome:
    company: str
    result: str          # ok | held | static | offline
    detail: str
    before: int
    after: int
    added: list
    removed: list
    took_s: float | None = None   # wall time of the source run; None when it never started


def removal_verdict(hold: dict | None, removed: list[str], rows: list[Row], res: SourceResult,
                    now: dt.datetime) -> str:
    """Decide a large removal: 'confirmed', 'new' (start a hold), or 'wait' (keep any existing hold).

    A hold starts only from a complete healthy observation (an authoritative listing, or a definitive
    live/closed answer for every row). It is confirmed only by another complete healthy observation at
    least one cadence later that removes nothing outside the held set. Failed runs never reach here,
    and partial ones neither start nor advance a hold.
    """
    complete = res.listing_complete or {r.job_id for r in rows} <= (res.live | res.closed | res.gone)
    if not complete:
        return "wait"
    held_at = iso_time(hold["at"]) if hold else None
    if held_at is None or not set(removed) <= set(hold["ids"]):
        return "new"
    return "confirmed" if now - held_at >= REFRESH_CADENCE else "wait"


def apply_result(rows: list[Row], cs: CompanyState, res: SourceResult, now: dt.datetime,
                 ) -> tuple[list[Row], CompanyState, list[str]]:
    """Merge one source result into a company's rows. Returns (rows, state, removed IDs)."""
    today = now.astimezone(IST).date().isoformat()
    when = stamp(now)
    new_cs = dataclasses.replace(cs, last_attempt=when, screened=dict(cs.screened))
    if res.discovery_attempted:
        new_cs.last_discovery_attempt = when
    if res.ok and res.listing_complete:
        # A removal-guard hold is only ever set after this run's shrink check already passed, so it
        # must not re-arm the shrink guard and bounce between the two holds.
        repeat_shrink = cs.status == "stale" and cs.detail in (SHRINK_DETAIL, REMOVAL_DETAIL)
        if res.listing_total == 0 and rows:
            res = dataclasses.replace(res, ok=False, detail="empty listing")
        elif (cs.listing_total or 0) >= SHRINK_MIN_PRIOR and res.listing_total is not None \
                and res.listing_total * 2 < cs.listing_total and not repeat_shrink:
            # Held once; a second consecutive shrink is accepted as real. Rows still need two
            # authoritative absences (and pass the removal guard) before anything is removed.
            res = dataclasses.replace(res, ok=False, detail=SHRINK_DETAIL)
    out: list[Row] = []
    removed: list[str] = []
    if res.ok:
        scope = res.absence_scope if res.absence_scope is not None else {r.job_id for r in rows}
        for r in rows:
            if r.job_id in res.closed and r.job_id not in res.live:
                removed.append(r.job_id)
                continue
            if r.job_id in res.live:
                r = dataclasses.replace(r, liveness="live", absent_runs=0, last_seen=today,
                                        closing_date=res.closing.get(r.job_id, r.closing_date))
            elif r.job_id in res.gone or (res.listing_complete and r.job_id in scope and r.job_id not in res.listed):
                if r.absent_runs + 1 >= ABSENCES_TO_REMOVE:
                    removed.append(r.job_id)
                    continue
                r = dataclasses.replace(r, liveness="absent", absent_runs=r.absent_runs + 1)
            elif not res.listing_observed:
                pass                     # no listing this run and no row evidence: streak unchanged
            else:
                # Ambiguous, blocked, out of scope or a partial listing: no evidence either way, so
                # the row stays and any earlier absence no longer counts toward removal.
                r = dataclasses.replace(r, liveness="unconfirmed", absent_runs=0)
            out.append(r)
        if len(removed) >= REMOVAL_GUARD_MIN and len(removed) * 2 > len(rows):
            verdict = removal_verdict(cs.removal_hold, removed, rows, res, now)
            if verdict == "confirmed":
                res = dataclasses.replace(res, detail="removal confirmed; " + res.detail)
            else:
                if verdict == "new":
                    new_cs.removal_hold = {"at": when, "ids": sorted(removed)}
                res = dataclasses.replace(res, ok=False, detail=REMOVAL_DETAIL)
    if not res.ok:
        new_cs.status, new_cs.detail = "stale", clean_text(res.detail, 120)
        new_cs.stale_since = cs.stale_since if cs.status == "stale" and cs.stale_since else when
        if res.detail == REMOVAL_DETAIL:
            return list(rows), new_cs, []      # the guard re-checks these exact rows one cadence later
        # A failed run keeps every row (last known good) but breaks any absence streak: the two
        # absences that remove a row must come from consecutive healthy complete runs.
        return [dataclasses.replace(r, absent_runs=0, liveness="unconfirmed") if r.absent_runs else r
                for r in rows], new_cs, []
    seen = {r.job_id for r in out}
    for r in sorted(res.added, key=lambda r: r.job_id, reverse=True):
        if r.job_id not in seen:
            out.append(r)
            seen.add(r.job_id)
    new_cs.status, new_cs.detail = "ok", clean_text(res.detail, 120) or "ok"
    new_cs.last_success, new_cs.stale_since = when, None
    new_cs.removal_hold = None
    if res.listing_complete and res.listing_total is not None:
        new_cs.listing_total = res.listing_total
    new_cs.screened.update(res.screened)
    return out, new_cs, removed


def finalize(rows: list[Row], today: dt.date, config: Config, excluded: dict) -> tuple[list[Row], list[tuple]]:
    """Deterministic, source-independent pruning: exclusions, passed deadlines, 30-day age-out."""
    keep, dropped = [], []
    for r in rows:
        posted = dt.date.fromisoformat(r.posted_date)
        if r.job_id in excluded.get(r.company, ()):
            dropped.append((r.company, r.job_id, "excluded"))
        elif r.closing_date and dt.date.fromisoformat(r.closing_date) < today:
            dropped.append((r.company, r.job_id, "deadline passed"))
        elif (today - posted).days > config.max_age_days and config.sources[r.company]["mode"] not in SEEN_BASIS_MODES:
            dropped.append((r.company, r.job_id, "older than window"))
        # A seen-basis row (dated from first sight) stays while the source lists it; the page already hides
        # rows past the window, and re-adding it later would wrongly make it "new" again.
        else:
            keep.append(r)
    return sort_rows(keep, config), dropped


FetcherFactory = Callable[[str, dict], Fetcher]


def source_floor(cfg: dict) -> float:
    """The smallest budget_s the config schema allows for this source's mode."""
    return float(_TUNABLES[cfg["mode"]].get("budget_s", (MIN_SOURCE_BUDGET_S,))[0])


def source_budget(cfg: dict, run_left: float, reserve_s: float) -> float:
    """A source's own budget, capped so later sources keep reserve_s (the sum of their floors)."""
    return max(0.0, min(float(cfg["budget_s"]), run_left - reserve_s))


def run_refresh(state: State, config: Config, excluded: dict, now: dt.datetime,
                factory: FetcherFactory | None, clock: Callable[[], float] = time.monotonic,
                ) -> tuple[State, list[Outcome]]:
    """factory=None: offline (no network); only dates, ages and deterministic pruning change."""
    today = now.astimezone(IST).date()
    run_deadline = clock() + RUN_BUDGET_S
    live_sources = [c for c in config.companies if config.sources[c]["mode"] != "static"]
    companies = {c: dataclasses.replace(s, screened=dict(s.screened)) for c, s in state.companies.items()}
    all_rows: list[Row] = []
    outcomes: list[Outcome] = []
    for company in config.companies:
        rows = [r for r in state.jobs if r.company == company]
        cfg = config.sources[company]
        cs = companies[company]
        cutoff = (today - dt.timedelta(days=SCREENED_TTL_DAYS)).isoformat()
        cs.screened = {k: v for k, v in cs.screened.items() if screened_parts(v)[0] >= cutoff}
        if cfg["mode"] == "static" or factory is None:
            kind = "static" if cfg["mode"] == "static" else "offline"
            outcomes.append(Outcome(company, kind, cs.detail, len(rows), len(rows), [], []))
            all_rows += rows
            continue
        later = live_sources[live_sources.index(company) + 1:]
        budget = source_budget(cfg, run_deadline - clock(), sum(source_floor(config.sources[c]) for c in later))
        started = clock()
        took = None
        try:
            if budget < source_floor(cfg):     # e.g. ZS cannot finish its listing at the crawl delay
                res = held(company, "run time budget exhausted")
            else:
                try:
                    res = RUNNERS[cfg["mode"]](cfg, rows, factory(company, {**cfg, "budget_s": budget}), now, cs,
                                               excluded.get(company, frozenset()), config)
                finally:
                    took = max(0.0, clock() - started)
        except Exception as exc:  # noqa: BLE001 - one source must never break the others
            res = held(company, f"source error ({type(exc).__name__})")
        new_rows, companies[company], removed = apply_result(rows, cs, res, now)
        added = [r.job_id for r in new_rows if r.job_id not in {x.job_id for x in rows}]
        outcomes.append(Outcome(company, "ok" if companies[company].status == "ok" else "held",
                                companies[company].detail, len(rows), len(new_rows), added, removed, took))
        all_rows += new_rows
    final, dropped = finalize(all_rows, today, config, excluded)
    for company, jid, why in dropped:
        for o in outcomes:
            if o.company == company:
                o.after -= 1
                if jid in o.added:         # found and pruned in the same run: never published
                    o.added.remove(jid)
                elif why != "excluded":    # private exclusions are never named in reports
                    o.removed.append(f"{jid} ({why})")
    checked = state.checked_at if factory is None else stamp(now)
    after = State(today, checked, companies, list(state.empty_companies), final)
    record_pulls(after, config, outcomes)
    return after, outcomes


def record_pulls(state: State, config: Config, outcomes: list[Outcome]) -> None:
    """Append one pull per attempted source from the finalised rows; keep the newest MAX_PULLS.

    Only ok/held outcomes are attempts (each set last_attempt this run); static and offline record nothing.
    """
    counts = published_counts(state, config)
    for o in outcomes:
        if o.result not in ("ok", "held"):
            continue
        cs = state.companies[o.company]
        result = attempt_outcome(cs.status, cs.last_success, cs.last_attempt, counts[o.company])
        if result not in PULL_RESULTS:
            raise AssertionError("unreachable: an attempted source has a recorded outcome")
        entry = pull_entry(cs.last_attempt, result, counts[o.company], len(o.added), len(o.removed),
                           None if o.took_s is None else int(o.took_s + 0.5))
        cs.pulls = (list(cs.pulls) + [entry])[-MAX_PULLS:]


def meaningful(before: State, after: State) -> bool:
    """True when anything persisted changed, including checked_at and per-source attempt/success times.

    The health panel classifies from the committed last_success, so every real refresh attempt must be
    committed: dropping a same-day success would let a later held run load an older success and show
    STALE where the cached data is still fresh. An offline run changes no timestamps and stays False.
    """
    return before.to_json() != after.to_json()


def summary_markdown(outcomes: list[Outcome], after: State, changed: bool) -> str:
    def cell(s: str) -> str:
        return clean_text(s, 160).replace("|", "/")
    lines = [f"### Job ledger refresh: {checked_text(after)}", "",
             "| Company | Result | Detail | Rows | Added | Removed |", "|---|---|---|---|---|---|"]
    for o in outcomes:
        lines.append(f"| {cell(o.company)} | {o.result} | {cell(o.detail)} | {o.before} → {o.after} | "
                     f"{cell(', '.join(o.added)) or '-'} | {cell(', '.join(o.removed)) or '-'} |")
    lines += ["", f"Rows: {len(after.jobs)} · as of {after.as_of.isoformat()} · "
              f"meaningful change: {'yes' if changed else 'no'}", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- phone alerts
# dist/alerts.json is a small public payload that the iPhone Shortcuts app polls after each refresh.
# `refresh --outcome FILE` persists this run's additions and removal count outside the repository
# (the workflow uses $RUNNER_TEMP), bound by SHA-256 to the state the run wrote; `alert` turns that
# outcome plus the state into the payload. A failed run writes no outcome, and a stale or mismatched
# outcome is rejected, so the deploy can never carry a payload for a run that did not complete.

OUTCOME_FIELDS = ("schema", "run_at", "mode", "state_sha256", "added", "removed_count")
OUTCOME_MODES = ("live", "fixtures", "offline")
MAX_OUTCOME_BYTES = 262_144
MAX_OUTCOME_ADDED = 5000
ALERT_MAX_NEW = 8
ALERT_MAX_CLOSING = 5
ALERT_CLOSING_DAYS = 7          # same window as the page's "closing within 7 days" filter
ALERT_BODY_MAX = 240
ALERT_TITLE_MAX = 60
ALERT_FIELDS = ("schema", "refresh_id", "checked_at", "as_of", "total_jobs", "company_count", "new_count",
                "new_jobs", "remaining_new_count", "removed_count", "closing_soon_count", "closing_soon",
                "notification_title", "notification_body", "ledger_url", "source_status")
ALERT_SOURCE_STATUSES = ("ok", "stale", "static")
# This repository's GitHub Pages URL. The workflow derives the owner from GITHUB_REPOSITORY, so the
# owner name is never written to a tracked file; the strict shape keeps the value from carrying anything else.
LEDGER_URL_RE = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.github\.io/job-openings-ledger/")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_outcome(after: State, outcomes: list[Outcome], now: dt.datetime, mode: str, excluded: dict) -> dict:
    """Public outcome of one completed run: added job keys and a removal count, never private IDs."""
    added = [[o.company, jid] for o in outcomes for jid in o.added]
    if any(jid in excluded.get(c, ()) for c, jid in added):
        raise ValueError("outcome: an excluded job was recorded as added")
    return {"schema": 1, "run_at": stamp(now), "mode": mode, "state_sha256": sha256_text(after.to_json()),
            "added": added, "removed_count": sum(len(o.removed) for o in outcomes)}


def outcome_json(outcome: dict) -> str:
    return json.dumps(outcome, ensure_ascii=True, indent=2) + "\n"


def load_outcome(data: object, config: Config) -> dict:
    """Validate a persisted run outcome. Errors name the field only, never its content."""
    if not isinstance(data, dict) or set(data) != set(OUTCOME_FIELDS) or type(data["schema"]) is not int \
            or data["schema"] != 1:
        raise ValueError("outcome: schema")
    if iso_time(data["run_at"]) is None:
        raise ValueError("outcome: run_at")
    if data["mode"] not in OUTCOME_MODES:
        raise ValueError("outcome: mode")
    if not isinstance(data["state_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["state_sha256"]):
        raise ValueError("outcome: state_sha256")
    added = data["added"]
    if not isinstance(added, list) or len(added) > MAX_OUTCOME_ADDED or not all(
            isinstance(k, list) and len(k) == 2 and k[0] in config.companies and isinstance(k[1], str)
            and JOB_ID_RE[k[0]].fullmatch(k[1]) for k in added):
        raise ValueError("outcome: added")
    if len({tuple(k) for k in added}) != len(added):
        raise ValueError("outcome: duplicate added jobs")
    if data["mode"] == "offline" and added:
        raise ValueError("outcome: an offline run cannot add jobs")
    n = data["removed_count"]
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError("outcome: removed_count")
    return {k: data[k] for k in OUTCOME_FIELDS}


NOTIFICATION_TITLE = "New openings listed"      # the phone notification's title whenever a refresh found news


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def notification_text(new_by_company: list[tuple[str, int]], closing_count: int, total: int,
                      companies: int) -> tuple[str, str]:
    """Plain-text popup title and body (at most ALERT_BODY_MAX characters, no markup).

    The title is fixed wording (iOS appends the web app's own name to it); the counts live in the body."""
    new_count = sum(n for _c, n in new_by_company)
    title = NOTIFICATION_TITLE if new_count else "No new job openings"
    tail = (f"{closing_count} closing within {ALERT_CLOSING_DAYS} days. {_plural(total, 'job')} across "
            f"{companies} {'company' if companies == 1 else 'companies'}.")
    if new_count:
        # The popup text may carry no '<', '>' or '&' (check_alert); a company name such as "S&P Global" keeps its
        # look with the full-width ampersand U+FF06, which no renderer reads as markup.
        detail = "New: " + ", ".join(f"{c.replace('&', '＆')} {n}" for c, n in new_by_company) + ". "
        body = detail + tail
        if len(body) > ALERT_BODY_MAX:
            body = f"New: {new_count}. " + tail
    else:
        body = "No new openings. " + tail
    return title, clean_text(body, ALERT_BODY_MAX)


def _alert_strings(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _alert_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _alert_strings(v)


def alert_json(payload: dict) -> str:
    """ASCII JSON with '<', '>' and '&' escaped, so no reader can see markup or a script terminator."""
    out = json.dumps(payload, ensure_ascii=True, indent=2)
    return out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") + "\n"


# --------------------------------------------------------------------------- widget feed (dist/widget.json)
# A small public feed for a Home Screen widget on the reader's phone: iOS gives web apps no widgets, so a
# Scriptable script (widget/k9-widget.js, served next to this) fetches it every quarter hour or so and draws
# the newest openings in the page's own order with the page's three counts. Built from the committed state
# alone (deterministic, so both producers rebuild it), compact, ASCII, and holding nothing the page does not
# already show.
WIDGET_JOBS_MAX = 40
WIDGET_FIELDS = ("schema", "checked_at", "as_of", "total_jobs", "company_count", "new_today", "closing_soon_count",
                 "new_by_day", "companies", "jobs")
WIDGET_DAYS = 14                 # the widget's chart: openings first listed on each of the last 14 days
WIDGET_COMPANY_FIELDS = ("name", "open", "new_today", "icon")
# The widget's company row shows each company's icon: its site's favicon, fetched once by the phone through a
# public favicon service and cached there. The careers hosts the ledger reads are mostly vendor-hosted
# (Workday, Oracle, SuccessFactors), whose favicons are the vendor's, so the company's own domain is named here;
# an unlisted company falls back to the registrable domain of its careers host.
WIDGET_ICON_URL = "https://www.google.com/s2/favicons?domain={domain}&sz=64"
WIDGET_COMPANY_DOMAINS = {
    "AMD": "amd.com", "Accenture": "accenture.com", "Amazon": "amazon.com", "AstraZeneca": "astrazeneca.com",
    "D. E. Shaw India": "deshawindia.com", "Deloitte": "deloitte.com", "EY": "ey.com", "Fractal": "fractal.ai",
    "GE HealthCare": "gehealthcare.com", "GE Vernova": "gevernova.com", "Honeywell": "honeywell.com",
    "IQVIA": "iqvia.com", "JPMorganChase": "jpmorganchase.com", "Lilly": "lilly.com", "Oracle": "oracle.com",
    "Qualcomm": "qualcomm.com", "Shell": "shell.com", "Siemens": "siemens.com", "ZS": "zs.com",
    "Tesco": "tesco.com", "Novotech": "novotech-cro.com", "S&P Global": "spglobal.com", "Emerson": "emerson.com",
    "HSBC": "hsbc.com",
}


def company_domain(company: str, url: str) -> str:
    """The domain whose favicon stands for the company: the listed one, else the registrable part of its careers
    host (the last two labels, three under a two-letter country code such as .co.in)."""
    if company in WIDGET_COMPANY_DOMAINS:
        return WIDGET_COMPANY_DOMAINS[company]
    labels = (urllib.parse.urlparse(url).netloc.split(":")[0].lower().split("."))
    keep = 3 if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in ("co", "com", "org", "net", "ac", "gov") else 2
    return ".".join(labels[-keep:])
WIDGET_JOB_FIELDS = ("company", "job_id", "title", "location", "url", "apply_url", "posted", "first_seen", "closing",
                     "band", "seen_basis")
MAX_WIDGET_BYTES = 32_768


def build_widget(state: State, config: Config) -> dict:
    """The widget payload for the committed state: counts and the WIDGET_JOBS_MAX newest openings, newly listed
    first, then by posting date, then company order — the feed's own "newest" sort."""
    for r in state.jobs:
        validate_row(r, config)
    as_of = state.as_of
    visible = [r for r in state.jobs if days_since(r.posted_date, as_of) <= config.max_age_days]
    order = {c: i for i, c in enumerate(config.companies)}
    newest = sorted(visible, key=lambda r: (days_since(r.first_seen, as_of), days_since(r.posted_date, as_of),
                                            order[r.company]))
    closing = sum(1 for r in visible if r.closing_date
                  and 0 <= (dt.date.fromisoformat(r.closing_date) - as_of).days <= ALERT_CLOSING_DAYS)
    checked = iso_time(state.checked_at)
    by_day = [0] * WIDGET_DAYS                      # oldest first; the last entry is today
    for r in visible:
        age = days_since(r.first_seen, as_of)
        if age < WIDGET_DAYS:
            by_day[WIDGET_DAYS - 1 - age] += 1
    # One entry per company with openings: its open count, today's new listings, and its icon; the ones with news
    # first (most first), then the biggest, then the page's company order.
    per: dict[str, dict] = {}
    for r in newest:                                                            # newest first: the first row's host
        c = per.setdefault(r.company, {"name": r.company, "open": 0, "new_today": 0,
                                       "icon": WIDGET_ICON_URL.format(domain=company_domain(r.company, r.canonical_url))})
        c["open"] += 1
        c["new_today"] += days_since(r.first_seen, as_of) == 0
    companies = sorted(per.values(), key=lambda c: (-c["new_today"], -c["open"], order[c["name"]]))
    payload = {
        "schema": 1,
        "checked_at": checked.astimezone(IST).isoformat(timespec="minutes") if checked else None,
        "as_of": as_of.isoformat(),
        "total_jobs": len(visible),
        "company_count": len({r.company for r in visible}),
        "new_today": by_day[-1],
        "closing_soon_count": closing,
        "new_by_day": by_day,
        "companies": companies,
        "jobs": [{"company": r.company, "job_id": r.job_id, "title": r.title, "location": r.location,
                  "url": r.canonical_url, "apply_url": apply_url(r, config), "posted": r.posted_date,
                  "first_seen": r.first_seen, "closing": r.closing_date, "band": r.experience_band,
                  "seen_basis": config.sources[r.company]["mode"] in SEEN_BASIS_MODES}
                 for r in newest[:WIDGET_JOBS_MAX]],
    }
    validate_widget(payload)
    return payload


def validate_widget(payload: dict) -> None:
    if not isinstance(payload, dict) or tuple(payload) != WIDGET_FIELDS or payload["schema"] != 1:
        raise ValueError("widget: schema")
    if payload["checked_at"] is not None and iso_time(payload["checked_at"]) is None:
        raise ValueError("widget: checked_at")
    for key in ("total_jobs", "company_count", "new_today", "closing_soon_count"):
        v = payload[key]
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"widget: {key}")
    days = payload["new_by_day"]
    if not isinstance(days, list) or len(days) != WIDGET_DAYS \
            or any(not isinstance(d, int) or isinstance(d, bool) or d < 0 for d in days) \
            or days[-1] != payload["new_today"] or sum(days) > payload["total_jobs"]:
        raise ValueError("widget: new_by_day")
    companies = payload["companies"]
    if not isinstance(companies, list) or len(companies) != payload["company_count"]:
        raise ValueError("widget: companies")
    for c in companies:
        if not isinstance(c, dict) or tuple(c) != WIDGET_COMPANY_FIELDS or not isinstance(c["name"], str) or not c["name"] \
                or any(not isinstance(c[k], int) or isinstance(c[k], bool) or c[k] < 0 for k in ("open", "new_today")) \
                or c["new_today"] > c["open"] or not isinstance(c["icon"], str) or not c["icon"].startswith("https://"):
            raise ValueError("widget: company")
    if len({c["name"] for c in companies}) != len(companies) or sum(c["open"] for c in companies) != payload["total_jobs"] \
            or sum(c["new_today"] for c in companies) != payload["new_today"] \
            or any(c["open"] == 0 for c in companies) \
            or [c["name"] for c in companies] != [c["name"] for c in sorted(companies, key=lambda c: (-c["new_today"], -c["open"]))]:
        raise ValueError("widget: companies")
    jobs = payload["jobs"]
    if not isinstance(jobs, list) or len(jobs) > WIDGET_JOBS_MAX:
        raise ValueError("widget: jobs")
    for job in jobs:
        if not isinstance(job, dict) or tuple(job) != WIDGET_JOB_FIELDS:
            raise ValueError("widget: job fields")
        for key in ("company", "job_id", "title", "location", "url", "apply_url", "posted", "first_seen", "band"):
            if not isinstance(job[key], str) or not job[key]:
                raise ValueError(f"widget: job {key}")
        for key in ("posted", "first_seen", "closing"):
            if job[key] is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", job[key]):
                raise ValueError(f"widget: job {key}")
        if not isinstance(job["seen_basis"], bool):
            raise ValueError("widget: job seen_basis")


def widget_json(payload: dict) -> str:
    """Compact ASCII JSON with '<', '>' and '&' escaped (the same rule as the alert file)."""
    out = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    out = out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") + "\n"
    if len(out.encode("ascii")) > MAX_WIDGET_BYTES:
        raise ValueError("widget: payload is too large")
    return out


def validate_alert(payload: dict, config: Config) -> None:
    if not isinstance(payload, dict) or tuple(payload) != ALERT_FIELDS or type(payload["schema"]) is not int \
            or payload["schema"] != 1:
        raise ValueError("alert: schema")
    if not LEDGER_URL_RE.fullmatch(payload["ledger_url"]):
        raise ValueError("alert: ledger_url must be this repository's GitHub Pages URL")
    for key in ("total_jobs", "company_count", "new_count", "remaining_new_count", "removed_count",
                "closing_soon_count"):
        v = payload[key]
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"alert: {key}")
    if len(payload["new_jobs"]) > ALERT_MAX_NEW or len(payload["closing_soon"]) > ALERT_MAX_CLOSING:
        raise ValueError("alert: too many records")
    if payload["new_count"] != len(payload["new_jobs"]) + payload["remaining_new_count"]:
        raise ValueError("alert: new_count")
    for rec in payload["new_jobs"] + payload["closing_soon"]:
        if check_url(rec["canonical_url"], config.link_hosts):
            raise ValueError("alert: URL outside link-host allowlist")
    if set(payload["source_status"]) != set(config.companies) or \
            not set(payload["source_status"].values()) <= set(ALERT_SOURCE_STATUSES):
        raise ValueError("alert: source_status")
    title, body = payload["notification_title"], payload["notification_body"]
    if len(title) > ALERT_TITLE_MAX or len(body) > ALERT_BODY_MAX or re.search(r"[<>&]", title + body):
        raise ValueError("alert: notification text")
    # Any C0 control (including tab and newlines) or DEL; U+2028/9 are escaped by alert_json.
    if any(re.search(r"[\x00-\x1f\x7f]", s) for s in _alert_strings(payload)):
        raise ValueError("alert: control characters")
    doc = alert_json(payload)
    if "</script" in doc.lower() or "<" in doc:
        raise ValueError("alert: markup in serialized payload")
    # The validated Pages URL is the site's own public address; everything else must pass the boundary scan.
    hits = find_forbidden(json.dumps(payload, ensure_ascii=False).replace(payload["ledger_url"], ""))
    if hits:
        raise ValueError("alert: forbidden content: " + ", ".join(hits))


def build_alert(state: State, outcome: dict, config: Config, ledger_url: str) -> dict:
    """The phone payload for one completed run. Deterministic for a given state and outcome."""
    as_of = state.as_of
    for r in state.jobs:
        validate_row(r, config)
    visible = [r for r in state.jobs if (as_of - dt.date.fromisoformat(r.posted_date)).days <= config.max_age_days]
    keys = {tuple(k) for k in outcome["added"]}
    if keys - {(r.company, r.job_id) for r in visible}:
        raise ValueError("alert: outcome names jobs that are not in the published state")
    new_rows = [r for r in visible if (r.company, r.job_id) in keys]          # page order
    closing = sorted(((dt.date.fromisoformat(r.closing_date), i, r) for i, r in enumerate(visible)
                      if r.closing_date and 0 <= (dt.date.fromisoformat(r.closing_date) - as_of).days
                      <= ALERT_CLOSING_DAYS), key=lambda t: (t[0], t[1]))
    companies = len({r.company for r in visible})
    new_by_company = [(c, n) for c in config.companies if (n := sum(1 for r in new_rows if r.company == c))]
    title, body = notification_text(new_by_company, len(closing), len(visible), companies)
    status = {}
    for c in config.companies:
        cs = state.companies[c]
        if cs.status in ("ok", "stale", "static"):
            status[c] = cs.status
        else:                       # an unconfirmed seed: labelled like a static source on the page
            status[c] = "static" if cs.last_success is None else "stale"

    def job(r: Row, with_closing: bool = False) -> dict:
        d = {"company": r.company, "job_id": r.job_id, "title": r.title}
        if with_closing:
            d["closing_date"] = r.closing_date
        d["canonical_url"] = r.canonical_url
        return d

    payload = {
        "schema": 1,
        "refresh_id": f"{outcome['run_at']}#{sha256_text(outcome_json(outcome))[:12]}",
        "checked_at": iso_time(outcome["run_at"]).astimezone(IST).isoformat(timespec="minutes"),
        "as_of": as_of.isoformat(),
        "total_jobs": len(visible),
        "company_count": companies,
        "new_count": len(new_rows),
        "new_jobs": [job(r) for r in new_rows[:ALERT_MAX_NEW]],
        "remaining_new_count": max(0, len(new_rows) - ALERT_MAX_NEW),
        "removed_count": outcome["removed_count"],
        "closing_soon_count": len(closing),
        "closing_soon": [job(r, True) for _d, _i, r in closing[:ALERT_MAX_CLOSING]],
        "notification_title": title,
        "notification_body": body,
        "ledger_url": ledger_url,
        "source_status": status,
    }
    validate_alert(payload, config)
    return payload


# --------------------------------------------------------------------------- fixtures transport

class FixtureTransport:
    """Serves canned responses from a JSON file; unknown requests behave like a network outage."""

    def __init__(self, path: str):
        with open(path, encoding="utf-8") as fh:
            spec = json.load(fh)
        base = os.path.dirname(os.path.abspath(path))
        self.entries = []
        for e in spec["responses"]:
            body = e.get("body", "")
            if "body_file" in e:
                name = e["body_file"]
                if not re.fullmatch(r"[a-z0-9_.-]+", name):
                    raise ValueError("fixture body_file must be a plain file name")
                with open(os.path.join(base, name), encoding="utf-8") as fh:
                    body = fh.read()
            self.entries.append((e["method"], e.get("url"), e.get("url_prefix"), int(e["status"]),
                                 e.get("content_type", "text/html; charset=utf-8"), body,
                                 list(e.get("headers", {}).items())))
        self.misses: list[str] = []

    def __call__(self, method, url, headers, body, timeout):
        for m, exact, prefix, status, ctype, text, extra in self.entries:
            if m != method or not (url == exact or (prefix and url.startswith(prefix))):
                continue
            tail = urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
            text = text.replace("{tail}", html.escape(tail))
            # {jid}: the job ID a request asks about (Oracle finder Id, else a trailing [R]digits path ID).
            m = re.search(r"Id=%22(\d{1,12})%22", url) or re.search(r"(R?\d{3,12})(?:-\d{1,3})?$", tail)
            text = text.replace("{jid}", m.group(1) if m else "")
            return status, [("Content-Type", ctype), *extra], text.encode("utf-8")
        self.misses.append(f"{method} {url}")
        raise ConnectionError("no fixture")


# --------------------------------------------------------------------------- legacy seed

def parse_legacy_page(doc: str) -> tuple[dt.date, list[list], list[list]]:
    m_rows = re.search(r"\nconst jobs=(\[\n.*?\n\]);\n", doc, re.S)
    m_empty = re.search(r"\nconst emptyCompanies=(\[\n.*?\]\]);\n", doc, re.S)
    m_asof = re.search(r'const AS_OF="(\d{4}-\d{2}-\d{2})"', doc)
    if not (m_rows and m_empty and m_asof):
        raise ValueError("legacy page: data block not found")
    return dt.date.fromisoformat(m_asof.group(1)), json.loads(m_rows.group(1)), json.loads(m_empty.group(1))


def seed_state(doc: str, as_of: dt.date, config: Config) -> State:
    page_as_of, rows, empty = parse_legacy_page(doc)
    if page_as_of != as_of:
        raise ValueError("legacy page AS_OF differs from --as-of")
    jobs = []
    for r in rows:
        company, jid, title, exp, label, age, loc, url, band, closing = r
        posted = as_of - dt.timedelta(days=age)
        if label_for(posted) != label:
            raise ValueError(f"legacy row {jid}: label disagrees with age")
        row = Row(company=company, job_id=jid, title=title, experience_text=exp, experience_band=band,
                  location=loc, canonical_url=url, posted_date=posted.isoformat(), closing_date=closing,
                  first_seen=as_of.isoformat(), last_seen=as_of.isoformat())
        validate_row(row, config)
        jobs.append(row)
    companies = {}
    for c in config.companies:
        static = config.sources[c]["mode"] == "static"
        companies[c] = CompanyState("static" if static else "seed",
                                    f"manual snapshot {as_of.isoformat()}")
    return State(as_of, None, companies, [tuple(e) for e in empty], sort_rows(jobs, config))


# --------------------------------------------------------------------------- files and scan

def read_text(path: str) -> str:
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    if "\r\n" in text:
        raise ValueError(f"{os.path.basename(path)}: expected LF line endings")
    return text


def read_json(path: str) -> dict:
    return json.loads(read_text(path))


def write_atomic(path: str, text: str) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".refresh-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)        # mkstemp is 0600; published files must be world-readable
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_all(root: str) -> tuple[Config, State, str]:
    """Public inputs only; private exclusions are read separately, by the refresh command alone."""
    config = load_config(read_json(os.path.join(root, CONFIG_PATH)))
    state = load_state(read_json(os.path.join(root, STATE_PATH)), config)
    template = read_text(os.path.join(root, TEMPLATE_PATH))
    return config, state, template


def _repo_files(root: str) -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                             cwd=root, capture_output=True, check=True, timeout=30).stdout
        files = [f for f in out.decode("utf-8").split("\0") if f]
        return sorted(f for f in files if os.path.isfile(os.path.join(root, f)))
    except (OSError, subprocess.SubprocessError):
        files = []
        for base, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "dist")]
            for n in names:
                files.append(os.path.relpath(os.path.join(base, n), root).replace(os.sep, "/"))
        return sorted(files)


def scan_repo(root: str) -> list[str]:
    """Recursive public-boundary scan. Problems name the path and rule, never matched content."""
    problems = []
    for rel in _repo_files(root):
        if rel in ALLOWED_PNG:
            with open(os.path.join(root, rel), "rb") as fh:
                problem = png_problem(fh.read(), ALLOWED_PNG[rel])
            if problem:
                problems.append(f"{rel}: {problem}")
            continue
        if rel not in ALLOWED_FILES and not ALLOWED_FIXTURE.fullmatch(rel):
            problems.append(f"{rel}: file not in allowlist")
            continue
        with open(os.path.join(root, rel), "rb") as fh:
            raw = fh.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"{rel}: not UTF-8 text")
            continue
        for pattern in find_forbidden(text):
            problems.append(f"{rel}: forbidden pattern {pattern}")
    try:
        config, state, template = load_all(root)
        expected = render(state, template, config)
        if read_text(os.path.join(root, INDEX_PATH)) != expected:
            problems.append("index.html: does not match render(state/jobs.json)")
        # Published files and fixture request specs may only name allowlisted company hosts.
        fixtures = [f for f in _repo_files(root) if ALLOWED_FIXTURE.fullmatch(f) and f.endswith(".json")]
        for rel in (INDEX_PATH, STATE_PATH, *fixtures):
            for url in re.findall(r"https?://[^\s\"'<>)\\]+", read_text(os.path.join(root, rel))):
                if check_url(url, config.link_hosts):
                    problems.append(f"{rel}: URL outside link-host allowlist")
                    break
    except (OSError, ValueError) as exc:
        problems.append(f"data: {exc}")
    return problems


# --------------------------------------------------------------------------- CLI

def _now(arg: str | None) -> dt.datetime:
    if not arg:
        return dt.datetime.now(IST)
    now = dt.datetime.fromisoformat(arg)
    return now if now.tzinfo else now.replace(tzinfo=IST)


def cmd_refresh(args, root: str) -> int:
    if args.outcome and args.dry_run:
        raise ValueError("--outcome records a run that writes state; it cannot be combined with --dry-run")
    config, before, template = load_all(root)
    excluded = read_excluded(root, config)
    now = _now(args.now)
    factory: FetcherFactory | None = None
    fixture: FixtureTransport | None = None
    if not args.offline:
        if args.fixtures:
            fixture = FixtureTransport(args.fixtures)

        def factory(company: str, cfg: dict) -> Fetcher:  # noqa: F811 - closure over fixture
            sleep = (lambda _s: None) if fixture else time.sleep
            return Fetcher(config, cfg["budget_s"], transport=fixture, sleep=sleep,
                           cookies=cfg["mode"] in ("siemens_avature_html", "gevernova_paradox_api"))
    after, outcomes = run_refresh(before, config, excluded, now, factory)
    doc = render(after, template, config)
    changed = meaningful(before, after)
    report = summary_markdown(outcomes, after, changed)
    if fixture and fixture.misses:
        report += f"\nFixture misses (treated as outages): {len(fixture.misses)}\n"
    outcome = None
    if args.outcome:
        mode = "offline" if args.offline else "fixtures" if args.fixtures else "live"
        outcome = outcome_json(run_outcome(after, outcomes, now, mode, excluded))
    if not args.dry_run:
        write_atomic(os.path.join(root, STATE_PATH), after.to_json())
        write_atomic(os.path.join(root, INDEX_PATH), doc)
    if outcome is not None:          # written last: it exists only once the state it describes does
        write_atomic(args.outcome, outcome)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changed and not args.dry_run else 'false'}\n"
                     f"as_of={after.as_of.isoformat()}\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(report)
    print(report)
    return 0


def cmd_due(args, root: str) -> int:
    """Gate for the workflow: what this run should do (see slot_due). A manual run in mode "now" refreshes at
    once; mode "slot" behaves like a scheduled tick, which is what the external clock sends."""
    _config, state, _template = load_all(root)
    if args.active_runs < 0:
        raise ValueError("due: --active-runs must be a count")
    if args.event == "workflow_dispatch" and args.mode == "now":
        due, until, why = True, None, "manual run: refreshing now"
    else:
        due, until, why = slot_due(state, _now(args.now), args.active_runs)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"due={'true' if due else 'false'}\n"
                     f"until={until.isoformat(timespec='seconds') if until else ''}\n")
    report = f"{'Refreshing' if due else 'Nothing to do'}: {why}.\n"
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(report)
    print("due: " + report.rstrip())
    return 0


def cmd_wait(args, root: str) -> int:
    """Hold the run until the slot the gate named, so the refresh starts on the exact minute."""
    if not args.until:
        print("wait: no slot to wait for")
        return 0
    until = iso_time(args.until)
    if until is None:
        raise ValueError("wait: --until must be an ISO 8601 time with a UTC offset")
    waited = wait_until(until, lambda: dt.datetime.now(IST), time.sleep)
    print(f"wait: slot {until.astimezone(IST):%d %b %H:%M} IST reached after {waited} s")
    return 0


def cmd_render(args, root: str) -> int:
    config, state, template = load_all(root)
    write_atomic(os.path.join(root, args.out) if not os.path.isabs(args.out) else args.out,
                 render(state, template, config))
    return 0


def cmd_alert(args, root: str) -> int:
    config, state, _template = load_all(root)
    with open(args.outcome, "rb") as fh:
        raw = fh.read(MAX_OUTCOME_BYTES + 1)
    if len(raw) > MAX_OUTCOME_BYTES:
        raise ValueError("outcome: file is too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError("outcome: not valid JSON") from None
    outcome = load_outcome(data, config)
    if sha256_text(read_text(os.path.join(root, STATE_PATH))) != outcome["state_sha256"]:
        raise ValueError("outcome: does not match state/jobs.json (stale or incomplete run)")
    payload = build_alert(state, outcome, config, args.ledger_url)
    write_atomic(os.path.join(root, args.out) if not os.path.isabs(args.out) else args.out, alert_json(payload))
    print(f"alert: new {payload['new_count']}, removed {payload['removed_count']}, "
          f"closing soon {payload['closing_soon_count']}, total {payload['total_jobs']}")
    return 0


MAX_ALERT_BYTES = 65_536


def cmd_widget(args, root: str) -> int:
    """Write the Home Screen widget feed (dist/widget.json) from the committed state."""
    config, state, _template = load_all(root)
    payload = build_widget(state, config)
    write_atomic(os.path.join(root, args.out) if not os.path.isabs(args.out) else args.out, widget_json(payload))
    print(f"widget: {len(payload['jobs'])} newest of {payload['total_jobs']} openings, {payload['new_today']} new today")
    return 0


def cmd_alert_verify(args, root: str) -> int:
    """Check a carried-forward alerts.json (the publish-only path): it must pass every alert check and
    describe the committed state's own run, so a stale or foreign payload is never redeployed."""
    config, state, _template = load_all(root)
    path = args.path if os.path.isabs(args.path) else os.path.join(root, args.path)
    with open(path, "rb") as fh:
        raw = fh.read(MAX_ALERT_BYTES + 1)
    if len(raw) > MAX_ALERT_BYTES:
        raise ValueError("alert-verify: file is too large")
    try:
        payload = json.loads(raw.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("alert-verify: not ASCII JSON") from None
    validate_alert(payload, config)
    if payload["checked_at"] != state.checked_at or payload["as_of"] != state.as_of.isoformat():
        raise ValueError("alert-verify: payload does not describe the committed state's run")
    if alert_json(payload) != raw.decode("ascii"):
        raise ValueError("alert-verify: payload is not in canonical form")
    print(f"alert-verify: ok ({payload['checked_at']}, total {payload['total_jobs']})")
    return 0


def cmd_check(args, root: str) -> int:
    config, state, template = load_all(root)
    if read_text(os.path.join(root, INDEX_PATH)) != render(state, template, config):
        print("check: index.html does not match render(state)")
        return 1
    print("check: index.html matches state")
    return 0


def cmd_scan(args, root: str) -> int:
    problems = scan_repo(os.path.abspath(args.scan_root or root))
    for p in problems:
        print("scan: " + p)
    print(f"scan: {'FAILED' if problems else 'clean'}")
    return 1 if problems else 0


def cmd_seed(args, root: str) -> int:
    config = load_config(read_json(os.path.join(root, CONFIG_PATH)))
    template = read_text(os.path.join(root, TEMPLATE_PATH))
    state = seed_state(read_text(args.from_html), dt.date.fromisoformat(args.as_of), config)
    write_atomic(os.path.join(root, STATE_PATH), state.to_json())
    write_atomic(os.path.join(root, INDEX_PATH), render(state, template, config))
    print(f"seed: {len(state.jobs)} rows")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=ROOT, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("refresh", help="refresh sources, update state and index.html")
    p.add_argument("--now", help="override the current time (ISO 8601)")
    p.add_argument("--offline", action="store_true", help="no network; recompute dates and pruning only")
    p.add_argument("--fixtures", help="serve HTTP from a JSON fixture file instead of the network")
    p.add_argument("--dry-run", action="store_true", help="do not write state or index.html")
    p.add_argument("--github-output", help="append changed=/as_of= lines to this file")
    p.add_argument("--summary", help="append a Markdown summary to this file")
    p.add_argument("--outcome", help="write this run's public outcome (for the alert command) to this file")
    p = sub.add_parser("due", help="workflow gate: refresh now, wait for the next slot, or nothing to do")
    p.add_argument("--event", required=True, choices=("schedule", "workflow_dispatch"), help="GITHUB_EVENT_NAME")
    p.add_argument("--mode", default="now", choices=("now", "slot"), help="manual runs: refresh now or act as a tick")
    p.add_argument("--active-runs", type=int, default=0, help="older scheduled/manual runs still active")
    p.add_argument("--now", help="override the current time (ISO 8601)")
    p.add_argument("--github-output", help="append due=true|false and until=<time or empty> lines to this file")
    p.add_argument("--summary", help="append a one-line Markdown summary to this file")
    p = sub.add_parser("wait", help="sleep until the slot named by the gate (no-op when empty or past)")
    p.add_argument("--until", default="", help="ISO 8601 time with offset, from the gate's until= output")
    p = sub.add_parser("render", help="render state into an HTML file")
    p.add_argument("--out", default=INDEX_PATH)
    p = sub.add_parser("alert", help="build the phone alert payload from a refresh outcome")
    p.add_argument("--outcome", required=True, help="file written by refresh --outcome")
    p.add_argument("--out", required=True, help="alerts.json path, e.g. dist/alerts.json")
    p.add_argument("--ledger-url", required=True, help="the repository's GitHub Pages URL")
    p = sub.add_parser("alert-verify", help="verify a carried-forward alerts.json against the committed state")
    p.add_argument("path", help="alerts.json to verify, e.g. dist/alerts.json")
    p = sub.add_parser("widget", help="build the Home Screen widget feed from the committed state")
    p.add_argument("--out", required=True, help="widget.json path, e.g. dist/widget.json")
    sub.add_parser("check", help="verify index.html matches the state")
    p = sub.add_parser("scan", help="recursive public-boundary scan")
    p.add_argument("scan_root", nargs="?", metavar="ROOT")
    p = sub.add_parser("seed", help="one-time: build state from a legacy page")
    p.add_argument("--from-html", required=True)
    p.add_argument("--as-of", required=True)
    args = ap.parse_args(argv)
    handlers = {"refresh": cmd_refresh, "render": cmd_render, "alert": cmd_alert, "alert-verify": cmd_alert_verify,
                "widget": cmd_widget, "check": cmd_check, "scan": cmd_scan, "seed": cmd_seed, "due": cmd_due,
                "wait": cmd_wait}
    try:
        return handlers[args.cmd](args, args.root)
    except (OSError, ValueError) as exc:
        print(f"{args.cmd}: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
