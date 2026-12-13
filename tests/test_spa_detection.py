"""Enhanced SPA detection: escalate to the browser rung for JS-rendered pages
whose static HTML is a shell (framework mount / noscript / script-heavy),
without over-launching a browser for content-rich static pages."""

from __future__ import annotations

from hydra_aci.data.fetch_ladder import FetchLadder


def _spa(html: str) -> bool:
    fl = FetchLadder.__new__(FetchLadder)  # the helper is pure; no init needed
    return fl._looks_like_spa(html)


def test_content_rich_static_is_not_spa():
    html = "<html><body><h1>Real Article</h1>" + ("<p>" + ("word " * 40) + "</p>") * 10 + "</body></html>"
    assert _spa(html) is False


def test_sparse_but_real_static_is_not_spa():
    html = "<html><body><h1>Contact</h1><p>Email us at hi@example.com for support and questions.</p></body></html>"
    assert _spa(html) is False


def test_truly_empty_is_spa():
    assert _spa("<html><body></body></html>") is True


def test_empty_react_mount_is_spa():
    assert _spa('<html><body><div id="root"></div><script src="/main.abc.js"></script></body></html>') is True


def test_empty_next_mount_is_spa():
    assert _spa('<html><body><div id="__next"></div></body></html>') is True


def test_noscript_enable_js_is_spa():
    html = '<html><body><noscript>You need to enable JavaScript to run this app.</noscript><div id="app"></div></body></html>'
    assert _spa(html) is True


def test_script_heavy_content_light_is_spa():
    # A JS-data-loop page: sparse visible boilerplate + a big inline data script
    # that builds the DOM (the quotes.toscrape.com/js pattern).
    data = "".join('{"text":"' + ("word " * 20) + '","author":"A","tags":["a","b"]},' for _ in range(15))
    html = (
        "<html><body><div class='container'><h1>Quotes</h1><nav>Login Home About</nav></div>"
        "<script>var data=[" + data + "];for(var i in data){document.body.innerHTML+=data[i].text;}</script>"
        "</body></html>"
    )
    assert _spa(html) is True


def test_content_rich_page_with_big_script_is_not_spa():
    # Lots of real visible text + a big analytics script must NOT over-trigger
    # (the visible<400 ceiling protects content-rich pages).
    body = "<h1>News</h1>" + ("<p>" + ("sentence " * 30) + "</p>") * 12
    big_script = "<script>" + ("x=1;" * 800) + "</script>"
    assert _spa("<html><body>" + body + big_script + "</body></html>") is False


def test_content_rich_page_with_noscript_enable_js_notice_is_not_spa():
    # A content-rich server-rendered page (Wikipedia, MDN, and many others)
    # carries a <noscript> "enable JavaScript" notice for an optional widget
    # while shipping hundreds of KB of real text. Heuristic (3) must NOT flag
    # it as a shell -- the visible<400 ceiling protects it, exactly as it does
    # for the big-script case. Regression for the C7/C8 tier-D divergence.
    body = "<h1>Array.prototype.flatMap()</h1>" + ("<p>" + ("word " * 40) + "</p>") * 12
    notice = "<noscript>You need to enable JavaScript to run this app.</noscript>"
    assert _spa("<html><body>" + notice + body + "</body></html>") is False
