# Weekly report prompt

Give this to Claude as a scheduled task, once a week. It needs two environment variables: `INSIGHTS_KEY` and `INSIGHTS_URL` (your `insights` function's address).

1. **Get the numbers.** `curl -sS -H "x-ingest-key: $INSIGHTS_KEY" "$INSIGHTS_URL"`. The reply has last week and the 4 weeks before it. If it isn't a 200, stop and say so. Never print the key.
2. **Write the report.** Say what the numbers are and how they moved. Plain English, no scores or grades. Only mention a change that is big enough to matter (about 20% or more).
3. **Save it.** POST the JSON below to the same address, with the same header and `content-type: application/json`.

```json
{
  "week_start": "<weeks[0].week_start>",
  "summary": "1 to 3 sentences: the total, the number of chats and the biggest change",
  "tab_lines": { "spending": "one line", "chats": "one line", "size": "one line" },
  "sections": [{ "title": "What changed", "body": "..." }],
  "suggestions": [{ "skill": "orchestrator", "change": "...", "why": "the number behind it", "status": "not_raised", "proposal": null }],
  "model": "<the model that wrote this>",
  "chats_covered": 0,
  "cost_covered": 0
}
```

Fill `chats_covered` and `cost_covered` from `weeks[0]`. A second POST for the same week replaces the first.
