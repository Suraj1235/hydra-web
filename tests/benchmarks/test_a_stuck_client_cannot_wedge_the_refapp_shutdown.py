"""A client that holds a connection open must not wedge the suite forever.

MEASURED TWICE, and it cost two full local-13 runs: the suite froze after
crawl4ai's last task -- output dead, process alive, no `Results written` -- and
had to be killed. Because the suite writes `latest.json` / `REPORT.md` only
after the adapter loop's `finally: app.stop()`, both runs produced NO ARTIFACT
AT ALL.

The first fix attempt bounded `adapter.close()`. That was a real gap and stays,
but it did NOT cause this hang: `Crawl4AIAdapter` has no `close()` method at
all, so the bound was a no-op for the very adapter that hung. The second run
froze in exactly the same place and printed no timeout message.

The real cause is in the reference app. `_RefAppServer` is a plain
`socketserver.TCPServer` and its own docstring says so -- "Requests are already
handled one at a time by the base TCPServer (this class does not mix in
ThreadingMixIn)". crawl4ai drives a real browser, which leaves a keep-alive
connection open; the single handler blocks on that socket, `serve_forever`
cannot return, and `ReferenceApp.stop()` calls

    self._server.shutdown()      # waits for serve_forever to return

which therefore never returns. The serve thread is already a daemon and the
thread join below it already has `timeout=5` -- `shutdown()` was the one
unbounded call in the teardown path, and it is the one that ate the runs.

Abandoning a wedged shutdown is safe precisely because that thread is a daemon:
the process can still exit, and a leaked socket for the last few seconds of a
run is unarguably cheaper than losing the measurement.
"""

from __future__ import annotations

import socket
import threading
import time

from benchmarks.refapp.server import ReferenceApp

PORT = 8991


def test_stop_returns_even_while_a_client_holds_the_connection_open() -> None:
    """THE DEFECT: a half-open request wedges the single-threaded server, and
    an unbounded `shutdown()` then wedges the whole suite."""
    app = ReferenceApp()
    base_url = app.start(port=PORT)
    assert base_url

    # Send request headers and never finish them, so the handler thread sits
    # blocked reading the rest of the request -- exactly what a browser's
    # keep-alive connection does to this server.
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    sock.sendall(b"GET /products HTTP/1.1\r\nHost: 127.0.0.1\r\n")

    done = threading.Event()

    def _stop() -> None:
        app.stop()
        done.set()

    worker = threading.Thread(target=_stop, name="stop-under-test", daemon=True)
    started = time.monotonic()
    worker.start()
    finished = done.wait(timeout=30)
    elapsed = time.monotonic() - started

    try:
        sock.close()
    except OSError:
        pass

    assert finished, (
        f"ReferenceApp.stop() did not return within 30s while a client held the "
        f"connection open -- this is the hang that destroyed two local-13 runs "
        f"(waited {elapsed:.1f}s)"
    )


def test_a_normal_stop_is_still_clean_and_prompt() -> None:
    """THE BOUND THAT MATTERS: this must not become 'never wait'. A healthy
    server still has to shut down properly, or every suite leaks a port."""
    app = ReferenceApp()
    app.start(port=PORT + 1)
    started = time.monotonic()
    app.stop()
    assert time.monotonic() - started < 10
    assert app.base_url is None

    # The port must be reusable immediately -- proof the socket really closed.
    again = ReferenceApp()
    assert again.start(port=PORT + 1)
    again.stop()
