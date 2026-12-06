"""France Travail (French public employment service), "Offres d'emploi v2" API.

Needs an application on https://francetravail.io subscribed to that API, with its
credentials in .env (OAuth2 client credentials).
"""

from typing import Any

import httpx

from app.config import get_settings
from app.models import Posting, Source
from app.sources.common import join_sections, make_posting, parse_iso

TOKEN_URL = "https://entreprise.francetravail.fr/connexion/oauth2/access_token"
SEARCH_URL = "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search"
DETAIL_URL = "https://candidat.francetravail.fr/offres/recherche/detail/{id}"
SCOPE = "api_offresdemploiv2 o2dsoffre"


class FranceTravailError(RuntimeError):
    pass


def get_token(client: httpx.Client) -> str:
    settings = get_settings()
    if not settings.france_travail_client_id:
        raise FranceTravailError("FRANCE_TRAVAIL_CLIENT_ID is missing from .env")
    response = client.post(
        TOKEN_URL,
        params={"realm": "/partenaire"},
        data={
            "grant_type": "client_credentials",
            "client_id": settings.france_travail_client_id,
            "client_secret": settings.france_travail_client_secret.get_secret_value(),
            "scope": SCOPE,
        },
    )
    if response.status_code != 200:
        # OAuth error bodies never contain the secret: safe to show.
        raise FranceTravailError(f"token refused ({response.status_code}): {response.text[:200]}")
    return str(response.json()["access_token"])


def parse(offer: dict[str, Any]) -> Posting:
    salary = (offer.get("salaire") or {}).get("libelle")
    contract = offer.get("typeContratLibelle") or offer.get("typeContrat")
    experience = offer.get("experienceLibelle")
    url = (offer.get("origineOffre") or {}).get("urlOrigine") or DETAIL_URL.format(id=offer["id"])
    return make_posting(
        source=Source.FRANCE_TRAVAIL,
        source_id=str(offer["id"]),
        url=url,
        title=offer.get("intitule") or "",
        company=(offer.get("entreprise") or {}).get("nom") or "Undisclosed company",
        location=(offer.get("lieuTravail") or {}).get("libelle") or "",
        description=join_sections(
            f"Contract: {contract}" if contract else None,
            f"Salary: {salary}" if salary else None,
            f"Experience: {experience}" if experience else None,
            offer.get("description"),
        ),
        published_at=parse_iso(offer.get("dateCreation")),
    )


def fetch(client: httpx.Client, keywords: list[str], region: str | None = None) -> list[Posting]:
    """Search each keyword (up to 150 results each) and merge the results."""
    if not keywords:
        raise FranceTravailError("no keywords: set france_travail.keywords in config/search.yaml")
    headers = {"Authorization": f"Bearer {get_token(client)}", "Accept": "application/json"}
    offers: dict[str, dict[str, Any]] = {}
    for keyword in keywords:
        params = {"motsCles": keyword, "range": "0-149"}
        if region:
            params["region"] = region
        response = client.get(SEARCH_URL, params=params, headers=headers)
        response.raise_for_status()
        # 204 = no results (empty body).
        results = response.json().get("resultats", []) if response.content else []
        for offer in results:
            offers[str(offer["id"])] = offer
    return [parse(offer) for offer in offers.values()]
