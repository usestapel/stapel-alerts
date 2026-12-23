# stapel-alerts — MODULE.md

> Agent-facing map of this module: what it provides, where to extend it
> without forking, and what not to do. Kept in the same commit as any change
> to a seam. See also README.md, CONFIG.MD and CHANGELOG.md.

## What this module provides

- **`Issue` / `ErrorEvent`** — the tracker and the occurrences. `Issue` is one
  bug (fingerprint, service, status, counters, first/last seen, `fixed_in_*`,
  `regressed_at`); `ErrorEvent` is one occurrence with the full trace and the
  redacted context. `Service` is the registry of processes allowed to report,
  each with a key stored only as a sha256.
- **A normaliser and a grouping rule** (`normalise.py`) — uuid/hex/int/
  timestamp/address substitution, path-head stripping, generated-frame
  dropping, `fingerprint()`, `similarity()` and `should_group()`. The
  threshold is 0.9 over normalised frames; a trace under four frames groups
  only on an exact match.
- **Inputs that need no host code** — a WARNING+ logging handler, a DRF
  exception handler, Celery's `task_failure`, core's `bus_event_parked` (DLQ
  parks and task-ledger `unprocessable`), and a wrapper around
  `deliver_to_subscribers`. All wired in `AppConfig.ready()`.
- **Two reporting paths** — in-process when this service owns the store, HTTP
  with `X-Service-Key` when it does not, plus a bounded buffer, backoff retry
  and a Telegram fallback. Both run on a background delivery worker;
  `capture()` only enqueues.
- **An API for agents** — list/detail/patch/fix, JSON only, ETag, stable ids.
- **Notifications, metrics, retention, GDPR erasure, Sentry export.**

**Why an alert store rather than a log shipper.** A log shipper answers "what
did the system say"; a tracker answers "which bugs are open, which are fixed,
and which came back". The second question is the one a fix wave is
reconciled against, and it needs a row per bug with a status — not a search
over text.

## Extension points (fork-free)

### 1. `STAPEL_ALERTS["MODE"]` — topology (axis)

`"auto"` (default) reads the presence of `OWNER_URL`: a monolith configures
nothing, a microservice configures the two settings it obviously needs.
`"owner"` / `"reporter"` force it. This is the only axis that changes what the
module *is* rather than what it captures.

### 2. `STAPEL_ALERTS["NOTIFY"]` — the fallback channel (import-string seam)

A dotted path to `notify(subject, body) -> bool`, a callable, `"telegram"`
(the shipped sender), or `"none"`. This is where a deployment plugs in
whatever it actually reads at 3am. `"telegram"` prefers stapel-notifications'
`TELEGRAM_PROVIDER` when that is configured, and falls back to a direct Bot
API call from `STAPEL_ALERTS["FALLBACK"]` — deliberately, because in a small
fleet the notifications module lives in the alerts owner, and a fallback that
needs the thing that is down is not a fallback.

### 3. `alerts_exception_handler` — the 5xx input (settings seam)

```python
REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "stapel_alerts.inputs.alerts_exception_handler",
}
```

It delegates to core's `stapel_exception_handler` — the envelope stays core's,
the response a client sees does not change — and captures what came back as a
5xx or as `None`. A host that would rather not replace the handler can call
`stapel_alerts.inputs.capture_exception(exc, context)` from its own.

### 4. Serializer seams — `SerializerSeamMixin`

Every view exposes `request_serializer_class` / `response_serializer_class`.
Subclass the view, set the attribute, remount the URL.

### 5. The input switches — `CAPTURE_5XX`, `CAPTURE_CELERY`, `CAPTURE_DLQ`,
`LOG_LEVEL`, `LOG_EXCLUDE`

Each input is individually switchable. `LOG_EXCLUDE` is the loop-breaker:
records from `stapel_alerts.*` are never captured, because a failure to report
an alert logs an error which becomes an alert which fails to report.

### 6. `STAPEL_ALERTS["MONITORING"]` — the blind-spot watchdog (axis)

`PROMETHEUS_URL` empty (the default) = off. Configured, `TARGETS` / `METRICS`
/ `HEARTBEAT_ALERT` / `ALERTMANAGER_URL` say what to look at, and
`stapel_alerts.beat.get_alerts_beat_schedule()` is the schedule to splat into
`CELERY_BEAT_SCHEDULE`. `manage.py alerts_watch_monitoring` is the same pass
for cron; `--dry-run` prints without filing.

### 7. The two comm facts — `alerts.issue.opened` / `alerts.issue.regressed`

Schemas in `schemas/emits/`, registered by core's `autoload_schemas()`,
validated on every emit. Subscribe with `@on_action`. Two facts, not one per
occurrence.

### 8. Grouping knobs — `SIMILARITY_THRESHOLD`, `SIMILARITY_CANDIDATES`

Lower the threshold to merge more aggressively. Think twice: a wrong merge
hides a live bug behind one marked fixed, and that failure is silent.

## Mechanisms that exist — do not rebuild them

- **`superseded_loggers()`.** Core logs a DLQ park *and* (from 0.68.1)
  announces it; a comm handler failure is both logged and returned. When the
  structured input is connected it registers the logger it supersedes, so the
  log line does not open a second issue with a different fingerprint. If you
  add an input that duplicates a log line, register it the same way.
- **The rate limiter carries what it dropped.** A suppressed occurrence is
  folded into the next accepted event's `occurrences`. Do not "fix" the
  limiter by counting rows — the count is the fact, the events are the sample.
- **`Service.authenticate` looks up by hash**, so the plaintext key never
  reaches a slow-query log. There is no code path that reads a key back.
- **`services.record` is the only writer.** It does the duplicate check,
  grouping, the regression flip and the event cap in one transaction (the
  ledger row and the event commit together), and queues the Sentry forward,
  metrics, notifications and the comm fact for after the commit: no network
  I/O runs under the issue lock. Creating an `Issue` or an `ErrorEvent`
  directly skips all of it.
- **`ReportView` is never inside `ATOMIC_REQUESTS`** (`ReportView.as_view`
  marks it non-atomic on every database). Each event is its own
  transaction, which locks at most one issue row, so the lock order is
  trivially fixed and two batches over the same issues in opposite order
  cannot deadlock or wait out a reporter's `TIMEOUT_SECONDS`. Do not wrap
  the loop in one transaction.
- **Intake is idempotent per `(source, event_id)`.** `capture()` mints the
  id; `record(event_id=..., source=...)` claims it in `ReceivedEvent` (its
  own table: the event cap and retention delete `ErrorEvent` rows while a
  re-delivery can still arrive) before touching an issue, and returns
  `services.DUPLICATE` for a key it holds. The source is who minted the id:
  the service the key authenticates (`ReportView`), the owner's own
  `SERVICE` (in-process), the body's `service` for a staff replay — never
  the body's claim under a key. A duplicate is a key whose row exists: any
  other integrity error on the claim (an id sequence behind the rows) is a
  store failure, never a duplicate. The ledger row also records the event
  it stored and when the post-commit Sentry forward was done
  (`forwarded_at`: Sentry returned an id, or no DSN): a duplicate of a key
  whose forward is not done (the process died after the commit, or the
  forward failed) forwards it. Nothing else retries a forward. The issue row is locked for the update
  (`select_for_update`), and a concurrent create of one fingerprint updates
  the winner's row. Do not dedupe by reading first: the unique index is the
  lock.
- **`capture()` cannot raise, and is re-entrancy guarded.** Every caller is on
  a failure path.
- **`capture()` never blocks on delivery (`_delivery`).** It appends to a
  bounded queue (`QUEUE_MAX`, full = the new event is dropped, counted in
  `alerts_dropped_total` and the digest, one throttled WARNING) and returns.
  One daemon thread per process delivers in both modes, with the re-entrancy
  flag raised (an ERROR logged while delivering files nothing) and, in owner
  mode, `close_old_connections()` around the store; the worker's own
  connection is closed as soon as the queue is empty and when the worker
  stops, so an idle process holds no backend whatever `CONN_MAX_AGE` says.
  Because the store is written outside the caller's transaction, an alert
  raised inside a transaction that later rolls back is kept. With
  `DELIVERY="sync"` a capture inside the caller's open transaction stores
  only its own event, in a savepoint of that transaction, and attempts
  nothing else; the event is in flight (`transport._Pending`, its own
  `on_commit` hook) and no other thread and no worker attempts it. The
  commit releases it and gives the held events one bounded attempt, outside
  the transaction; a rolled-back transaction or savepoint (the hook gone
  from `run_on_commit`, or the transaction over without it) holds it again
  at that thread's next capture; a dead thread's or a stale
  (`IN_FLIGHT_STALE_SECONDS`) mark is held again by anyone. Held events are
  attempted only outside a caller transaction. `transport._report_lock` is
  never held across a store: events are taken under it, stored without it,
  settled under it. Every owner-mode store waits at most
  `STORE_LOCK_TIMEOUT_MS` for a row lock on PostgreSQL (`SET LOCAL`, scoped
  to its savepoint and restored before the release); a lock waited out is
  one event held, not an unreachable store. Do not hold a lock of this
  library across a database or network call a request thread waits for, and
  do not attempt held events inside a caller's transaction: that is how two
  requests deadlocked half in Python, half in PostgreSQL. An owner's
  first store failure that says the store is unreachable
  (`transport._unreachable`: a connection or operational error other than a
  lock timeout or deadlock, a broken transaction, a `ProgrammingError` only
  for a missing table, column or schema) holds the rest of the attempt and
  backs off; do not loop over every held event against a dead database. The caller's
  `context` is copied at capture time by a walk (`transport.json_safe`):
  every `Mapping` (not only `dict`), dataclasses, namedtuples and
  pydantic-shaped models are walked with their keys; keys become plain
  strings (an Enum key as its value, or `Cls.NAME[=value]`), cycles
  `"<cycle>"`; an unknown object is its type name, never its `repr` (a repr
  can carry a secret no key points at); the copy is bounded
  (`JSON_SAFE_MAX_NODES` / `_STRING` / `_CHARS`, `"<truncated>"`).
  Never flatten a container into one string — redaction
  (`redaction.redact`) matches on key names, per segment of a stringified
  key (`redaction.is_secret_key`; see "What is redacted" below). It runs
  twice: in `capture()` on the walked copy before it is queued
  (`bounded=False`: redact only, the copy's markers travel), so a secret
  never leaves the process in clear, and again in `record()`, which also
  cuts. The event `capture()` queues already satisfies the
  receiver's `ReportEventSerializer` (`transport.wire_event`: no NUL, lone
  surrogate or non-finite number, non-blank vocabularies, a uuid or no
  `user_id`/`event_id`, a non-text value in a text field as its type
  name; every text field cut to the store's own column bound). A request
  the receiver refuses as a whole (any 4xx, 5xx, no answer, a 2xx other
  than a 202 or a 207 that reads whole with both lists) is held whole
  (backoff, fallback naming the cause); never drop on such a refusal — it
  does not say which event is bad, and an outage or a misconfigured
  replica refuses healthy events too. See "The dropping rule" below. The
  receiver parses `NaN` and repairs each event with `wire_event` before
  validating, so an older reporter's held batch is accepted. A body is
  bounded by `BATCH_MAX_BYTES`; a 413 on several events halves the limit
  and re-sends, the learned limit doubles back after `RECOVER_AFTER`
  delivered requests; an event refused alone with a 413 is held uncut
  while the rest go on; only an event bigger than `BATCH_MAX_BYTES` itself
  goes as a `fit_event` copy. `flush()` attempts every held event, also one
  inside its own backoff step, without counting it toward parking. The
  retry schedule is
  state on the outage buffer ("no attempt before T"), never a sleep, so an
  unreachable owner costs one attempt per backoff step however many captures
  happen. The queue, its locks and the retry state are rebuilt in a forked
  child (`os.register_at_fork` plus a pid check). Exit flushes with a bounded
  deadline (`atexit`, Celery `worker_process_shutdown`). `stapel_alerts.flush
  (timeout) -> bool` is the test seam; `DELIVERY="sync"` is the emergency
  switch back to the caller's thread — not the old behaviour (one attempt,
  backoff as state, context copied, `occurred_at` added). A capture when no
  thread can start (interpreter shutdown) is delivered inline. Do not put I/O back in `capture()`.
- **Ownership is read from what the process serves, not from URLs.**
  `checks.serves_report_endpoint()` walks `ROOT_URLCONF` for `ReportView`;
  a process that serves it and resolves as a reporter under `MODE="auto"` is
  boot error `E003`; the fix is one line,
  `STAPEL_ALERTS["MODE"] = "owner"` in that service. The receiver also logs once when events arrive claiming
  its own `SERVICE`. Do not "detect" self-posting by comparing `OWNER_URL`
  with the host's own address.
- **The alert tables are copies, not CDN claim holders.** `Issue` and
  `ErrorEvent` declare `CDN_EXEMPT_FIELDS` for every column that copies error
  text (not `Issue.note`, which a person writes), so a ref quoted in a message is not a finding of core's
  `cdn_claims_audit`. Inert on cores that predate the audit.
- **The issue fact is emitted AFTER commit, in its own transaction.** Not in
  the ingest's atomic block, where the rest of the fleet emits. `emit` marks
  its transaction rollback-only when it fails, so emitting inside the ingest
  would mean a broken outbox *deletes* the alert row. The bus is the thing
  whose failures this store records. Do not "fix" this to match the fleet
  pattern without reading `services.emit_issue_fact`.
- **The watchdog's message is fixed per (check, target).** The run's numbers
  live in the event context, out of the fingerprint, so a scrape gap that
  recurs every night is one issue with a count of ninety and not ninety
  issues. Do not put the gap length back into the message.
- **Recovery only closes checks the run actually asked.** `expected_checks()`
  is the universe; a finding's absence is evidence of recovery only if the
  question was put. Closing a check that was removed from the config would
  write a lie into the tracker that the tracker then repeats forever.

## The dropping rule

A signal from the receiver says how THAT receiver is configured, not that
the event is bad. The reporter drops an event only on evidence a broken,
misconfigured, older or partly failing receiver cannot produce. Exactly:

1. The receiver names it in `refused_events` of a 207 that reads whole, with
   a reason in the closed list `transport.FINAL_REASONS` (`invalid`). The
   receiver gives `invalid` only for an event that fails the library's own
   `ReportEventSerializer` after the repair — a check no host setting
   touches: `occurred_at` is parsed by `serializers.WireDateTimeField`
   (ISO 8601 by library code, no offset = UTC), never by
   `REST_FRAMEWORK["DATETIME_INPUT_FORMATS"]` or `TIME_ZONE`. After the
   repair the only such event is one whose `occurred_at` is not ISO 8601,
   which `capture()` never produces.
2. AND the same answer newly stored another event of the chunk (its
   `accepted` count). A duplicate, an ignored event or one held for retry
   is no evidence: each is what a misconfigured receiver answers too.
3. AND the answer states the reporter's own wire schema (`schema` ==
   `serializers.WIRE_SCHEMA`). Another library version may validate by
   another rule, and a stricter one refuses healthy events as `invalid`.

A 207 that names every event of a chunk and refuses one for good is held
whole, the owner marked down, the fallback raised.

Everything else is kept and sent again: what a host's
`request_serializer_class` refuses (`retry_events`, reason `rejected`), a
store failure (`store_failed`), a reason off the list, an `invalid` without
proofs 2 and 3, a 207 that cannot be read or lacks a list. A request
refused as a whole marks the owner down (backoff, outage digest). An event
kept one by one while the same receiver stores the events around it does
not: it goes again on its own step of `RETRY_BACKOFF` (`transport._due`;
events captured meanwhile go at once), so its attempts are spaced by the
schedule, and once it has been kept in `PARK_AFTER_ATTEMPTS` such attempts
AND `PARK_AFTER_MINUTES` have passed since the first, it is parked — out
of the retry loop, counted (`alerts_dropped_total{reason="parked_<reason>"}`)
and named in a digest with its reason (the last ten listed, all counted,
cleared only once NOTIFY took it). An attempt in which the receiver stored
nothing, or refused a chunk whole, measures nothing and never counts
toward parking. Owner mode applies the same rule to the events its local
store fails to write. A drop that does happen
is counted (`alerts_dropped_total{reason="refused_invalid"}`), logged (one
WARNING a minute) and sent to the NOTIFY seam as its own digest (the first
at once, then at most once per `FALLBACK_AFTER_MINUTES`, with the events'
lines).

**The wire schema is a contract.** `WIRE_SCHEMA` names one rule of
`ReportEventSerializer`; bump it with any change to what that serializer
accepts, and never make a schema stricter under the same number.
`tests/test_wire_schema.py` pins each number to the shape of the event
serializer `ReportSerializer` validates by (with the constants, regexes and
helpers of this library its code reads) and
pins what schema 1 accepts, so neither can change silently. Every
`POST /report` answer states it (`schema`).

Why a misconfigured owner or replica cannot lose an event under this rule:
its host settings cannot make the library's check fail, and what its host
serializer refuses is `rejected`, which is never dropped — whichever replica
answers, in whatever order, the event is retried until one stores it.

## What is redacted

`redaction.redact` replaces a value with `"***"` when its KEY names a
secret, in the reporter (before queueing) and in the store (before writing).

- **Names:** core's `STAPEL_OBSERVABILITY["REDACT_FIELDS"]` (read at call
  time; by default `access_token`, `api_key`, `apikey`, `authorization`,
  `client_secret`, `cookie`, `otp`, `passwd`, `password`, `private_key`,
  `refresh_token`, `secret`, `session`, `token`) plus
  `redaction.ALERTS_REDACT_FIELDS` (`set-cookie`, `x-api-key`, `api-key`,
  `secret_key`, `proxy-authorization`, `x-auth-token`, `x-csrftoken`,
  `csrftoken`, `sessionid`, `session_id`, `accesstoken`, `new_password`,
  `password1`, `password2`). The reporter uses ITS core settings, the store
  its own.
- **Matching:** exact, ignoring case, `-` equal to `_`, a camelCase boundary
  read as `_` (`X-Api-Key`, `x_api_key`, `xApiKey`, `secretKey` match;
  `xapikey` does not); applied to the whole key and to each segment of it,
  segments split on anything but letters, digits, `_` and `-`
  (`('user', 'password')`, `Cls.TOKEN`, `user.password`); a segment with
  Django's `HTTP_` prefix also matches without it (`HTTP_AUTHORIZATION`).
  `password_hint`, `token_count`, `passwords` do not match.
- **Where:** every mapping at any depth (dicts, `Mapping`s, dataclasses,
  namedtuples and models walked by `json_safe` into dicts), and the second
  item of a two-item list whose first item is a secret name
  (`request.META.items()`).
- **Containers outside `context`** are printed masked: a message is what
  0.5.2 put there (`str(value)`, `record.getMessage()`), with every value
  under a secret key name replaced (`redaction.safe_str` / `safe_repr`: a
  string `'***'`, an int `normalise.INT_PLACEHOLDER`, so the fingerprint
  reads it as it read the number). That covers `capture({...})`,
  `logger.error({...})`, `logger.error("x %s", {...})` (`%s`, `%r`,
  `%(key)s`), `logger.exception(exc)` and an exception whose default
  `__str__` prints its arguments (`ValueError({...})`), in the message and
  in the trace's exception line, for every exception in the chain;
  `OrderedDict`, `defaultdict`, `deque` and dict views are walked the same
  way. A class, a function, a dataclass, a namedtuple or any other object
  with its own `__repr__` is that repr, with each `name=value` and
  `'name': value` (a dotted `obj.name=` too, names up to 128 characters)
  whose name is a secret masked (`redaction.mask_text`). Do not
  change what these print: the fingerprint is taken over it, and a changed
  text reopens every existing issue (`tests/test_fingerprint_stability.py`
  pins 0.5.2's values for 44 inputs). An exception class or object with its
  own `__str__` keeps its text.
- **NOT redacted:** values are never read. A secret inside a value under an
  ordinary key (`{"note": "Bearer abc"}`, a URL with a token in its query),
  inside an exception's own `__str__` — `KeyError`, `OSError` and its
  subclasses, `ImportError`, `SyntaxError`, Django's and DRF's
  `ValidationError`, `subprocess.CalledProcessError` print their arguments
  unmasked, in the message and the trace —, in an `ExceptionGroup`'s
  sub-exceptions or an exception's notes (trace only), in an own repr in
  any form but `name=value` / `'name': value` (`<Conn postgres://u:secret@db>`,
  `password: x`, `--password x`, `DB_PASSWORD=x`, `dbPassword=x`; of
  `password=a b` only `a`),
  a source line in a traceback, a plain-text `message`, `request_path` or
  `release` travels and is stored as it is. In `context`, an object that is
  not walked becomes its type name, never its repr.

## For tests

- Consumer tests asserting alert rows need `stapel_alerts.flush()` and
  `django_db(transaction=True)`: delivery runs on a background thread with
  its own database connection, which a rolled-back test transaction cannot
  contain. A Django `TestCase` (or plain `django_db`) test asserting alert
  rows breaks: the rows commit outside its rollback and outlive it.
- `flush()` returns False on timeout, or when any delivery failed since the
  previous `flush()` (even one the worker finished before the call); each
  failure is reported once. Assert on it.
  `DELIVERY="sync"` is not a test seam.

## What this module deliberately does NOT do

- **It does not report over the bus.** The bus is the thing whose failures it
  records; a reporting path that dies with it is a smoke detector wired to the
  burning fuse box. Microservices report by HTTP, monoliths in process.
- **It does not create a shadow user row.** `user_id` is a plain uuid with no
  FK, precisely so an alert about an account this database has never heard of
  can still be recorded.
- **It does not let a caller set `regressed`.**
- **It does not capture a 400.** A validation error is the API working.
- **It does not notify on every occurrence.** New issue, regression, and count
  spike — nothing else.

## Comm and core seams used

| seam | why |
|---|---|
| `stapel_core.conf.AppSettings` | the `STAPEL_ALERTS` namespace |
| `stapel_core.signals.bus_event_parked` | DLQ / task-ledger input |
| `stapel_core.comm.emit` + `schemas/emits/` | `alerts.issue.opened` / `.regressed` |
| `stapel_core.i18n` | the ru/es error catalogs and their provenance gate |
| `stapel_core.comm.actions.deliver_to_subscribers` | comm handler failures |
| `stapel_core.django.api.errors` | the fleet error envelope + error registry |
| `stapel_core.django.api.permissions.IsStaffUser` | the tracker wall |
| `stapel_core.observability.metrics` | `alerts_new_total` / `alerts_open_total` |
| `stapel_core.observability` `REDACT_FIELDS` | context redaction (plus `services.ALERTS_REDACT_FIELDS`) |
| `stapel_core.observability.trace_ids` | correlation on every event |
| `stapel_core.gdpr.GDPRProvider` | `erase_subject` |
| `stapel_notifications` (optional) | email/chat + the telegram channel |
| `sentry_sdk` (optional extra) | the export |

## Not yet here (0.3 candidates)

- `@stapel/alerts-react` — the feed pair (built separately).
- Per-issue assignment and a "who is looking at this" field.
- Alertmanager *silence age*: a silence that outlives its stated end is a
  different bug from one somebody set an hour ago, and today they are one
  issue.
- A native-reader pass over the ru/es catalogs. Every string is machine
  translation (`origin: llm`) and the gate counts them as unreviewed.
