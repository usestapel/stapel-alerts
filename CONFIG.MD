# stapel-alerts — configuration

Everything is read through `stapel_alerts.conf.alerts_settings` at call time.
Resolution per key: `settings.STAPEL_ALERTS` dict → a flat Django setting of
the same name → an environment variable → the default.

## The two mounts

```python
# A monolith that owns the store
INSTALLED_APPS = [..., "stapel_alerts"]
urlpatterns = [path("alerts/", include("stapel_alerts.urls"))]
STAPEL_ALERTS = {"SERVICE": "monolith"}

# A microservice that reports to it
INSTALLED_APPS = [..., "stapel_alerts"]
STAPEL_ALERTS = {
    "SERVICE": "svc-billing",
    "OWNER_URL": "https://api.example.com",
    "SERVICE_KEY": "...",                       # manage.py alerts_service svc-billing
    "FALLBACK": {"TELEGRAM_BOT_TOKEN": "...", "TELEGRAM_CHAT_ID": "..."},
}
```

## Keys

### Topology

| key | default | what it decides |
|---|---|---|
| `MODE` | `"auto"` | `owner` / `reporter`; `auto` = reporter iff `OWNER_URL` is set. An owner whose env carries the fleet's `OWNER_URL` must say `"owner"` (boot error `stapel_alerts.E003`) |
| `SERVICE` | `""` | this service's name in the tracker. Empty is a boot **error** |
| `OWNER_URL` | `""` | where the owner lives; `/alerts/api/v1/report` is appended |
| `SERVICE_KEY` | `""` | the per-service key, shown once at creation |
| `ENVIRONMENT` | `"production"` | recorded on every event |
| `RELEASE` | `""` | the running release, so `fixed_in` can be compared against it |

### Inputs

| key | default | what it decides |
|---|---|---|
| `LOG_LEVEL` | `"WARNING"` | the handler's floor. Below WARNING this becomes a log shipper |
| `LOG_EXCLUDE` | `["stapel_alerts", "django.db.backends", "django.request"]` | loggers never captured (loop breaker) |
| `RATE_LIMIT` | `10` | accepted captures per fingerprint per window |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | the window |
| `CAPTURE_5XX` | `True` | capture from the exception handler |
| `CAPTURE_CELERY` | `True` | connect Celery's `task_failure` |
| `CAPTURE_DLQ` | `True` | capture DLQ parks / task-ledger `unprocessable` |

### Store

| key | default | what it decides |
|---|---|---|
| `EVENTS_PER_ISSUE` | `50` | events kept per issue. Counters are never capped |
| `RETENTION_DAYS` | `{debug:3, info:7, warning:30, error:90, fatal:180}` | what `alerts_sweep` drops |
| `SIMILARITY_THRESHOLD` | `0.9` | the grouping threshold over normalised frames |
| `SIMILARITY_CANDIDATES` | `25` | recent issues compared before opening a new one |
| `INTAKE_LEDGER_DAYS` | `7` | how long the store remembers an `event_id` (`alerts_sweep` prunes older keys). A re-delivery later than this is stored again |

### Notifications

| key | default | what it decides |
|---|---|---|
| `NOTIFY_USER_IDS` | `[]` | who is reached through stapel-notifications |
| `NOTIFY_TYPE` | `"alerts.issue"` | the notifications type name |
| `SPIKE_FACTOR` | `5` | hour-over-hour multiple that counts as a spike |
| `SPIKE_MIN_COUNT` | `20` | floor below which a factor means nothing |
| `QUIET_HOURS` | `None` | e.g. `{"start": 23, "end": 8, "tz": "Europe/Berlin"}`; `fatal` still goes out |

### Fallback

| key | default | what it decides |
|---|---|---|
| `NOTIFY` | `"telegram"` | the seam: `"telegram"`, `"none"`, a callable, or a dotted path to `notify(subject, body)` |
| `FALLBACK` | `{}` | `{"TELEGRAM_BOT_TOKEN": ..., "TELEGRAM_CHAT_ID": ...}` |
| `FALLBACK_AFTER_MINUTES` | `10` | how long the owner may be silent before the digest |
| `BUFFER_MAX` | `500` | bounded buffer; oldest dropped, count kept |
| `RETRY_BACKOFF` | `[1, 5, 30]` | after the Nth consecutive failure, no attempt for step N (the last repeats); the worker only accumulates meanwhile. An event held alone beside stored ones waits for its own Nth step while the rest goes at once. `[]` = no timer, held events go with the next one. Owner mode uses it for what the local store fails to write |
| `TIMEOUT_SECONDS` | `3.0` | per HTTP attempt |
| `BATCH_MAX_BYTES` | `512000` | the largest `POST /report` body (beside the 100-event batch). A 413 on several events halves the limit (floor 8192), and it doubles back after 8 delivered requests until it is this value again. An event is never cut for a learned limit: one refused alone with a 413 is held uncut while the rest go on (and parked after `PARK_AFTER_*`). Only an event bigger than this value is sent as a cut copy (trace to what the store keeps, context, then trace, message and path halved), never dropped. Set it to a proxy's limit that will not change |
| `PARK_AFTER_ATTEMPTS` | `20` | an event the owner keeps refusing one by one while it stores the events around it (a host serializer's `rejected`, `store_failed`, a proxy's 413 on it alone, `invalid` without the evidence to drop it) does not mark the owner down; it is parked — out of the retry loop, counted as `alerts_dropped_total{reason="parked_<reason>"}`, named in a digest (ten listed, all counted) — after this many such attempts AND `PARK_AFTER_MINUTES` since the first. Attempts are spaced by `RETRY_BACKOFF` (on `[1, 5, 30]`, the 20th attempt comes 516 s after the first at the earliest). An attempt in which the owner stored nothing, or refused a chunk whole, never counts. `0`: never park |
| `PARK_AFTER_MINUTES` | `1440` | the other bound of `PARK_AFTER_ATTEMPTS`; `0`: never park |

### Delivery

| key | default | what it decides |
|---|---|---|
| `DELIVERY` | `"async"` | `"async"`: `capture()` appends to a bounded queue and returns; one daemon thread per process delivers (owner and reporter). `"sync"`: deliver in the caller's thread — an emergency switch, not a test seam (tests call `stapel_alerts.flush()`), and not the 0.4.1 behaviour: one attempt per capture of at most `transport.SYNC_MAX_EVENTS` (10) events, backoff as state (no sleeping retries), context copied, `occurred_at` added. In owner mode a capture inside the caller's open transaction stores only its own event, in a savepoint of that transaction, waiting at most `transport.STORE_LOCK_TIMEOUT_MS` (500 ms, PostgreSQL) for a row lock another transaction holds (then it is held); it attempts no held event there. The commit releases it and gives the held events one attempt of at most 10, after the commit; after a rollback the event is held again by the same thread's next capture or deliver; another thread holds it again only once the capturing thread is dead (at the next capture or deliver by any thread) or after `transport.IN_FLIGHT_STALE_SECONDS`. A capture outside a transaction attempts the held events but never one in another transaction's flight. A reporter's sync capture never waits for another thread's POST: it holds its event. Prefer `"async"`: a sync capture adds a store (or a POST) to the caller's request and, in a transaction, can wait out one lock |
| `QUEUE_MAX` | `1000` | the hand-off queue; full = the NEW event is dropped, counted in `alerts_dropped_total{reason="queue_full"}` and the digest, one throttled WARNING. The other reasons: `buffer_full` (oldest evicted from the outage buffer), `refused_invalid` (the receiver refused the event by id with the library's own check, beside events it stored; also sent as a digest to `NOTIFY`) |
| `FLUSH_ON_EXIT_SECONDS` | `2.0` | at interpreter exit and on Celery's `worker_process_shutdown`: one last attempt, no backoff, at most this long |

These are module constants of `stapel_alerts.transport`, not `STAPEL_ALERTS` keys; set them in code (`transport.NAME = value`) if the default does not fit:

| constant | default | what it decides |
|---|---|---|
| `transport.SYNC_MAX_EVENTS` | `10` | the most events one `DELIVERY = "sync"` capture attempts: its own first, then the oldest held |
| `transport.IN_FLIGHT_STALE_SECONDS` | `300` (seconds) | an event stored in a caller's transaction that never ended is held again for any thread after this long; a dead thread's events are held again at the next capture or deliver by any thread (a sync-mode `flush()` does not do it) |
| `transport.STORE_LOCK_TIMEOUT_MS` | `500` (milliseconds) | the longest an owner-mode store waits for a row lock; PostgreSQL only, other backends use their own lock wait. A lock waited out holds that one event |

Lost on process death: whatever is still queued when a process dies without
running its exit hooks (SIGKILL, OOM kill, `os._exit`), or when the exit flush
runs out of its deadline.

In owner mode the worker writes on its own database connection, so a test that
asserts alert rows after `flush()` needs a transactional test
(`django_db(transaction=True)`); a rolled-back test transaction cannot contain
what another connection committed.

### Monitoring watchdog

`STAPEL_ALERTS["MONITORING"]`, a nested block. Empty `PROMETHEUS_URL` = off.

| key | default | what it decides |
|---|---|---|
| `PROMETHEUS_URL` | `""` | base URL, e.g. `http://prometheus:9090`. Empty disables the whole watchdog |
| `TARGETS` | `[]` | scrape targets checked for `up == 0` **and** for having no `up` series at all. A bare name matches on `job`; anything containing `=` is used as the label matcher verbatim (`instance="10.0.0.4:9100"`) |
| `METRICS` | `[]` | metric names checked with `absent()` — the only expression that fires when a metric stops existing |
| `HEARTBEAT_ALERT` | `""` | alertname of an always-firing dead-man's switch. Empty skips the check |
| `ALERTMANAGER_URL` | `""` | base URL; active silences become issues, and an Alertmanager that does not answer is one too |
| `SERVICE` | `""` | tracker name findings are filed under. Falls back to `SERVICE` |
| `TIMEOUT_SECONDS` | `5.0` | per HTTP request |
| `SCHEDULED` | `False` | "something runs this" — silences `W003` for a deployment driving it from cron rather than Celery beat |

Findings go to the tracker **and** to the `NOTIFY` seam on every run that has
one — not on the new/regressed/spike thresholds, because a blind spot on its
ninth consecutive run is not less urgent than on its first. The cadence is
the knob (`get_alerts_beat_schedule(seconds=...)`); silence is not.

### Sentry

| key | default | what it decides |
|---|---|---|
| `SENTRY_DSN` | `""` | falls back to the `SENTRY_DSN` environment variable. Needs `pip install 'stapel-alerts[sentry]'` |

## Boot checks

| id | level | when |
|---|---|---|
| `stapel_alerts.E001` | error | `SERVICE` is empty — every alert reads as "unknown" |
| `stapel_alerts.E002` | error | reporter mode with no `SERVICE_KEY` |
| `stapel_alerts.E003` | error | the process mounts the report endpoint but resolves as a reporter under `MODE="auto"` (an inherited `OWNER_URL`); set `MODE="owner"` |
| `stapel_alerts.W001` | warning | reporter mode with no fallback channel |
| `stapel_alerts.W002` | warning | owner mode with an `OWNER_URL` that is ignored |
| `stapel_alerts.W003` | warning | the watchdog is configured, this process runs beat, and nothing schedules it |

## `stapel-service.toml` example

```toml
[service]
name = "svc-billing"

[service.alerts]
mode = "reporter"
owner_url = "https://api.example.com"
# service_key comes from the environment, never from a committed file
service_key_env = "STAPEL_ALERTS_SERVICE_KEY"
fallback_telegram_chat_id = "-1001234567890"
```

Read it into settings the way the rest of the fleet does:

```python
STAPEL_ALERTS = {
    "SERVICE": svc["name"],
    "MODE": svc["alerts"]["mode"],
    "OWNER_URL": svc["alerts"]["owner_url"],
    "SERVICE_KEY": os.environ[svc["alerts"]["service_key_env"]],
    "FALLBACK": {
        "TELEGRAM_BOT_TOKEN": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "TELEGRAM_CHAT_ID": svc["alerts"]["fallback_telegram_chat_id"],
    },
}
```
