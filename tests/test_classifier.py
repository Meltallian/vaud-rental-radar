from appart_scraper.domain.classifier import classify_listing
from appart_scraper.domain.models import LeaseType


def test_classify_colocation_and_coliving():
    lt, _ = classify_listing("Chambre à louer en colocation Renens", "3 colocataires")
    assert lt == LeaseType.COLOCATION

    lt2, _ = classify_listing("Coliving alliant intimité et vie partagée", "")
    assert lt2 == LeaseType.COLOCATION


def test_classify_sous_location():
    lt, furn = classify_listing(
        "Sous-location 2.5 pièces meublé Renens", "Disponible pour 3 mois"
    )
    assert lt == LeaseType.SOUS_LOCATION
    assert furn is True


def test_classify_temporary():
    lt, _ = classify_listing("Appartement temporaire 2.5 pcs", "Contrat à durée déterminée")
    assert lt == LeaseType.TEMPORARY

    lt_slug, _ = classify_listing(
        "Appartement 3 pièces",
        "",
        url="https://www.immobilier.ch/fr/louer/appartement-3-pieces-duree-determinee-123",
    )
    assert lt_slug == LeaseType.TEMPORARY


def test_classify_reprise_de_bail():
    lt, furn = classify_listing(
        "Joli 2.5 pièces à remettre proche M1",
        "Reprise de bail dès le 1er février, non meublé.",
    )
    assert lt == LeaseType.REPRISE_DE_BAIL
    assert furn is False


def test_classify_standard_with_negated_colocation():
    lt, furn = classify_listing(
        "Appartement 3 pièces lumineux",
        "Bail standard. Pas de colocation, sous-location interdite.",
    )
    assert lt == LeaseType.STANDARD
    assert furn is False


def test_classify_furnished_flag_respected():
    lt, furn = classify_listing("2.5 pièces", "Proche gare", is_furnished_flag=True)
    assert lt == LeaseType.STANDARD
    assert furn is True
