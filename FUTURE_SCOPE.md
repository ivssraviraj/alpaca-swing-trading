# Swing engine future work

| Priority | Work | Evidence of completion |
|---|---|---|
| Paper rollout | Exercise the real paper broker and durable database through the scenarios in [ACCEPTANCE.md](ACCEPTANCE.md). | Record order acknowledgement, fill, protective legs, restart reconciliation and alert delivery against a dedicated paper account. |
| Sector coverage | Supply a verified, maintained sector map for the dynamic universe, including an explicit policy for funds. | Report coverage and review symbols left UNKNOWN before evaluating concentration limits. |
| Earnings reversals | Verify daily bars, split adjustments and 14-day ATR for DELL and ADI on November 25. | Reproduce their 20.0% and 12.0% modeled stop distances. Compare alternative stops in replay with costs before changing the 7% cap. |
| Selection research | Compare the liquidity top 100 with a fixed watchlist and a broader news/earnings discovery universe. | Compare opportunity coverage, drawdown and returns after costs on held-out dates using point-in-time inputs. |
| Event evidence | Evaluate confirmed release timestamps, actual versus expected results, guidance and post-release price confirmation. | Test event setups separately from ordinary breakouts and pullbacks without using future information. |
| Forward monitoring | Collect market-hours outcomes across sessions for each setup and rejection stage. | Measure match frequency, fill quality, exposure and outcomes, including under IEX coverage limits. |
| Operations | Validate backups, recovery, missed schedules and private audit retention. | Document recovery drills and a retention policy before reducing verbose diagnostics. |

November 25 baseline: the 2:05 PM ET dry run found zero patterns across 100 symbols. The closing-bar observation found two earnings reversals, both above the stop-distance cap. Neither run exercised AI review or broker submission.
