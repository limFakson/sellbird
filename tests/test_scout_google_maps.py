"""Tests for Google Maps discovery inside Scout."""

from types import SimpleNamespace
import pytest

from sellbird.agents.scout import MAX_GMAPS_QUERIES_PER_CYCLE, Scout
from sellbird.collectors.discover import Business, GooglePlaces
from sellbird.config import EnvConfig
from sellbird.state import StateManager


def _make_scout(tmp_path, api_key="test-key", industries=None, geography=None):
    cfg = SimpleNamespace(
        icp=SimpleNamespace(
            industries=industries if industries is not None else ["B2B SaaS", "fintech SaaS"],
            geography=geography if geography is not None else ["London, UK", "Austin, TX"],
        )
    )
    env = EnvConfig(google_maps_api_key=api_key)
    state = StateManager(str(tmp_path / "test.db"))
    s = Scout.__new__(Scout)
    s.config = cfg
    s.env = env
    s.state = state
    s._seen_domains = set()
    s._deadline = None
    return s


@pytest.mark.asyncio
async def test_google_maps_skips_without_api_key(tmp_path, monkeypatch):
    s = _make_scout(tmp_path, api_key="")
    await s.state.init_db()
    called = False

    async def fail_fetch(*args, **kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(GooglePlaces, "fetch", fail_fetch)
    result = await s._find_companies_via_google_maps()
    assert result == []
    assert not called


@pytest.mark.asyncio
async def test_google_maps_discovers_and_filters_companies(tmp_path, monkeypatch):
    s = _make_scout(tmp_path, api_key="k")
    await s.state.init_db()
    # Pre-seed an existing company to ensure deduplication against DB
    from sellbird.models.company import Company
    await s.state.add_company(Company(name="Already Here", domain="existing.io", website="https://existing.io"))

    calls = []

    async def fake_fetch(self, client, env, query):
        assert self.MAX_PAGES == 1
        assert env["google_maps_api_key"] == "k"
        calls.append(query.keyword())
        return [
            Business(
                name="Acme SaaS",
                domain="acmesaas.io",
                website="https://acmesaas.io",
                category="software company",
                rating=4.8,
                review_count=42,
                address="100 Tech Way, London",
                source_url="https://maps.google.com/?cid=1",
                provider="google_places",
            ),
            Business(
                name="No Website Co",
                domain="",
                website="",
                provider="google_places",
            ),
            Business(
                name="Facebook Page",
                domain="facebook.com",
                website="https://facebook.com/foo",
                provider="google_places",
            ),
            Business(
                name="Already Here",
                domain="existing.io",
                website="https://existing.io",
                provider="google_places",
            ),
            Business(
                name="WeWork Hub",
                domain="weworkhub.test",
                website="https://weworkhub.test",
                category="coworking space",
                provider="google_places",
            ),
        ]

    monkeypatch.setattr(GooglePlaces, "fetch", fake_fetch)
    monkeypatch.setattr(s, "_do_not_contact_entry", lambda d: "")

    found = await s._find_companies_via_google_maps()
    assert len(calls) == MAX_GMAPS_QUERIES_PER_CYCLE
    assert len(found) == 1
    assert found[0]["domain"] == "acmesaas.io"
    assert found[0]["source"] == "google_maps"
    assert "4.8★ (42 reviews)" in found[0]["description"]


@pytest.mark.asyncio
async def test_google_places_skips_closed_businesses():
    from sellbird.collectors.discover import DiscoveryQuery

    class FakeResp:
        status_code = 200
        def json(self):
            return {
                "places": [
                    {
                        "id": "p1",
                        "displayName": {"text": "Open SaaS"},
                        "websiteUri": "https://opensaas.io",
                        "businessStatus": "OPERATIONAL",
                        "types": ["software_company"],
                    },
                    {
                        "id": "p2",
                        "displayName": {"text": "Dead SaaS"},
                        "websiteUri": "https://deadsaas.io",
                        "businessStatus": "CLOSED_PERMANENTLY",
                        "types": ["software_company"],
                    },
                    {
                        "id": "p3",
                        "displayName": {"text": "Paused SaaS"},
                        "websiteUri": "https://pausedsaas.io",
                        "businessStatus": "CLOSED_TEMPORARILY",
                        "types": ["software_company"],
                    },
                ]
            }

    class FakeClient:
        async def post(self, *args, **kwargs):
            return FakeResp()

    provider = GooglePlaces()
    provider.MAX_PAGES = 1
    provider.remaining_budget = 1.0
    out = await provider.fetch(FakeClient(), {"google_maps_api_key": "k"}, DiscoveryQuery(term="B2B SaaS", location="London, UK"))
    assert [b.domain for b in out] == ["opensaas.io"]
