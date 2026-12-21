"""Tests for free public email discovery (GitHub + web + social snippets) and guess filtering."""

from types import SimpleNamespace
import pytest

from sellbird.agents import scout as scout_mod
from sellbird.agents.scout import Scout
from sellbird.config import EnvConfig
from sellbird.integrations import free_email_discovery as fed
from sellbird.state import StateManager


def test_extract_github_orgs_filters_reserved():
    pages = [
        ("https://acme.io", '<a href="https://github.com/features">Features</a>'
         '<a href="https://github.com/acme-hq/app">GitHub</a>'),
    ]
    assert fed.extract_github_orgs(pages) == ["acme-hq"]


@pytest.mark.asyncio
async def test_discover_github_emails_from_linked_org_events():
    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.content = b"1"
        def json(self):
            return self._payload

    class FakeClient:
        async def get(self, url, **kwargs):
            if url.endswith("/orgs/acme-hq"):
                return FakeResp(200, {"blog": "https://acme.io", "email": None})
            if url.endswith("/orgs/acme-hq/events"):
                return FakeResp(200, [
                    {
                        "type": "PushEvent",
                        "payload": {
                            "commits": [
                                {"author": {"email": "123+jane@users.noreply.github.com"}},
                                {"author": {"email": "jane@acme.io"}},
                                {"author": {"email": "other@gmail.com"}},
                            ]
                        },
                    }
                ])
            return FakeResp(404, {})

    pages = [("https://acme.io", '<a href="https://github.com/acme-hq">GH</a>')]
    emails = await fed.discover_github_emails("acme.io", pages=pages, client=FakeClient())
    assert emails == ["jane@acme.io"]


@pytest.mark.asyncio
async def test_discover_github_emails_rejects_unverified_stem_org():
    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.content = b"1"
        def json(self):
            return self._payload

    class FakeClient:
        async def get(self, url, **kwargs):
            # Unrelated org whose blog does NOT match acme.io
            return FakeResp(200, {"blog": "https://totally-different.org", "email": "hi@totally-different.org"})

    emails = await fed.discover_github_emails("acme.io", pages=[], client=FakeClient())
    assert emails == []


@pytest.mark.asyncio
async def test_discover_person_web_and_social_extracts_email_and_linkedin():
    queries = []

    class FakeResp:
        def __init__(self, text):
            self.status_code = 200
            self.text = text

    class FakeClient:
        async def get(self, url, **kwargs):
            queries.append(url)
            if len(queries) == 1:
                # Pass 1: no email yet
                return FakeResp("<html><body>No email here</body></html>")
            # Pass 2: social snippet has email + DDG-wrapped LinkedIn & Instagram URLs
            return FakeResp(
                '<a href="/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fjane-doe-cto">Jane Doe</a>'
                '<a href="/l/?uddg=https%3A%2F%2Fwww.instagram.com%2Fjanedoe_builds">IG</a>'
                '<span>Reach me at jane@acme.io for product demos</span>'
            )

    res = await fed.discover_person_web_and_social(
        "Jane", "Doe", "acme.io", company_name="Acme", client=FakeClient()
    )
    assert len(queries) == 2
    assert res["emails"] == ["jane@acme.io"]
    assert res["linkedin_url"] == "https://www.linkedin.com/in/jane-doe-cto"
    assert "https://www.instagram.com/janedoe_builds" in res["social_urls"]


@pytest.mark.asyncio
async def test_scout_drops_unverified_guesses_and_uses_inbox_fallback(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        icp=SimpleNamespace(titles=["Founder", "CTO"]),
        channels=SimpleNamespace(
            email=SimpleNamespace(allow_published_without_verifier=True)
        ),
    )
    state = StateManager(str(tmp_path / "test.db"))
    await state.init_db()

    s = Scout.__new__(Scout)
    s.config = cfg
    s.env = EnvConfig()  # no verifier keys
    s.state = state
    s._seen_prospect_keys = set()

    async def fake_team(domain):
        return [{"first_name": "Adam", "last_name": "John", "title": "CTO", "owner": False, "rank": 2}]

    async def fake_resolve(fn, ln, domain):
        return "adam.john@acme.io", "guess"

    async def fake_find_inbox(domain):
        return "hello@acme.io"

    async def fake_verify_pub(email, env=None, allow_mx_fallback=False):
        return "risky" if allow_mx_fallback else "guess"

    monkeypatch.setattr(s, "_scrape_team_page", fake_team)
    monkeypatch.setattr(s, "_resolve_email", fake_resolve)
    monkeypatch.setattr(s, "_find_inbox_address", fake_find_inbox)
    monkeypatch.setattr(scout_mod, "verify_published_address", fake_verify_pub)

    contacts = await s._contacts_from_company("c1", "acme.io", "Acme", "B2B SaaS")
    assert len(contacts) == 1
    assert contacts[0].email == "hello@acme.io"
    assert contacts[0].email_status == "risky"


@pytest.mark.asyncio
async def test_discover_person_accepts_matched_commercial_email_and_rejects_unrelated():
    class FakeResp:
        def __init__(self, text):
            self.status_code = 200
            self.text = text

    class FakeClient:
        def __init__(self):
            self.calls = 0
        async def get(self, url, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return FakeResp("<html>No corporate email</html>")
            return FakeResp(
                '<span>Unrelated noise: bobsmith@gmail.com</span>'
                '<span>Instagram bio: Contact Jane Doe at janedoe.dev@gmail.com</span>'
            )

    res = await fed.discover_person_web_and_social(
        "Jane", "Doe", "acme.io", company_name="Acme", client=FakeClient()
    )
    assert res["emails"] == []
    assert res["personal_emails"] == ["janedoe.dev@gmail.com"]


@pytest.mark.asyncio
async def test_scout_uses_discovered_commercial_email_when_domain_email_is_guess(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        icp=SimpleNamespace(titles=["Founder", "CTO"]),
        channels=SimpleNamespace(
            email=SimpleNamespace(allow_published_without_verifier=True)
        ),
    )
    state = StateManager(str(tmp_path / "test.db"))
    await state.init_db()

    s = Scout.__new__(Scout)
    s.config = cfg
    s.env = EnvConfig()
    s.state = state
    s._seen_prospect_keys = set()

    async def fake_team(domain):
        return [{
            "first_name": "Jane",
            "last_name": "Doe",
            "title": "Founder",
            "owner": True,
            "rank": 5,
            "discovered_email": "janedoe.dev@gmail.com",
            "linkedin_url": "https://www.linkedin.com/in/janedoe",
        }]

    async def fake_resolve(fn, ln, domain):
        return "jane.doe@acme.io", "guess"

    async def fake_verify_pub(email, env=None, allow_mx_fallback=False):
        return "risky" if (email == "janedoe.dev@gmail.com" and allow_mx_fallback) else "guess"

    monkeypatch.setattr(s, "_scrape_team_page", fake_team)
    monkeypatch.setattr(s, "_resolve_email", fake_resolve)
    monkeypatch.setattr(scout_mod, "verify_published_address", fake_verify_pub)

    contacts = await s._contacts_from_company("c1", "acme.io", "Acme", "B2B SaaS")
    assert len(contacts) == 1
    assert contacts[0].email == "janedoe.dev@gmail.com"
    assert contacts[0].email_status == "risky"
    assert contacts[0].linkedin_url == "https://www.linkedin.com/in/janedoe"


def test_parse_linkedin_people_from_ddg_extracts_ceo_and_ignores_unrelated():
    html = (
        '<a class="result__a" href="/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fin%2Falex-rivera-ceo">'
        'Alex Rivera - Co-Founder &amp; CEO - Acme | LinkedIn</a>'
        '<a class="result__a" href="/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fother-person">'
        'Bob Smith - CEO - TotallyDifferentCo | LinkedIn</a>'
        '<a class="result__a" href="/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fsara-chen-cto">'
        'Sara Chen - CTO at Acme | LinkedIn</a>'
    )
    people = fed.parse_linkedin_people_from_ddg(html, "Acme | B2B SaaS", "acme.io")
    assert len(people) == 2
    assert people[0]["first_name"] == "Alex"
    assert people[0]["last_name"] == "Rivera"
    assert people[0]["owner"] is True
    assert people[0]["linkedin_url"] == "https://www.linkedin.com/in/alex-rivera-ceo"
    assert people[1]["first_name"] == "Sara"
    assert people[1]["owner"] is False


@pytest.mark.asyncio
async def test_generic_inbox_does_not_skip_per_person_lookup(monkeypatch):
    async def fake_gh(*args, **kwargs):
        return []

    async def fake_web(*args, **kwargs):
        return ["info@acme.io"]  # generic inbox only

    person_called = []

    async def fake_person(fn, ln, domain, **kwargs):
        person_called.append((fn, ln))
        return {
            "emails": ["alex@acme.io"],
            "personal_emails": [],
            "linkedin_url": "https://www.linkedin.com/in/alex-rivera",
            "social_urls": [],
        }

    monkeypatch.setattr(fed, "discover_github_emails", fake_gh)
    monkeypatch.setattr(fed, "discover_web_emails", fake_web)
    monkeypatch.setattr(fed, "discover_person_web_and_social", fake_person)

    emails, social = await fed.discover_public_emails(
        "acme.io",
        people=[{"first_name": "Alex", "last_name": "Rivera"}],
        company_name="Acme",
    )
    assert person_called == [("Alex", "Rivera")]
    assert "alex@acme.io" in emails
    assert social[("alex", "rivera")]["linkedin_url"] == "https://www.linkedin.com/in/alex-rivera"


def test_parse_linkedin_people_from_tinyfish_snippet_format():
    html = (
        '<a class="result__a" href="https://linkedin.com/in/benpipp">Ben Pippenger</a>'
        '<div class="result__snippet">### Co-Founder at Zylo - Dates: June 2016 - Present</div>'
    )
    people = fed.parse_linkedin_people_from_ddg(html, "Zylo", "zylo.com")
    assert len(people) == 1
    assert people[0]["first_name"] == "Ben"
    assert people[0]["last_name"] == "Pippenger"
    assert people[0]["owner"] is True
    assert people[0]["linkedin_url"] == "https://linkedin.com/in/benpipp"


@pytest.mark.asyncio
async def test_confirm_github_contact_role_via_linkedin_snippet(monkeypatch):
    async def fake_search(query, client):
        return (
            '<a class="result__a" href="https://linkedin.com/in/nick-teets">Nick Teets</a>'
            '<div class="result__snippet">Director of Engineering at Zylo · Indianapolis</div>'
        )

    monkeypatch.setattr(fed, "_ddg_search_html", fake_search)
    confirmed = await fed.confirm_github_contact_role(
        {"first_name": "Nick", "last_name": "Teets", "email": "nteets@zylo.com"},
        "Zylo",
        "zylo.com",
    )
    assert confirmed is not None
    assert confirmed["title"].lower() == "director of engineering"
    assert confirmed["discovered_email"] == "nteets@zylo.com"
    assert confirmed["linkedin_url"] == "https://linkedin.com/in/nick-teets"
