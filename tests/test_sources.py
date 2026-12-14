from pathlib import Path

import httpx
import pytest
import respx

from appart_scraper.config import EnvSettings
from appart_scraper.domain.models import SearchCriteria
from appart_scraper.sources.bernard_nicod import BernardNicodAdapter
from appart_scraper.sources.burnier import BurnierAdapter
from appart_scraper.sources.cogestim import CogestimAdapter
from appart_scraper.sources.email_alerts import EmailAlertsAdapter, parse_alert_email
from appart_scraper.sources.flatfox import FlatfoxAdapter
from appart_scraper.sources.immobilier_ch import ImmobilierChAdapter
from appart_scraper.sources.regie_braun import RegieBraunAdapter
from appart_scraper.sources.regie_rhone import RegieRhoneAdapter
from appart_scraper.storage.db import Database

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.asyncio
async def test_flatfox_adapter_mocked():
    pins_json = (FIXTURES / "flatfox_pins.json").read_text(encoding="utf-8")
    listings_json = (FIXTURES / "flatfox_listings.json").read_text(encoding="utf-8")

    with respx.mock(assert_all_called=True) as mock:
        mock.get(url__startswith="https://flatfox.ch/api/v1/pin/").mock(
            return_value=httpx.Response(200, text=pins_json)
        )
        mock.get(url__startswith="https://flatfox.ch/api/v1/public-listing/").mock(
            return_value=httpx.Response(200, text=listings_json)
        )
        async with httpx.AsyncClient() as client:
            items = await FlatfoxAdapter().fetch(client, SearchCriteria())

    assert len(items) == 1
    it = items[0]
    assert it.source_id == "1001"
    assert it.rent_net == 1370
    assert it.rent_charges == 150
    assert it.rent_total_cc == 1520
    assert it.charges_unknown is False
    assert it.rooms == 2.5
    assert it.surface_m2 == 58.0
    assert it.image_url == "https://flatfox.ch/thumb/ff/sample_thumb.jpg"


@pytest.mark.asyncio
async def test_immobilier_ch_adapter_mocked():
    html = (FIXTURES / "immobilier_ch_page.html").read_text(encoding="utf-8")
    detail_html = (
        "<html><body><div class='object-description'>Lumineux 2.5 pièces avec balcon.</div>"
        "<a href='mailto:contact@regie-test.ch'>Email</a></body></html>"
    )

    with respx.mock() as mock:
        mock.get("https://www.immobilier.ch/fr/louer/appartement/vaud/renens-vd/page-1").mock(
            return_value=httpx.Response(200, text=html)
        )
        mock.get(
            "https://www.immobilier.ch/fr/louer/appartement/vaud/renens-vd/regie-test/agreable-appartement-1625005"
        ).mock(return_value=httpx.Response(200, text=detail_html))

        async with httpx.AsyncClient() as client:
            items = await ImmobilierChAdapter(communes=["renens-vd"]).fetch(
                client, SearchCriteria()
            )

    assert len(items) == 2
    first = items[0]
    assert first.source_id == "1625005"
    assert first.rent_total_cc == 1520
    assert first.rooms == 2.5
    assert first.surface_m2 == 55.0
    assert first.contact_email == "contact@regie-test.ch"
    assert first.image_url == "https://www.immobilier.ch/Medias/test/1625005/photo.jpg"


@pytest.mark.asyncio
async def test_cogestim_adapter_mocked():
    list_html = (FIXTURES / "cogestim_list.html").read_text(encoding="utf-8")
    detail_html = (FIXTURES / "cogestim_detail.html").read_text(encoding="utf-8")

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://cogestim.ch/louer/").mock(
            return_value=httpx.Response(200, text=list_html)
        )
        mock.get(
            "https://cogestim.ch/louer/appartement/prilly/appartement-de-3-pieces-au-4eme-etage-4/"
        ).mock(return_value=httpx.Response(200, text=detail_html))

        async with httpx.AsyncClient() as client:
            items = await CogestimAdapter().fetch(client, SearchCriteria())

    assert len(items) == 2
    prilly = items[0]
    assert prilly.rent_net == 1430
    assert prilly.rent_charges == 160
    assert prilly.rent_total_cc == 1590
    assert prilly.charges_unknown is False
    assert prilly.contact_email == "location.lausanne@cogestim.ch"
    assert prilly.available_from == "Dès 16 janvier 2027"


@pytest.mark.asyncio
async def test_regie_braun_adapter_mocked():
    list_html = (FIXTURES / "regie_braun_list.html").read_text(encoding="utf-8")
    detail_html = "<html><body><p>1022 Chavannes-près-Renens - Contact: info@regiebraun.ch</p></body></html>"

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://www.regiebraun.ch/louer/").mock(
            return_value=httpx.Response(200, text=list_html)
        )
        mock.get(
            "https://www.regiebraun.ch/louer/objets/appartement-3-pieces-chavannes-pres-renens-rue-de-la-blancherie-29_0143"
        ).mock(return_value=httpx.Response(200, text=detail_html))

        async with httpx.AsyncClient() as client:
            items = await RegieBraunAdapter().fetch(client, SearchCriteria())

    # Parking object skipped
    assert len(items) == 1
    it = items[0]
    assert it.source_id == "REF0143"
    assert it.rent_total_cc == 1550
    assert it.rooms == 3.0
    assert it.surface_m2 == 62.0
    assert it.postcode == "1022"
    assert it.contact_email == "info@regiebraun.ch"


def test_parse_tier2_alert_emails():
    html_homegate = """
    <html><body>
      <div class="card">
        <h3>Appartement 2.5 pièces à 1020 Renens VD</h3>
        <p>CHF 1'490.-/mois charges comprises · 56 m²</p>
        <a href="https://www.homegate.ch/louer/4001234567">Voir l'annonce</a>
      </div>
      <a href="https://www.homegate.ch/unsubscribe?token=xyz">Se désabonner</a>
    </body></html>
    """
    hg = parse_alert_email(
        subject="Nouvelle alerte Homegate",
        sender="noreply@homegate.ch",
        body_html=html_homegate,
    )
    assert len(hg) == 1
    assert hg[0].source == "homegate_email"
    assert hg[0].tier == 2
    assert hg[0].rent_total_cc == 1490
    assert hg[0].postcode == "1020"
    assert hg[0].rooms == 2.5
    assert hg[0].surface_m2 == 56.0

    text_immoscout = (
        "Nouveau bien correspondant à votre recherche:\n"
        "Appartement 3 pièces - 1023 Crissier - CHF 1'580.- CC\n"
        "https://www.immoscout24.ch/fr/d/appartement-louer-crissier/9876543\n"
    )
    is24 = parse_alert_email(
        subject="ImmoScout24 Alerte",
        sender="alert@immoscout24.ch",
        body_text=text_immoscout,
    )
    assert len(is24) == 1
    assert is24[0].source == "immoscout24_email"
    assert is24[0].postcode == "1023"
    assert is24[0].rent_total_cc == 1580

    html_comparis = """
    <html><body>
      <div>
        <span>3.5 pièces · 1024 Ecublens · CHF 1'550 charges comprises · 65 m2</span>
        <a href="https://www.comparis.ch/immobilien/marktplatz/details/show/31234567">Ouvrir</a>
      </div>
    </body></html>
    """
    comp = parse_alert_email(
        subject="Comparis Alerte",
        sender="info@comparis.ch",
        body_html=html_comparis,
    )
    assert len(comp) == 1
    assert comp[0].source == "comparis_email"
    assert comp[0].postcode == "1024"
    assert comp[0].rent_total_cc == 1550


@pytest.mark.asyncio
async def test_email_alerts_skips_when_imap_unset():
    db = Database(":memory:")
    try:
        adapter = EmailAlertsAdapter(settings=EnvSettings(_env_file=None), db=db)
        async with httpx.AsyncClient() as client:
            res = await adapter.fetch(client, SearchCriteria())
        assert res == []
    finally:
        db.close()


def test_parse_tier2_sendgrid_tracked_immoscout_email():
    html_is24 = """
    <html><body>
      <table><tr><td>
        <a href="https://u38864477.ct.sendgrid.net/uni/ls/click?upn=u001.listing">
          <img src="https://cdn.immoscout24.ch/f_auto/t_mail_notification_thumb/listings/v2/is24nif/4003682489/image/photo.jpg" />
        </a>
        <a href="https://u38864477.ct.sendgrid.net/uni/ls/click?upn=u001.listing">
          Chemin Isabelle-de-Montolieu 187, 1010 Lausanne
        </a>
        <div>4.5 pièces</div>
        <div>CHF 697.–</div>
        <a href="https://u38864477.ct.sendgrid.net/uni/ls/click?upn=u001.listing">Contacte l'annonceur</a>
      </td></tr></table>
      <div>
        <a href="https://u38864477.ct.sendgrid.net/ls/click?upn=u001.all">Voir tous les résultats</a>
        <a href="https://u38864477.ct.sendgrid.net/ls/click?upn=u001.manage">Gérer l’alerte</a>
        <a href="https://u38864477.ct.sendgrid.net/wf/unsubscribe?upn=u001.unsub">Se désinscrire</a>
      </div>
    </body></html>
    """
    items = parse_alert_email(
        subject="1 nouveau résultat pour 'Appartement louer: Renens VD'",
        sender="ImmoScout24 <noreply@notifications.immoscout24.ch>",
        body_html=html_is24,
    )
    assert len(items) == 1
    it = items[0]
    assert it.source == "immoscout24_email"
    assert it.source_id == "4003682489"
    assert it.url == "https://www.immoscout24.ch/d/4003682489"
    assert it.rooms == 4.5
    assert it.postcode == "1010"
    assert it.commune == "Lausanne"
    assert it.address == "Chemin Isabelle-de-Montolieu 187"
    assert it.rent_net == 697
    assert it.image_url == (
        "https://cdn.immoscout24.ch/f_auto/t_mail_notification_thumb/"
        "listings/v2/is24nif/4003682489/image/photo.jpg"
    )


def test_parse_tier2_ignores_transactional_emails():
    assert (
        parse_alert_email(
            subject="Activate your search alert 'Property for rent in Renens VD'",
            sender="Homegate <noreply@notification.homegate.ch>",
            body_html="<a href='https://www.homegate.ch/louer/1234567'>Activate</a>",
        )
        == []
    )
    assert (
        parse_alert_email(
            subject="=?UTF-8?Q?_Votre_code_de_v=C3=A9rification_ImmoScout24_?=",
            sender="ImmoScout24 <info@auth.immoscout24.ch>",
            body_text="Code: 123456",
        )
        == []
    )


def test_parse_tier2_multi_listing_sendgrid_homegate_email():
    html_hg = """
    <html><body>
      <table>
        <tr>
          <td>
            <a href="https://u8489473.ct.sendgrid.net/ls/click?upn=u001.listingA">
              Rue Pichard 9, 1003 Lausanne
            </a>
            <div>86 m2 · 4 rooms · CHF 1,400.–</div>
          </td>
        </tr>
        <tr>
          <td>
            <a href="https://u8489473.ct.sendgrid.net/ls/click?upn=u001.listingB">
              Chemin de Montelly 15, 1007 Lausanne
            </a>
            <div>138 m2 · 3.5 rooms · CHF 1,500.–</div>
          </td>
        </tr>
      </table>
    </body></html>
    """
    items = parse_alert_email(
        subject="2 matches for 'Property for rent in Renens VD'",
        sender="Homegate <noreply@notifications.homegate.ch>",
        body_html=html_hg,
    )
    assert len(items) == 2
    assert items[0].source_id != items[1].source_id
    assert items[0].source_id != "8489473"
    assert items[1].source_id != "8489473"
    assert [it.rent_net for it in items] == [1400, 1500]
    assert [it.postcode for it in items] == ["1003", "1007"]
    assert [it.rooms for it in items] == [4.0, 3.5]
    assert [it.surface_m2 for it in items] == [86.0, 138.0]


@pytest.mark.asyncio
async def test_new_vaud_regies_mocked():
    bn_page0 = {
        "html": """
        <div class="view-content">
          <div class="views-row">
            <img src="data:image/svg+xml;charset=utf-8,%3Csvg%3E" data-src="/sites/default/files/ap1.jpg" />
            <a href="/fr/annonces/appartement-25-pieces-renens-9384">
              Adresse Renens Vd 2.5 pièces Bel appartement à Renens CHF 1'400.-
            </a>
          </div>
          <div class="views-row">
            <a href="/fr/annonces/villa-nyon-9999">
              Adresse Nyon 5 pièces Villa à Nyon CHF 3'900.-
            </a>
          </div>
        </div>
        """
    }
    bn_detail = """
    <html><head><meta property="og:image" content="/sites/default/files/og1.jpg"/></head><body>
      <h1>Appartement 2.5 pièces à Renens</h1>
      <div>Surface habitable 58 m 2 Nombre de pièces 2.5 Disponibilité De suite</div>
      <div>Emplacement 1020 Renens</div>
      <div>Loyer mensuel net CHF 1'400.- + CHF 150.- forfait de charges</div>
      <a href="mailto:?subject=Share">Partager</a>
      <a href="mailto:agent.test%40bernard-nicod.ch">Contacter</a>
      <h2>Biens à proximité</h2>
      <div>1095 Lutry CHF 2'900.- 120 m 2</div>
    </body></html>
    """

    rr_page1 = """
    <html><body>
      <div class="card">
        <a href="/22076-101003-renens-appartement-3-5-pieces">
          Appartement 3.5 pièces RENENS 3.5 pièce(s) • CHF 1'420.-
        </a>
      </div>
    </body></html>
    """
    rr_detail = """
    <html><body>
      <h1>Appartement 3.5 pièces</h1>
      <div>Loyer net : CHF 1'420.- Charges : CHF 130.- Pièce(s) : 3.5 Surface habitable : 64 m² Disponibilité : 01/02/2027 1020 Renens</div>
      <a href="mailto:regie.agent@grrsa.ch">Email</a>
      <section>Découvrir ce bien CHF 3'500.- 1202 Genève</section>
    </body></html>
    """

    burnier_list = """
    <html><body>
      <article class="property">
        <h3>Appartement 3 pièces lumineux</h3>
        <div>Prilly 3 pièces Disponible 01.03.2027 1'390 CHF</div>
        <a href="https://burnier.ch/location/prilly-test-3p">Voir →</a>
      </article>
    </body></html>
    """
    burnier_detail = """
    <html><body>
      <h1>Appartement 3 pièces lumineux</h1>
      <div>1008 Prilly · Loyer : CHF 1'390.- Charges : CHF 140.- Surface : 61 m2</div>
      <a href="mailto:info@burnier.ch">Contact</a>
    </body></html>
    """

    with respx.mock() as mock:
        mock.get(url__startswith="https://www.bernard-nicod.ch/fr/api/search-list/residentiel/location").mock(
            side_effect=[
                httpx.Response(200, json=bn_page0),
                httpx.Response(200, json={"html": ""}),
            ]
        )
        mock.get("https://www.bernard-nicod.ch/fr/annonces/appartement-25-pieces-renens-9384").mock(
            return_value=httpx.Response(200, text=bn_detail)
        )

        mock.get(url__startswith="https://www.regierhone.ch/p3157-alouer.html").mock(
            side_effect=[
                httpx.Response(200, text=rr_page1),
                httpx.Response(200, text="<html><body></body></html>"),
            ]
        )
        mock.get("https://www.regierhone.ch/22076-101003-renens-appartement-3-5-pieces").mock(
            return_value=httpx.Response(200, text=rr_detail)
        )

        mock.get("https://burnier.ch/locations").mock(
            return_value=httpx.Response(200, text=burnier_list)
        )
        mock.get("https://burnier.ch/location/prilly-test-3p").mock(
            return_value=httpx.Response(200, text=burnier_detail)
        )

        async with httpx.AsyncClient() as client:
            bn_items = await BernardNicodAdapter().fetch(client, SearchCriteria())
            rr_items = await RegieRhoneAdapter().fetch(client, SearchCriteria())
            bu_items = await BurnierAdapter().fetch(client, SearchCriteria())

    assert len(bn_items) == 2
    renens_bn = next(x for x in bn_items if x.source_id == "9384")
    assert renens_bn.rent_total_cc == 1550
    assert renens_bn.surface_m2 == 58.0
    assert renens_bn.postcode == "1020"
    assert renens_bn.contact_email == "agent.test@bernard-nicod.ch"
    assert renens_bn.image_url == "https://www.bernard-nicod.ch/sites/default/files/ap1.jpg"

    assert len(rr_items) == 1
    assert rr_items[0].rent_total_cc == 1550
    assert rr_items[0].surface_m2 == 64.0
    assert rr_items[0].postcode == "1020"
    assert rr_items[0].contact_email == "regie.agent@grrsa.ch"

    assert len(bu_items) == 1
    assert bu_items[0].rent_total_cc == 1530
    assert bu_items[0].surface_m2 == 61.0
    assert bu_items[0].postcode == "1008"
    assert bu_items[0].contact_email == "info@burnier.ch"
