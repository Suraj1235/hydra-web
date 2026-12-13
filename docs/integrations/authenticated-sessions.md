# Authenticated Sessions in Project Hydra

Hydra uses **Head 6 (The Vault)** to provide strict, zero-trust credential injection for authenticated sessions. Unlike other tools that require you to pass plaintext passwords in the prompt or rely on persistent cloud profiles that leak your data, Hydra injects credentials directly into the browser DOM in a way that is invisible to the LLM.

Head 6 now has two authenticated execution paths:

- **Browser login/form injection:** secrets are injected into page fields through
  Head 5 governed browser actions.
- **Authenticated structured execution:** `scrape`, `crawl`, and `extract` can
  opt into a Head 6 `RequestSigner` that attaches scoped cookies or headers
  inside Hydra and redacts signer-owned values before results are returned.

## Why This Matters

When a foundation model reads your prompt or examines a page trace, it sees the capabilities, the structure, and the content. It should **never** see your password. 

1. **Zero-Trust Trace Logging:** Execution traces stored in the local SQLite Knowledge Archive (`H8`) are strictly sanitized. Passwords are never logged.
2. **Local Browser Ownership:** Credentials remain local to your machine. There is no cloud proxy to intercept your login cookies.
3. **LLM Blindness:** The model is presented with a `login(username, password)` capability, but when it attempts to call it with dummy variables, Hydra's Vault intercepts the call, maps the intent to the matching credential bundle, and executes the actual form submission natively via Playwright.
4. **Domain-Locked Structured Calls:** request signing refuses cross-domain
   attachment, so an `example.com` cookie or bearer token cannot be silently
   reused for another origin.

## How to Run Authenticated Sessions

To run a task requiring authentication, pass a `credentials` dictionary to `sdk.run()` or `sdk.scrape()`.

### Example: Running an Agent

```python
import asyncio
from hydra_aci.sdk import HydraSDK

async def main():
    sdk = HydraSDK()
    
    # 1. Define your secure credentials bundle
    my_creds = {
        "github.com": {
            "username": "my_agent_bot",
            "password": "SUPER_SECRET_PASSWORD_123"
        }
    }
    
    # 2. Pass them to sdk.run
    result = await sdk.run(
        target="github.com",
        goal="Star the 'project-hydra' repository.",
        credentials=my_creds
    )
    
    print(f"Goal success: {result['success']}")

asyncio.run(main())
```

### Example: Authenticated Structured Scrape

```python
import asyncio
from hydra_aci.sdk import HydraSDK

async def main():
    sdk = HydraSDK()
    sdk.vault.set_secret(
        "example_session",
        "sid=<cookie-value>",
        domain="example.com",
        scope={"placement": "cookie"},
    )

    result = await sdk.scrape(
        "https://example.com/account",
        formats=("prose", "metadata"),
        authenticated=True,
    )

    assert result["auth"]["source"] == "H6"
    print(result["prose"])

asyncio.run(main())
```

The returned `auth` block is intentionally small and redaction-safe. It can
tell the caller that H6 was used and which header names were prepared, but it
does not return the cookie, bearer token, API key, or raw signed request.


## How It Works Under the Hood

1. **Head 1 (Scout)** detects a login wall on the target domain.
2. **Head 6 (Vault)** receives the `credentials` dictionary and securely holds it in memory.
3. The LLM is provided a schema for a generic `login` or `fill_form` capability.
4. When the LLM attempts to fulfill the action, it emits dummy arguments (e.g., `password: "<secret>"`) because it knows it shouldn't guess passwords.
5. The **ActionExecutor** intercepts the call, identifies it as an authentication capability, and queries the Vault.
6. The Vault returns the real credential bundle for the domain, which the Executor uses to drive the Playwright `page.fill()` and `page.click()` calls.

For authenticated structured execution, the SDK calls
`SecurityVault.use_credentials(scope, callback)`. The callback receives a
`RequestSigner`, not raw secret values. The signer can prepare internal
`Cookie` or `Authorization` headers for the scoped URL and can redact
credential values from response payloads. Attempts to sign a URL outside the
stored domain/path/tool/session scope raise `SecretScopeError`.

## Human-in-the-Loop (HITL) Fallback

If a domain employs complex CAPTCHAs, MFA, or passkeys, Hydra's `sdk.run()` supports a `mode="interactive"` flag. When the Vault determines that automated credential injection has failed (or if MFA is required), Hydra pauses execution and yields control to the local desktop browser, allowing the operator to manually complete the login step before returning control to the agent loop.
