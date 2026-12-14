# Security policy

Evalry runs untrusted, model-generated code and holds tenants' evaluation data, signing keys and audit records, so we take
security reports seriously and want to hear about problems before anyone can exploit them.

## Reporting a vulnerability

**Please do not open a public issue, pull request or discussion for a security problem.** Report it privately:

- **Email:** [nikhil.scales.systems@gmail.com](mailto:nikhil.scales.systems@gmail.com) with the subject `Evalry security`.
- If private vulnerability reporting is enabled on this repository, you can use the "Report a vulnerability" button on its
  Security tab instead.

Include what you can of:

- what is affected (a component, a route, a command, a commit or version) and what an attacker gains;
- steps to reproduce, or a proof of concept, kept as small as possible;
- your assessment of the impact, and any fix you already have in mind.

Please do not send real credentials, production data or anyone's personal data. Synthetic data is enough to show a problem.

## What to expect

This is an early-stage project maintained by one person, so these are targets, not guarantees:

- an acknowledgement of your report within **5 working days**;
- an assessment, and a plan or a request for more detail, within **14 days**;
- a fix or a mitigation as soon as we can make one, then a public advisory once users have had a chance to update. We will credit
  you if you want credit, and keep your name out if you prefer.

We ask you to give us reasonable time to fix a problem before you disclose it, and we will not ask you to wait indefinitely.

## What is in scope

The areas where a flaw matters most, roughly in order:

- **The sandbox.** Anything that lets untrusted code escape its container, reach the network, read the hidden tests or the
  expected values, read another job's data, or run on the host or in the control plane.
- **Tenant and project isolation.** Reading or changing another tenant's data, including through the API, the database roles,
  row-level security, object storage or a worker.
- **Held-out data.** Any route by which held-out dataset items, or their tests, references or answers, reach a caller who should
  not see them, including through run results, logs and error messages.
- **Authentication and authorisation.** Bypassing the token checks, escalating a role, or acting as an approver without the role.
- **Integrity of decisions.** Forging or altering a gate decision, a signature, a baseline, an approval or an audit record, or
  breaking the audit log's hash chain without detection.
- **Secrets and privacy.** Leaks of keys, tokens or personal data into logs, records or responses.
- **The supply chain.** The pinned runner images and their verification, the dependencies, and the release workflow.

## Out of scope

- Findings that need an already-compromised host, a stolen signing key or a malicious administrator.
- Volumetric denial of service, and automated scanner output with no demonstrated impact.
- Social engineering of maintainers or users, and physical attacks.
- Weaknesses in a third-party service Evalry talks to (a model provider, your identity provider), unless Evalry's use of it is
  what makes them exploitable.
- The documented limits of container isolation: Evalry's sandbox is a hardened container, not a microVM, and a kernel-level escape
  is a known residual risk. A concrete, reproducible escape is still very much in scope.

## Supported versions

Evalry is in early development and has no stable release yet. Security fixes go into the `main` branch, and we recommend running
the latest commit. Once there are releases, this section will say which ones receive fixes.

## Good-faith research

If you make a good-faith effort to follow this policy, stay within what you need to show the problem, and do not access or
disclose other people's data, we will treat your research as authorised and will not pursue action against you.

## A note on claims

This policy describes how we handle reports. It is not a certification or an attestation of any kind. Compliance mapping and
certifications are for each organisation's own security and legal teams to decide.
