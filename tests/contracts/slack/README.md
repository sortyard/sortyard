# Slack Web API: the vendored fragment

`fragment.json` is cut from Slack's published OpenAPI (Swagger 2.0) description of its Web API.
The strict fake Slack (`tests/fake_slack.py`) and the Slack channel adapter
(`src/sortyard/notify/adapters/slack.py`) are both held to it by `tests/test_slack_contract.py`.

- Source: <https://github.com/slackapi/slack-api-specs>
- File: `web-api/slack_web_openapi_v2.json`
- Commit: `bc08db49625630e3585bf2f1322128ea04f2a7f3` (read 2026-12-16)

What is kept: for `conversations.open`, `chat.postMessage` and `chat.update` (the `OPERATIONS`
list in `extract.py`), the accepted media types, the parameters, and the success and error
response schemas, with every definition they refer to. Descriptions and examples are dropped.

To refresh, download the file at a newer commit and run:

```sh
python tests/contracts/slack/extract.py slack_web_openapi_v2.json <commit>
```

`block_actions.schema.json` is not in that description (Slack publishes none for interaction
payloads): it is written by hand from Slack's documentation of the `block_actions` payload
(<https://api.slack.com/reference/interaction-payloads/block-actions>, read 2026-12-16), for
the fields the adapter reads and the fake sends. The request signature is as documented at
<https://api.slack.com/authentication/verifying-requests-from-slack> (v0, HMAC-SHA256 of
`v0:<timestamp>:<body>` under the signing secret).
