from appart_scraper.domain.dedup import compute_dedup_key
from appart_scraper.domain.filters import evaluate_listing
from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.pipeline.runner import normalize_listing
from appart_scraper.storage.db import Database


def test_cross_source_dedup_merges_without_realerting():
    raw_flatfox = RawListing(
        source="flatfox",
        source_id="ff-1001",
        tier=1,
        url="https://flatfox.ch/fr/flat/1020-renens/1001/",
        title="2.5 pièces Renens",
        rent_net=1400,
        rent_charges=120,
        rent_total_cc=1520,
        rooms=2.5,
        surface_m2=55.0,
        postcode="1020",
        commune="Renens VD",
        address="Av. de la Poste 19c",
    )
    raw_immo = RawListing(
        source="immobilier_ch",
        source_id="1625005",
        tier=1,
        url="https://www.immobilier.ch/fr/louer/appartement/1625005",
        title="Appartement 2.5 pièces",
        rent_net=1400,
        rent_charges=120,
        rent_total_cc=1520,
        rooms=2.5,
        surface_m2=55.0,
        postcode="1020",
        commune="Renens VD",
        address="Avenue de la Poste 19c",
    )

    assert compute_dedup_key(raw_flatfox) == compute_dedup_key(raw_immo)

    db = Database(":memory:")
    try:
        criteria = SearchCriteria()
        n1 = normalize_listing(raw_flatfox)
        d1 = evaluate_listing(n1, criteria)
        id1, new1 = db.upsert_listing(n1, d1)

        n2 = normalize_listing(raw_immo)
        d2 = evaluate_listing(n2, criteria)
        id2, new2 = db.upsert_listing(n2, d2)

        assert new1 is True
        assert new2 is False
        assert id1 == id2
        sources = db.get_listing_sources(id1)
        assert {s["source"] for s in sources} == {"flatfox", "immobilier_ch"}
    finally:
        db.close()


def test_different_apartments_have_distinct_dedup_keys():
    a = RawListing(
        source="flatfox",
        source_id="1",
        url="https://flatfox.ch/1",
        title="Apt A",
        rent_total_cc=1500,
        rooms=2.5,
        surface_m2=55,
        postcode="1020",
        address="Rue du Lac 1",
    )
    b = RawListing(
        source="flatfox",
        source_id="2",
        url="https://flatfox.ch/2",
        title="Apt B",
        rent_total_cc=1500,
        rooms=3.5,
        surface_m2=75,
        postcode="1020",
        address="Rue du Simplon 10",
    )
    assert compute_dedup_key(a) != compute_dedup_key(b)
