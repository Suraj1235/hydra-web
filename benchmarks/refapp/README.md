# benchmarks/refapp — Hermetic Local Reference Application

A deterministic, self-contained HTTP server used by Hydra benchmark tasks.
It runs on `http.server` / `socketserver` inside a daemon thread so it starts
and stops within a single test process.  No external dependencies are required
beyond the standard library and the packages already installed in the project
virtual-environment.

---

## Quick start

```python
from benchmarks.refapp.server import ReferenceApp

app = ReferenceApp()
base_url = app.start(port=8099)   # "http://127.0.0.1:8099"
# ... exercise routes ...
app.stop()
```

Or run the built-in self-test:

```
python -m benchmarks.refapp.server
```

---

## Routes

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | HTML home page linking to `/products`, `/products-drift`, `/docs/api`, `/contact`, `/login`, `/page1` |
| GET | `/products` | HTML table of 5 fixed products (name + price) plus a related crawl link |
| GET | `/products-drift` | Alternate product layout for local-13 drift extraction |
| GET | `/api/products` | JSON array of 5 product objects |
| GET | `/api/products/{id}` | JSON single product (404 if not found) |
| GET | `/api/docs` | JSON method/signature description for docs extraction |
| GET | `/openapi.json` | Minimal OpenAPI 3.0 spec describing the products API |
| GET | `/docs/api` | HTML method/signature documentation for docs extraction |
| GET | `/contact` | HTML form posting to `/submit` |
| POST | `/submit` | Returns 200 with `SUBMISSION_OK` and echoes the submitted name |
| GET | `/page1` | Links to `/page2` |
| GET | `/page2` | Links to `/page3` |
| GET | `/page3` | Leaf page |
| GET | `/login` | HTML login form posting to `/login` |
| POST | `/login` | 302 + session cookie on valid creds; 401 otherwise |
| GET | `/protected` | 200 `PROTECTED_OK` with valid session cookie; 401 otherwise |

**BFS crawl** starting at `/page1` visits 3 pages total: `/page1`, `/page2`,
and `/page3`.

---

## Ground-truth constants

Import these in scorer code for deterministic verification:

```python
from benchmarks.refapp.server import (
    PRODUCTS,           # list of 5 dicts: id, name, price
    CRAWL_PAGE_COUNT,   # 3
    SUBMISSION_MARKER,  # "SUBMISSION_OK"
    LOGIN_USER,         # "demo"
    LOGIN_PASS,         # "demo123"
)
```

| Constant | Value |
|----------|-------|
| `PRODUCTS` | 5-item list: Widget A ($9.99), Gadget B ($24.99), Doohickey C ($4.49), Thingamajig D ($49.95), Whatchamacallit E ($14.00) |
| `CRAWL_PAGE_COUNT` | `3` |
| `SUBMISSION_MARKER` | `"SUBMISSION_OK"` |
| `LOGIN_USER` | `"demo"` |
| `LOGIN_PASS` | `"demo123"` |

---

## Design notes

* **Stdlib only** — `http.server`, `socketserver`, `json`, `urllib`, `re`,
  `threading`.  Zero new pip dependencies.
* **Daemon thread** — the server thread is `daemon=True` so it does not block
  process exit if `stop()` is not called.
* **Address reuse** — `allow_reuse_address = True` allows rapid restarts in
  tests.
* **Deterministic** — all data is hard-coded; no randomness, no I/O to disk,
  no network calls.
* **Session** — the `/login` → `/protected` flow uses a simple `HttpOnly`
  cookie named `refapp_session`.  There is no server-side session store; the
  cookie value itself is the credential (`authenticated`).
