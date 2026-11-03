# Clean 24-hour shadow

Before the live gate can open, the bot must complete one uninterrupted 24-hour shadow on the VPS.

## Definition

The bot runs unattended against the live exchange for 24 hours in read-only mode. It logs every order it would place and sends none.

## The run

- All 12 two-hour ticks fire on time. No crashes, restarts, or skipped bars.
- Every tick gets a fresh price feed. Zero stale or failed fetches. A failure must halt cleanly and recover on the next tick.

## Order logic

- Would-place orders match the paper ledger on the same bars exactly (levels, sides, sizes, prices). Any difference is a fail.
- Every order passes the exchange’s real rules (tick size, lot size, minimum notional).
- Client order IDs are deterministic. Kill and restart must produce no duplicate orders.

## Exchange client (read-only)

- Balance, open-order, and ticker calls succeed on every tick and stay within rate limits.
- Reconciler reports no mismatches between exchange balance and the ledger’s starting state.

## Safety rails (each tested once)

- Kill switch: creating the file stops the next tick.
- Daily-loss and size caps: a forced over-cap order is refused and logged.
- Gate: with `live.enable` missing or expired, the live path refuses. No secrets in logs or process list.

## Before opening the gate

- API key has trade permission only, withdrawals disabled, IP allowlisted to the VPS.
- Account holds only the ~$20 float.
- A person reads the 24-hour log, signs off, and issues that day’s `live.enable` token by hand.

If any check fails, fix it and start a new 24-hour run from zero.
