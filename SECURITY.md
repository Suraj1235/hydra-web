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
- Affected component(s) (e.g. vault, MCP server, approval page, network policy)
- Steps to reproduce or a minimal proof-of-concept (describe the class of issue; full exploit code is not required and should not be shared publicly)
- Any suggested mitigations you have identified

### Response timeline

Reports are handled on a best-effort basis during developer alpha; no response-time SLA is currently guaranteed. Receipt, triage, remediation status, and coordinated disclosure will be communicated through the private advisory.

---

## Scope

### In scope

The following components are within the scope of Hydra's security policy:

- The `hydra_aci` package, its public API and the command line
- The MCP servers (stdio and HTTP), the web UI and the approval page
- The network policy that decides which addresses may be reached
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

Hydra is in **developer alpha**. Do not treat it as hardened.

- Text read from a web page is untrusted and reaches the model. The protections are deterministic checks around each act and your approval for consequential ones, not the model's judgement.
- Without a durable key (`HYDRA_VAULT_KEY`, a passphrase or an OS keychain) secrets and sign-ins are kept in memory only.
- A program that runs as your user on your computer can read your files and drive your browser. Hydra does not defend against it.

---

## Security Best Practices for Operators

1. **Grant only the sites a caller needs** (`--site`), and add `--writes` or `--store-access` only when the caller needs them.
2. **Keep approvals on** — use `--approvals all` when you want to be asked for every change.
3. **Set a durable `HYDRA_VAULT_KEY`** if sign-ins should be kept: a random 32 bytes, base64-encoded, stored in your secrets manager or environment, never in source code or config files.
4. **Run with least privilege** — a non-root user, ideally in a container with only the mounts and network access it needs.
5. **Do not run against targets you do not own or have explicit permission to access**; see [AUP.md](./AUP.md).
6. **Keep secrets in the vault or environment variables** — never in agent scripts, prompts or config files under version control.
7. **Pin dependency versions in production** until a stable release cadence exists.

---

## Disclosure Policy

Hydra follows **coordinated disclosure**:

1. The reporter submits details privately (see [Reporting a Vulnerability](#reporting-a-vulnerability) above).
2. Maintainers investigate and develop a fix, keeping the reporter informed.
3. A patch is released and a GitHub Security Advisory is published simultaneously.
4. The reporter is credited in the advisory (unless they prefer to remain anonymous).

**Safe harbor:** We consider good-faith security research conducted in accordance with this policy to be authorized. We will not pursue legal action against researchers who discover and responsibly disclose vulnerabilities under these terms. We ask only that researchers act in good faith, avoid accessing data beyond what is necessary to demonstrate the issue, and refrain from disrupting services or disclosing findings publicly before a fix is available.

---

*Last updated: 2026-12-30. For questions about this policy, open a discussion in the repository.*
