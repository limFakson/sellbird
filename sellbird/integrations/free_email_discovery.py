"""Free, evidence-backed public email discovery (no paid API required).

Instead of guessing ``first.last@domain.com`` when a company's team page
lists names without addresses, this module looks for addresses that the
company or its engineers have actually published in public places:

1. **GitHub public orgs & commit metadata** — checks any ``github.com/<org>``
   linked from the company's own site (or a GitHub org matching the domain
   stem whose ``blog`` URL points to the company's domain). Public push
   events and member profiles often carry real ``@domain`` work addresses
   used by founders and engineers. Respects ``GITHUB_TOKEN`` if set in the
   environment (5,000 req/hr) and degrades cleanly on unauthenticated rate
   limits (60 req/hr).
2. **Public web mentions** — one lightweight DuckDuckGo HTML query for
   ``"@domain"`` to pick up ``@domain`` addresses published in press
   releases, speaker bios, podcasts, docs, or partner directories.

Every returned address is strictly scoped to ``domain`` (or a subdomain)
and filtered against noreply/bot/placeholder addresses.
"""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import httpx

logger = logging.getLogger("sellbird.free_email_discovery")

GITHUB_API = "https://api.github.com"
SERPER_API = "https://google.serper.dev/search"
DDG_HTML = "https://html.duckduckgo.com/html/"
HTTP_TIMEOUT = 8.0

_GITHUB_RESERVED = frozenset({
    "about", "apps", "blog", "collections", "contact", "customer-stories",
    "enterprise", "events", "explore", "features", "issues", "join", "login",
    "marketplace", "new", "notifications", "orgs", "pricing", "pulls",
    "search", "security", "settings", "signup", "site", "sponsors", "team",
    "topics", "trending", "users",
})

_GITHUB_LINK_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9\-]{0,37}[A-Za-z0-9])?)",
    re.IGNORECASE,
)

_EMAIL_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b"
)

_LINKEDIN_PROFILE_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+",
    re.IGNORECASE,
)
_SOCIAL_PROFILE_RE = re.compile(
    r"https?://(?:www\.)?(?:instagram\.com|facebook\.com)/[A-Za-z0-9._\-]+",
    re.IGNORECASE,
)
_GENERIC_INBOX_LOCALS = frozenset({
    "info", "hello", "hi", "contact", "sales", "support", "help", "admin",
    "office", "team", "general", "enquiries", "inquiries", "mail", "press",
    "media", "marketing", "billing", "hr", "careers", "jobs", "legal",
    "privacy", "security", "feedback", "service", "services", "customerservice",
})

_LINKEDIN_TITLE_RE = re.compile(
    r"<a[^>]+class=[\"'][^\"']*result__a[^\"']*[\"'][^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_EXEC_TITLE_RE = re.compile(
    r"\b(co-?founder|founder|ceo|chief executive|cto|chief technology|"
    r"vp of engineering|vp engineering|head of product|head of growth|"
    r"vp of marketing|managing director|president|owner)\b",
    re.IGNORECASE,
)

_IGNORED_LOCALS = frozenset({
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "postmaster", "abuse", "dependabot", "renovate", "github-actions",
    "bot", "example", "test", "user", "name", "email", "yourname",
    "firstname.lastname", "first.last", "john.doe", "jane.doe",
})

_PUBLIC_MAIL_PROVIDERS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk",
    "outlook.com", "hotmail.com", "live.com", "icloud.com", "me.com",
    "proton.me", "protonmail.com", "aol.com", "zoho.com", "gmx.com",
})

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _norm_domain(domain: str) -> str:
    d = (domain or "").strip().lower()
    if "://" in d:
        d = urlparse(d).hostname or ""
    d = d.split("/")[0].split(":")[0]
    return d.removeprefix("www.")


def _matches_domain(email: str, domain: str) -> bool:
    email = (email or "").strip().lower()
    if "@" not in email:
        return False
    local, _, host = email.partition("@")
    if not local or not host:
        return False
    if local in _IGNORED_LOCALS or local.endswith("[bot]") or "noreply" in local:
        return False
    if "users.noreply.github.com" in host:
        return False
    host = host.removeprefix("www.")
    return host == domain or host.endswith("." + domain)


def _matches_person_email(
    email: str,
    domain: str,
    first_name: str = "",
    last_name: str = "",
    company_name: str = "",
) -> bool:
    """True when ``email`` belongs to ``domain`` OR is a major commercial
    mailbox (gmail/yahoo/outlook/icloud/proton/etc.) whose local part clearly
    matches the person's name or company/domain stem."""
    if _matches_domain(email, domain):
        return True
    email = (email or "").strip().lower()
    if "@" not in email:
        return False
    local, _, host = email.partition("@")
    host = host.removeprefix("www.")
    if host not in _PUBLIC_MAIL_PROVIDERS:
        return False
    if not local or local in _IGNORED_LOCALS or "noreply" in local:
        return False
    local_alnum = re.sub(r"[^a-z0-9]", "", local)
    if len(local_alnum) < 3:
        return False

    tokens = []
    for raw in (first_name, last_name, domain.split(".")[0]):
        tok = re.sub(r"[^a-z0-9]", "", (raw or "").lower())
        if len(tok) >= 3:
            tokens.append(tok)
    for word in re.findall(r"[a-z0-9]{4,}", (company_name or "").lower()):
        if word not in ("inc", "llc", "ltd", "corp", "company", "software", "labs", "tech", "group"):
            tokens.append(word)

    return any(tok in local_alnum for tok in tokens)


def extract_github_orgs(pages: list[tuple[str, str]] | None) -> list[str]:
    """Return unique GitHub org/user slugs linked from the company's HTML pages."""
    orgs: list[str] = []
    seen: set[str] = set()
    for _, html in pages or []:
        if not html:
            continue
        for m in _GITHUB_LINK_RE.finditer(html):
            slug = m.group(1).strip()
            low = slug.lower()
            if low in _GITHUB_RESERVED or low in seen:
                continue
            seen.add(low)
            orgs.append(slug)
            if len(orgs) >= 3:
                return orgs
    return orgs


def _blog_matches_domain(blog_url: str, domain: str) -> bool:
    if not blog_url:
        return False
    url = blog_url.strip()
    if "://" not in url:
        url = "https://" + url
    host = _norm_domain(url)
    return bool(host) and (host == domain or host.endswith("." + domain))


def _emails_from_github_events(events: list, domain: str) -> list[str]:
    found: list[str] = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") or {}
        for commit in payload.get("commits") or []:
            if not isinstance(commit, dict):
                continue
            author = commit.get("author") or {}
            email = (author.get("email") or "").strip().lower()
            if _matches_domain(email, domain) and email not in found:
                found.append(email)
    return found


async def discover_github_emails(
    domain: str,
    pages: list[tuple[str, str]] | None = None,
    github_token: str = "",
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Find real ``@domain`` addresses from the company's public GitHub org.

    Checks orgs explicitly linked from the company's website first; if none
    are linked, tries the domain stem only when the GitHub org's ``blog``
    field points back to ``domain`` (preventing false matches on unrelated
    orgs with the same name).
    """
    domain = _norm_domain(domain)
    if not domain:
        return []

    token = (github_token or os.environ.get("GITHUB_TOKEN", "")).strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "sellbird-scout",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    linked_orgs = extract_github_orgs(pages)
    stem = domain.split(".")[0]
    candidates: list[tuple[str, bool]] = [(slug, True) for slug in linked_orgs]
    if stem and len(stem) >= 3 and stem.lower() not in {s.lower() for s in linked_orgs}:
        candidates.append((stem, False))

    found: list[str] = []
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True)

    try:
        for slug, from_site in candidates:
            try:
                r = await client.get(f"{GITHUB_API}/orgs/{slug}", headers=headers)
            except Exception as e:
                logger.debug(f"GitHub org lookup failed for {slug}: {e}")
                continue
            if r.status_code in (403, 429):
                logger.debug("GitHub API rate limit reached; skipping remaining orgs.")
                break
            if r.status_code != 200:
                continue

            org_data = r.json() if r.content else {}
            if not isinstance(org_data, dict):
                continue
            # Unlinked stem guesses must verify via the org's own blog/email
            org_email = (org_data.get("email") or "").strip().lower()
            blog_ok = _blog_matches_domain(org_data.get("blog") or "", domain)
            email_ok = _matches_domain(org_email, domain)
            if not from_site and not (blog_ok or email_ok):
                continue

            if email_ok and org_email not in found:
                found.append(org_email)

            # Public org events often carry PushEvent commit author emails
            try:
                ev_r = await client.get(
                    f"{GITHUB_API}/orgs/{slug}/events",
                    params={"per_page": 30},
                    headers=headers,
                )
                if ev_r.status_code == 200:
                    for addr in _emails_from_github_events(ev_r.json(), domain):
                        if addr not in found:
                            found.append(addr)
                elif ev_r.status_code in (403, 429):
                    break
            except Exception as e:
                logger.debug(f"GitHub org events failed for {slug}: {e}")

            # Fallback to recent commits on top 2 pushed public repos when
            # events didn't yield a personal @domain address.
            if not any(_is_personal_email(a) for a in found):
                try:
                    repos_r = await client.get(
                        f"{GITHUB_API}/orgs/{slug}/repos",
                        params={"sort": "pushed", "per_page": 2},
                        headers=headers,
                    )
                    if repos_r.status_code == 200 and isinstance(repos_r.json(), list):
                        for repo in repos_r.json()[:2]:
                            rname = repo.get("name") if isinstance(repo, dict) else ""
                            if not rname:
                                continue
                            cm_r = await client.get(
                                f"{GITHUB_API}/repos/{slug}/{rname}/commits",
                                params={"per_page": 10},
                                headers=headers,
                            )
                            if cm_r.status_code == 200 and isinstance(cm_r.json(), list):
                                for cm in cm_r.json():
                                    author = ((cm.get("commit") or {}).get("author") or {}) if isinstance(cm, dict) else {}
                                    email = (author.get("email") or "").strip().lower()
                                    if _matches_domain(email, domain) and email not in found:
                                        found.append(email)
                            elif cm_r.status_code in (403, 429):
                                break
                    elif repos_r.status_code in (403, 429):
                        break
                except Exception as e:
                    logger.debug(f"GitHub repo commits failed for {slug}: {e}")

            if any(_is_personal_email(a) for a in found):
                break
    finally:
        if owns_client:
            await client.aclose()

    return found


_DDG_UDDG_RE = re.compile(r'uddg=([^&"\']+)', re.IGNORECASE)


def _is_personal_email(email: str) -> bool:
    local = (email or "").strip().lower().partition("@")[0]
    return bool(local) and local not in _GENERIC_INBOX_LOCALS and local not in _IGNORED_LOCALS


def _clean_company_hint(company_name: str, domain: str) -> str:
    """Short, searchable company name (strips SEO taglines like ' | AI Dev Co')."""
    raw = (company_name or "").strip()
    if raw:
        raw = re.split(r"\s*[|–—:]\s*|\s+-\s+", raw, maxsplit=1)[0].strip()
        raw = re.sub(r"[™®©]", "", raw).strip()
        if 2 <= len(raw) <= 45:
            return raw
    return _norm_domain(domain).split(".")[0]


def parse_linkedin_people_from_ddg(
    html: str, company_name: str, domain: str
) -> list[dict]:
    """Extract decision-maker (CEO/Founder/CTO) records from DDG LinkedIn results."""
    from html import unescape
    from sellbird.collectors import people as people_mod

    hint = _clean_company_hint(company_name, domain).lower()
    stem = _norm_domain(domain).split(".")[0].lower()
    people: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for m in _LINKEDIN_TITLE_RE.finditer(html or ""):
        raw_href, raw_title = m.group(1), m.group(2)
        uddg = _DDG_UDDG_RE.search(raw_href)
        href = unescape(unquote(uddg.group(1))) if uddg else unescape(raw_href)
        if not _LINKEDIN_PROFILE_RE.match(href):
            continue
        li_url = _LINKEDIN_PROFILE_RE.match(href).group(0).rstrip("/")
        title_text = re.sub(r"\s+", " ", unescape(_TAG_RE.sub("", raw_title))).strip()
        # Strip trailing "| LinkedIn" or "- LinkedIn"
        title_text = re.sub(r"\s*[|–—-]\s*LinkedIn\s*$", "", title_text, flags=re.IGNORECASE).strip()
        if not title_text:
            continue

        # Typical LinkedIn title: "Jane Doe - Co-Founder & CEO - Acme"
        parts = [p.strip() for p in re.split(r"\s+[–—-]\s+|\s*\|\s*", title_text) if p.strip()]
        if len(parts) < 2:
            continue
        name_part = parts[0]
        rest = " - ".join(parts[1:])
        rest_low = rest.lower()
        # Must mention an executive role AND reference the company or domain stem
        if not _EXEC_TITLE_RE.search(rest):
            continue
        if hint not in rest_low and (len(stem) < 3 or stem not in rest_low):
            continue

        split = people_mod.split_person_name(name_part)
        if not split:
            continue
        first, last = split
        key = (first.lower(), last.lower())
        if key in seen:
            continue
        seen.add(key)

        role_match = _EXEC_TITLE_RE.search(rest)
        role = parts[1][:120] if _EXEC_TITLE_RE.search(parts[1]) else (role_match.group(0) if role_match else "Founder")
        owner = bool(re.search(r"\b(founder|ceo|owner|chief executive)\b", role, re.IGNORECASE))
        people.append({
            "first_name": first,
            "last_name": last,
            "title": role,
            "owner": owner,
            "rank": 10 if owner else 7,
            "source": "linkedin_web_discovery",
            "evidence": f"{first} {last} — {rest}"[:240],
            "evidence_url": li_url,
            "linkedin_url": li_url,
        })
        if len(people) >= 3:
            break
    return people


async def discover_decision_makers_via_web(
    company_name: str,
    domain: str,
    client: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Find CEO/Founder/CTO names + LinkedIn URLs when a company site has no team page."""
    domain = _norm_domain(domain)
    hint = _clean_company_hint(company_name, domain)
    if not hint or len(hint) < 2:
        return []

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True)
    try:
        q = f'"{hint}" (CEO OR Founder OR "Co-Founder" OR CTO) site:linkedin.com/in'
        html = await _ddg_search_html(q, client)
        return parse_linkedin_people_from_ddg(html, company_name, domain)
    finally:
        if owns_client:
            await client.aclose()


async def _ddg_search_html(query: str, client: httpx.AsyncClient) -> str:
    """Search public web results: uses Serper JSON API when SERPER_API_KEY
    is configured (reliable, 2,500 free Google queries), else falls back to
    DuckDuckGo public HTML."""
    serper_key = os.environ.get("SERPER_API_KEY", "").strip()
    if serper_key:
        try:
            r = await client.post(
                SERPER_API,
                headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                json={"q": query, "num": 10},
            )
            if r.status_code == 200:
                data = r.json()
                parts = []
                for item in data.get("organic") or []:
                    link = item.get("link") or ""
                    title = item.get("title") or ""
                    snippet = item.get("snippet") or ""
                    parts.append(
                        f'<a class="result__a" href="{link}">{title}</a>'
                        f'<div class="result__snippet">{snippet}</div>'
                    )
                if parts:
                    return "\n".join(parts)
        except Exception as e:
            logger.debug(f"Serper search failed for {query!r}: {e}")

    try:
        r = await client.get(
            f"{DDG_HTML}?q={quote_plus(query)}",
            headers={"User-Agent": _USER_AGENT},
        )
        if r.status_code == 200 and r.text:
            return r.text
    except Exception as e:
        logger.debug(f"DuckDuckGo lookup failed for {query!r}: {e}")
    return ""


def _extract_social_urls(html: str) -> tuple[str, list[str]]:
    """Pull LinkedIn, Instagram, and Facebook profile URLs from DDG HTML."""
    # DDG wraps outbound links in /l/?uddg=<url-encoded-target>
    decoded_chunks = [html]
    for m in _DDG_UDDG_RE.finditer(html):
        decoded_chunks.append(unquote(m.group(1)))
    blob = "\n".join(decoded_chunks)

    linkedin_url = ""
    social_urls: list[str] = []
    for m in _LINKEDIN_PROFILE_RE.finditer(blob):
        url = m.group(0).rstrip("/")
        if not linkedin_url:
            linkedin_url = url
        if url not in social_urls:
            social_urls.append(url)
    for m in _SOCIAL_PROFILE_RE.finditer(blob):
        url = m.group(0).rstrip("/")
        low = url.lower()
        if any(skip in low for skip in ("/p/", "/reel/", "/explore", "/sharer", "/login", "/help")):
            continue
        if url not in social_urls:
            social_urls.append(url)
    return linkedin_url, social_urls[:5]


async def discover_web_emails(
    domain: str,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Find ``@domain`` addresses appearing in public DuckDuckGo search snippets."""
    domain = _norm_domain(domain)
    if not domain:
        return []

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True)

    found: list[str] = []
    try:
        html = await _ddg_search_html(f'"@{domain}"', client)
        for m in _EMAIL_RE.finditer(html):
            addr = m.group(1).strip().lower()
            if _matches_domain(addr, domain) and addr not in found:
                found.append(addr)
    finally:
        if owns_client:
            await client.aclose()

    return found


async def discover_person_web_and_social(
    first_name: str,
    last_name: str,
    domain: str,
    company_name: str = "",
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Search public web & social snippets (LinkedIn, Instagram, Facebook) for a person.

    1. Searches DuckDuckGo for ``"First Last" "@domain"`` to catch emails
       published in bios, press releases, podcasts, or docs.
    2. If no ``@domain`` email is found, searches public indexed snippets on
       LinkedIn, Instagram, and Facebook for ``"First Last" "<company>"`` —
       picking up any ``@domain`` email printed in a public bio/about snippet
       plus any LinkedIn / Instagram / Facebook profile URL without hitting
       login walls or anti-bot gates.

    Returns ``{"emails": list[str], "linkedin_url": str, "social_urls": list[str]}``.
    """
    domain = _norm_domain(domain)
    full_name = f"{(first_name or '').strip()} {(last_name or '').strip()}".strip()
    if not full_name or not domain:
        return {"emails": [], "linkedin_url": "", "social_urls": []}

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True)

    emails: list[str] = []
    personal_emails: list[str] = []
    linkedin_url = ""
    social_urls: list[str] = []
    org_hint = (company_name or domain.split(".")[0]).strip()

    def _collect_emails(html_blob: str):
        for m in _EMAIL_RE.finditer(html_blob):
            addr = m.group(1).strip().lower()
            if _matches_domain(addr, domain):
                if addr not in emails:
                    emails.append(addr)
            elif _matches_person_email(addr, domain, first_name, last_name, company_name):
                if addr not in personal_emails:
                    personal_emails.append(addr)

    try:
        # Pass 1: direct person + @domain web search
        html1 = await _ddg_search_html(f'"{full_name}" "@{domain}"', client)
        _collect_emails(html1)
        li1, soc1 = _extract_social_urls(html1)
        if li1:
            linkedin_url = li1
        for u in soc1:
            if u not in social_urls:
                social_urls.append(u)

        # Pass 2: social & bio snippets (LinkedIn / Instagram / Facebook / contact)
        # Accepts both @domain and matched commercial emails (gmail/yahoo/outlook/etc.)
        if not emails and not personal_emails:
            hint = _clean_company_hint(org_hint, domain)
            social_q = (
                f'"{full_name}" "{hint}" '
                f'(email OR "@gmail.com" OR site:linkedin.com/in OR site:instagram.com OR site:facebook.com)'
            )
            html2 = await _ddg_search_html(social_q, client)
            _collect_emails(html2)
            li2, soc2 = _extract_social_urls(html2)
            if li2 and not linkedin_url:
                linkedin_url = li2
            for u in soc2:
                if u not in social_urls:
                    social_urls.append(u)
    finally:
        if owns_client:
            await client.aclose()

    return {
        "emails": emails,
        "personal_emails": personal_emails,
        "linkedin_url": linkedin_url,
        "social_urls": social_urls[:5],
    }


async def discover_public_emails(
    domain: str,
    pages: list[tuple[str, str]] | None = None,
    people: list[dict] | None = None,
    company_name: str = "",
    github_token: str = "",
    allow_web: bool = True,
    max_person_lookups: int = 3,
) -> tuple[list[str], dict[tuple[str, str], dict]]:
    """Combine free public sources (GitHub + web + social snippets) for ``@domain``.

    Generic inboxes (``info@``, ``sales@``) never short-circuit per-person
    lookups, so named decision-makers (CEO/Founder/CTO) still get searched
    for their direct corporate or matched commercial email.
    """
    domain = _norm_domain(domain)
    if not domain:
        return [], {}

    found: list[str] = []
    person_social: dict[tuple[str, str], dict] = {}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        for addr in await discover_github_emails(
            domain, pages=pages, github_token=github_token, client=client
        ):
            if addr not in found:
                found.append(addr)

        if allow_web and not any(_is_personal_email(a) for a in found):
            for addr in await discover_web_emails(domain, client=client):
                if addr not in found:
                    found.append(addr)

        if allow_web and people and not any(_is_personal_email(a) for a in found):
            for person in people[:max_person_lookups]:
                fn = (person.get("first_name") or "").strip()
                ln = (person.get("last_name") or "").strip()
                if not (fn and ln):
                    continue
                res = await discover_person_web_and_social(
                    fn, ln, domain, company_name=company_name, client=client
                )
                for addr in res["emails"]:
                    if addr not in found:
                        found.append(addr)
                if res["linkedin_url"] or res["social_urls"] or res["personal_emails"]:
                    person_social[(fn.lower(), ln.lower())] = {
                        "linkedin_url": res["linkedin_url"],
                        "social_urls": res["social_urls"],
                        "personal_email": res["personal_emails"][0] if res["personal_emails"] else "",
                    }

    return found, person_social
