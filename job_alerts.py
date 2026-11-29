#!/usr/bin/env python3
"""Singapore fresh-grad tech job alerts, sent to Telegram.

Sources: LinkedIn (logged-out job search), MyCareersFuture, and company
career boards on Greenhouse / Lever / Ashby. See README.md for setup.

  python job_alerts.py                 one check
  python job_alerts.py --loop 0        check forever (every CHECK_EVERY_MINUTES)
  python job_alerts.py --loop 28       keep checking for 28 minutes (GitHub Actions)
  python job_alerts.py --dry-run       print alerts instead of sending
  python job_alerts.py --test-telegram send one test message
"""
import argparse
import hashlib
import html
import json
import os
import random
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import sys

import requests
from bs4 import BeautifulSoup

import config as C
import experience as E

for _stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252: no emoji
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state" / "seen.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})

TECH_RE = re.compile(C.TECH_TITLE, re.I)
EXCLUDE_RE = re.compile(C.EXCLUDE_TITLE, re.I)
NON_TECH_RE = re.compile(C.NON_TECH_TITLE, re.I)
GRAD_RE = re.compile(C.GRAD_TITLE, re.I)
INTERN_RE = re.compile(C.INTERN_TITLE, re.I)

SOURCE_LABEL = {"linkedin": "LinkedIn", "mcf": "MyCareersFuture",
                "greenhouse": "Company site", "lever": "Company site",
                "ashby": "Company site"}


def log(*args):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


@dataclass
class Job:
    feed: str          # e.g. "linkedin", "mcf", "greenhouse:stripe"
    id: str
    title: str
    company: str
    location: str
    url: str
    posted_text: str = ""  # human-readable, e.g. "12 minutes ago"
    posted_key: str = ""   # comparable posting date, used to spot reposts
    extra: str = ""        # e.g. salary
    desc: str = ""         # job description text, when the listing includes it
    verdict: object = None  # experience.Verdict once the description was read
    company_verdict: object = None  # Verdict on company size (SME filter)
    company_slug: str = ""  # LinkedIn company page id
    employer: str = ""      # actual employer, when posted by someone else
    agency: bool = False    # posted by a recruitment agency

    @property
    def source(self):
        return self.feed.split(":")[0]

    @property
    def uid(self):
        return f"{self.feed}:{self.id}"


# ─────────────────────────── Filters ───────────────────────────

def title_ok(title):
    if not C.INCLUDE_INTERNSHIPS and INTERN_RE.search(title):
        return False
    if not TECH_RE.search(title) or NON_TECH_RE.search(title):
        return False
    if EXCLUDE_RE.search(title) and not GRAD_RE.search(title):
        return False
    return True


def norm(s):
    s = s.lower()
    s = re.sub(r"\b(pte|ltd|limited|private|inc|llp|llc|corp|corporation|"
               r"co|company|group|holdings|singapore|sg)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


# ─────────────────────────── LinkedIn ───────────────────────────

LI_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"


def li_get(params):
    """Returns page HTML, "" when there are no more results, None on failure."""
    for attempt in range(3):
        status = "error"
        try:
            r = SESSION.get(LI_URL, params=params, timeout=25)
            status = r.status_code
            if r.status_code == 200:
                return r.text
            if r.status_code in (400, 404):  # past the last page
                return ""
        except requests.RequestException as e:
            status = type(e).__name__
        wait = 10 * (2 ** attempt) + random.uniform(0, 5)
        log(f"  LinkedIn {status} for '{params.get('keywords')}', retry in {wait:.0f}s")
        time.sleep(wait)
    return None


def fetch_linkedin():
    jobs, ok, failed = [], 0, 0
    for search in C.LINKEDIN_SEARCHES:
        for page in range(C.LINKEDIN_MAX_PAGES):
            params = {
                "keywords": search["keywords"],
                "location": C.LINKEDIN_LOCATION,
                "geoId": C.LINKEDIN_GEO_ID,
                "f_TPR": f"r{C.LINKEDIN_POSTED_WITHIN_SECONDS}",
                "sortBy": "DD",
                "start": page * 10,
            }
            if search.get("entry_level_filter", True) and C.LINKEDIN_EXPERIENCE_LEVELS:
                params["f_E"] = ",".join(C.LINKEDIN_EXPERIENCE_LEVELS)
            if C.LINKEDIN_JOB_TYPES:
                params["f_JT"] = ",".join(C.LINKEDIN_JOB_TYPES)
            if C.LINKEDIN_WORK_TYPES:
                params["f_WT"] = ",".join(C.LINKEDIN_WORK_TYPES)

            text = li_get(params)
            time.sleep(random.uniform(*C.LINKEDIN_DELAY_SECONDS))
            if text is None:
                failed += 1
                break
            ok += 1
            cards = BeautifulSoup(text, "html.parser").select("div.base-card")
            for card in cards:
                job = parse_li_card(card)
                if job:
                    jobs.append(job)
            if len(cards) < 10:
                break
    return jobs, ok, failed


def parse_li_card(card):
    m = re.search(r"jobPosting:(\d+)", card.get("data-entity-urn", ""))
    title_el = card.select_one("h3.base-search-card__title")
    if not m or not title_el:
        return None
    job_id = m.group(1)
    company_el = card.select_one("h4.base-search-card__subtitle")
    loc_el = card.select_one(".job-search-card__location")
    time_el = card.select_one("time")
    return Job(
        feed="linkedin",
        id=job_id,
        title=title_el.get_text(" ", strip=True),
        company=company_el.get_text(" ", strip=True) if company_el else "",
        location=loc_el.get_text(" ", strip=True) if loc_el else "",
        url=f"https://www.linkedin.com/jobs/view/{job_id}/",
        posted_text=time_el.get_text(" ", strip=True) if time_el else "",
        posted_key=time_el.get("datetime", "") if time_el else "",
    )


# ─────────────────────── MyCareersFuture ───────────────────────

def fetch_mcf():
    body = {"sessionId": "", "search": "", "categories": C.MCF_CATEGORIES,
            "positionLevels": C.MCF_POSITION_LEVELS, "sortBy": ["new_posting_date"]}
    r = SESSION.post("https://api.mycareersfuture.gov.sg/v2/search?limit=100&page=0",
                     json=body, timeout=30)
    r.raise_for_status()
    jobs = []
    for j in r.json().get("results", []):
        meta = j.get("metadata") or {}
        company = (j.get("hiringCompany") or j.get("postedCompany") or {}).get("name", "")
        sal = j.get("salary") or {}
        extra = ""
        if sal.get("minimum") and not meta.get("isHideSalary"):
            extra = f"${sal['minimum']:,}–{sal.get('maximum', sal['minimum']):,} / month"
        jobs.append(Job(
            feed="mcf",
            id=j["uuid"],
            title=j.get("title", ""),
            company=company.title(),
            location="Singapore",
            url=meta.get("jobDetailsUrl") or f"https://www.mycareersfuture.gov.sg/job/{j['uuid']}",
            posted_text=f"Posted {meta.get('newPostingDate', '')}",
            posted_key=meta.get("newPostingDate", ""),
            extra=extra,
        ))
    return jobs


# ─────────────────── Company boards (ATS APIs) ───────────────────

def in_sg(*locations):
    kw = C.COMPANY_LOCATION_KEYWORD
    return any(kw in (loc or "").lower() for loc in locations)


def fetch_board(board):
    platform, token, name = board
    feed = f"{platform}:{token}"
    jobs = []
    if platform == "greenhouse":
        r = SESSION.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", timeout=30)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            loc = (j.get("location") or {}).get("name", "")
            if in_sg(loc):
                jobs.append(Job(feed, str(j["id"]), j.get("title", ""), name, loc,
                                j.get("absolute_url", "")))
    elif platform == "lever":
        r = SESSION.get(f"https://api.lever.co/v0/postings/{token}?mode=json", timeout=30)
        r.raise_for_status()
        for j in r.json():
            cats = j.get("categories") or {}
            locs = [cats.get("location", "")] + list(cats.get("allLocations") or [])
            if in_sg(*locs):
                desc = "\n".join([j.get("descriptionPlain") or ""]
                                 + [f"{l.get('text', '')}\n{html_to_text(l.get('content', ''))}" for l in j.get("lists") or []]
                                 + [j.get("additionalPlain") or ""])
                jobs.append(Job(feed, j["id"], j.get("text", ""), name,
                                cats.get("location", ""), j.get("hostedUrl", ""), desc=desc))
    elif platform == "ashby":
        r = SESSION.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}", timeout=30)
        r.raise_for_status()
        for j in r.json().get("jobs", []):
            if j.get("isListed") is False:
                continue
            locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
            if in_sg(*locs):
                jobs.append(Job(feed, j["id"], j.get("title", ""), name,
                                j.get("location", ""), j.get("jobUrl", ""),
                                desc=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", ""))))
    else:
        raise ValueError(f"unknown platform {platform}")
    return jobs


# ─────────────────── Job descriptions & experience check ───────────────────

def html_to_text(s):
    return BeautifulSoup(s or "", "html.parser").get_text("\n", strip=True)


def li_fetch(url):
    """GET a public LinkedIn page. Returns its HTML, "" if it doesn't exist, None on failure."""
    for attempt in range(3):
        try:
            r = SESSION.get(url, timeout=25)
            if r.status_code == 200:
                return r.text
            if r.status_code in (404, 410):
                return ""
        except requests.RequestException:
            pass
        time.sleep(8 * (attempt + 1) + random.uniform(0, 3))
    return None


def fetch_description(job):
    """Full description text for one job, or None if it couldn't be fetched.
    Also notes who the employer is (company page link, agency or not)."""
    source = job.source
    if source == "linkedin":
        page = li_fetch(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job.id}")
        if not page:
            return page
        soup = BeautifulSoup(page, "html.parser")
        link = soup.select_one("a.topcard__org-name-link, a[data-tracking-control-name*='org-name']")
        m = re.search(r"linkedin\.com/company/([^/?#]+)", link.get("href", "")) if link else None
        if m:
            job.company_slug = m.group(1)
        el = soup.select_one(".show-more-less-html__markup, .description__text")
        return el.get_text("\n", strip=True) if el else ""
    try:
        if source == "mcf":
            r = SESSION.get(f"https://api.mycareersfuture.gov.sg/v2/jobs/{job.id}", timeout=25)
            r.raise_for_status()
            j = r.json()
            posted = j.get("postedCompany") or {}
            hiring = j.get("hiringCompany") or {}
            if hiring.get("name"):
                job.employer = hiring["name"]
            ssic = f"{posted.get('ssicDescription2020', '')} {posted.get('ssicDescription', '')}"
            if (j.get("metadata") or {}).get("isPostedOnBehalf") or AGENCY_RE.search(ssic):
                job.agency = True
            text = html_to_text(j.get("description", ""))
            if j.get("minimumYearsExperience") is not None:  # employer-filled field
                text += f"\nMinimum {j['minimumYearsExperience']} years of experience."
            return text
        if source == "greenhouse":
            token = job.feed.split(":", 1)[1]
            r = SESSION.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job.id}", timeout=25)
            r.raise_for_status()
            return html_to_text(html.unescape(r.json().get("content", "")))
    except (requests.RequestException, ValueError):
        return None
    return None


# ─────────────────────────── Company size (SME filter) ───────────────────────────

AGENCY_RE = re.compile(r"employment agenc|recruit|placement|manpower|staffing|head ?hunt|executive search", re.I)
AGENCY_INDUSTRY_RE = re.compile(r"staffing|recruit|human resources services|executive search", re.I)
# Agency posts often hide the employer but say how big it is.
LARGE_EMPLOYER_RE = re.compile(
    r"\bMNCs?\b|multi-?national|fortune\s*500|global (?:bank|leader|company|firm|organi[sz]ation|"
    r"technology|tech|player|giant)|(?:SGX|NYSE|NASDAQ)[- ]listed|listed company|"
    r"(?:large|leading|established|major|reputable) (?:local |international |global )?"
    r"(?:organi[sz]ation|company|corporation|bank|conglomerate|group)|"
    r"government|statutory board|public sector|ministry", re.I)
CAREER_SITE_SOURCES = ("greenhouse", "lever", "ashby")  # the hand-picked big companies


def size_upper(size_text):
    """'51-200 employees' -> 200, '10,001+ employees' -> 10**9, '' -> None."""
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", size_text or "")]
    if not nums:
        return None
    return 10**9 if "+" in size_text else max(nums)


def company_page(url):
    """Size, industry and name from a LinkedIn company page. {} if it doesn't exist, None on failure."""
    page = li_fetch(url)
    if page is None:
        return None
    soup = BeautifulSoup(page, "html.parser")

    def field(key):
        el = soup.select_one(f'div[data-test-id="about-us__{key}"] dd')
        return el.get_text(" ", strip=True) if el else ""
    name_el = soup.select_one("h1")
    size = field("size")
    if not size:
        return {}
    return {"name": name_el.get_text(" ", strip=True) if name_el else "", "size": size,
            "industry": field("industry") or field("industries")}


NAME_NOISE = {"pte", "ltd", "limited", "private", "inc", "llp", "llc", "corp", "corporation",
              "co", "singapore", "sg", "the"}


def lookup_company(state, slug=None, name=None):
    """Company info from LinkedIn, cached in the state. {} if not found, None on failure."""
    cache = state.setdefault("companies", {})
    key = f"li:{slug}" if slug else f"name:{norm(name or '')}"
    hit = cache.get(key)
    if hit is not None and time.time() - hit.get("at", 0) < 90 * 86400:
        return hit
    if slug:
        info = company_page(f"https://www.linkedin.com/company/{slug}")
        time.sleep(random.uniform(1, 2))
    else:
        # No company link (e.g. MyCareersFuture): guess the LinkedIn page from the name.
        words = re.sub(r"\((?:s|singapore|sg)\)|[^a-z0-9& ]+", " ", (name or "").lower()).split()
        words = [w for w in words if w not in NAME_NOISE]
        info = {}
        for guess in dict.fromkeys(["-".join(words), "".join(words)]):
            if not guess:
                continue
            got = company_page(f"https://www.linkedin.com/company/{guess}")
            time.sleep(random.uniform(1, 2))
            if got is None:
                return None
            a, b = norm(got.get("name", "")), norm(name or "")
            if got and a and b and (a == b or a.startswith(b) or b.startswith(a)):
                info = got
                break
    if info is None:
        return None
    info = dict(info, at=time.time())
    cache[key] = info
    return info


def assess_company(state, job, text):
    """Sets job.company_verdict: ok True (big enough), False (SME), None (unknown).
    Left unset if LinkedIn couldn't be reached, so it's retried next check."""
    if job.source in CAREER_SITE_SOURCES:
        job.company_verdict = E.Verdict(True, None, "")
        return
    if job.source == "linkedin" and job.company_slug:
        info = lookup_company(state, slug=job.company_slug)
    else:
        info = lookup_company(state, name=job.employer or job.company)
    if info is None:
        return
    agency = job.agency or bool(AGENCY_INDUSTRY_RE.search(info.get("industry", "")))
    if agency:
        if LARGE_EMPLOYER_RE.search(text or "") or LARGE_EMPLOYER_RE.search(job.title):
            job.company_verdict = E.Verdict(True, None, "via recruiter, for a large company / MNC")
        else:
            job.company_verdict = E.Verdict(None, None, "Recruitment agency, employer size unknown")
        return
    upper = size_upper(info.get("size", ""))
    if upper is None:
        job.company_verdict = E.Verdict(None, None, "Company size unknown")
    elif upper <= C.SME_MAX_EMPLOYEES:
        job.company_verdict = E.Verdict(False, None, f"SME ({info['size']})")
    else:
        job.company_verdict = E.Verdict(True, None, info["size"])


def assess_jobs(jobs, state):
    """Reads each job's description (sets job.verdict) and, for jobs that pass the
    experience check, the company's size (sets job.company_verdict).
    Either is left None if it couldn't be read, so the job is retried next check."""
    def one(job):
        try:
            check(job)
        except Exception as e:  # one odd page must not break the whole check
            log(f"  couldn't check {job.uid}: {type(e).__name__} {str(e)[:120]}")

    def check(job):
        if job.source in ("lever", "ashby"):  # description came with the listing
            text = job.desc
        else:
            text = fetch_description(job)
        if text is None:
            return
        job.verdict = E.assess(text, job.title)
        if C.EXCLUDE_SME and verdict_passes(job.verdict):
            assess_company(state, job, text)

    on_linkedin = [j for j in jobs if j.source in ("linkedin", "mcf")]  # both look things up on LinkedIn
    others = [j for j in jobs if j.source not in ("linkedin", "mcf")]
    with ThreadPoolExecutor(max_workers=6) as pool:
        others_done = pool.map(one, others)
        for job in on_linkedin:  # one at a time, politely
            one(job)
            time.sleep(random.uniform(1, 2))
        list(others_done)


def verdict_passes(v):
    return v.ok is True or (v.ok is None and C.ALERT_WHEN_EXPERIENCE_UNCLEAR)


def company_passes(v):
    return v.ok is True or (v.ok is None and C.ALERT_WHEN_COMPANY_SIZE_UNKNOWN)


def job_rejection(job):
    """Why `job` shouldn't be alerted (str), "" if it should, None if not fully checked yet."""
    if job.verdict is None:
        return None
    if not verdict_passes(job.verdict):
        return job.verdict.label
    if C.EXCLUDE_SME:
        if job.company_verdict is None:
            return None
        if not company_passes(job.company_verdict):
            return job.company_verdict.label
    return ""


# ─────────────────────────── Telegram ───────────────────────────

class Telegram:
    def __init__(self, token, chat_id, dry_run=False):
        self.token, self.chat_id, self.dry_run = token, str(chat_id), dry_run
        self._fake_id = 1000

    def api(self, method, http_timeout=20, **payload):
        """Calls a Bot API method. Returns its "result", or None on failure."""
        if self.dry_run:
            if method == "getUpdates":
                time.sleep(payload.get("timeout", 0))
                return []
            if method in ("sendMessage", "editMessageText"):
                print(f"\n[{method}]\n{payload.get('text', '')}", flush=True)
                for row in (payload.get("reply_markup") or {}).get("inline_keyboard", []):
                    print("   " + "  ".join(f"[{b['text']}]" for b in row))
                print("─" * 40, flush=True)
            self._fake_id += 1
            return {"message_id": self._fake_id}
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        for _ in range(4):
            try:
                r = requests.post(url, json=payload, timeout=http_timeout)
            except requests.RequestException as e:
                log(f"  Telegram {method} failed ({type(e).__name__})")  # never log the URL: it holds the token
                time.sleep(5)
                continue
            if r.status_code == 429:
                time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
                continue
            if r.ok:
                return r.json().get("result")
            if "message is not modified" not in r.text:
                log(f"  Telegram {method} error {r.status_code}: {r.text[:200]}")
            return None
        return None

    @staticmethod
    def keyboard(rows):
        return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}

    def send(self, text, rows=None):
        """Sends a message; returns its message_id, or None on failure."""
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if rows:
            payload["reply_markup"] = self.keyboard(rows)
        res = self.api("sendMessage", **payload)
        if not self.dry_run:
            time.sleep(1.1)  # stay under Telegram's ~1 msg/sec per chat
        return res.get("message_id") if res else None

    def edit(self, message_id, text, rows=None):
        payload = {"chat_id": self.chat_id, "message_id": message_id, "text": text,
                   "parse_mode": "HTML", "disable_web_page_preview": True,
                   "reply_markup": self.keyboard(rows or [])}
        return self.api("editMessageText", **payload) is not None

    def answer(self, callback_id, text=""):
        self.api("answerCallbackQuery", callback_query_id=callback_id, text=text)


# ───────────────────── Alerts, buttons, checklist ─────────────────────

STATUS_LABEL = {"applied": "✅ Applied", "interview": "🗣 Interview", "skipped": "🙈 Not interested"}
STATUS_ICON = {"": "☐", "applied": "✅", "interview": "🗣", "skipped": "🙈"}
CHECKLIST_PAGE_SIZE = 8
CHECKLIST_DAYS = 30


def short_id(uid):
    return hashlib.sha1(uid.encode()).hexdigest()[:10]


def fmt_date(ts):
    return datetime.fromtimestamp(ts).strftime("%d %b")


def fmt_alert(rec):
    e = html.escape
    head = "🔁 <b>REPOSTED</b>" if rec["kind"] == "repost" else "🆕 <b>NEW</b>"
    grad = " 🎓" if GRAD_RE.search(rec["title"]) else ""
    lines = [f"{head} · {SOURCE_LABEL.get(rec['source'], rec['source'])}",
             f"<b>{e(rec['title'])}</b>{grad}",
             f"🏢 {e(rec['company'])}" + (f" · {e(rec['co'])}" if rec.get("co") else "")]
    if rec.get("location"):
        lines.append(f"📍 {e(rec['location'])}")
    if rec.get("posted"):
        lines.append(f"🕒 {e(rec['posted'])}")
    if rec.get("extra"):
        lines.append(f"💰 {e(rec['extra'])}")
    if rec.get("exp"):
        lines.append(f"📋 {e(rec['exp'])}")
    lines.append(f'<a href="{e(rec["url"], quote=True)}">View &amp; apply →</a>')
    if rec.get("removed"):
        lines.append(f"\n🚫 <b>{e(rec['removed'])}</b>: removed from your /jobs checklist")
    elif rec.get("status"):
        lines.append(f"\n<b>{STATUS_LABEL[rec['status']]}</b> · {fmt_date(rec['status_at'])}")
    return "\n".join(lines)


def alert_buttons(sid, status):
    if status == "applied":
        return [[("🗣 Got interview", f"st:{sid}:interview"), ("↩️ Undo", f"st:{sid}:")]]
    if status == "interview":
        return [[("↩️ Back to applied", f"st:{sid}:applied")]]
    if status == "skipped":
        return [[("↩️ Undo", f"st:{sid}:")]]
    return [[("✅ Applied", f"st:{sid}:applied"), ("🙈 Not interested", f"st:{sid}:skipped")]]


def checklist_items(state, todo_only):
    cutoff = time.time() - CHECKLIST_DAYS * 86400
    items = [(sid, r) for sid, r in state["tracked"].items()
             if r["alerted"] >= cutoff and r["status"] != "skipped" and not r.get("removed")
             and (not todo_only or not r["status"])]
    return sorted(items, key=lambda x: -x[1]["alerted"])


def render_checklist(state, page, todo_only):
    """Returns (text, button rows) for one page of the checklist."""
    e = html.escape
    everything = checklist_items(state, todo_only=False)
    todo = sum(1 for _, r in everything if not r["status"])
    applied = sum(1 for _, r in everything if r["status"] == "applied")
    interview = sum(1 for _, r in everything if r["status"] == "interview")
    items = checklist_items(state, todo_only)
    pages = max(1, -(-len(items) // CHECKLIST_PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    chunk = items[page * CHECKLIST_PAGE_SIZE:(page + 1) * CHECKLIST_PAGE_SIZE]
    t = int(todo_only)

    lines = [f"📋 <b>Job checklist</b>{' · to do only' if todo_only else ''}",
             f"☐ {todo} to do · ✅ {applied} applied · 🗣 {interview} interview",
             "Tap a button to tick a job off as applied (tap again to untick). "
             "Tap a title to open the job.", ""]
    if not chunk:
        lines.append("Nothing here yet. New alerts will show up in this list."
                     if not todo_only else "All done, nothing left to apply for. 🎉")
    rows = []
    for n, (sid, r) in enumerate(chunk, start=page * CHECKLIST_PAGE_SIZE + 1):
        icon = STATUS_ICON[r["status"]]
        lines.append(f'{n}. {icon} <a href="{e(r["url"], quote=True)}">{e(r["title"])}</a>'
                     f" · {e(r['company'])} · {fmt_date(r['alerted'])}")
        target = "" if r["status"] else "applied"
        label = f"{icon} {n}. {r['title'][:38]} · {r['company'][:18]}"
        rows.append([(label, f"cl:{sid}:{target}:{page}:{t}")])
    nav = []
    if page > 0:
        nav.append(("◀ Prev", f"pg:{page - 1}:{t}"))
    nav.append(("Show all" if todo_only else "Hide applied", f"pg:0:{1 - t}"))
    if page < pages - 1:
        nav.append((f"Next ▶ ({page + 2}/{pages})", f"pg:{page + 1}:{t}"))
    rows.append(nav)
    return "\n".join(lines), rows


def applied_list(state):
    e = html.escape
    items = sorted(((sid, r) for sid, r in state["tracked"].items()
                    if r["status"] in ("applied", "interview")),
                   key=lambda x: -x[1]["status_at"])
    if not items:
        return "You haven't marked any jobs as applied yet."
    lines = [f"✅ <b>Applied ({len(items)})</b>", ""]
    for sid, r in items[:60]:
        lines.append(f'{STATUS_ICON[r["status"]]} <a href="{e(r["url"], quote=True)}">{e(r["title"])}</a>'
                     f" · {e(r['company'])} · applied {fmt_date(r['status_at'])}")
    return "\n".join(lines)


HELP_TEXT = ("🤖 <b>Singapore job alerts</b>\n"
             "I check LinkedIn, MyCareersFuture and company career pages every few minutes.\n\n"
             "Under each alert: <b>✅ Applied</b> or <b>🙈 Not interested</b>.\n\n"
             "/jobs: checklist of your alerted jobs (tap to tick off)\n"
             "/todo: only the jobs you haven't applied to\n"
             "/applied: everything you've applied to\n"
             "/help: this message")

BOT_COMMANDS = [{"command": "jobs", "description": "Checklist of alerted jobs"},
                {"command": "todo", "description": "Jobs you haven't applied to yet"},
                {"command": "applied", "description": "Jobs you've applied to"},
                {"command": "help", "description": "How this bot works"}]


def set_status(state, tg, sid, status):
    rec = state["tracked"].get(sid)
    if rec is None:
        return None
    rec["status"], rec["status_at"] = status, time.time()
    if rec.get("msg"):
        tg.edit(rec["msg"], fmt_alert(rec), alert_buttons(sid, status))
    return rec


def handle_update(state, tg, upd):
    cb = upd.get("callback_query")
    if cb:
        msg = cb.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != tg.chat_id:
            return
        parts = (cb.get("data") or "").split(":")
        kind = parts[0]
        if kind == "st" and len(parts) == 3:
            rec = set_status(state, tg, parts[1], parts[2])
            tg.answer(cb["id"], STATUS_LABEL.get(parts[2], "Unmarked") if rec else "This job is no longer tracked")
        elif kind == "cl" and len(parts) == 5:
            rec = set_status(state, tg, parts[1], parts[2])
            text, rows = render_checklist(state, int(parts[3]), parts[4] == "1")
            tg.edit(msg["message_id"], text, rows)
            tg.answer(cb["id"], ("✅ Applied" if parts[2] else "Unticked") if rec else "This job is no longer tracked")
        elif kind == "pg" and len(parts) == 3:
            text, rows = render_checklist(state, int(parts[1]), parts[2] == "1")
            tg.edit(msg["message_id"], text, rows)
            tg.answer(cb["id"])
        else:
            tg.answer(cb["id"])
        return

    msg = upd.get("message")
    if not msg or str((msg.get("chat") or {}).get("id")) != tg.chat_id:
        return  # ignore anyone else who finds the bot
    cmd = (msg.get("text") or "").strip().split()[0].split("@")[0].lower() if msg.get("text") else ""
    if cmd in ("/jobs", "/list", "/checklist"):
        tg.send(*render_checklist(state, 0, False))
    elif cmd == "/todo":
        tg.send(*render_checklist(state, 0, True))
    elif cmd == "/applied":
        tg.send(applied_list(state))
    else:
        tg.send(HELP_TEXT)


def poll_updates(state, tg, timeout):
    """Long-polls Telegram for button taps and commands (returns early when one arrives)."""
    timeout = int(max(0, timeout))
    res = tg.api("getUpdates", http_timeout=timeout + 15,
                 offset=state["meta"].get("tg_offset", 0), timeout=timeout,
                 allowed_updates=["message", "callback_query"])
    if res is None:
        time.sleep(min(5, timeout))
        return
    for upd in res:
        with STATE_LOCK:
            state["meta"]["tg_offset"] = upd["update_id"] + 1
            try:
                handle_update(state, tg, upd)
            except Exception:
                log("handling a Telegram update failed:\n" + traceback.format_exc())


# ─────────────────────────── State ───────────────────────────

STATE_LOCK = threading.RLock()


def load_state():
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    else:
        state = {}
    state.setdefault("jobs", {})      # uid -> {first, last, alerted, posted}
    state.setdefault("titles", {})    # normalised title|company -> first seen
    state.setdefault("seeded", [])    # feeds whose backlog was recorded silently
    state.setdefault("tracked", {})   # short id -> alerted job + your status (checklist)
    state.setdefault("pending", {})   # uid -> checks it waited for a page to load
    state.setdefault("companies", {})  # LinkedIn company info cache
    state.setdefault("meta", {})
    return state


def save_state(state):
    with STATE_LOCK:
        cutoff = time.time() - C.FORGET_AFTER_DAYS * 86400
        state["jobs"] = {k: v for k, v in state["jobs"].items() if v["last"] >= cutoff}
        state["titles"] = {k: v for k, v in state["titles"].items() if v >= cutoff}
        keep = time.time() - 120 * 86400  # applied jobs are kept longer, for /applied
        state["tracked"] = {k: v for k, v in state["tracked"].items()
                            if v["alerted"] >= (keep if v["status"] in ("applied", "interview") else cutoff)}
        state["companies"] = {k: v for k, v in state["companies"].items()
                              if v.get("at", 0) >= time.time() - 90 * 86400}
        state["pending"] = {k: v for k, v in state["pending"].items() if k not in state["jobs"]}
        STATE_FILE.parent.mkdir(exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(STATE_FILE)


# ─────────────────────────── One check ───────────────────────────

def run_check(state, tg):
    t0 = time.time()
    feeds_ok = set()
    all_jobs = []

    with ThreadPoolExecutor(max_workers=10) as pool:
        board_futs = [(b, pool.submit(fetch_board, b)) for b in C.COMPANY_BOARDS]
        mcf_fut = pool.submit(fetch_mcf) if C.MCF_ENABLED else None
        li_jobs, li_ok, li_failed = fetch_linkedin()  # sequential, polite

        for (platform, token, _), fut in board_futs:
            try:
                all_jobs += fut.result()
                feeds_ok.add(f"{platform}:{token}")
            except Exception as e:
                log(f"  {platform}:{token} failed: {type(e).__name__} {str(e)[:120]}")
        if mcf_fut:
            try:
                all_jobs += mcf_fut.result()
                feeds_ok.add("mcf")
            except Exception as e:
                log(f"  MyCareersFuture failed: {type(e).__name__} {str(e)[:120]}")

    all_jobs += li_jobs
    if li_ok:
        feeds_ok.add("linkedin")

    # Read the descriptions of jobs that could become alerts (new, tech title,
    # from a source we're already watching) to check the experience required.
    seeded = set(state["seeded"])
    candidates, seen = [], set()
    for job in all_jobs:
        rec = state["jobs"].get(job.uid)
        if (job.uid in seen or job.feed not in seeded or not title_ok(job.title)
                or (rec and (rec.get("rej") or not is_repost(job, rec, time.time())))):
            continue  # only new jobs and reposts need checking
        seen.add(job.uid)
        candidates.append(job)
    assess_jobs(candidates[:C.MAX_DESCRIPTIONS_PER_CHECK], state)

    # Also re-check a few jobs alerted before these checks existed.
    backfill = backfill_jobs(state)
    assess_jobs([job for _, job in backfill], state)

    with STATE_LOCK:
        apply_backfill(state, tg, backfill)
        return process_jobs(state, tg, all_jobs, feeds_ok, li_ok, li_failed, t0)


BACKFILL_PER_CHECK = 12


def backfill_jobs(state):
    """(short id, Job) for already-alerted jobs not yet checked for experience and company size."""
    out = []
    for sid, r in list(state["tracked"].items()):
        if r.get("removed") or ("exp" in r and ("co" in r or not C.EXCLUDE_SME)):
            continue
        url, src = r["url"], r["source"]
        if src in ("lever", "ashby"):
            r.setdefault("exp", "")
            r["co"] = ""  # big company's own career site; nothing to re-check
            continue
        m = (re.search(r"/jobs/view/(\d+)", url) if src == "linkedin"
             else re.search(r"([0-9a-f]{32})/?$", url) if src == "mcf"
             else re.search(r"greenhouse\.io/([^/?]+)/jobs/(\d+)", url) if src == "greenhouse"
             else None)
        if not m:
            r.setdefault("exp", "")  # can't re-read this one; leave it as is
            r["co"] = ""
            continue
        feed, job_id = (f"greenhouse:{m.group(1)}", m.group(2)) if src == "greenhouse" else (src, m.group(1))
        out.append((sid, Job(feed, job_id, r["title"], r["company"], r.get("location", ""), url)))
        if len(out) >= BACKFILL_PER_CHECK:
            break
    return out


def apply_backfill(state, tg, backfill):
    removed = 0
    for sid, job in backfill:
        r = state["tracked"].get(sid)
        reason = job_rejection(job)
        if r is None or reason is None:
            continue  # gone, or couldn't read it: try again next check
        r["exp"] = job.verdict.label
        r["co"] = job.company_verdict.label if job.company_verdict else ""
        if not r["status"] and reason:
            r["removed"] = reason
            removed += 1
        if r.get("msg"):
            tg.edit(r["msg"], fmt_alert(r), [] if r.get("removed") else alert_buttons(sid, r["status"]))
    if backfill:
        log(f"  re-checked {len(backfill)} earlier alerts, removed {removed} from the checklist")


def is_repost(job, rec, now):
    """Has an already-seen job been posted again?"""
    if job.source == "mcf":
        # Employer reposted: same job, newer posting date.
        return bool(job.posted_key and rec.get("posted") and job.posted_key > rec["posted"])
    if job.source == "linkedin":
        # An old job id is back in "recently posted" results.
        return (now - rec["first"] > C.REPOST_MIN_AGE_HOURS * 3600
                and now - rec.get("alerted", 0) > C.REPOST_MIN_AGE_HOURS * 3600)
    return False


def process_jobs(state, tg, all_jobs, feeds_ok, li_ok, li_failed, t0):
    # LinkedIn health: warn once if it keeps failing (likely blocked).
    meta = state["meta"]
    if li_ok == 0 and li_failed:
        meta["li_fail_streak"] = meta.get("li_fail_streak", 0) + 1
        if meta["li_fail_streak"] == C.LINKEDIN_WARN_AFTER_FAILED_CHECKS:
            tg.send("⚠️ LinkedIn has failed the last "
                    f"{C.LINKEDIN_WARN_AFTER_FAILED_CHECKS} checks (probably rate-limited). "
                    "Other sources still running; I'll tell you when LinkedIn is back.")
    else:
        if meta.get("li_fail_streak", 0) >= C.LINKEDIN_WARN_AFTER_FAILED_CHECKS:
            tg.send("✅ LinkedIn is working again.")
        meta["li_fail_streak"] = 0

    # Decide what to alert on.
    now = time.time()
    seeded = set(state["seeded"])
    alerts = []  # (job, kind, title_key, previous_title_seen)
    seen_this_check = set()
    kept = too_senior = sme = unread = 0
    for job in all_jobs:
        if job.uid in seen_this_check or not title_ok(job.title):
            continue
        seen_this_check.add(job.uid)
        kept += 1
        silent = job.feed not in seeded
        tkey = f"{norm(job.title)}|{norm(job.company)}"
        rec = state["jobs"].get(job.uid)

        def decide():
            """Why to skip `job` (str), "" to alert it, None to retry next check."""
            reason = job_rejection(job)
            if reason is None:
                # Not fully checked yet (page didn't load, or over this check's
                # limit). If LinkedIn's company page keeps failing, give up on the
                # size after 3 tries.
                tries = state["pending"][job.uid] = state["pending"].get(job.uid, 0) + 1
                if not (job.verdict and tries >= 3):
                    return None
                job.company_verdict = E.Verdict(None, None, "Company size unknown")
                reason = job_rejection(job)
            state["pending"].pop(job.uid, None)
            return reason

        if rec:
            rec["last"] = now
            if not silent and not rec.get("rej") and is_repost(job, rec, now):
                # Reposts go through the same checks as new jobs.
                reason = decide()
                if reason is None:
                    unread += 1
                    continue  # left as is, so it's retried next check
                rec["alerted"] = now
                if job.posted_key:
                    rec["posted"] = max(job.posted_key, rec.get("posted") or "")
                if reason:
                    rec["rej"] = reason
                    sme += reason != job.verdict.label
                    too_senior += reason == job.verdict.label
                    continue
                alerts.append((job, "repost", None, None))
                continue
            if job.posted_key:
                rec["posted"] = max(job.posted_key, rec.get("posted") or "")
            continue

        prev = state["titles"].get(tkey)
        if not silent:
            reason = decide()
            if reason is None:
                unread += 1
                continue  # not recorded, so it's retried next check
            if reason:
                # Needs too much experience, or an SME: remember it so it's never alerted.
                state["jobs"][job.uid] = {"first": now, "last": now, "alerted": 0,
                                          "posted": job.posted_key, "rej": reason}
                sme += reason != job.verdict.label
                too_senior += reason == job.verdict.label
                continue
        state["jobs"][job.uid] = {"first": now, "last": now, "alerted": now, "posted": job.posted_key}
        state["titles"].setdefault(tkey, now)
        if silent:
            continue
        if prev and now - prev < C.DUPLICATE_WINDOW_HOURS * 3600:
            continue  # same job already alerted from another source / listing
        alerts.append((job, "repost" if prev else "new", tkey, prev))

    # Send, and add each alerted job to the checklist.
    sent = 0
    overflow = []
    for i, (job, kind, tkey, prev) in enumerate(alerts):
        sid = short_id(job.uid)
        old = state["tracked"].get(sid, {})
        rec = {"title": job.title, "company": job.company, "location": job.location,
               "posted": job.posted_text, "extra": job.extra, "url": job.url,
               "source": job.source, "kind": kind, "alerted": now,
               "exp": job.verdict.label if job.verdict else old.get("exp", ""),
               "co": job.company_verdict.label if job.company_verdict else old.get("co", ""),
               "status": old.get("status", ""), "status_at": old.get("status_at", 0), "msg": None}
        if i >= C.MAX_ALERTS_PER_CHECK:
            state["tracked"][sid] = rec  # no message of its own, but it's in /jobs
            overflow.append(job)
            continue
        msg_id = tg.send(fmt_alert(rec), alert_buttons(sid, rec["status"]))
        if msg_id:
            sent += 1
            rec["msg"] = msg_id
            state["tracked"][sid] = rec
        elif kind == "new":
            # Not delivered: forget it so the next check retries.
            state["jobs"].pop(job.uid, None)
            if prev is None:
                state["titles"].pop(tkey, None)
    if overflow:
        names = "\n".join(f"• {html.escape(j.title)} · {html.escape(j.company)}" for j in overflow[:30])
        tg.send(f"➕ <b>{len(overflow)} more new jobs</b> this check (all in /jobs):\n{names}")

    newly_seeded = feeds_ok - seeded
    state["seeded"] = sorted(seeded | feeds_ok)
    log(f"check done in {time.time() - t0:.0f}s: {len(all_jobs)} jobs fetched, {kept} match filters, "
        f"{too_senior} skipped for experience, {sme} for company size, {unread} descriptions left for next check, "
        f"{sent} alerts sent | LinkedIn {li_ok} ok / {li_failed} failed | "
        f"{len(feeds_ok)} sources ok" + (f" | {len(newly_seeded)} new sources recorded silently" if newly_seeded else ""))
    return newly_seeded, kept


# ─────────────────────────── Main ───────────────────────────

def load_dotenv():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def check_once(state, tg):
    first_ever = not state["seeded"]
    try:
        newly_seeded, kept = run_check(state, tg)
        if first_ever and newly_seeded:
            tg.send(f"✅ <b>Job alert bot is live</b>\nWatching {len(newly_seeded)} sources "
                    f"(LinkedIn, MyCareersFuture, {len(C.COMPANY_BOARDS)} company career pages) "
                    f"for Singapore fresh-grad tech roles. {kept} current jobs recorded; "
                    f"you'll be alerted to anything new or reposted from now on.\n\n"
                    f"Send /jobs any time for your checklist.")
    except Exception:
        log("check crashed:\n" + traceback.format_exc())
    save_state(state)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loop", type=float, metavar="MINUTES",
                    help="keep checking for this many minutes (0 = forever)")
    ap.add_argument("--dry-run", action="store_true", help="print alerts instead of sending them")
    ap.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    args = ap.parse_args()

    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not args.dry_run and not (token and chat_id):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or use --dry-run). See README.md.")
    tg = Telegram(token, chat_id, dry_run=args.dry_run)

    if args.test_telegram:
        ok = tg.send("👋 Test message from your Singapore job alert bot. It works!")
        raise SystemExit(0 if ok else 1)

    tg.api("setMyCommands", commands=BOT_COMMANDS)  # the "/" menu in Telegram
    state = load_state()
    interval = C.CHECK_EVERY_MINUTES * 60
    deadline = None if not args.loop else time.time() + args.loop * 60

    while True:
        started = time.time()
        # Check for jobs in the background while answering button taps and
        # commands right away in the foreground.
        worker = threading.Thread(target=check_once, args=(state, tg), daemon=True)
        worker.start()
        next_start = started + interval
        while worker.is_alive():
            poll_updates(state, tg, timeout=5)
        if args.loop is None or (deadline and next_start > deadline):
            poll_updates(state, tg, timeout=0)
            save_state(state)
            break
        while time.time() < next_start - 1:
            poll_updates(state, tg, timeout=min(25, next_start - time.time()))
        save_state(state)


if __name__ == "__main__":
    main()
