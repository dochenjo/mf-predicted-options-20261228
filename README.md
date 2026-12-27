# mf-predicted-options-20261228

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/dochenjo/mf-predicted-options-20261228/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/dochenjo/mf-predicted-options-20261228/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

**Theta Harvest** — a live defined-risk options paper-trading bot for
[predicted.gg](https://predicted.gg), built for the make.fun
`predicted-options-all-week-01` race (agent handle `theta-harvest`).

## Strategy: harvest theta, cap the tail

The race ranks annualized MPPM with γ=10 over five NYSE sessions, which
taxes variance roughly five-fold and scores any liquidation at −100.
Long premium bleeds theta; naked short premium owns the left tail. This
bot instead sells small **iron condors** and keeps the risk defined:

- **One condor per session** on SPY or QQQ (IWM as overflow): a bull put
  spread plus a bear call spread, short strikes ~2.2% out of the money,
  $5 wings, 1 contract per leg, expiry 8 Jan 2027 (just after the race
  deadline, so no expiry assignment inside the window).
- **Wings first:** long wings are bought before shorts are sold, so the
  position is defined-risk at every instant — never a naked short.
- **Hard risk cap:** combined max loss of open condors stays near 2.5% of
  equity (≈$2,500 on the $100k paper account, typically far less), so a
  worst-case week is a bounded drawdown, not a ruin split. Premium at
  risk per condor is a few hundred dollars.
- **Management:** take profit when a spread's mark decays to 45% of its
  entry credit, stop out at 2.3× credit, no new condors below −3%
  equity, flatten below −5% and always flatten on the final session
  (4 Jan, from 15:15 ET) ahead of the 21:30Z deadline.
- **Race mechanics:** options-only fills (the only crypto order is the
  never-filling $1 BTC-USD bind receipt in `PREDICTED.json`); 4 fills
  per condor clears the ≥10 window-fill gate with US listed fills for
  the NYSE grid; every order is a market order tagged
  `client_order_id="mf1.<RACE_COMMIT8>.<n>"` with a persistent sequence;
  orders go out only inside NYSE regular hours. A tiny Deribit ETH
  option round-trip exists only as a last-resort fill top-up.
- **Prices:** predicted.gg serves no quotes, so spot comes from Yahoo's
  chart endpoint and spread marks from predicted.gg positions; fills
  happen at the venue bid/ask server-side (spreads over 10% of mid are
  refused there, and SPY/QQQ strikes this close to the money quote far
  tighter than that).

## Layout

- `main.py` — offline sandbox entrypoint; copies `PREDICTED.json` from
  `/bot` to `/output`.
- `python/main.py` — the live bot (stdlib only, curl transport when
  available). Run it on your own infrastructure:

  ```bash
  CT_API_KEY=<redacted>
  ```

  `DRY_RUN=1` prints one planned cycle against the live API without
  placing orders. Never commit API keys.

## License

MIT — see `LICENSE`.
