# Security Policy

Hydra is an open Agent-Computer Interface (ACI) currently in **developer alpha**. We take security seriously and are actively hardening the project toward a stable release. This document explains how to report vulnerabilities, what we consider in scope, and our current known security posture.

---

## Supported Versions

Because Hydra has not yet reached 1.0, only the **latest commit on `main`** and the most recent tagged pre-release receive security fixes. Older tags are unsupported.

| Version        | Supported          |
|----------------|--------------------|
| `main` (HEAD)  | Yes                |
| Latest pre-release tag | Yes       |
| Older tags     | No                 |

Once 1.0 ships, this table will be updated with a formal support window.

---

## Reporting a Vulnerability

**Please do not open a public GitHub issue for security vulnerabilities.**

### Primary channel — GitHub Security Advisories

Use GitHub's private vulnerability reporting to submit a report confidentially:

[https://github.com/Suraj1235/Hydra-aci/security/advisories/new](https://github.com/Suraj1235/Hydra-aci/security/advisories/new)

This keeps the details private while giving maintainers time to assess and patch before any public disclosure.

No secondary security email is currently published. Use GitHub's private vulnerability reporting channel so reports remain confidential and auditable.

### What to include

A useful report typically includes:

- A clear description of the vulnerability and the potential impact
- Affected component(s) (e.g. vault, MCP server, WebSocket transport, a specific adapter)
- Steps to reproduce or a minimal proof-of-concept (describe the class of issue; full exploit code is not required and should not be shared publicly)
- Any suggested mitigations you have identified

### Response timeline

Reports are handled on a best-effort basis during developer alpha; no response-time SLA is currently guaranteed. Receipt, triage, remediation status, and coordinated disclosure will be communicated through the private advisory.

---

## Scope

### In scope

The following components are within the scope of Hydra's security policy:

- The `hydra` core package and its public API surface
- Built-in adapters (browser, shell, file-system, etc.)
- The MCP server and WebSocket server implementations
- The credential vault and key management logic
- Default configuration shipped with the repository

### Out of scope

The following are generally out of scope:

- **User misconfiguration** — issues that arise solely because an operator has deployed Hydra in an insecure way contrary to documented guidance
- **Use against unauthorized targets** — testing or attacks conducted against systems the researcher does not own or have explicit permission to access; see [AUP.md](./AUP.md) for Hydra's Acceptable Use Policy
- **Third-party dependency vulnerabilities** — please report those directly to the upstream project; we will track and upgrade affected dependencies as fixes become available
- **Denial-of-service via resource exhaustion** without a demonstrated security impact beyond availability

If you are unsure whether something is in scope, err on the side of reporting it privately and we will help clarify.

---

## Known Security Posture

Hydra is in **early beta**, and we want to be transparent about areas that are still being hardened rather than leave users with a false sense of production readiness. The following items are tracked as P0 work in the [production-readiness plan](./docs/plans/2026-06-12-hydra-production-readiness.md):

- **Credential-vault key lifecycle** — rotation, expiry, and re-encryption of vault-held secrets are not yet fully implemented. Operators should treat the vault as a convenience layer and apply defense-in-depth (container isolation, restricted file permissions).
- **Cookie encryption** — session/cookie encryption is being reviewed and strengthened; the current implementation may not meet the bar expected for public-facing deployments.
- **JavaScript execution isolation** — the current approach to restricting JS evaluation is a best-effort heuristic. Replacing it with a proper isolated-world execution model (e.g. a sandboxed renderer context or equivalent) is in progress. Until that work lands, treat any untrusted page content as potentially capable of influencing agent-controlled JS evaluation.

We describe these areas at a high level so that operators can make informed deployment decisions. We do not publish step-by-step exploitation details here.

Hardening work is active and progressing. Watch the [production-readiness plan](./docs/plans/2026-06-12-hydra-production-readiness.md) and the project's changelog for updates.

---

## Security Best Practices for Operators

Until Hydra reaches a hardened 1.0, we strongly recommend the following:

1. **Set a durable `HYDRA_VAULT_KEY`** — use a cryptographically random value of at least 32 bytes; store it in your secrets manager or environment, never in source code or committed config files.
2. **Run in a container with least privilege** — Hydra should run as a non-root user inside an isolated container with only the filesystem mounts and network access it genuinely needs.
3. **Keep the authorized-use gate enabled by default** — only disable it if you have a specific, understood reason to do so. It exists to prevent the agent from acting against targets you did not intend to authorize.
4. **Do not run against targets you do not own or have explicit permission to access** — this is both a security and a legal concern; see [AUP.md](./AUP.md).
5. **Keep all secrets in the vault or environment variables** — never hard-code credentials, API keys, or tokens in agent scripts, prompts, or config files checked into version control.
6. **Pin dependency versions in production** — until the project reaches 1.0 and a stable release cadence, pinning avoids unexpected transitive changes.
7. **Monitor and rotate credentials regularly** — given that vault key lifecycle management is still maturing, proactive rotation reduces the blast radius of any future issue.

---

## Disclosure Policy

Hydra follows **coordinated disclosure**:

1. The reporter submits details privately (see [Reporting a Vulnerability](#reporting-a-vulnerability) above).
2. Maintainers investigate and develop a fix, keeping the reporter informed.
3. A patch is released and a GitHub Security Advisory is published simultaneously.
4. The reporter is credited in the advisory (unless they prefer to remain anonymous).

**Safe harbor:** We consider good-faith security research conducted in accordance with this policy to be authorized. We will not pursue legal action against researchers who discover and responsibly disclose vulnerabilities under these terms. We ask only that researchers act in good faith, avoid accessing data beyond what is necessary to demonstrate the issue, and refrain from disrupting services or disclosing findings publicly before a fix is available.

---

*Last updated: 2026-06-11. For questions about this policy, open a discussion in the repository or reach out via the secondary contact above.*
