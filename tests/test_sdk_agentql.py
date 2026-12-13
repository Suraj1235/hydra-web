"""`agentql_query` quotes the page; it does not pass a matcher's guess through.

⚠ THIS FILE'S EARLIER VERSION ASSERTED THE DEFECT. It mocked `page.evaluate` to
return `{"login button": "Log In"}` and asserted `agentql_query` returned that
verbatim -- i.e. it pinned "whatever the extractor picked IS the answer", which
is exactly the contract the item-53 council ruled against.

That matcher scored hit=0 of 6 across five real sites and, on
books.toscrape.com, answered "how many books are listed" with "Travel" -- a
category name stolen from a nav link's next sibling. `agentql_query` is
`extract()`'s no-LLM-key fallback, i.e. the ZERO-CONFIG path a stranger cloning
the repo gets, so that is what it served by default.

The contract now: return the page's OWN lines for a query the page states, and
OMIT the key for one it does not. Quotes, never answers.
"""

from unittest import mock

import pytest

from hydra_aci.sdk import HydraSDK

PAGE_TEXT = (
    "Example Domain\n"
    "Log In\n"
    "Search here\n"
    "This domain is for use in documentation examples.\n"
)


def _sdk_with_page(page_text: str):
    sdk = HydraSDK()
    mock_kernel = mock.AsyncMock()
    mock_session = {"enclave": mock.AsyncMock()}
    mock_page = mock.AsyncMock()
    mock_session["enclave"].start.return_value = mock_page
    mock_kernel.create_session.return_value = mock_session
    sdk.kernel = mock_kernel
    sdk._execute_browser_navigation = mock.AsyncMock(return_value={"success": True})
    # The shape `ActionExecutor.page_text` reads.
    mock_page.evaluate.return_value = {"text": page_text, "truncations": []}
    return sdk, mock_page, mock_session


@pytest.mark.asyncio
async def test_a_query_the_page_states_comes_back_as_the_pages_own_words():
    sdk, _page, _session = _sdk_with_page(PAGE_TEXT)

    result = await sdk.agentql_query("https://example.com", ["log in"])

    assert result, result
    for value in result.values():
        for line in str(value).splitlines():
            if line.strip():
                assert line.strip() in PAGE_TEXT, line


@pytest.mark.asyncio
async def test_a_query_the_page_does_not_state_omits_its_key():
    """THE HONESTY. Not a sentinel, not another element's text."""
    sdk, _page, _session = _sdk_with_page(PAGE_TEXT)

    result = await sdk.agentql_query(
        "https://example.com", ["the chief executive fax machine"]
    )

    assert "the chief executive fax machine" not in result
    assert "Not found" not in str(result)


@pytest.mark.asyncio
async def test_it_still_navigates_and_closes_the_session():
    """The plumbing this file has always guarded, unchanged."""
    sdk, mock_page, mock_session = _sdk_with_page(PAGE_TEXT)

    await sdk.agentql_query("https://example.com", ["log in"])

    sdk._execute_browser_navigation.assert_awaited_once()
    navigation_args = sdk._execute_browser_navigation.await_args.args
    assert navigation_args[0] is mock_page
    assert navigation_args[2] == "https://example.com"
    mock_page.evaluate.assert_called()
    mock_session["enclave"].close.assert_called_once()
