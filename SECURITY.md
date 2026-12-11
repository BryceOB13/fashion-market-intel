# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's private vulnerability
reporting for this repository: open the **Security** tab and choose
**Report a vulnerability**. Do not open a public issue for a suspected
vulnerability.

Useful reports include the affected file or component, the conditions needed
to reproduce the problem, and its impact. This is a single-maintainer project;
reports are read and acknowledged on a best-effort basis.

## Scope

In scope: the code in this repository, for example the SQL policy gate
(`src/fmi/agent/sql_policy.py`), the API and MCP server, secret handling in the
orchestration layer, and the share-publishing path.

Out of scope: third-party services and marketplaces, and anything that
requires credentials this repository does not contain.

## Secrets

No credentials are stored in this repository. `.env.example` contains
placeholders only, and deployment secrets are resolved at run time from the
orchestrator's secret store (see `docs/INFRASTRUCTURE.md`). If you believe you
have found a real credential anywhere in the repository or its history, please
report it through the channel above.
