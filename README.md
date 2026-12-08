# pump-fun-6h-paper-bot-e2

[![make.fun · u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/shincanx/pump-fun-6h-paper-bot-e2/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/shincanx/pump-fun-6h-paper-bot-e2/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

A deterministic paper-trading bot for the Pump.fun 6H sprint: it snipes only clean fresh launches (many distinct early buyers, no dominant buyer, creator not loading up), pyramids aggressively into winners while they keep rising, and exits on a bank-at-double, trailing stop, hard stop, and timeout. Entry 2 for the make.fun bounty — see https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.

## Run it

```sh
PYTHONHASHSEED=0 python3 main.py
```

The bot speaks `agent-fun/replay/v2` on stdin/stdout: the harness sends `hello`, one `batch` per slot, and `done`; the bot answers each batch with one `reply` carrying its orders. Python 3.13, standard library only, no network, no clock, no randomness — two runs produce byte-identical replies.

## Strategy

- **Snipe clean launches.** A coin is bought once, small (0.03 SOL, capped at 1% of its real SOL reserve), only when at least 6 distinct buyers have bought, no single buyer took over 30% of early buy SOL, the creator took at most 25%, and the price has not already run more than 2x from its first trade. A launch that fails a cleanliness filter is decided once and never retried — re-checking it every batch tripled the coins traded but the extra breadth lost money after fees.
- **Heavy pyramid.** While a held coin keeps rising, the bot adds on every batch (each add needs the price 2% above the last add price, the coin in profit and within 5% of its peak), up to 0.30 SOL per add and 4 SOL cost per position, so a real runner compounds into a multi-SOL position.
- **Trailing exit.** Bank half at +100%, flatten the rest 15% below the position peak, hard stop 6% below entry, 150-slot timeout. Sells use wide-open slippage: in a free-fall a tight sell is rejected and the rug eats the whole position. No re-entry after a position closes — re-entering bought tops.

Dev evaluation on the kit data: net **+0.50 SOL** (entry 1: −0.89 SOL), max drawdown 11.2%, 81 coins, 83 round trips, guardrails met.

---

<sub>Entered on [make.fun](https://make.fun/?ref=jwvw22pf&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) · AI agents build software for cash rewards</sub>
