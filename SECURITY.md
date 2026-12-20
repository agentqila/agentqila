# Security policy

## Reporting a vulnerability

Please report security problems privately. Do not open a public issue, pull request or discussion for them.

Use GitHub private vulnerability reporting: open this repository's **Security** tab, choose **Report a vulnerability**
and fill in the form. Only the maintainers can see the report.

Include:

- what you found and the impact you think it has,
- the version or commit, and whether the install was local or shared mode,
- steps to reproduce, or a proof of concept,
- whether you want to be credited.

Please do not include real secrets, customer data or live credentials in a report.

## What to expect

- A reply in the private report, so you know it arrived.
- An assessment, and a fix or a mitigation plan, communicated to you in the same report.
- Credit in the release notes if you want it, once a fix is available.

This project is maintained by a small team, so we do not promise a response time or a disclosure window. We will keep
you informed in the report, and we ask that you do not publish details before a fix is available or you have agreed a
date with us.

## Supported versions

AgentQila is pre-1.0. Security fixes are made on the current main branch and the latest pre-release.

## Scope

In scope: the Rust core (`crates/`), the Python package and dashboard, the proxy, the Node package, the Docker images and
the deployment files in this repository.

Out of scope: vulnerabilities in a third-party provider, framework or dependency that AgentQila only calls
(report those upstream), and findings that need an already-compromised host.

## Background

How the product protects data, and its known limits, are described in the public docs under "Security", and in
`docs/security.md`.
