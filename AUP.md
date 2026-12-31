# Acceptable Use Policy (AUP)

**Project:** Hydra — Open Agent–Computer Interface (ACI)  
**Maintainer:** Suraj Kuncham ([@Suraj1235](https://github.com/Suraj1235))  
**Repo:** [github.com/Suraj1235/Hydra-aci](https://github.com/Suraj1235/Hydra-aci)
**License:** GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)
**Last updated:** 2026-12-30

> [TODO: legal review] — Before the 1.0 release, the maintainer should have a qualified attorney review this policy for completeness and jurisdictional applicability.

---

## 1. Purpose & Scope

Hydra is an open-source engine that runs web tasks on the sites you name — preferring the machine surfaces a site already exposes (MCP, OpenAPI, GraphQL, embedded page data, the requests its own pages make) and using a browser when those are not enough. It is designed to enable **authorized agentic web automation** — helping developers, researchers, and operators build agents that interact with web interfaces they own, maintain, or have explicit permission to access.

This policy states the maintainers' responsible-use expectations and governs project-operated infrastructure, services, and community spaces. It does not modify or add restrictions to the rights granted by the GNU Affero General Public License v3.0 only. Use, modification, and distribution of Hydra's code are governed by [`LICENSE`](LICENSE); access to third-party systems remains governed by applicable law and the terms of those systems.

---

## 2. Core Principle

**Only operate on systems you own or have explicit, documented permission to access.**

This is not a technicality — it is the foundation of responsible use. Hydra provides capabilities (including browser automation, credential handling, and changes made on your behalf) that can cause real harm when directed at systems without authorization. The fact that a system is technically reachable does not mean you are permitted to automate against it.

If you are unsure whether you have permission, you do not have permission.

---

## 3. Permitted Uses

The following are examples of acceptable use. This list is illustrative, not exhaustive.

- **Your own applications and websites** — automating, testing, or integrating against infrastructure you own or control.
- **Internal and legacy tooling** — automating interactions with internal enterprise systems where you are the authorized operator.
- **Consented end-user automation** — building agents that act on behalf of users who have explicitly authorized the agent to act as them, within the scope of that authorization.
- **QA and test automation** — running automated tests against staging or production environments you operate.
- **Accessibility tooling** — building assistive interfaces that help users interact with web content, consistent with the site's terms and applicable law.
- **Academic and security research** — studying web automation, LLM tool use, or security posture, conducted within the bounds of authorization (e.g., bug bounty scope, research ethics approval, or explicit operator consent) and applicable law.
- **Personal productivity automation** — automating repetitive tasks on services you actively use and are entitled to access, where doing so does not violate those services' terms.

---

## 4. Prohibited Uses

The following uses are explicitly prohibited regardless of technical capability:

- **Unauthorized access** — using Hydra to access, scrape, or interact with any system, account, or data without the owner's permission.
- **Circumventing access controls** — bypassing authentication, paywalls, CAPTCHAs, IP restrictions, or any other access control on systems you are not entitled to access.
- **Terms of Service violations** — automating against a site or service in ways that violate its Terms of Service or equivalent agreements, where those terms govern your access.
- **Unauthorized access laws** — any activity that constitutes unauthorized computer access under applicable law, including but not limited to CFAA-type statutes (US), the Computer Misuse Act (UK), or equivalent legislation in your jurisdiction.
- **Privacy and data violations** — scraping, collecting, or processing personal data without a lawful basis under applicable privacy law (e.g., GDPR, CCPA), or in violation of a site's privacy policy where that policy governs your use.
- **Credential theft or session hijacking** — capturing, replaying, or misusing credentials, tokens, cookies, or sessions belonging to third parties.
- **Spam, fraud, and fake engagement** — generating fake reviews, votes, followers, ad clicks, or other artificial engagement; submitting fraudulent forms or transactions.
- **Ticket and sneaker botting** — using Hydra to circumvent purchase limits or queue systems on platforms that explicitly prohibit such automation.
- **Denial-of-service and abusive volumes** — sending request volumes that are intended to, or foreseeably likely to, degrade the availability or performance of a system you do not control.
- **Defeating bot protections** — modifying Hydra, or pairing it with other tools, to get past a block, challenge or bot-detection system on sites or services you do not own or have authorization to test.
- **Re-exporting in violation of law** — distributing or deploying Hydra in a manner that violates applicable export control regulations.

---

## 5. What Hydra Actually Does by Default

This section describes the shipped defaults.

- **Hydra does not disguise itself.** It has no stealth mode, fingerprint changes, user-agent disguise, CAPTCHA solving or identity rotation. A block or a challenge is reported, or handed to you to pass yourself.
- **Bulk collection obeys `robots.txt`** and the site's AI-use preferences (`hydra collect` and the crawl and map tools). A single task you ask for is not a crawl and does not consult them.
- **Requests are paced**: by default one request per second per host, and a site's rate-limit answer is waited out.
- **Private networks are closed.** Loopback, private and cloud-metadata addresses are refused, except the literal loopback or private address you type as the target and the networks you open with `--allow-private`.
- **Only you approve.** Changes pause for your approval on Hydra's own screen, and no tool call or model output can approve one. In `payments` mode (the `hydra run` and `hydra ui` default) Hydra asks before money moves and the first time a command changes something; free steps that can be undone, and later uses of a command that already succeeded and pays nothing (which can include sending or deleting), go ahead without asking. `--approvals all` (the MCP server's default) asks before every change.
- **A caller reaches only the sites you grant** (`--site`), and writes only with `--writes`.

---

## 6. Responsibility & Disclaimer

**You are solely responsible for your use of Hydra.**

It is your obligation to:

- Determine whether your intended use is legal in your jurisdiction and compliant with the terms of any third-party services involved.
- Obtain and maintain any required permissions, consents, or authorizations before automating against a system.
- Ensure that data collected or processed through Hydra is handled in compliance with applicable law.

Hydra is provided **as-is under the GNU Affero General Public License v3.0 only, with no warranty**, as described in sections 15 and 16 of [`LICENSE`](LICENSE). The maintainers make no representations regarding the fitness of this software for any particular purpose and, to the extent permitted by applicable law, are not liable for damages arising from its use or misuse.

The AGPL governs rights and obligations for the software, including corresponding-source obligations for certain modified network deployments. It does not grant permission to access third-party systems and does not indemnify users against liability for how they deploy the software.

---

## 7. Reporting Abuse & Security Issues

### Security Vulnerabilities

If you discover a security vulnerability in Hydra itself, please follow the responsible disclosure process described in [`SECURITY.md`](./SECURITY.md). Do not file public issues for unpatched vulnerabilities.

### Reporting Misuse

If you become aware of Hydra being used in violation of this policy — for example, to conduct unauthorized scraping, fraud, or access attacks — please report it.

[TODO: contact method] — Add a dedicated abuse-reporting contact (e.g., a `abuse@` email address, a private GitHub form, or a security contact in `SECURITY.md`) before the 1.0 release.

---

## 8. Changes to This Policy

This policy may be updated as Hydra's capabilities evolve or as relevant legal and community standards develop. Changes will be recorded in the repository's commit history. For significant changes, a notice will be included in the project's release notes.

Changes to this policy do not amend the software license. Any change to Hydra's license will be made explicitly in [`LICENSE`](LICENSE) and the package metadata.

---

*Hydra is built to make authorized agentic automation accessible. Keeping it legitimate is what keeps it useful — for everyone.*
