# V12.4 FADE + protections

## Режим
- FADE: сигнал long→short, short→long
- Стоп новых сделок −10.00, stall OFF, 3 слота
- Blacklist 6ч после hard stop-loss по тикеру
- BTC guard: |move| ≥ 1.5% за 15 мин → пауза; ≤ 0.6% → авто-старт
- TAKE: внизу P&L сутки + неделя (Минск)

## Не трогать env для ядра; опционально
| MAX_SIGNAL_AGE_SECONDS | 8 |
| STALL_EXIT | 0 |
