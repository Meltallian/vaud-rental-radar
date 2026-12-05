from appart_scraper.domain.filters import evaluate_listing
from appart_scraper.domain.models import LeaseType, NormalizedListing, SearchCriteria


def _base_listing(**overrides) -> NormalizedListing:
    data = dict(
        dedup_key="abc123",
        source="flatfox",
        source_id="1",
        tier=1,
        url="https://flatfox.ch/fr/flat/1/",
        title="2.5 pièces Renens",
        rent_net=1400,
        rent_charges=150,
        rent_total_cc=1550,
        charges_unknown=False,
        rooms=2.5,
        surface_m2=55.0,
        postcode="1020",
        commune="Renens",
        latitude=46.538,
        longitude=6.588,
        lease_type=LeaseType.STANDARD,
        is_furnished=False,
    )
    data.update(overrides)
    return NormalizedListing(**data)


def test_filter_accepts_valid_renens_listing():
    criteria = SearchCriteria()
    decision = evaluate_listing(_base_listing(), criteria)
    assert decision.matched is True
    assert decision.reasons == []


def test_filter_price_cc_boundary():
    criteria = SearchCriteria(max_price_cc=1600)
    assert evaluate_listing(_base_listing(rent_total_cc=1600), criteria).matched is True
    res = evaluate_listing(_base_listing(rent_total_cc=1601), criteria)
    assert res.matched is False
    assert any("rent_total_cc" in r for r in res.reasons)


def test_filter_warns_when_charges_unknown_and_net_within_budget():
    criteria = SearchCriteria(max_price_cc=1600)
    res = evaluate_listing(
        _base_listing(rent_net=1450, rent_charges=None, rent_total_cc=None, charges_unknown=True),
        criteria,
    )
    assert res.matched is True
    assert "charges_unknown" in res.warnings


def test_filter_rejects_rooms_surface_and_lease_types():
    criteria = SearchCriteria()
    assert evaluate_listing(_base_listing(rooms=2.0), criteria).matched is False
    assert evaluate_listing(_base_listing(surface_m2=49.0), criteria).matched is False
    assert evaluate_listing(_base_listing(lease_type=LeaseType.COLOCATION), criteria).matched is False
    assert evaluate_listing(_base_listing(lease_type=LeaseType.SOUS_LOCATION), criteria).matched is False
    assert evaluate_listing(_base_listing(lease_type=LeaseType.REPRISE_DE_BAIL), criteria).matched is True


def test_filter_furnished_allowed_and_zone_radius():
    criteria = SearchCriteria(allow_furnished=True)
    assert evaluate_listing(_base_listing(is_furnished=True), criteria).matched is True

    # Far outside Renens (Vevey) without matching postcode/commune
    far = _base_listing(
        postcode="1800", commune="Vevey", latitude=46.4628, longitude=6.8419
    )
    assert evaluate_listing(far, criteria).matched is False


def test_filter_tier2_missing_surface_allowed_with_warning():
    criteria = SearchCriteria(allow_missing_surface_for_tier2=True)
    tier2 = _base_listing(source="homegate_email", tier=2, surface_m2=None)
    res = evaluate_listing(tier2, criteria)
    assert res.matched is True
    assert "surface_unknown" in res.warnings
