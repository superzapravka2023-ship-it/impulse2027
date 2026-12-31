# FADE EARLY — counter impulse (0.35% / 25s)

Signal detects early micro-move; **entry is inverted**.

| Signal | Entry |
|--------|--------|
| Long (Buy impulse) | **Short** |
| Short (Sell impulse) | **Long** |

Orderbook filter uses **entry** side (not signal).

| Param | Value |
|-------|-------|
| Window / threshold | 25 s / ≥0.35% |
| Max late skip | >0.85% |
| Confirm | 2 s |
| Stop / ladder | −5 / +0.10… |
| Slots / lev | 7 / ×10 |
