# Data model

The §3 domain objects are frozen as JSON Schemas in [`spec/`](../spec/), and everything else is
derived from them:

- **Python models** — `sortyard.models` holds one frozen dataclass per object (and per nested
  shape), generated into `src/sortyard/models/_generated.py` by `python -m
  sortyard.models.codegen`. Never edit that file: change the schema, regenerate, commit both.
  `Model.from_dict()` / `to_dict()` convert to and from the schema's JSON form;
  `sortyard.models.MODELS` maps each schema file to its model.
- **Postgres** — [`charts/sortyard/migrations/`](../charts/sortyard/migrations/) holds numbered SQL
  migrations, applied in order by `migrate.sh`, which the chart runs as a Job after every
  install and upgrade. Each §3 object has a table in the `sortyard` schema whose `doc` JSONB
  column is the object exactly as its schema defines it; the other columns are generated from
  `doc`. Definitions are keyed by `(id, version)` and are immutable; everything else by `id`.
  A released migration is never edited: the runner refuses one whose file changed.
- **Event ledger** — `sortyard.event` is append-only (UPDATE, DELETE and TRUNCATE are refused;
  the same holds for the DecisionLog and AuditLog). `SELECT sortyard.append_event(doc)` assigns
  the event its `seq` and is idempotent: the same event appended twice records once, while
  reusing an id for different content is refused. `sortyard.object_history(kind, id)` returns
  one object's events in ledger order.
