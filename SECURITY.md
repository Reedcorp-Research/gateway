# Security policy

## Reporting a vulnerability

Email the maintainers via GitHub's private vulnerability reporting for this
repository (Security tab → Report a vulnerability). Do not open a public
issue for an unfixed vulnerability.

## Scope

The gateway is a loopback-only mediation proxy. Its security-relevant
surfaces are:

- Authentication (`forwarded` vs `issued-loopback` key handling)
- Tool and skill filtering, and the SSE sanitizer that drops denied tool
  calls from streams
- Payload remediation
- Audit and capture logging (what is recorded, and what is stripped)
- The admin API and its token file

A finding in any of these is in scope. Findings that require an attacker who
already has loopback access and the admin token are lower severity but still
welcome.

## Design invariants we enforce in review

- The gateway never stores key bytes; manifests reference key file paths.
- Audit records strip prompt, messages, arguments, bearer tokens, and key
  lengths.
- Auth failures fail closed with 502; they never fall through to the
  upstream.
- The listener is loopback-only; remote exposure is a misconfiguration, not
  a feature.
- Manifest loading rejects unknown auth modes and invalid ids rather than
  guessing.
