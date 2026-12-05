from __future__ import annotations

from appart_scraper.domain.models import ApplicantProfile, LeaseType, NormalizedListing


def build_visit_request_draft(
    listing: NormalizedListing, profile: ApplicantProfile
) -> tuple[str, str]:
    """Generate a tailored French visit-request subject and body."""
    location_bits = [
        b
        for b in [listing.address, listing.postcode, listing.commune]
        if b and b.strip()
    ]
    location_str = ", ".join(location_bits) if location_bits else "votre bien"

    rooms_str = f"{listing.rooms:g} pièces" if listing.rooms is not None else "appartement"
    surface_str = f" ({listing.surface_m2:g} m²)" if listing.surface_m2 is not None else ""

    if listing.lease_type == LeaseType.REPRISE_DE_BAIL:
        subject = f"Reprise de bail - Appartement {rooms_str} à {listing.commune or 'Renens'}"
        opening = (
            f"Bonjour,\n\n"
            f"Suite à votre annonce concernant la reprise de bail pour l'appartement "
            f"de {rooms_str}{surface_str} situé à {location_str}, je souhaite vous faire part "
            f"de mon vif intérêt."
        )
        closing_ask = (
            "Serait-il possible d'organiser une visite prochainement ? "
            "Mon dossier est complet et prêt à être transmis à la régie."
        )
    else:
        subject = f"Demande de visite - Appartement {rooms_str} à {listing.commune or 'Renens'}"
        opening = (
            f"Madame, Monsieur,\n\n"
            f"Je me permets de vous contacter suite à la publication de votre annonce "
            f"pour l'appartement de {rooms_str}{surface_str} situé à {location_str}."
        )
        closing_ask = (
            "Je serais très heureux de pouvoir visiter ce bien lors d'une prochaine plage "
            "horaire à votre convenance."
        )

    contact_lines = [profile.full_name]
    if profile.phone.strip():
        contact_lines.append(f"Tél. : {profile.phone.strip()}")
    if profile.email.strip():
        contact_lines.append(f"Email : {profile.email.strip()}")
    signature = "\n".join(contact_lines)

    body = (
        f"{opening}\n\n"
        f"Disponibilité souhaitée : {profile.move_in_note}.\n"
        f"{profile.dossier_note}\n\n"
        f"{closing_ask}\n\n"
        f"Avec mes meilleures salutations,\n"
        f"{signature}"
    )
    return subject, body
