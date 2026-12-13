"""A Google-style ``?key=`` query parameter is a credential and must redact.

Found live: a benchmark run's log carried

    HTTP Request: POST https://generativelanguage.googleapis.com/v1beta/
    models/gemini-2.5-flash:generateContent?key=<the real API key>

`_ASSIGNMENT_RE` (audit/redaction.py:40) covers `authorization`, `token`,
`secret`, `api_key`, `apikey`, `x-api-key`, `client_secret`, `credential` --
but NOT a bare `key`. Google's Gemini endpoint passes the API key as exactly
`?key=<value>`, so the repo's own redaction owner returned that URL unchanged
and every artifact routed through `redact_sensitive` leaked the credential.

The redaction must stay TARGETED: `key=` is an ordinary word in prose and in
countless non-secret settings, so only a URL QUERY parameter (`?key=` or
`&key=`) is treated as a credential. That restriction is asserted here too --
a fix that redacts every `key=` in every string would be a different, worse
bug.
"""

from __future__ import annotations

from hydra_aci.audit.redaction import REDACTED, _redact_string, redact_sensitive

# Not a real credential: shaped like a Google API key so the pattern is
# exercised, but deliberately fake.
FAKE_KEY = "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKEFAKE12345"
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"gemini-2.5-flash:generateContent?key={FAKE_KEY}"
)


def test_the_live_leak_is_redacted() -> None:
    """The exact string shape observed in the benchmark log."""
    line = f'HTTP Request: POST {GEMINI_URL} "HTTP/1.1 200 OK"'
    out = _redact_string(line, [])
    assert FAKE_KEY not in out
    assert REDACTED in out


def test_an_ampersand_key_is_redacted() -> None:
    out = _redact_string(f"https://api.example.com/v1/thing?alt=json&key={FAKE_KEY}", [])
    assert FAKE_KEY not in out


def test_the_rest_of_the_url_survives() -> None:
    """Redaction must remove the credential, not destroy the diagnostic."""
    out = _redact_string(GEMINI_URL, [])
    assert "generativelanguage.googleapis.com" in out
    assert "gemini-2.5-flash" in out


def test_redact_sensitive_covers_nested_values() -> None:
    payload = {"request": {"url": GEMINI_URL}, "notes": [f"called {GEMINI_URL}"]}
    out = redact_sensitive(payload)
    assert FAKE_KEY not in repr(out)


def test_prose_key_equals_is_left_alone() -> None:
    """THE TARGETING. `key=` outside a URL query is not a credential."""
    for benign in (
        "the key=value pair is malformed",
        "sort key=name ascending",
        "monkey=banana",
    ):
        assert _redact_string(benign, []) == benign


def test_a_query_param_merely_ending_in_key_is_not_over_matched() -> None:
    """`?monkey=` must not be treated as `?key=`."""
    line = "https://example.com/x?monkey=banana"
    assert _redact_string(line, []) == line
