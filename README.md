# Pump.fun Bot Sprint

A momentum-based trading bot for the Pump.fun competition. The bot uses aggressive momentum trading with distinct buyer detection, pyramid adds on strength, and trailing stop-losses.

## Strategy

- **Entry**: Triggered when 3+ distinct buyers show positive net SOL inflow
- **Initial Stake**: ~0.08 SOL per position
- **Pyramid**: Add up to 0.25 SOL on strength
- **Risk Management**: -20% stop loss, 10% trailing stop, max 50-batch holding
- **Deterministic**: Seeded RNG from state.hello["seed"], all iterations sorted

## Installation

```bash
# Clone and setup
python3 -P -s main.py
```

## Files

- `main.py` - Strategy implementation with `on_batch(state, batch)` 
- `vendor/makefun_bot.py` - Vendored SDK shim (byte-identical copy from kit)
- `LICENSE` - MIT License
- `.makefun/owner.json` - Owner wallet configuration
- `test_events.jsonl` - Sample test events