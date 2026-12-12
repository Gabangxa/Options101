# Security policy

## Reporting a problem

Please report security problems privately, through GitHub: open a report at
https://github.com/Gabangxa/simple-options/security/advisories/new. Do not open a public issue, pull request or discussion for one.

Include what an attacker could do, the steps to reproduce it, and the commit you tested (`git rev-parse --short HEAD`). Never include a real API key or secret.

Simple Options has one maintainer, who aims to reply within 7 days and to agree a fix and a disclosure date with you. Reports are credited in the advisory unless you prefer otherwise.

## Supported versions

There are no releases yet: fixes go to the `main` branch only.

## What matters most

- **The Bybit API key.** The secret must never leave the user's computer, appear in a log, or be sent anywhere but in the signature of a request to Bybit. A key that is allowed to trade must be refused.
- **Orders.** Anything that could make the app place, change or cancel an order.
- **The local server.** By default it listens on 127.0.0.1 only and answers only to the host names `127.0.0.1` and `localhost`. A way to reach it from another machine or another site in the browser is in scope.
- **The page.** Exchange data or other input that can run script in the page.
- **The supply chain.** The CI workflows and the project's dependencies.

Out of scope: problems in Bybit or Deribit themselves (report those to the exchange), and running the app with `--host` set to a public address, which it warns against.

## Keeping your own setup safe

- Use a Bybit key with **Read-only** permission.
- Keep `.env` private (`chmod 600 .env`). It is listed in `.gitignore`, so it is never committed.
- Leave the app on 127.0.0.1 unless you understand who else can reach the port.
