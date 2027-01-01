from enum import Enum

import requests
from flask import current_app
from sqlalchemy import func


class Currency(Enum):
    """Currencies that we use for payments. Maps currency to its code.

    Currently only in use with PayPal. List of all currencies supported by
    PayPal is available at https://developer.paypal.com/docs/classic/api/currency_codes/#paypal.

    Values of these must match ones that are defined in the `payment_currency`
    type in the database.
    """
    US_Dollar = "usd"
    Euro = "eur"


SUPPORTED_CURRENCIES = [code.value.lower() for code in Currency.__members__.values()]


def lookup_editor_id(editor):
    """Resolve a donation to an active account, distinguishing outages from missing names."""
    # Payment imports Currency from this module.
    from metabrainz.model import Payment, db

    if not editor:
        return None
    # PostgreSQL and autocomplete can disagree on Unicode case variants.
    # Search for the registered spelling when the local import knows it.
    user = Payment.get_active_editor(editor)
    if user is not None:
        editor = user.name
    response = requests.get(
        current_app.config["MUSICBRAINZ_BASE_URL"] + "ws/js/editor/",
        params={"q": editor}, timeout=5,
    )
    response.raise_for_status()
    results = response.json()
    if not isinstance(results, list):
        raise ValueError("Invalid MusicBrainz search response")

    # MusicBrainz autocomplete appends a pager after its ranked results.
    pages = 1
    if results and isinstance(results[-1], dict) and "pages" in results[-1]:
        pages = results[-1]["pages"]
        if type(pages) is not int or pages < 1:
            raise ValueError("Invalid MusicBrainz search page")
        results = results[:-1]

    local_id = user.id if user is not None else None
    candidates = [item for item in results
                  if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]]
    # Compare non-exact hits together using the account index's lower().
    # Python can merge distinct names (e.g. ΟΣ and ος) or miss a conflict.
    matching_names = {editor}
    other_names = [item["name"] for item in candidates if item["name"] != editor]
    if other_names:
        name = func.unnest(other_names).column_valued("name")
        matching_names.update(db.session.scalars(db.select(name).where(func.lower(name) == func.lower(editor))))
    matches = []
    for item in candidates:
        if item["name"] in matching_names:
            matches.append(item)
        elif local_id is not None and item.get("id") == local_id:
            raise ValueError("MusicBrainz account name mismatch")
    if matches:
        if any(item.get("deleted") for item in matches):
            return None
        if any(type(item.get("id")) is not int or item["id"] != local_id for item in matches):
            raise ValueError("MusicBrainz account unavailable locally")
        return local_id

    if len(candidates) != len(results):
        raise ValueError("Invalid MusicBrainz search results")
    if local_id is None:
        if pages > 1:
            raise ValueError("Incomplete MusicBrainz search")
        return None
    # A truncated page may omit the account entirely.
    if pages > 1:
        return local_id
    # MusicBrainz skips "0" and cannot match names without searchable words.
    if not results:
        query = func.plainto_tsquery("simple", editor)
        if editor == "0" or db.session.query(func.numnode(query)).scalar() == 0:
            return local_id
    # An unexplained disagreement with the import needs a retry.
    raise ValueError("Cannot confirm MusicBrainz account")
