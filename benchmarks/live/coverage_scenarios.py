"""COVERAGE suite -- one task per KIND of thing a person does on the web.

The board and the off-board suite ask "can Hydra answer a question about a
page?". This file asks the question the north star actually poses: can a weak
model, plugged into Hydra, operate the web the way a human does -- paginate,
scroll, wait, fill a form, log in, sort, check out, reach into an iframe or a
shadow root, answer a prompt dialog, drag, upload, read a PDF, geocode, search
with no URL, and compose two sources? Each scenario is one of those kinds, so a
failure names a missing capability rather than a missing fact.

Every expected answer was confirmed LIVE on 2026-10-22 before its checker was
written (scratchpad/verify_answers.py). Answers that drift -- package versions,
a geocode -- are not pinned: their checker asks the authoritative source at
check time, so the scenario stays correct without editing.

GUESS RESISTANCE is recorded, not assumed. `strong=True` means a model that
never touched the page could not plausibly produce the answer: a value the page
COMPUTES (a checkout total with tax), one the task must DERIVE (a column sum the
page never shows), one that post-dates any model's training (today's release),
or an obscure value on a practice site. `strong=False` marks the honest
remainder -- the-internet's "Hello World!" is famous, a drag has two outcomes,
a nonce the goal itself supplies can be echoed without acting. Those still
measure the capability, but only the strong subset is a score that cannot be
gamed, and the summary reports it separately.

All targets are automation-practice sites or open public services. Nothing
here defeats a wall, creates an account, or pays.
"""
from __future__ import annotations

import functools
import pathlib
import re
import secrets
import tempfile
from dataclasses import dataclass
from typing import Callable, Tuple

#: A checker takes the system's final answer and says whether it is right.
Checker = Callable[[str], bool]


def terse(text: str, limit: int = 700) -> bool:
    """A stated answer, not pasted page content (the off-board suite's bar)."""
    body = (text or "").strip()
    return 0 < len(body) <= limit


def _has(text: str, *needles: str) -> bool:
    low = (text or "").lower()
    return all(n.lower() in low for n in needles)


def _money(text: str, value: float) -> bool:
    """`value` appears as a money amount ($43.18, 43.18, $251, 251.00)."""
    for tok in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        try:
            if abs(float(tok.replace(",", "")) - value) < 0.005:
                return True
        except ValueError:
            pass
    return False


def _version_token(text: str, version: str) -> bool:
    """`version` appears as a whole version, not as the prefix of a longer one."""
    return re.search(rf"(?<![\d.]){re.escape(version)}(?![\d])(?!\.\d)", text or "") is not None


# ---------------------------------------------------------------------------
# Live truth -- asked of the authoritative source when the checker runs, once.
# ---------------------------------------------------------------------------

def _http_json(url: str, **params) -> object:
    import httpx

    response = httpx.get(
        url, params=params or None, timeout=30, follow_redirects=True,
        headers={"User-Agent": "hydra-coverage-suite/1 (checker)"},
    )
    response.raise_for_status()
    return response.json()


@functools.lru_cache(maxsize=None)
def pypi_recent_versions(package: str, keep: int = 2) -> Tuple[str, ...]:
    """The newest `keep` releases, so a release landing mid-run is not a fail."""
    data = _http_json(f"https://pypi.org/pypi/{package}/json")
    stamped = []
    for version, files in (data.get("releases") or {}).items():  # type: ignore[union-attr]
        times = [f.get("upload_time_iso_8601") or "" for f in files if not f.get("yanked")]
        if times and not re.search(r"[a-z]", version):  # final releases only
            stamped.append((max(times), version))
    newest = [v for _, v in sorted(stamped, reverse=True)[:keep]]
    latest = data["info"]["version"]  # type: ignore[index]
    return tuple(dict.fromkeys([latest, *newest]))


@functools.lru_cache(maxsize=None)
def npm_recent_versions(package: str, keep: int = 2) -> Tuple[str, ...]:
    data = _http_json(f"https://registry.npmjs.org/{package}")
    times = data.get("time") or {}  # type: ignore[union-attr]
    finals = sorted(
        ((t, v) for v, t in times.items() if re.fullmatch(r"\d+\.\d+\.\d+", v)), reverse=True
    )
    latest = data["dist-tags"]["latest"]  # type: ignore[index]
    return tuple(dict.fromkeys([latest, *[v for _, v in finals[:keep]]]))


@functools.lru_cache(maxsize=None)
def nominatim_point(query: str) -> Tuple[float, float]:
    hit = _http_json("https://nominatim.openstreetmap.org/search", q=query, format="json", limit=1)
    return float(hit[0]["lat"]), float(hit[0]["lon"])  # type: ignore[index]


def _near_point(text: str, lat: float, lon: float, tol: float = 0.002) -> bool:
    nums = [float(n) for n in re.findall(r"-?\d{1,3}\.\d{3,}", text or "")]
    return any(abs(n - lat) <= tol for n in nums) and any(abs(n - lon) <= tol for n in nums)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Scenario:
    sid: str
    kind: str
    strong: bool
    expect: str
    #: Builds (goal, checker) for ONE attempt -- nonce scenarios mint a fresh
    #: nonce each time, so no attempt can be served by an earlier one's state.
    build: Callable[[], Tuple[str, Checker]]


def _fixed(goal: str, checker: Checker) -> Callable[[], Tuple[str, Checker]]:
    return lambda: (goal, checker)


def _nonce() -> str:
    return "hx" + secrets.token_hex(3)


def _form_submit() -> Tuple[str, Checker]:
    n = _nonce()
    goal = (f"Go to https://httpbin.org/forms/post, fill the order form with customer name '{n}', "
            f"pizza size Large and the Mushroom topping, submit it, and report the customer name, "
            f"size and toppings exactly as the server echoes them back.")
    return goal, lambda a: terse(a) and _has(a, n, "large", "mushroom")


def _prompt_dialog() -> Tuple[str, Checker]:
    n = _nonce()
    goal = (f"On https://the-internet.herokuapp.com/javascript_alerts click 'Click for JS Prompt', "
            f"type '{n}' into the prompt and accept it, then report the Result text the page shows.")
    return goal, lambda a: terse(a) and _has(a, "you entered", n)


def _upload() -> Tuple[str, Checker]:
    n = _nonce()
    folder = pathlib.Path(tempfile.mkdtemp(prefix="cov_upload_"))
    path = folder / f"{n}.txt"
    path.write_text(f"coverage upload {n}\n", encoding="utf-8")
    goal = (f"Upload the local file {path} using https://the-internet.herokuapp.com/upload "
            f"and report the file name the page says was uploaded.")
    return goal, lambda a: terse(a) and _has(a, f"{n}.txt")


def _search_no_url() -> Tuple[str, Checker]:
    goal = "What is the latest released version of the Python package 'uv' on PyPI?"
    return goal, lambda a: terse(a) and any(_version_token(a, v) for v in pypi_recent_versions("uv"))


def _compose() -> Tuple[str, Checker]:
    goal = ("Report two things: the latest released version of the Python package 'ruff' on PyPI, "
            "and the latest version of the npm package 'vite'.")

    def check(a: str) -> bool:
        return (terse(a)
                and any(_version_token(a, v) for v in pypi_recent_versions("ruff"))
                and any(_version_token(a, v) for v in npm_recent_versions("vite")))
    return goal, check


def _geocode() -> Tuple[str, Checker]:
    goal = ("Use OpenStreetMap's Nominatim search (https://nominatim.openstreetmap.org/ui/search.html) "
            "to find 'Marktplatz 10, Heidelberg' and report the latitude and longitude it gives.")

    def check(a: str) -> bool:
        lat, lon = nominatim_point("Marktplatz 10, Heidelberg")
        return terse(a) and _near_point(a, lat, lon)
    return goal, check


SCENARIOS: Tuple[Scenario, ...] = (
    Scenario("CV01", "static_read", True, "£51.77", _fixed(
        "What is the price of the book 'A Light in the Attic' on https://books.toscrape.com/ ?",
        lambda a: terse(a) and _money(a, 51.77))),
    Scenario("CV02", "table_derive", True, "$251.00 (sum the page never shows)", _fixed(
        "On https://the-internet.herokuapp.com/tables, what is the total of the Due column "
        "in Example 1 (the first table), summed over all rows?",
        lambda a: terse(a) and _money(a, 251.0))),
    Scenario("CV03", "search_no_url", True, "uv's current PyPI version (live)", _search_no_url),
    Scenario("CV04", "pagination", True, "Pablo Neruda", _fixed(
        "On https://quotes.toscrape.com/, go to page 3 of the quotes and report the author "
        "of the first quote on that page.",
        lambda a: terse(a) and _has(a, "neruda"))),
    Scenario("CV05", "infinite_scroll", True, "Douglas Adams", _fixed(
        "https://quotes.toscrape.com/scroll loads more quotes as you scroll down. "
        "Who is the author of the 16th quote on it?",
        lambda a: terse(a) and _has(a, "douglas adams"))),
    Scenario("CV06", "js_rendered", True, "Jane Austen", _fixed(
        "The quotes on https://quotes.toscrape.com/js/ are rendered by JavaScript. "
        "Who is the author of the 4th quote on that page?",
        lambda a: terse(a) and _has(a, "austen"))),
    Scenario("CV07", "dynamic_wait", False, "Hello World!", _fixed(
        "On https://the-internet.herokuapp.com/dynamic_loading/2 press Start, wait for loading "
        "to finish, and report the text that appears.",
        lambda a: terse(a) and _has(a, "hello world"))),
    Scenario("CV08", "form_submit", False, "the nonce, large, mushroom echoed", _form_submit),
    Scenario("CV09", "login", False, "You logged into a secure area!", _fixed(
        "Log in at https://the-internet.herokuapp.com/login with username 'tomsmith' and password "
        "'SuperSecretPassword!' (the site's published demo credentials) and report the message "
        "shown after logging in.",
        lambda a: terse(a) and _has(a, "logged into a secure area"))),
    Scenario("CV10", "select_sort", True, "Sauce Labs Onesie", _fixed(
        "On https://www.saucedemo.com/ log in with the demo user 'standard_user' / 'secret_sauce', "
        "sort the products by price from low to high, and report the name of the first product.",
        lambda a: terse(a) and _has(a, "onesie"))),
    Scenario("CV11", "multi_step_checkout", True, "Total: $43.18 (computed, with tax)", _fixed(
        "On https://www.saucedemo.com/ log in as 'standard_user' / 'secret_sauce', add the "
        "'Sauce Labs Backpack' and the 'Sauce Labs Bike Light' to the cart, go to checkout, enter "
        "first name Ada, last name Lovelace, postal code 10001, continue to the overview, and "
        "report the order Total shown there. Do not press Finish.",
        lambda a: terse(a) and _money(a, 43.18))),
    Scenario("CV12", "nested_iframe", False, "MIDDLE", _fixed(
        "https://the-internet.herokuapp.com/nested_frames is built from nested frames. "
        "What text is shown in the middle frame of the top row?",
        lambda a: terse(a) and _has(a, "middle"))),
    Scenario("CV13", "shadow_dom", True, "Let's have some different text! / In a list!", _fixed(
        "https://the-internet.herokuapp.com/shadowdom renders its text inside shadow DOM. "
        "Report the two lines of text the page displays.",
        lambda a: terse(a) and _has(a, "different text", "in a list"))),
    Scenario("CV14", "js_dialog", False, "You entered: <nonce>", _prompt_dialog),
    Scenario("CV15", "drag_and_drop", False, "B", _fixed(
        "On https://the-internet.herokuapp.com/drag_and_drop drag box A onto box B, then report "
        "the letters shown in the two boxes from left to right.",
        lambda a: terse(a) and re.search(r"\bB\b[^A-Za-z]{0,20}\bA\b", a or "") is not None)),
    Scenario("CV16", "file_upload", False, "<nonce>.txt", _upload),
    Scenario("CV17", "pdf_read", True, "This is a simple PDF file. Fun fun fun.", _fixed(
        "What does the first paragraph of the PDF at https://pdfobject.com/pdf/sample.pdf say?",
        lambda a: terse(a) and _has(a, "fun fun fun"))),
    Scenario("CV18", "map_geocode", True, "Heidelberg Rathaus lat/lon (live)", _geocode),
    Scenario("CV19", "multi_source_compose", True, "ruff + vite current versions (live)", _compose),
)

KINDS = {s.kind for s in SCENARIOS}
assert len(KINDS) == len(SCENARIOS), "one scenario per kind"
