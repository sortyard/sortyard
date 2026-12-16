# Telegram Bot API: the vendored contract

`schema.json` holds the parts of the Telegram Bot API the Telegram channel adapter
(`src/sortyard/notify/adapters/telegram.py`) uses, as JSON Schema (draft 2020-12), written by
hand from the API's documentation. The strict fake (`tests/fake_telegram.py`) validates every
request it is sent, and every update it delivers, against it; `tests/test_notify_telegram.py`
runs the adapter against the fake.

- Source: <https://core.telegram.org/bots/api>
- Bot API version: 9.2
- Read: 2026-12-16

What is kept: the parameters of `sendMessage`, `editMessageText`, `answerCallbackQuery` and
`setWebhook`; the response envelope (`ok`, `result`, `error_code`, `description`,
`parameters.retry_after`); and the types `Update`, `Message`, `CallbackQuery`, `User`, `Chat`,
`InlineKeyboardMarkup` and `InlineKeyboardButton`, with only the fields the adapter reads or
sends. Documented limits kept: `callback_data` is 1-64 bytes; `secret_token` is 1-256 characters
of `A-Z a-z 0-9 _ -`; `text` is 1-4096 characters (the adapter's text stays far below it).
Telegram sends the webhook's secret in the `X-Telegram-Bot-Api-Secret-Token` header.

The byte limit of `callback_data` is not expressible in JSON Schema (`maxLength` counts
characters); the fake checks it in UTF-8 bytes besides the schema.

`InlineKeyboardButton` is closed: `text` and exactly one action, `url` or `callback_data`. The
documented other actions (`callback_game`, `login_url`, `pay`, ...) are refused, as is any button
with two actions, so the fake answers 400 to a button the adapter must never send.
