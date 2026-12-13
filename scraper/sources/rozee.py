"""
rozee.pk — full-site job scraper for employment discrimination research.

Strategy (hybrid: listing HTML + internal JSON API — no clicking)
-----------------------------------------------------------------
- A Selenium-driven Chrome session loads the public listing pages
- Listing pages hydrate client-side (skeleton `panel-effect` placeholders are
  replaced by real cards via JS) — we explicitly WAIT for hydration before
  reading the DOM, and classify each page as cards / empty / CF-challenge
- Card URLs + company/location come from the listing HTML
- All other fields come from POST /services/job/jobDetail (jid + rzTkn CSRF
  token + CF clearance cookies re-used in a requests.Session)
- Paginates via /fpn/<offset> path segments; stops when the rendered
  pagination has no Next link, with a 2-consecutive-empty-page backstop
- Returns a flat list[dict] with one entry per job ad
- Supports resumption via a seen-URL set passed in from the orchestrator

(`_extract_panel` / `_extract_rozeegpt` are legacy click-mode extractors,
kept only as reference for a potential fallback — not called anywhere.)
"""

import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional


def _debug_page_path(category: str) -> str:
    """
    Return a per-worker, per-category filename for the debug HTML dump.

    Reads `JOBSCOPE_WORKER_ID` set by `scraper/main.py` when running as a
    parallel worker. Single-worker runs write `debug_page.html` for
    backward compat with existing debug habits.
    """
    worker = os.environ.get("JOBSCOPE_WORKER_ID")
    if not worker:
        return "debug_page.html"
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", category).strip("_").lower()[:40] or "unknown"
    debug_dir = Path("data/debug")
    debug_dir.mkdir(parents=True, exist_ok=True)
    return str(debug_dir / f"debug_w{worker}_{slug}.html")

import requests
from bs4 import BeautifulSoup
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By

logger = logging.getLogger("jobscope.rozee")

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
]

VIEWPORTS = [(1280, 800), (1366, 768), (1440, 900), (1920, 1080)]

CARD_SELECTORS = [
    "div.job.Pjbs h3.s-18 a",
    "div.j-area div.job h3.s-18 a",
    "div.job-listing h3.s-18 a",
    "h3.s-18 a",
]

DETAILS_MAP = {
    "Industry": "industry",
    "Functional Area": "functional_area",
    "Total Positions": "total_positions",
    "Job Shift": "job_shift",
    "Job Type": "job_type",
    "Gender": "gender_preference",
    "Minimum Education": "education_required",
    "Career Level": "career_level",
    "Minimum Experience": "experience_required",
    "Apply Before": "apply_before",
    "Posting Date": "posted_date",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pause(cfg_delay: list[float]) -> None:
    lo = cfg_delay[0]
    hi = cfg_delay[1] if len(cfg_delay) > 1 else lo
    time.sleep(random.uniform(lo, hi))


def _smooth_scroll(driver, element, steps: int = 8) -> None:
    try:
        current_y = driver.execute_script("return window.pageYOffset")
        target_y = driver.execute_script(
            "return arguments[0].getBoundingClientRect().top + window.pageYOffset - (window.innerHeight / 2)",
            element,
        )
        delta = (target_y - current_y) / max(steps, 1)
        for _ in range(steps):
            driver.execute_script(f"window.scrollBy(0, {delta:.0f});")
            time.sleep(random.uniform(0.03, 0.08))
    except Exception:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
        except Exception:
            pass


def _human_click(driver, element) -> None:
    try:
        actions = ActionChains(driver)
        for i in range(random.randint(2, 4)):
            scale = 1 - i / 4
            actions.move_to_element_with_offset(
                element,
                int(random.randint(-80, 80) * scale),
                int(random.randint(-40, 40) * scale),
            ).pause(random.uniform(0.05, 0.15))
        actions.move_to_element(element).pause(random.uniform(0.1, 0.3)).click().perform()
    except Exception:
        try:
            driver.execute_script("arguments[0].click();", element)
        except Exception:
            pass


def _build_paginated_url(base_url: str, offset: int) -> str:
    clean = re.sub(r"/fpn/\d+", "", base_url).rstrip("/")
    return f"{clean}/fpn/{offset}"


_UTM_PARAMS = {"utm_source", "utm_medium", "utm_content", "utm_campaign", "utm_term"}

def _normalize_url(href: str) -> str:
    """Strip tracking params and normalise to an absolute clean https:// URL.

    Selenium's get_attribute('href') returns absolute URLs, but BeautifulSoup's
    .get('href') returns the raw attribute (often relative, e.g. '/job/...').
    Both must normalise to the SAME absolute form so the card-meta lookup keyed
    by URL matches the collected card URL.
    """
    from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
    if not href:
        return ""
    href = href.strip()
    if href.startswith("//"):
        href = "https:" + href
    elif href.startswith("/"):
        href = "https://www.rozee.pk" + href
    parsed = urlparse(href)
    qs = {k: v for k, v in parse_qs(parsed.query).items() if k not in _UTM_PARAMS}
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


# ---------------------------------------------------------------------------
# rozeegpt.ai extraction (fallback when job card navigates away from rozee.pk)
# ---------------------------------------------------------------------------

_rozeegpt_debug_saved: set = set()  # track which workers have already saved a debug file


def _save_rozeegpt_debug(driver) -> None:
    """Save rozeegpt.ai page source once per worker so we can inspect the HTML structure."""
    worker = os.environ.get("JOBSCOPE_WORKER_ID", "0")
    if worker in _rozeegpt_debug_saved:
        return
    _rozeegpt_debug_saved.add(worker)
    debug_dir = Path("data/debug")
    debug_dir.mkdir(parents=True, exist_ok=True)
    path = debug_dir / f"debug_rozeegpt_w{worker}.html"
    try:
        path.write_text(driver.page_source, encoding="utf-8")
        logger.info("Saved rozeegpt.ai debug HTML → %s", path)
    except Exception as exc:
        logger.warning("Could not save rozeegpt.ai debug HTML: %s", exc)


def _extract_rozeegpt(driver, current_url: str) -> dict:
    """
    Extract job fields from a rozeegpt.ai seeker page (Material UI / React app).

    Structure:
      <title> = "{job_title} | {location} | {company}"
      .MuiTypography-title36Bold  = job title
      .MuiTypography-title20Bold  = meta line "PKR X•Published Date: Y•Location"
      .MuiTypography-title16Bold  = multiple: short summary, description paragraphs,
                                    experience ("5 Years"), apply-before date
      .MuiTypography-title14Bold  = skills tags
    """
    job: dict = {k: "" for k in DETAILS_MAP.values()}
    job.update({"title": "", "company": "", "company_url": "", "location": "",
                "salary": "", "job_url": current_url, "description": "", "skills": "",
                "is_verified": None, "gender_preference": "Unknown"})

    soup = BeautifulSoup(driver.page_source, "lxml")

    # 1. <title> tag is the most reliable source: "{job} | {location} | {company}"
    title_tag = soup.find("title")
    if title_tag:
        parts = [p.strip() for p in title_tag.get_text().split("|")]
        if len(parts) >= 1:
            job["title"] = parts[0]
        if len(parts) >= 2:
            job["location"] = parts[1]
        if len(parts) >= 3:
            job["company"] = parts[2]

    # 2. Override with the bigger in-page title span if present
    title36 = soup.find("span", class_=re.compile(r"MuiTypography-title36Bold"))
    if title36 and title36.get_text(strip=True):
        job["title"] = title36.get_text(strip=True)

    # 3. Meta line: "PKR 250,000•Published Date: May 7, 2026•Pakistan (Remote)"
    title20 = soup.find("span", class_=re.compile(r"MuiTypography-title20Bold"))
    if title20:
        meta = title20.get_text(strip=True).replace("\xa0", " ")
        sal_match = re.search(r"(PKR[\s]*[\d,]+(?:\s*[-–]\s*[\d,]+)?)", meta)
        if sal_match:
            job["salary"] = sal_match.group(1).strip()
        date_match = re.search(r"Published Date:\s*([A-Za-z]+ \d+,\s*\d{4})", meta)
        if date_match:
            job["posted_date"] = date_match.group(1)
        loc_match = re.search(r"([A-Za-z ]+(?:,\s*Pakistan)?(?:\s*\([^)]+\))?)\s*$", meta)
        if loc_match and not job["location"]:
            job["location"] = loc_match.group(1).strip()

    # 4. Description: longest title16Bold span (skip short ones like "Login", "5 Years")
    desc_candidates = soup.find_all("span", class_=re.compile(r"MuiTypography-title16Bold"))
    longest = ""
    for s in desc_candidates:
        txt = s.get_text(separator="\n", strip=True)
        if len(txt) > len(longest):
            longest = txt
    if longest and len(longest) > 30:
        job["description"] = longest

    # 5. Skills: all title14Bold spans
    skills = [s.get_text(strip=True) for s in soup.find_all("span", class_=re.compile(r"MuiTypography-title14Bold"))]
    skills = [s for s in skills if s and len(s) < 60]
    if skills:
        job["skills"] = ", ".join(skills)

    # 6. Experience: a title16Bold span matching "N Years" / "Fresh"
    for s in desc_candidates:
        txt = s.get_text(strip=True)
        if re.match(r"^\d+\s*Years?$|^Fresh$|^Less than \d+\s*Year", txt, re.I):
            job["experience_required"] = txt
            break

    if job["title"]:
        logger.info("rozeegpt extracted: %s @ %s", job["title"], job.get("company", "?"))
    else:
        logger.warning("rozeegpt extraction failed for %s", current_url)

    return job


# ---------------------------------------------------------------------------
# Panel extraction (BeautifulSoup — robust, 4-strategy fallback)
# ---------------------------------------------------------------------------

def _extract_panel(driver) -> dict:
    """Parse the #jobDetail right-side panel from current page source."""
    soup = BeautifulSoup(driver.page_source, "lxml")
    panel = soup.find(id="jobDetail")
    if not panel:
        return {}

    header = panel.find(id="job-header")
    content = panel.find(id="job-content")
    search_root = content or panel

    job: dict = {k: "" for k in DETAILS_MAP.values()}
    job.update({"title": "", "company": "", "company_url": "", "location": "",
                "salary": "", "job_url": "", "description": "", "skills": "",
                "is_verified": None})

    # URL
    copy_btn = panel.find(id="copyClipBoard")
    if copy_btn:
        job["job_url"] = copy_btn.get("data-clipboard-text", "")

    # Title
    if header:
        jtitle = header.find("h1", class_="jtitle")
        if jtitle:
            job["title"] = jtitle.get_text(strip=True)

    # Company — try the linked employer first, fall back to full cname text
    if header:
        company_a = header.select_one('h2.cname a[href*="/company/"]')
        if company_a:
            job["company"] = company_a.get_text(strip=True).rstrip(",").strip()
            href = company_a.get("href", "")
            if href and not href.startswith("http"):
                href = "https://www.rozee.pk" + href
            job["company_url"] = href
        else:
            cname = header.find("h2", class_="cname")
            if cname:
                # Strip out location spans (class="jblk") to isolate the employer name
                for loc in cname.find_all("a", class_="jblk"):
                    loc.decompose()
                text = cname.get_text(separator=" ", strip=True).rstrip(",").strip()
                job["company"] = text if text else "Confidential"
            else:
                job["company"] = "Confidential"

    # Location
    if header:
        loc_spans = header.select("h2.cname a.jblk span")
        job["location"] = "".join(s.get_text(strip=True) for s in loc_spans).strip()

    # Salary
    if header:
        sal_el = header.find("div", class_="mrsl")
        if sal_el:
            job["salary"] = sal_el.get_text(strip=True)

    # Employer verification badge
    if header:
        unverified_badge = header.find("img", src=lambda x: x and "un-verified.svg" in x)
        verified_badge = header.find("img", src=lambda x: x and "verified.svg" in x and "un-verified" not in x)
        if unverified_badge:
            job["is_verified"] = False
        elif verified_badge:
            job["is_verified"] = True

    # Description and skills from jblk sections
    if content:
        for jblk in content.find_all("div", class_="jblk"):
            heading = jblk.find(["h3", "h4"])
            if not heading:
                continue
            heading_text = heading.get_text(strip=True).lower()
            if "description" in heading_text:
                desc_div = jblk.find("div", dir="ltr") or jblk
                job["description"] = desc_div.get_text(separator="\n", strip=True)[:4000]
            elif "skill" in heading_text:
                skills = [a.get_text(strip=True) for a in jblk.find_all("a", class_="label")]
                job["skills"] = "; ".join(s for s in skills if s)

    # Fallback skills from badge spans
    if not job["skills"]:
        spans = [s.get_text(strip=True) for s in panel.find_all("span", class_="label") if len(s.get_text(strip=True)) < 60]
        job["skills"] = "; ".join(s for s in spans if s)

    # Structured detail fields — 4 strategies
    # Strategy D is restricted to div.jobd (the structured table) to prevent
    # false matches when the label word appears inside the free-text description.
    jobd_root = search_root.find("div", class_="jobd") or search_root

    for label, key in DETAILS_MAP.items():
        if job[key]:
            continue

        # Strategy A: div.jobd div.row
        for row in search_root.select("div.jobd div.row"):
            cols = row.find_all("div", recursive=False)
            if len(cols) >= 2 and cols[0].get_text(strip=True).rstrip(":").strip().lower() == label.lower():
                job[key] = cols[1].get_text(separator=" ", strip=True)
                break

        if job[key]:
            continue

        # Strategy B: any div.row
        for row in search_root.select("div.row"):
            cols = row.find_all("div", recursive=False)
            if len(cols) >= 2 and cols[0].get_text(strip=True).rstrip(":").strip().lower() == label.lower():
                job[key] = cols[1].get_text(separator=" ", strip=True)
                break

        if job[key]:
            continue

        # Strategy C: table rows
        for row in search_root.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if len(cells) >= 2 and cells[0].get_text(strip=True).rstrip(":").strip().lower() == label.lower():
                job[key] = cells[1].get_text(separator=" ", strip=True)
                break

        if job[key]:
            continue

        # Strategy D: text-node search — scoped to jobd only to avoid
        # picking up the label word from inside the free-text description.
        for node in jobd_root.find_all(string=re.compile(re.escape(label), re.I)):
            parent = node.parent
            nxt = parent.find_next_sibling()
            if nxt:
                val = nxt.get_text(separator=" ", strip=True)
                if val and val.lower() != label.lower():
                    job[key] = val
                    break
            parent_text = parent.get_text(strip=True)
            cleaned = re.sub(re.escape(label), "", parent_text, flags=re.I).strip().lstrip(":").strip()
            if cleaned:
                job[key] = cleaned
                break

        # Length guard: structured fields (industry, job type, etc.) are never
        # full sentences. Discard anything implausibly long.
        if job[key] and len(job[key]) > 80:
            job[key] = ""

    # Job Channel fallback — only used when the explicit "Gender" row is absent.
    # "Women Jobs" / "Male Jobs" are rozee.pk channel categories, not direct
    # employer statements, so we never let them override a Gender field value.
    if not job.get("gender_preference"):
        job_channel = ""
        jobd_root = search_root.find("div", class_="jobd") or search_root
        for row in jobd_root.select("div.row"):
            cols = row.find_all("div", recursive=False)
            if len(cols) >= 2 and cols[0].get_text(strip=True).rstrip(":").strip().lower() == "job channel":
                job_channel = cols[1].get_text(strip=True)
                break
        _CHANNEL_MAP = {
            "women jobs": "Female",
            "male jobs":  "Male",
            "men jobs":   "Male",
        }
        mapped = _CHANNEL_MAP.get(job_channel.lower(), "")
        if mapped:
            job["gender_preference"] = mapped

    return job


# ---------------------------------------------------------------------------
# rozee.pk internal API — fast job detail fetching (no clicking)
# ---------------------------------------------------------------------------

_JOB_DETAIL_API = "https://www.rozee.pk/services/job/jobDetail"


def _make_cf_session(driver) -> requests.Session:
    """Build a requests.Session seeded with the browser's CF clearance cookies."""
    sess = requests.Session()
    for cookie in driver.get_cookies():
        sess.cookies.set(cookie["name"], cookie["value"], domain=cookie.get("domain", ""))
    ua = driver.execute_script("return navigator.userAgent")
    sess.headers.update({"User-Agent": ua, "Referer": "https://www.rozee.pk/"})
    return sess


def _extract_jid(url: str) -> str:
    """Extract the numeric job ID from a rozee.pk card URL.

    Handles slug-style (/job/title-1234567), detail-style (/job/detail/1234567),
    and legacy .php permalinks (/company-title-jobs-1234567.php).
    """
    match = re.search(r"[/-](\d{6,})(?:\.php)?(?:[?#/]|$)", url)
    return match.group(1) if match else ""


def _extract_rztkn(page_source: str) -> str:
    """Extract the session CSRF token embedded in every rozee.pk listing page."""
    match = re.search(r'name="rzTkn"[^>]*value="([a-f0-9]{32,})"', page_source)
    if not match:
        match = re.search(r"var rzTkn\s*=\s*['\"]([a-f0-9]{32,})['\"]", page_source)
    return match.group(1) if match else ""


# Company slugs that belong to rozee itself rather than the advertising employer.
_HOST_ACCOUNT_SLUGS = {"naseeb-enterprise-inc"}


def _load_apresp(page_source: str):
    """Decode the ``var apResp = {...}`` listing JSON, or None if absent/broken."""
    match = re.search(r"var\s+apResp\s*=\s*", page_source)
    if not match:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(page_source, match.end())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _apresp_job_count(page_source: str):
    """
    Number of jobs the server embedded in apResp, or None when apResp is
    missing or has no jobs section. A page past the end of a category is
    served with apResp present but zero jobs, and its skeleton never hydrates.
    """
    data = _load_apresp(page_source)
    if data is None:
        return None
    jobs = (data.get("response") or {}).get("jobs")
    if not isinstance(jobs, dict):
        return 0 if isinstance(data.get("response"), dict) else None
    return sum(len(v) for v in jobs.values() if isinstance(v, list))


def _extract_listing_companies(page_source: str) -> dict:
    """
    Map job id -> {"company_url", "company_id"} from the ``var apResp = {...}``
    JSON every listing page embeds for client-side hydration.

    The current card markup links the company name to ``javascript:;``, so the
    profile URL is not in the HTML cards, but apResp carries ``companyLink``
    ("company/<slug>") and ``company_id`` for every job. Confidential
    employers (hideCompany == "Y") are skipped so they are never linked.
    """
    data = _load_apresp(page_source)
    if data is None:
        return {}
    jobs = (data.get("response") or {}).get("jobs") or {}
    out: dict = {}
    for bucket in jobs.values() if isinstance(jobs, dict) else []:
        for job in bucket if isinstance(bucket, list) else []:
            if not isinstance(job, dict) or job.get("hideCompany") == "Y":
                continue
            jid = str(job.get("jid") or "")
            link = job.get("companyLink") or (
                f"company/{job['companyPermaLink']}" if job.get("companyPermaLink") else ""
            )
            if jid and link:
                # companyLink is either "company/<slug>" or protocol-relative
                # "//www.rozee.pk/company/<slug>"; reduce both to the path.
                path = re.sub(r"^(?:https?:)?/*(?:www\.)?rozee\.pk/", "", link).lstrip("/")
                # Jobs imported from rozeegpt.ai are hosted under rozee's own
                # parent-company account and link to its profile, not to the
                # real employer's. Linking them would attach Naseeb's size and
                # industry to unrelated firms, so leave company_url blank.
                if path.rstrip("/").split("/")[-1] in _HOST_ACCOUNT_SLUGS:
                    continue
                out[jid] = {
                    "company_url": _normalize_url("/" + path),
                    "company_id": str(job.get("company_id") or ""),
                }
    return out


_card_meta_debug_saved: set = set()


def _extract_listing_jobs(page_source: str) -> dict:
    """
    Parse the server-rendered listing cards into usable job records.

    Rozee's private ``jobDetail`` endpoint is useful enrichment, but it is not
    a dependable collection boundary: it periodically returns 403 while the
    public listing page remains available.  The listing cards already contain
    the core research fields, so this parser is the durable baseline and API
    data is merged over it when available.

    Returns ``{normalized_url: job_dict}`` in page order.

    Anchors the search on each job link (h3.s-18 a) and walks up to the
    nearest card container, so skeleton placeholders (which have no link)
    are skipped and the company/location lookup is relative to the real card.

    Two markup generations are handled:
      - Legacy: <h2 class="cname"><a href="/company/...">Name</a><a class="jblk">
                  <span>City</span></a></h2>
      - Current (as of Jul 2026): <div class="cname"><bdi><a class="display-inline"
                  href="javascript:;">Name, </a><a class="display-inline">City</a>
                  <a class="display-inline">, Pakistan</a></bdi></div>
        — no company link (href is "javascript:;", a client-side handler), so
        company_url is unavailable in this generation. First fragment =
        company (strip trailing comma), remaining fragments joined = location.
        Confidential employers render the company fragment as a bare <span>
        ("Confidential, ") instead of an <a> — must include both tag types or
        the span is skipped and the city gets mistaken for the company.
    """
    soup = BeautifulSoup(page_source, "lxml")
    meta: dict = {}
    api_companies = _extract_listing_companies(page_source)
    links = soup.select("h3.s-18 a")
    for link in links:
        url = _normalize_url(link.get("href", ""))
        if not url:
            continue
        # Prefer the outer ``.job`` card so footer metadata is included. The
        # inner ``.jcont`` is only a fallback for older markup.
        container = link.find_parent(
            lambda tag: tag.name == "div" and "job" in (tag.get("class") or [])
        )
        if container is None:
            container = link.find_parent(
                lambda tag: tag.name == "div" and "jcont" in (tag.get("class") or [])
            )
        if container is None:
            container = link.parent

        company = company_url = location = ""

        cname_h2 = container.find("h2", class_="cname") if container else None
        if cname_h2:
            ca = cname_h2.select_one('a[href*="/company/"]')
            if ca:
                company = ca.get_text(strip=True).rstrip(",").strip()
                href = ca.get("href", "")
                company_url = _normalize_url(href)
            loc_spans = cname_h2.select("a.jblk span")
            location = ", ".join(s.get_text(strip=True) for s in loc_spans if s.get_text(strip=True))
            if not location:
                loc_links = cname_h2.select("a.jblk")
                location = ", ".join(s.get_text(strip=True) for s in loc_links if s.get_text(strip=True))

        if not company:
            cname_div = container.find("div", class_="cname") if container else None
            if cname_div:
                fragments = cname_div.find_all(["span", "a"])
                texts = [f.get_text(strip=True) for f in fragments if f.get_text(strip=True)]
                if texts:
                    company = texts[0].rstrip(",").strip()
                    # Concatenate (not space-join) — fragments like "Lahore"
                    # and ", Pakistan" already carry their own separators.
                    location = "".join(texts[1:]).strip().lstrip(",").strip()

        if not company_url and company != "Confidential":
            company_url = api_companies.get(_extract_jid(url), {}).get("company_url", "")

        title = link.get_text(" ", strip=True)
        description_el = container.select_one(".jbody bdi, .jbody") if container else None
        description = description_el.get_text(" ", strip=True) if description_el else ""

        def _data_title_text(*needles: str) -> str:
            if not container:
                return ""
            for element in container.select("[data-original-title]"):
                label = (element.get("data-original-title") or "").lower()
                if any(needle in label for needle in needles):
                    return element.get_text(" ", strip=True)
            return ""

        posted_date = _data_title_text("posted on", "posted")
        experience = _data_title_text("experience")
        salary = _data_title_text("salary")
        if not salary and container:
            salary_icon = container.select_one(".rz-salary, [class*='salary']")
            if salary_icon and salary_icon.parent:
                salary = salary_icon.parent.get_text(" ", strip=True)

        skills = []
        if container:
            for badge in container.select(".label, .skill"):
                value = badge.get_text(" ", strip=True)
                if value and value not in skills:
                    skills.append(value)

        searchable = f"{title} {description}"
        gender = _infer_explicit_gender(searchable)
        meta[url] = {
            "url": url,
            "title": title,
            "company": company,
            "company_url": company_url,
            "location": location,
            "description": description[:4000],
            "posted_date": posted_date,
            "experience_required": experience,
            "salary": salary,
            "skills": "; ".join(skills),
            "gender_preference": gender,
        }

    # One-time diagnostic: if we found cards but extracted NO company at all,
    # the markup changed — dump the page once per worker so we can fix selectors.
    if links and not any(m["company"] for m in meta.values()):
        worker = os.environ.get("JOBSCOPE_WORKER_ID", "0")
        if worker not in _card_meta_debug_saved:
            _card_meta_debug_saved.add(worker)
            try:
                dbg = Path("data/debug")
                dbg.mkdir(parents=True, exist_ok=True)
                (dbg / f"cardmeta_no_company_w{worker}.html").write_text(
                    page_source, encoding="utf-8"
                )
                logger.warning(
                    "card_meta: found %d cards but 0 companies — dumped HTML for inspection.",
                    len(links),
                )
            except Exception:
                pass
    return meta


def _extract_card_meta(page_source: str) -> dict:
    """Backward-compatible alias retained for tests and older callers."""
    return _extract_listing_jobs(page_source)


def _infer_explicit_gender(text: str) -> str:
    """Conservatively infer only explicit gender wording from a public card."""
    value = text or ""
    female = bool(re.search(r"\b(female|women|woman|lad(?:y|ies))\b", value, re.I))
    male = bool(re.search(r"\b(male|men|man|gentlemen)\b", value, re.I))
    if female and not male:
        return "Female"
    if male and not female:
        return "Male"
    if re.search(r"\b(no\s+gender\s+preference|any\s+gender|male\s*(?:or|/|&)\s*female)\b", value, re.I):
        return "No Preference"
    return "Unknown"


def _to_int(value) -> int:
    try:
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return 0


_ZERO_SALARY_RE = re.compile(r"^\s*PKR\.?\s*0\s*-\s*0\b", re.I)
_SHIFT_RE = re.compile(r"\bshift\b", re.I)


def _clean_job_fields(job: dict) -> dict:
    """Normalize values the listing card / detail API are known to garble."""
    salary = job.get("salary") or ""
    if _ZERO_SALARY_RE.match(salary):
        job["salary"] = ""

    job_type = job.get("job_type") or ""
    if job_type:
        job_type = re.sub(r"\s*/+\s*", " / ", job_type).strip(" /")
        # The API sometimes puts the roster ("First Shift (Day)") in the type
        # field; that value belongs in job_shift, not job_type.
        if _SHIFT_RE.search(job_type):
            if not job.get("job_shift"):
                job["job_shift"] = job_type
            job_type = ""
        job["job_type"] = job_type
    return job


def _parse_job_detail_api(sub: dict) -> dict:
    """Map a rozee.pk jobDetail API subDetail response to the internal job schema."""
    skills = "; ".join(
        s["skill"] for s in (sub.get("skillListing") or []) if s.get("skill")
    )
    salary_info = sub.get("salaryInfo") or {}
    salary = salary_info.get("salary", "")
    if not salary and sub.get("salary_range_from"):
        # The API sends "0" (a truthy string) when the employer hid the salary.
        frm = _to_int(sub["salary_range_from"])
        to  = _to_int(sub.get("salary_range_to")) or frm
        if frm:
            salary = f"PKR. {frm:,} - {to:,} /Month"

    # Job type: strip HTML from type_exact (e.g. "<a>Full Time</a>/<a>Permanent</a>").
    # The "/" between anchors is its own text node, so a "/" separator would
    # produce "Full Time///Permanent"; join with spaces and tidy the slashes.
    type_html = sub.get("type_exact") or sub.get("jbTypeDetail") or ""
    job_type = BeautifulSoup(type_html, "lxml").get_text(separator=" ", strip=True) if type_html else ""

    # Education: try multiple fields
    education = (sub.get("education") or "").strip()
    if not education:
        edu = sub.get("jobEducation")
        if isinstance(edu, dict):
            education = edu.get("label", "")
        elif isinstance(edu, str):
            education = edu.strip()
    if not education and sub.get("degreeTitle"):
        education = sub["degreeTitle"]

    company = "" if sub.get("hideCompany") == "Y" else ""  # filled from card meta
    if sub.get("hideCompany") == "Y":
        company = "Confidential"

    return {
        "title":              sub.get("title", ""),
        "company":            company,
        "company_url":        "",
        "location":           "",
        "salary":             salary,
        "gender_preference":  sub.get("gender", ""),
        "industry":           sub.get("industryName", ""),
        "functional_area":    (sub.get("otherDepartment") or "").strip(),
        "total_positions":    str(sub.get("TotalPositions", "")) if sub.get("TotalPositions") else "",
        "job_shift":          (sub.get("rosterName") or "").strip(),
        "job_type":           job_type,
        "career_level":       (sub.get("careerLevel") or "").strip(),
        "experience_required": (sub.get("req_experience") or sub.get("jobExperience") or "").strip(),
        "education_required": education,
        "apply_before":       (sub.get("applyBy") or "").strip(),
        "posted_date":        (sub.get("displayDate") or "").strip(),
        "description":        (sub.get("description") or "").strip()[:4000],
        "skills":             skills,
        "is_verified":        True if sub.get("isCompanyVerified") == "Y" else (False if sub.get("isCompanyVerified") == "N" else None),
    }


def _fetch_job_detail(jid: str, rztkn: str, cf_session: requests.Session, config: dict) -> dict:
    """POST to rozee.pk internal jobDetail API and return a parsed job dict."""
    timeout = config.get("source", {}).get("request_timeout", 30)
    max_retries = config.get("source", {}).get("detail_api", {}).get("max_retries", 1)
    delay = config.get("source", {}).get("page_delay", [1.5, 3.0])
    for attempt in range(max_retries):
        try:
            resp = cf_session.post(
                _JOB_DETAIL_API,
                data={"jid": jid, "uid": "", "rzTkn": rztkn},
                timeout=timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") != 200:
                logger.warning("jobDetail API code=%s for jid=%s", payload.get("code"), jid)
                return {}
            return _parse_job_detail_api(payload["subDetail"])
        except Exception as exc:
            logger.warning("jobDetail API attempt %d failed for jid=%s: %s", attempt + 1, jid, exc)
            if attempt < max_retries - 1:
                _pause(delay)
    return {}


# ---------------------------------------------------------------------------
# Listing page state detection
# ---------------------------------------------------------------------------
#
# rozee.pk listing pages arrive from the server as a skeleton (div.job shells
# full of `panel-effect` shimmer placeholders) and the real cards are injected
# by JavaScript afterwards. Reading the DOM too early sees ZERO cards on a
# page that actually has 20 — which the old code counted as "end of category"
# and marked the category complete with 0 jobs. These helpers make the three
# states explicit: cards rendered / genuinely empty / Cloudflare challenge.

def _page_state(driver) -> str:
    """Classify the current listing DOM without guessing that loading is empty."""
    try:
        title = (driver.title or "").lower()
    except Exception:
        return "no_cards"
    if "moment" in title or "checking" in title or "attention" in title:
        return "cf"
    try:
        if driver.find_elements(By.CSS_SELECTOR, "h3.s-18 a"):
            return "cards"
        if driver.find_elements(
            By.CSS_SELECTOR,
            ".panel-effect, .skeleton, [class*='skeleton'], [class*='shimmer']",
        ):
            # Skeletons never hydrate when the server sent zero jobs (page
            # past the end of a category). Report that as no_cards so the
            # confirmed-empty path ends the category instead of retrying it
            # as a loading timeout forever.
            try:
                source = driver.page_source
            except Exception:
                source = ""
            if source and _apresp_job_count(source) == 0:
                return "no_cards"
            return "loading"
    except Exception:
        pass
    return "no_cards"


def _wait_for_listing(driver, timeout: float = 25.0, cf_grace: float = 45.0) -> str:
    """
    Wait for a just-navigated listing page to settle.

    Returns:
        'cards' — job cards hydrated and present in the DOM
        'cf'    — Cloudflare challenge did not clear within cf_grace seconds
        'loading' — skeleton placeholders remained past the timeout
        'empty'   — no cards or loading placeholders remained after timeout
    """
    deadline = time.monotonic() + timeout
    cf_deadline = None
    while True:
        state = _page_state(driver)
        if state == "cards":
            return "cards"
        now = time.monotonic()
        if state == "cf":
            if cf_deadline is None:
                cf_deadline = now + cf_grace
                logger.info("Cloudflare challenge detected — waiting up to %.0fs to clear…", cf_grace)
            if now >= cf_deadline:
                return "cf"
        elif now >= deadline:
            return "loading" if state == "loading" else "empty"
        time.sleep(1.0)


def _no_next_page(driver) -> bool:
    """
    True when the rendered page tells us this is the last page of results:
    either no pagination widget at all (single-page category) or a pagination
    widget without a Next link. Errs toward False — the 2-consecutive-empty
    probe still terminates pagination if we can't tell.
    """
    try:
        pag = driver.find_elements(By.CSS_SELECTOR, "ul.pagination")
        if not pag:
            return True
        return not pag[0].find_elements(By.CSS_SELECTOR, "a.next")
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Driver factory
# ---------------------------------------------------------------------------

def create_driver(config: dict):
    """
    Create and return a configured undetected-chromedriver instance.

    The window is positioned off-screen so it never appears on the desktop
    (works on both macOS and Windows). The caller is responsible for
    calling driver.quit() when done.
    """
    import setuptools  # noqa: F401 — restores distutils shim on Python 3.13+
    import undetected_chromedriver as uc

    src = config.get("source", {})
    headless: bool = src.get("headless", False)
    show_browser: bool = src.get("show_browser", False)
    # None = let undetected_chromedriver auto-detect the installed Chrome.
    # A hardcoded pin breaks every worker the day Chrome auto-updates.
    version_main = src.get("chrome_version_main")

    def _build_options():
        # uc.ChromeOptions cannot be reused across Chrome() attempts
        options = uc.ChromeOptions()
        if headless:
            options.add_argument("--headless=new")
        if not show_browser:
            # Move window off-screen — invisible on macOS and Windows,
            # avoids headless detection by Cloudflare.
            options.add_argument("--window-position=-32000,-32000")
        vp = random.choice(VIEWPORTS)
        options.add_argument(f"--window-size={vp[0]},{vp[1]}")
        return options

    try:
        driver = uc.Chrome(options=_build_options(), use_subprocess=False,
                           version_main=version_main)
    except Exception as exc:
        # Version-mismatch recovery: parse the installed major from the error
        # ("Current browser version is 150.0.xxxx") and retry pinned to it.
        m = re.search(r"[Cc]urrent browser version is (\d+)", str(exc))
        if not m:
            raise
        detected = int(m.group(1))
        logger.warning(
            "chromedriver/Chrome version mismatch (%s) — retrying with version_main=%d",
            exc, detected,
        )
        driver = uc.Chrome(options=_build_options(), use_subprocess=False,
                           version_main=detected)

    logger.info(
        "Browser created (visible=%s, headless=%s)",
        show_browser, headless,
    )
    return driver


# ---------------------------------------------------------------------------
# Per-category scrape
# ---------------------------------------------------------------------------

def fetch_category(
    driver,
    config: dict,
    start_url: str,
    category: str,
    seen_urls: set,
    start_offset: int = 0,
    progress_callback: Optional[Callable[[int], None]] = None,
    store_callback: Optional[Callable[[list[dict]], Optional[set[str]]]] = None,
    category_update_callback: Optional[Callable[[list[tuple]], None]] = None,
    offset_callback: Optional[Callable[[int], None]] = None,
) -> dict:
    """
    Scrape a single category/URL with an already-open driver.

    Parameters
    ----------
    driver                   : active undetected_chromedriver instance
    config                   : full config.yaml dict
    start_url                : the category URL to scrape
    category                 : human-readable category name stored on each job row
    seen_urls                : durable dedup set; changed only after storage succeeds
    start_offset             : page offset to resume from (0 = start of category)
    progress_callback        : optional callable(n_collected)
    store_callback           : optional callable(batch) — crash-safe flush every batch;
                               may return the subset of URLs durably stored
    category_update_callback : optional callable(updates) — for cross-category dedup
    offset_callback          : optional callable(offset) — fired after each page
                               completes so the caller can checkpoint the offset

    Returns
    -------
    dict with keys:
        "jobs"      : list[dict] — empty when store_callback is used
        "completed" : bool — True if category ended naturally, False if stopped early
        "last_offset": int — last successfully processed offset
        "reason"    : str — 'completed' | 'max_jobs' | 'cf_blocked' |
                      'nav_failures' — lets the caller decide
                      between mark_complete / mark_failed / release
    """
    src = config.get("source", {})
    delay: list[float] = src.get("page_delay", [1.5, 3.0])
    max_jobs: Optional[int] = src.get("max_jobs")
    jobs_per_page: int = src.get("jobs_per_page", 20)
    max_retries: int = src.get("max_retries", 3)
    batch_size: int = config.get("supabase", {}).get("batch_size", 10)
    detail_cfg = src.get("detail_api", {})
    detail_api_enabled = bool(detail_cfg.get("enabled", True))
    max_detail_failures = max(1, int(detail_cfg.get("max_consecutive_failures", 3)))

    results: list[dict] = []
    pending_flush: list[dict] = []
    pending_cat_updates: list[tuple] = []
    session_urls = set(seen_urls)
    collected_count = 0
    detail_api_failures = 0
    listing_fallbacks = 0
    consecutive_detail_failures = 0
    detail_api_disabled = not detail_api_enabled
    completed_naturally = False
    reason = "stopped"
    offset = start_offset

    rztkn = ""
    cf_session = _make_cf_session(driver)
    cf_refreshes = 0
    MAX_CF_REFRESH = 2
    empty_debug_saved = False
    listing_timeout = float(src.get("listing_timeout", 30))
    loading_retries = max(0, int(src.get("loading_retries", 2)))
    loading_backoff = src.get("loading_backoff", [10, 20])

    logger.info("fetch_category: %s  →  %s (start_offset=%d)", category, start_url, start_offset)

    def _seed_session() -> None:
        """Refresh the CSRF token + CF cookie session from the current page."""
        nonlocal rztkn, cf_session
        tkn = _extract_rztkn(driver.page_source)
        if tkn:
            rztkn = tkn
        cf_session = _make_cf_session(driver)

    def _flush_jobs() -> None:
        """Persist a batch, then and only then publish its URLs as seen."""
        nonlocal pending_flush
        if not pending_flush or not store_callback:
            return
        batch = pending_flush.copy()
        try:
            stored_urls = store_callback(batch)
        except Exception:
            # These records were not durably stored. Allow a later retry in
            # this process instead of poisoning the dedup set.
            for pending_job in batch:
                session_urls.discard(pending_job.get("url", ""))
            raise
        # A callback may return the subset that passed its quality filter. If
        # it returns None, retain compatibility with callbacks that persist
        # the full batch.
        durable_urls = (
            {url for url in stored_urls if url}
            if stored_urls is not None
            else {job.get("url") for job in batch if job.get("url")}
        )
        seen_urls.update(durable_urls)
        pending_flush = []

    def _settle_page(url: str) -> str:
        """
        Wait for the just-navigated listing page to settle.

        Returns 'cards' | 'empty' | 'cf_blocked' | 'loading_timeout'.

        - Cloudflare challenges get up to MAX_CF_REFRESH homepage round-trips
          per category before we give up ('cf_blocked'). A CF page is NEVER
          reported as 'empty' — that used to mark half-scraped categories
          as complete.
        - 'empty' is only returned after the page had a full hydration wait
          AND one same-URL reload confirmed there are really no cards.
        """
        nonlocal cf_refreshes
        retried_empty = False
        loading_attempt = 0
        while True:
            state = _wait_for_listing(driver, timeout=listing_timeout)
            if state == "cards":
                _seed_session()
                return "cards"
            if state == "cf":
                if cf_refreshes >= MAX_CF_REFRESH:
                    return "cf_blocked"
                cf_refreshes += 1
                logger.warning(
                    "CF challenge did not clear — homepage refresh %d/%d.",
                    cf_refreshes, MAX_CF_REFRESH,
                )
                try:
                    driver.get("https://www.rozee.pk/")
                    _wait_for_listing(driver, timeout=8.0)
                    driver.get(url)
                except Exception as exc:
                    logger.warning("CF refresh navigation failed: %s", exc)
                continue
            if state == "loading":
                if loading_attempt >= loading_retries:
                    logger.error(
                        "Listing skeletons persisted after %d retries: %s",
                        loading_attempt, url,
                    )
                    return "loading_timeout"
                wait_index = min(loading_attempt, len(loading_backoff) - 1)
                wait_seconds = float(loading_backoff[wait_index]) if loading_backoff else 10.0
                loading_attempt += 1
                logger.warning(
                    "Listing remained in skeleton state — backoff %.0fs then reload %d/%d: %s",
                    wait_seconds, loading_attempt, loading_retries, url,
                )
                time.sleep(wait_seconds)
                try:
                    driver.refresh()
                except Exception:
                    driver.get(url)
                continue
            # state == 'empty' — confirm with one reload before believing it
            if retried_empty:
                _seed_session()
                return "empty"
            retried_empty = True
            logger.info("No cards after hydration wait — reloading once to confirm: %s", url)
            try:
                driver.refresh()
            except Exception:
                try:
                    driver.get(url)
                except Exception:
                    pass

    # Initial navigation — navigate directly to the resume offset if set
    initial_url = start_url if start_offset == 0 else _build_paginated_url(start_url, start_offset)
    for attempt in range(max_retries):
        try:
            driver.get(initial_url)
            break
        except Exception as exc:
            logger.warning("Initial nav failed attempt %d: %s", attempt + 1, exc)
            if attempt == max_retries - 1:
                logger.error("All %d initial nav attempts failed — skipping category.", max_retries)
                raise
            time.sleep(5)

    page_state = _settle_page(initial_url)
    if page_state == "cf_blocked":
        logger.error(
            "CF block could not be cleared for category '%s' — skipping. "
            "Will be retried on next run.",
            category,
        )
        return {"jobs": results, "completed": False, "last_offset": offset,
                "reason": "cf_blocked"}
    if page_state == "loading_timeout":
        debug_path = _debug_page_path(category)
        try:
            Path(debug_path).write_text(driver.page_source, encoding="utf-8")
        except OSError:
            pass
        logger.error("Listing never hydrated for '%s' — saved %s", category, debug_path)
        return {"jobs": results, "completed": False, "last_offset": offset,
                "reason": "loading_timeout"}

    if rztkn:
        logger.info("rzTkn extracted — detail enrichment is available.")
    else:
        detail_api_disabled = True
        logger.warning("rzTkn missing — continuing with server-rendered listing data.")

    consecutive_nav_fail = 0
    consecutive_empty = 0
    first_iteration = True  # initial page already loaded above

    while True:
        if max_jobs and collected_count >= max_jobs:
            logger.info("Reached max_jobs=%d, stopping.", max_jobs)
            reason = "max_jobs"
            break

        # Navigate to the next page — skip on the very first iteration since
        # we already loaded (and settled) the initial URL above.
        if first_iteration:
            first_iteration = False
        else:
            page_url = _build_paginated_url(start_url, offset)
            logger.info("Page offset %d: %s", offset, page_url)
            nav_ok = False
            for attempt in range(max_retries):
                try:
                    driver.get(page_url)
                    nav_ok = True
                    break
                except Exception as exc:
                    logger.warning("Nav failed offset %d attempt %d: %s", offset, attempt + 1, exc)
                    time.sleep(3)
            if not nav_ok:
                consecutive_nav_fail += 1
                if consecutive_nav_fail >= 3:
                    logger.warning("3 consecutive navigation failures — stopping category.")
                    reason = "nav_failures"
                    break
                offset += jobs_per_page
                continue
            consecutive_nav_fail = 0

            page_state = _settle_page(page_url)
            if page_state == "cf_blocked":
                logger.error(
                    "CF block mid-category '%s' at offset %d — stopping early "
                    "(will resume from saved offset).",
                    category, offset,
                )
                reason = "cf_blocked"
                break
            if page_state == "loading_timeout":
                debug_path = _debug_page_path(category)
                try:
                    Path(debug_path).write_text(driver.page_source, encoding="utf-8")
                except OSError:
                    pass
                logger.error(
                    "Listing never hydrated for '%s' at offset %d — stopping for retry.",
                    category, offset,
                )
                reason = "loading_timeout"
                break

        if page_state == "empty":
            # Rendered/settled page with genuinely no cards. One is usually the
            # end of results; require two in a row as a safety margin.
            if not empty_debug_saved:
                empty_debug_saved = True
                debug_path = _debug_page_path(category)
                logger.info("Empty page at offset %d — saving %s", offset, debug_path)
                try:
                    with open(debug_path, "w", encoding="utf-8") as f:
                        f.write(driver.page_source)
                except OSError:
                    pass
            consecutive_empty += 1
            if consecutive_empty >= 2:
                logger.info("2 consecutive empty pages — end of category results.")
                completed_naturally = True
                reason = "completed"
                break
            offset += jobs_per_page
            _pause(delay)
            continue
        consecutive_empty = 0

        # Parse the public, server-rendered cards first. This is also our
        # fallback whenever the detail endpoint rejects requests.
        listing_jobs = _extract_listing_jobs(driver.page_source)
        card_urls = list(listing_jobs)
        logger.info("Offset %d — %d card URLs collected", offset, len(card_urls))

        for url in card_urls:
            if max_jobs and collected_count >= max_jobs:
                break

            if url in seen_urls:
                if category_update_callback and url and category:
                    pending_cat_updates.append((url, category))
                    if len(pending_cat_updates) >= batch_size:
                        category_update_callback(pending_cat_updates.copy())
                        pending_cat_updates.clear()
                continue

            # Duplicate within this run/page, but not yet part of the durable
            # database snapshot. Do not emit a category update for it.
            if url in session_urls:
                continue

            jid = _extract_jid(url)
            if not jid:
                logger.warning("Could not extract jid from %s — skipping", url)
                continue

            listing_job = listing_jobs.get(url, {})
            api_job: dict = {}
            if not detail_api_disabled and rztkn:
                api_job = _fetch_job_detail(jid, rztkn, cf_session, config)
                if api_job.get("title"):
                    consecutive_detail_failures = 0
                else:
                    detail_api_failures += 1
                    consecutive_detail_failures += 1
                    if consecutive_detail_failures >= max_detail_failures:
                        detail_api_disabled = True
                        logger.warning(
                            "Detail API failed %d times consecutively; using listing-only "
                            "mode for the rest of '%s'.",
                            consecutive_detail_failures, category,
                        )

            # Start with the reliable listing fields, then overlay non-empty
            # API values. This prevents blank API fields from erasing useful
            # public-card content.
            job = dict(listing_job)
            for key, value in api_job.items():
                if value not in (None, "", []):
                    job[key] = value
            if not api_job.get("title"):
                listing_fallbacks += 1

            if not job.get("title"):
                logger.warning("Card had no usable title for jid=%s — skipping", jid)
                continue

            _clean_job_fields(job)
            session_urls.add(url)
            job["url"] = url
            job["category"] = category
            job["scraped_at"] = datetime.now(timezone.utc).isoformat()
            if not job.get("industry"):
                job["industry"] = category

            collected_count += 1
            if not store_callback:
                results.append(job)
            logger.info(
                "[cat:%s +%d] %s | Gender: %s | Salary: %s",
                category, collected_count,
                job.get("title", "?"),
                job.get("gender_preference", "?"),
                job.get("salary", "?"),
            )

            if progress_callback:
                progress_callback(collected_count)

            if store_callback:
                pending_flush.append(job)
                if len(pending_flush) >= batch_size:
                    _flush_jobs()

            _pause(delay)

        logger.info("Offset %d complete — %d jobs this category so far", offset, collected_count)

        if offset_callback:
            offset_callback(offset)

        # Deterministic end-of-category: the rendered pagination widget has no
        # Next link (or no pagination at all — single-page category). Saves a
        # beyond-the-end probe per category and can't be fooled by partial
        # pages (rozee shows Next whenever more pages exist).
        if card_urls and _no_next_page(driver):
            logger.info("Pagination shows no next page — end of category results.")
            completed_naturally = True
            reason = "completed"
            break

        offset += jobs_per_page
        _pause(delay)

    # Flush remaining batches
    if store_callback and pending_flush:
        _flush_jobs()

    if category_update_callback and pending_cat_updates:
        category_update_callback(pending_cat_updates.copy())
        pending_cat_updates.clear()

    if completed_naturally and reason == "stopped":
        reason = "completed"

    last_offset = max(0, offset if reason == "max_jobs" else offset - jobs_per_page)
    logger.info(
        "fetch_category done: %s — %d jobs collected, %d listing fallbacks, "
        "%d detail API failures (completed=%s, reason=%s, last_offset=%d)",
        category, collected_count, listing_fallbacks, detail_api_failures,
        completed_naturally, reason, last_offset,
    )
    return {
        "jobs":        results,
        "completed":   completed_naturally,
        "last_offset": last_offset,
        "reason":      reason,
        "collected":   collected_count,
        "listing_fallbacks": listing_fallbacks,
        "detail_api_failures": detail_api_failures,
    }


# ---------------------------------------------------------------------------
# Legacy wrapper (single-URL mode, creates + closes its own driver)
# ---------------------------------------------------------------------------

def fetch(
    config: dict,
    seen_urls: set,
    progress_callback: Optional[Callable[[int], None]] = None,
) -> list[dict]:
    """
    Backward-compatible single-URL scrape.
    Creates its own driver, scrapes start_url from config, closes driver.
    """
    src = config.get("source", {})
    start_url: str = src.get("start_url", "https://www.rozee.pk/job/jsearch/q/all")

    driver = create_driver(config)
    try:
        result = fetch_category(
            driver=driver,
            config=config,
            start_url=start_url,
            category="",
            seen_urls=seen_urls,
            progress_callback=progress_callback,
        )
        return result["jobs"]
    except Exception as exc:
        logger.exception("Fatal error in rozee.fetch: %s", exc)
        return []
    finally:
        driver.quit()
        driver = None  # prevent undetected_chromedriver __del__ from re-quitting on Windows
        logger.info("Browser closed.")
