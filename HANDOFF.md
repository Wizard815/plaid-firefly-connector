# Handoff: plaid-firefly-connector

For any model or person picking this repo up without the earlier chats. Written 2026-12-24. Code and docs in this repo win over this page when they differ.

Pulls bank data through Plaid into Firefly III.

## Read first
- `README.md` and `docs/`.
- Handoff share: `memory/money.md`, `threads/rewards-and-money.md`, `threads/plaid-screenshots.md`.

## Where things stand
- **`main` and the live line have diverged.** Build the next live version from branch `moneyandpoints` (2026-12-25: the live line plus Add account, the same code as `rewards-live`), not from `main` or `rewards`.
- The live folder has an uncommitted change to `gen_compose.py`. Keep it.
- PR 1: add another account at a bank you already linked. Open.

## Next steps
- Bring the live line and `main` back together, with tests, before new features.
- Try signing in to the live admin page and relinking one bank. Nobody has yet.

## Build and check
- `pytest`.

## Don't
- Don't run a plain `docker compose up -d`: it may restart the bank worker. Update only the gateway with `--no-deps gateway`.
- Don't pull a bank more often than its schedule. One bank locks the account after repeated logins.
- Don't run a full update on a bank that is in error.
- Don't put addresses, hostnames, logins, people's names or keys in this repo. Secrets live in environment files on the servers; docs name the variable only.
- Don't deploy, restart or change live settings without Wizard's OK. Tag the running image first so there is a way back.

## The rest of the notes
The full handoff (all systems, live paths, per-topic notes, project memory) is on the homelab NAS share: `HomeLab/handoff/START-HERE.md`. It isn't in this repo because it holds private details.
