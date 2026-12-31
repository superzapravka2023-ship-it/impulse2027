# SCALP EARLY — ride the impulse (0.35% / 25s)

Goal: enter near the **start** of a micro-move, not after 0.7% is already gone.

| Param | Value |
|-------|-------|
| Window | 25 s |
| Threshold | ≥ 0.35% |
| Max (late skip) | > 0.85% |
| Confirm | 2 s hold after threshold |
| Volume | window turnover ≥ EMA |
| 1m trend | 3 minutes, flat OK |
| Orderbook | depth leans with signal |
| 24h | \|move\| ≥ 45% skip |
| Stop | −5 USDT |
| Ladder | +0.10 → +0.25 → … |
| Slots / lev | 7 / ×10 |

Direction: with impulse (long→long, short→short).
