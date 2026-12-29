# Переход DEMO → LIVE (реальный Bybit)

## Railway Variables — что поменять

| Переменная | Было (DEMO) | Нужно (LIVE) |
|---|---|---|
| **BYBIT_MODE** | `DEMO` | **`LIVE`** |
| **BYBIT_API_KEY** | ключ demo | **ключ реального** Unified/Mainnet аккаунта |
| **BYBIT_API_SECRET** | секрет demo | **секрет реального** |

Остальное (Telegram, TG session, DATA_DIR, MAX_SIGNAL_AGE_SECONDS) **не менять**.

## Важно про баланс

- Нотионал входа **$100** и стоп **−$5** — **фиксированные USDT**, не % от депозита.
- На $120 equity: 1 позиция ≈ $20 маржи (×5), 3 слота ≈ $60 маржи; макс. серия стопов ≈ **−$15**.
- Это не «проверка баланса 1200 vs 120» — бот не масштабирует размер от equity.

## Telegram blacklist

- **🚫 Blacklist** → пришлите тикер (`MAGMA` или `MAGMAUSDT`) → бан **навсегда**
- **✅ Unblock** → тикер → снять
- После hard stop-loss по-прежнему **временный** бан 6ч (отдельно)

## Перед Стартом на LIVE

1. Bybit: API key с правом **Contracts / Trade** (без Withdraw).
2. Счёт: **USDT Perp, Cross, ×5** как на DEMO.
3. В Railway после смены переменных — Redeploy.
4. В боте: Баланс (должен показать LIVE equity ~120) → Старт.
