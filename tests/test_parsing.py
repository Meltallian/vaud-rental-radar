from appart_scraper.domain.parsing import (
    extract_postcode,
    haversine_km,
    normalize_commune,
    parse_chf_amount,
    parse_rent_text,
    parse_rooms,
    parse_surface,
    sanitize_url,
    validate_email_address,
)


def test_parse_chf_amount_variants():
    assert parse_chf_amount("CHF 1'400.-") == 1400
    assert parse_chf_amount("CHF 1,400.–") == 1400
    assert parse_chf_amount("CHF 1’590.– / mois") == 1590
    assert parse_chf_amount("1 600 CHF") == 1600
    assert parse_chf_amount("1450.00") == 1450
    assert parse_chf_amount("1400,50") == 1400
    assert parse_chf_amount("gratuit") is None


def test_parse_rent_text_english_comma_format():
    net, chg, total, unknown = parse_rent_text(
        "Rue Pichard 9, 1003 Lausanne 86 m2 4 rooms CHF 1,400.–"
    )
    assert net == 1400
    assert chg is None
    assert total is None
    assert unknown is True


def test_parse_rent_text_immobilier_ch_format():
    net, chg, total, unknown = parse_rent_text("CHF 1'400.-/mois (+120.- charges)")
    assert net == 1400
    assert chg == 120
    assert total == 1520
    assert unknown is False


def test_parse_rent_text_cogestim_detail_format():
    text = "Loyer net CHF 1'430 / mois Charges CHF 160.– / mois Loyer brut CHF 1'590 / mois"
    net, chg, total, unknown = parse_rent_text(text)
    assert net == 1430
    assert chg == 160
    assert total == 1590
    assert unknown is False


def test_parse_rent_text_regie_variants():
    n1, c1, t1, u1 = parse_rent_text(
        "Loyer mensuel net CHF 1'400.- + CHF 150.- forfait de charges"
    )
    assert (n1, c1, t1, u1) == (1400, 150, 1550, False)

    n2, c2, t2, u2 = parse_rent_text("Loyer : CHF 1'400.- Charges : CHF 150.-")
    assert (n2, c2, t2, u2) == (1400, 150, 1550, False)

    n3, c3, t3, u3 = parse_rent_text("Disponible 01.03.2027 1'390 CHF")
    assert (n3, c3, t3, u3) == (1390, None, None, True)


def test_parse_rent_text_charges_incl():
    net, chg, total, unknown = parse_rent_text("CHF 1'550.– / mois (charges incl.)")
    assert net is None
    assert chg is None
    assert total == 1550
    assert unknown is False


def test_parse_rent_text_charges_unknown():
    net, chg, total, unknown = parse_rent_text("CHF 1'450 / mois")
    assert net == 1450
    assert chg is None
    assert total is None
    assert unknown is True


def test_parse_rent_text_ignores_street_numbers_and_on_request():
    net, chg, total, unknown = parse_rent_text(
        "Rue de la Blancherie 29 CHAVANNES CHF 1'550.– / mois (charges incl.)"
    )
    assert total == 1550
    assert unknown is False

    n2, c2, t2, u2 = parse_rent_text("Loyer sur demande Appartement 3 pièces 67 m2")
    assert n2 is None
    assert t2 is None
    assert u2 is True


def test_extract_postcode_ignores_iso_and_years():
    long_text = (
        "Certifié ISO 9001 depuis 2012. Copyright 2026. "
        "Adresse: Ch. de la Coudraie 2, 1008 PRILLY, Lausanne et environs."
    )
    assert extract_postcode(long_text) == "1008"


def test_parse_rooms_and_surface():
    assert parse_rooms("2.5 pièces") == 2.5
    assert parse_rooms("3,5 pces") == 3.5
    assert parse_rooms("3 pcs") == 3.0
    assert parse_surface("55 m²") == 55.0
    assert parse_surface("68,5 m2") == 68.5


def test_commune_postcode_and_haversine():
    assert extract_postcode("1020 Renens VD") == "1020"
    assert normalize_commune("Chavannes-près-Renens VD") == "chavannes-pres-renens"
    assert normalize_commune("1020 Renens VD") == "renens"
    dist = haversine_km(46.5380, 6.5887, 46.5320, 6.5780)
    assert 0.5 < dist < 1.5


def test_sanitize_url_and_validate_email():
    assert sanitize_url("https://flatfox.ch/fr/flat/123/") == "https://flatfox.ch/fr/flat/123/"
    assert sanitize_url("javascript:alert(1)") is None
    assert sanitize_url("data:text/html,xss") is None
    assert sanitize_url("file:///etc/passwd") is None
    assert sanitize_url("https://example.com/\nEvil") is None

    assert validate_email_address("regie@example.ch") == "regie@example.ch"
    assert validate_email_address("bad\r\nBcc:evil@x.com") is None
    assert validate_email_address("not-an-email") is None
