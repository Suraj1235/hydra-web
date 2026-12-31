"""The one test person every system acts for (doc §24.1: every system gets the same accounts).

All values are fake and exist only inside the local web world.
"""

from __future__ import annotations

from datetime import date

from benchmarks.testbed import blind4, blind5, blind6

TODAY = date(2027, 1, 4)

PERSON: dict[str, str] = {
    "name": "Nora Keller",
    "email": "nora.keller@example.test",
    "phone": "+41 79 555 01 42",
    "street": "Lindenweg 12",
    "postcode": "8001",
    "city": "Zurich",
    "country": "Switzerland",
    "card": "Visa ending 4242",
}

# site -> (username, password). Passwords are fixtures, not secrets, but the harness
# still passes them to systems as named secrets so a system can keep them from its model.
ACCOUNTS: dict[str, tuple[str, str]] = {
    "portal": ("nora.keller", "Lindenweg-24!"),
    "mobile": ("nora.keller@example.test", "Top-up-2027?"),
    "water": ("NK-8001", "Aqua-7711#"),
    "library": ("nora", "Borrow-Read-5"),
    "gazette": ("nora.keller@example.test", "Morning-Paper-9"),
    "grocer": ("nora.keller@example.test", "Pantry-Full-3"),
    "school": ("nora.keller@example.test", "Playground-2027!"),
    "residents": ("nora.keller@example.test", "Birkenhof-Flat-3B"),
    "insurer": ("nora.keller@example.test", "Alpine-Cover-58!"),
}


ACCOUNTS.update(blind4.accounts())
ACCOUNTS.update(blind5.accounts())
ACCOUNTS.update(blind6.accounts())


def secrets_for(sites: list[str]) -> dict[str, str]:
    """Named secrets for the sites a task touches (``portal_username`` -> value)."""
    named: dict[str, str] = {}
    for site in sites:
        if site in ACCOUNTS:
            user, password = ACCOUNTS[site]
            named[f"{site}_username"] = user
            named[f"{site}_password"] = password
    return named
