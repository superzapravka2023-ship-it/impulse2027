# Актуальная политика: Quick Exit / STOP equity $50
См. README-BYBIT-SCANNER-RU.md. Ниже историческое описание старой сборки.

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

## Смена DEMO → LIVE и ошибка «Volume принадлежит другому ключу»

Volume хранит fingerprint API-ключа. После замены ключа на real:

1. Убедись, что на **DEMO** нет открытых позиций бота.
2. В Railway Variables добавь: **`ALLOW_ACCOUNT_REBIND=1`**
3. Redeploy — бот перепривяжет volume к новому ключу (сделки в state очистит, blacklist/история останутся).
4. После успешного старта **удали** `ALLOW_ACCOUNT_REBIND` (или поставь 0) и задеплой ещё раз по желанию.
5. В Telegram: `/reset_stats` → Баланс → Старт.

**Не удаляй Volume** — иначе потеряешь blacklist и историю.
