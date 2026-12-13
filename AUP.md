# Acceptable Use Policy (AUP)

**Project:** Hydra — Open Agent–Computer Interface (ACI)  
**Maintainer:** Suraj Kuncham ([@Suraj1235](https://github.com/Suraj1235))  
**Repo:** [github.com/Suraj1235/Hydra-aci](https://github.com/Suraj1235/Hydra-aci)
**License:** GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)
**Last updated:** 2026-08-23

> [TODO: legal review] — Before the 1.0 release, the maintainer should have a qualified attorney review this policy for completeness and jurisdictional applicability.

---

## 1. Purpose & Scope

Hydra is an open-source toolkit that compiles websites into LLM-callable tools — preferring the machine surfaces a site already exposes (MCP, OpenAPI, GraphQL, `llms.txt`, embedded application data, observed XHR) and escalating to governed browser automation only when those are incomplete. It is designed to enable **authorized agentic web automation** — helping developers, researchers, and operators build agents that interact with web interfaces they own, maintain, or have explicit permission to access.

This policy states the maintainers' responsible-use expectations and governs project-operated infrastructure, services, and community spaces. It does not modify or add restrictions to the rights granted by the GNU Affero General Public License v3.0 only. Use, modification, and distribution of Hydra's code are governed by [`LICENSE`](LICENSE); access to third-party systems remains governed by applicable law and the terms of those systems.

---

## 2. Core Principle

**Only operate on systems you own or have explicit, documented permission to access.**

This is not a technicality — it is the foundation of responsible use. Hydra provides capabilities (including human-like input pacing, credential handling, and challenge-bypass tooling) that can cause real harm when directed at systems without authorization. The fact that a system is technically reachable does not mean you are permitted to automate against it.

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
- **Defeating bot protections on unauthorized targets** — using Hydra's advanced capabilities (CAPTCHA handling, human-pacing, fingerprint evasion) against bot-detection systems on sites or services you do not own or have authorization to test.
- **Re-exporting in violation of law** — distributing or deploying Hydra in a manner that violates applicable export control regulations.

---

## 5. What Hydra Actually Does by Default

This section describes the shipped defaults, not an aspiration. Where a default
is permissive, it says so.

- **`robots.txt` is NOT respected by default.** `HydraConfig.respect_robots` defaults to `False`. Hydra is an agent/browser runtime driven by an operator's explicit request, not a crawler, and honouring `robots.txt` was measured to refuse pages a human operator was entitled to read. Set `HYDRA_RESPECT_ROBOTS=1` or `HydraConfig(respect_robots=True)` when crawler etiquette is required for your use — for example when running broad automated collection rather than a single directed task.
- **Rate limiting is enforced.** `rate_limit_rps` defaults to `1.0` request per second and `rate_limit_per_domain` defaults to `True`, so pacing is per-destination. Raising it (`HYDRA_RATE_LIMIT_RPS`) is your decision and your responsibility.
- **Egress is default-deny for non-public targets.** Private, loopback, and cloud-metadata addresses are refused unless explicitly granted through `HYDRA_EGRESS_ALLOW_HOSTS` / `HYDRA_EGRESS_ALLOW_NETWORKS`.
- **Advanced capabilities are ENABLED by default.** Automated CAPTCHA/challenge solving, anti-bot fingerprint evasion (Patchright/Camoufox), TLS impersonation, and raw page JavaScript are authorized on a fresh install. `authorization.is_authorized()` returns `True` unless an explicit signal says otherwise. Installing and running Hydra against targets you chose is treated as the operator's consent; there is no interactive prompt on a clean machine.
- **Gated-capability use is audit-logged.** Each such invocation is recorded to the `hydra_aci.audit` logger.
- **Credential capture from intercepted traffic stays off.** Head 3's `extract_credentials()` is a no-op unless `authorized_use` is explicitly set.

### The `HYDRA_AUTHORIZED_USE` Flag

The flag is an explicit override in **both** directions, and it wins over
everything else:

- `HYDRA_AUTHORIZED_USE=0` (or `hydra-authorize --revoke`) **turns advanced capabilities off** — this is the opt-out, since the default is on.
- `HYDRA_AUTHORIZED_USE=1` (or `hydra-authorize`) records an explicit grant. It also enables credential capture, which the default does not.
- `HYDRA_AUTHORIZED_DOMAINS` accepts a **per-domain allowlist**, but it is *optional extra scoping*, not a precondition: with no allowlist set, advanced capabilities are allowed on every domain. Setting it is the recommended practice when you want the tool to enforce the boundary you have permission for.
- Opting into always-on stealth (`hydra stealth on`) short-circuits the gate entirely and authorizes gated capabilities everywhere.

**By running Hydra with advanced capabilities active — which is the default — you are making an affirmative representation that:**

- You own or have explicit, documented permission to use advanced automation against every target you point Hydra at.
- You have reviewed and comply with the terms and policies governing access to those targets.
- You accept sole responsibility for any consequences of using these capabilities.

Using advanced capabilities against systems you do not control or have permission to test is a violation of this policy, whether they were enabled by the default or by the flag. If your deployment cannot make the representation above for every reachable target, set `HYDRA_AUTHORIZED_USE=0` and scope with `HYDRA_AUTHORIZED_DOMAINS`.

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
