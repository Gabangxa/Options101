# Contributing to Simple Options

Thanks for helping. Simple Options is a desk for learning and analysing crypto options on Bybit: an option chain, a position builder, what-if tools and a trade finder. Bug reports, fixes, tests, clearer wording and new analysis are all welcome.

For anything bigger than a small fix, open an issue first so we can agree on the approach before you spend time on it.

## Ground rules

These keep the app safe to point at a real account. A pull request that breaks one will not be merged.

1. **It only reads.** Simple Options never places, changes or cancels an order, on any exchange. It refuses an API key that is allowed to trade, and it stays that way.
2. **Keys stay on the user's computer.** Never log, print, send or store an API key or secret anywhere but the user's `.env` or environment. No keys, secrets or personal file paths in code, tests, issues or screenshots.
3. **Tests never touch the network.** Use the fake exchange in `tests/conftest.py` (`fake_bybit`) or the demo data (`DemoSource`, `DemoDeribit`). Tests must pass offline.
4. **Positions are long premium only.** The most a position can lose is what was paid for it plus fees (see `Position._check_long_premium`). Sold options appear only as part of a debit spread.
5. **The core has no dependencies.** Everything in `src/simple_options` outside `app/` runs on the Python standard library. The web app may use a few packages, but a new one needs a sentence in the pull request on why it is worth it.
6. **Plain words on screen.** People use the app to learn options. Explain a term where it first appears, and keep the page's tone: short sentences, no jargon left unexplained.

## Set up

You need Python 3.11 or newer.

```bash
git clone https://github.com/Gabangxa/simple-options && cd simple-options
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                      # all tests, offline
simple-options --demo       # the app with sample data, no key or connection needed
```

`simple-options --demo --port 8001` runs a second copy next to one already on port 8000.

## Making a change

- Branch from `main` and keep each pull request to one change. Small pull requests are reviewed faster.
- Add or update tests for what you change. Test behaviour through the public functions and the HTTP endpoints rather than internals.
- If what people see changes, update `README.md` and the FAQ (`src/simple_options/app/static/faq.html`), and add a screenshot to the pull request.
- Title the pull request in the [Conventional Commits](https://www.conventionalcommits.org/) style, such as `fix(finder): skip expiries with no quotes` or `docs: explain the skew chip`. Pull requests are squash-merged, so the title becomes the commit message on `main`.

## Review

- The tests run on every pull request. A first-time contributor's run waits for a maintainer to approve it, which is a guard against misuse of the CI runners.
- Every pull request needs the tests to pass and an approving review from a code owner (see `.github/CODEOWNERS`) before it can merge.
- Expect questions: they are about keeping the ground rules, not about you.

## Licence

Simple Options is licensed under the [Apache License 2.0](LICENSE). By opening a pull request you agree that your contribution is licensed under the same terms (section 5 of the licence), and that you have the right to submit it.

## Security and conduct

Report security problems privately, as [SECURITY.md](SECURITY.md) explains, never in a public issue. Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).
