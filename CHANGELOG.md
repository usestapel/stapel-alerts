# Changelog

## [0.6.0] - 2026-12-24

**Upgrade notes — read first.**

- **Deploy order: `migrate` → the owner (receiver) → reporters.** Migrations 0002 (new table `alerts_received_event`) and 0003 (two nullable columns on it) run before any new code serves.
- **New receiver code before `migrate`:** every event that carries an `event_id` fails to store; the receiver answers 422 `error.422.alerts_report_not_storable` (207 with `retry_events` reason `store_failed` when something else in the batch was stored) and HTTP reporters hold those events and send them again once the table exists. Id-less events from 0.5.2 reporters are stored as before.
- **New code before `migrate` in an owner or a monolith:** its own in-process captures cannot be stored either; they are held in the process's outage buffer (`BUFFER_MAX`, `RETRY_BACKOFF`, the fallback digest after `FALLBACK_AFTER_MINUTES`) and stored once the table exists — lost only if the process exits first (as any held event). `flush()` says False while they are held.
- **After a data-only restore** (or a logical-replication switchover) of the owner's database, run `manage.py sqlsequencereset alerts | manage.py dbshell`: until the ledger's id sequence has passed its rows, new events fail as `store_failed` and are held (never answered as duplicates), and each failed insert moves the sequence one step.
- **Rollback:** deploy 0.5.2 code first; the table can stay (0.5.2 never reads it). To drop it, run `migrate alerts 0001` from a one-off 0.6.0 process once no serving process runs 0.6.0. 0.5.2 does not ship 0002/0003, so its own `migrate` cannot reverse them.
- **Grouping:** fingerprints are 0.5.2's except where 0.5.2 hashed a secret's own text (see "Upgrade notes — grouping" below).

Minor. Two migrations: 0002 a new table, `alerts_received_event`; 0003 two nullable columns on it. New settings `INTAKE_LEDGER_DAYS`, `BATCH_MAX_BYTES`, `PARK_AFTER_ATTEMPTS`, `PARK_AFTER_MINUTES`. Boot check `stapel_alerts.E003` replaces `W004`. The HTTP contract only gains optional fields and a 207. The stapel-core floor does not move.

- **Idempotent intake.** `capture()` mints an `event_id` (uuid4) that rides the queue, the outage buffer and the wire (`POST /report`: optional). The store keeps one event per `(source, event_id)`: a second arrival is a no-op counted in the new `duplicates` field — no row, no counter, no regression, no notification. The source is the service the `X-Service-Key` authenticates (never the body's `service` claim), a staff session's replay uses the body's `service`, and an owner's in-process captures use its own `SERVICE`; two reporters can therefore not cancel each other's events. The key lives in its own ledger table, not on `alerts_error_event`, because the per-issue cap and retention delete event rows while a re-delivery can still arrive. Concurrent writers of one key serialise on its unique index (the second waits for the first's commit and is the duplicate). `alerts_sweep` prunes ledger keys older than `INTAKE_LEDGER_DAYS` (7). Events without an id are stored exactly as before.
- **Fixed: concurrent stores into one issue lost counts.** Two events updating one issue at once overwrote each other's `count` (the issue row is now locked for the update), and two events opening the same new issue at once made one of them unstorable (the second now updates the first's row). Found by the PostgreSQL concurrency tests on 0.5.2: two workers posting one batch stored 199 of 200.
- **The receiver names what it will not store, and says whose verdict it is.** When a batch is invalid and every failing event carries an `event_id`, they are named one by one and the rest stored, answered `207`. An event that fails the library's own `ReportEventSerializer` is `refused_events: [{event_id, reason: "invalid", fields}]`; that check reads no host setting (`occurred_at` is ISO 8601 parsed by library code, `serializers.WireDateTimeField`, no offset = UTC — not `REST_FRAMEWORK["DATETIME_INPUT_FORMATS"]`, not `TIME_ZONE`). An event only a host's `request_serializer_class` refuses is `retry_events` with `reason: "rejected"`: a statement about this receiver's configuration. A store failure is `retry_events` with `reason: "store_failed"`. Counts gain `duplicates` and `refused`. An invalid event without an id, or a host rule on the batch as a whole, keeps the whole-batch 400; a batch with nothing storable keeps the 422.
- **The reporter drops an event only on evidence no misconfigured receiver can produce** (MODULE.md, "The dropping rule"): named in `refused_events` with a reason in the closed list `transport.FINAL_REASONS` (`invalid`), AND the same answer newly stored another event of the chunk (`accepted`; a duplicate, an ignored event or a retry event is no evidence), AND the answer states the reporter's own wire schema (new `schema` field in every `POST /report` answer, `serializers.WIRE_SCHEMA` = 1: a replica on another library version may judge by a stricter rule). A 207 that names every event of a chunk and refuses one for good is held whole, the owner marked down, the fallback raised. A drop is counted in `alerts_dropped_total{reason="refused_invalid"}`, logged once a minute and sent to `NOTIFY` as its own digest with the events' lines. Everything else — `rejected`, `store_failed`, a reason off the list, `invalid` without both proofs — is kept and sent again. A request refused as a whole (any 4xx, 5xx, no answer) is held and marks the owner down, and a receiver that names nothing (0.5.2) delivers the whole chunk.
- **An event the owner keeps refusing alone is parked, not held for ever.** An event kept one by one (`rejected`, `store_failed`, a 413 on it alone, an `invalid` without the proofs) while the same receiver stores the events around it does not mark the owner down and causes no backoff; it goes again on its own step of `RETRY_BACKOFF` (the events captured meanwhile go at once, without it), so its attempts are spaced by the schedule, and after `PARK_AFTER_ATTEMPTS` (20) such attempts AND `PARK_AFTER_MINUTES` (1440, a day) since the first it is parked: out of the retry loop, counted in `alerts_dropped_total{reason="parked_<reason>"}`, named in a digest with its reason (the last ten listed, all counted; kept and sent again until the NOTIFY seam takes it). An attempt in which the owner stored nothing, or in which a chunk was refused whole, never counts; `0` for either bound never parks. With `RETRY_BACKOFF = []` attempts are not spaced and only the minutes bound measures time.
- **Only an answer that reads whole says anything was stored.** A `202` is delivered with or without a readable body (every receiver version answers it). A `207` is acted on only when its body reads whole, both lists present, every entry an object with an `event_id`; a cut body, a proxy page or a missing list holds the chunk (re-sending is safe: the ledger dedupes). Any other 2xx (a misrouted `OWNER_URL` answering 200) holds it too.
- **The report endpoint is never inside `ATOMIC_REQUESTS`.** Each event is stored in its own transaction, which locks at most one issue, and the Sentry forward now runs after the commit with the notifications, outside the lock. On PostgreSQL, two workers posting 60-event batches over two issues in opposite order under `ATOMIC_REQUESTS = True` no longer deadlock into `retry_events` and 16–30 s requests.
- **A Sentry forward that is not done is made by the re-delivery.** It runs after the commit; a process that died between the commit and that hook stored the event but never forwarded it, and the reporter's re-delivery was a duplicate, so it was never forwarded. The ledger row now records the event it stored and when its forward was done (`forwarded_at`, migration 0003: Sentry returned an id, or no DSN is configured); a duplicate of a key whose forward is not done — never ran, or failed — forwards it after its own commit. Nothing retries a failed forward on its own: it is made again only if the same event arrives again. Two concurrent duplicates may both forward.
- **Redaction on the reporter.** `capture()` applies the store's key-name rule to its walked copy of the context before the event is queued, so a secret never leaves the process in clear; the store redacts again as a second layer, and the stored row is what it was. The reporter's pass does not cut (the copy's own bounds and `"<truncated>"` markers travel); the store's pass still does. The rule moved to `stapel_alerts.redaction` (`services` re-exports the old names).
- **A request body is bounded by bytes.** `BATCH_MAX_BYTES` (512 000, under a stock nginx's 1 MiB) bounds every `POST /report` body beside the 100-event `MAX_BATCH`. A 413 on several events halves the limit (floor `transport.MIN_BATCH_BYTES` = 8192) and the same events go again in smaller requests; the learned limit doubles back after `transport.RECOVER_AFTER` (8) delivered requests and is forgotten at `BATCH_MAX_BYTES`. An event is never cut for a learned limit: one that does not fit it goes alone, uncut, and one refused alone with a 413 is held while the rest of the attempt goes on (the fallback names it). Only an event bigger than `BATCH_MAX_BYTES` itself is sent as a cut copy (`transport.fit_event`: the trace cut to what the store keeps of it, the context walked again under a halving budget, trace and message halved to 256, then trace, message and `request_path` to 32; `event_id` unchanged). A body at the floor refused with 413 is held, like any refusal.
- **Every text field is bounded at capture** (`wire_event`) exactly as the store bounds it: trace and message to `MAX_TRACE`, `request_path`, `release`, `trace_id`, `service`, `exc_class`, `environment`, `level`, `kind` to their column with `bounds.fit`. Nothing stored changes, and no single event can outgrow the floor once cut: a 9 kB client-chosen path no longer holds everything behind it.
- **Changed: a non-text value in a text field is its type name.** The repair (`wire_event`) turned a dict `message` into `str(dict)`, so a `{"password": ...}` sent as a message was stored in clear. A str, number or bool is still its text; anything else is `"<dict>"`, `"<list>"`. Still a repair, never a 400: an older reporter is never refused for it.
- **A container in a message is printed masked, as 0.5.2 printed it.** `capture({...})`, `logger.error({...})`, `logger.error("x %s", {...})` (`%s`, `%r`, `%(key)s`) and an exception whose default `__str__` prints its arguments (`ValueError({...})`, in the message and in the trace's exception line, through the whole chain) are the text 0.5.2 sent, with every value under a secret key name masked (`redaction.safe_str` / `safe_repr`: a string is `'***'`, an int `<int>`). `logger.exception(exc)` and `logger.error(exc)` send the exception's text as their message, as 0.5.2 did. `OrderedDict`, `defaultdict`, `deque` and dict views are walked and masked the same way. A class, a function, a dataclass, a namedtuple or any object with its own `__repr__` is that repr, as 0.5.2 printed it, with each `name=value` / `'name': value` in it whose name is a secret masked (`redaction.mask_text`). An exception class or object with its own `__str__` keeps its text.
- **Owner mode holds what it cannot store.** An in-process capture the local store fails to write (the ledger table missing before `migrate`, a database restarting, a lock timeout) was logged and lost; it is now held in the same outage buffer a reporter uses, retried on `RETRY_BACKOFF` (all failed) or on its own step (stored beside others, then parked like a reporter's), and digested to NOTIFY after `FALLBACK_AFTER_MINUTES`. `flush()` stays False while it is held. The first failure that says the store cannot write anything (`OperationalError` or `InterfaceError` other than a lock timeout or deadlock, a `ProgrammingError` for a missing table, column or schema, a broken transaction) holds the rest of the attempt whole, logs one line (no traceback per event), marks the store down and waits for the backoff, so an unreachable database costs one store call — one connect timeout — per backoff step, not one per held event. A failure of one event alone (its data) does not stop the others.
- **`flush()` and the exit flush attempt every held event**, also one inside its own `RETRY_BACKOFF` step (an event with one transient failure in the last 30 s was lost at exit). Such an early attempt does not count toward parking and keeps the event's schedule.
- **`DELIVERY = "sync"` in owner mode survives the caller's rollback, and two requests never wait on each other.** A capture inside the caller's open transaction stores only its own event, in a savepoint of that transaction (a failed store leaves the transaction usable), and attempts nothing held there. Until the transaction commits the event is in flight: counted as held, attempted by no other thread and no worker. The commit releases it and gives the held events one attempt of at most `transport.SYNC_MAX_EVENTS` (10), after the commit, in the same thread. A rolled-back transaction or savepoint holds the event again (seen by the same thread's next capture), and the next capture outside a transaction stores it; a re-store of an event that did commit is a duplicate in the ledger, never a second row. An in-flight event of a thread that died is held again at the next capture or deliver by any thread, of a transaction open longer than `transport.IN_FLIGHT_STALE_SECONDS` (300) after that. Every owner-mode store waits at most `transport.STORE_LOCK_TIMEOUT_MS` (500 ms) for a row lock on PostgreSQL (`SET LOCAL lock_timeout` in its own savepoint, the caller's value restored); a lock waited out holds that one event. No lock of the library is held across a store: a sync capture outside a transaction does not wait for another request's transaction (it waited for all of it: 2.83 s of a 3 s one), and two transactions capturing at once no longer deadlock (they hung for ever on PostgreSQL). A transaction already marked for rollback only holds. One sync capture outside a transaction attempts at most 10 events, its own first, then the oldest held. A reporter's sync capture holds its event instead of waiting for another thread's POST. `"async"` (the default) is the recommended mode.
- **1000 sync captures in one transaction cost one store each** and no false `buffer_full`: in-flight events are bounded by `BUFFER_MAX` apart from the outage buffer; past it they are untracked, and counted as `buffer_full` only if their transaction does not commit.
- **A NUL or a lone surrogate in a context key or value** no longer makes an event unstorable on PostgreSQL (jsonb refuses `\u0000`): `wire_event` cleans a raw context, and the store's redaction pass replaces them with U+FFFD before writing, for older reporters and hosts calling `record()`. The fingerprint does not read the context.
- **Fixed: a ledger insert that failed for another reason was answered as a duplicate.** With the table's id sequence behind its rows (a data-only restore, a logical-replication switchover) the insert violates the primary key, and a NEW event was answered 202 as a duplicate: not stored, not held, not counted. A duplicate is now only a key whose `(source, event_id)` row exists; any other integrity error is a store failure (`store_failed`), and the event is held and stored once the sequence has moved past the rows.
- **Changed: `stapel_alerts.E003` (error) replaces the 0.5.0 warning `W004`, as announced:** a process that mounts the report endpoint and resolves as a reporter under `MODE="auto"`. Fix: `STAPEL_ALERTS["MODE"] = "owner"` in that service.

### Upgrade

Owner first, then reporters.

**Upgrade notes — grouping.** Fingerprints are the ones 0.5.2 takes: `tests/test_fingerprint_stability.py` pins 44 inputs (classes, functions, dataclasses, namedtuples, own reprs, `OrderedDict` — whose repr differs on Python 3.11 in 0.5.2 too —, `defaultdict`, `deque`, dict views, exceptions, containers) against 0.5.2 from PyPI on Python 3.11–3.14, and 42 are equal (41 on 3.11, where 0.5.2 printed a secret `OrderedDict` as pairs and hashed the secret). Changed only where 0.5.2 hashed a secret's own text: a value under a secret key name that the normaliser does not read as a payload value — in a printed container a string containing a quote, a float, a nested container, or a value in a dict that itself contains a dict; in an own repr a `name=value` (`Login(user='bob', password='…')`). Those messages are now masked, so such an issue opens again once, as a new issue. Not masked, and grouped as before: an exception class with its own `__str__` (see Known limits) is sent as that class prints it.

1. **The owner** (the process that mounts `stapel_alerts.urls`): `manage.py migrate`, then the new code. 0002 creates one new, empty table with its unique and `received_at` indexes; 0003 adds two nullable columns to it (`error_event_id`, `forwarded_at`; no default, no rewrite). Neither touches, rewrites or locks `alerts_error_event` or `alerts_issue`, so their cost does not grow with the store. Reversible, but not by 0.5.2 code: it does not ship 0002/0003, so its own `migrate` cannot reverse them. Deploy 0.5.2 code first; the table can stay. To reverse, use a one-off 0.6.0 process once no serving process runs 0.6.0: `migrate alerts 0002` drops the two columns (a forward that is not done is not made again), `migrate alerts 0001` drops the table (duplicate checking stops; nothing else changes). Before deploying, check `manage.py check`: an owner that relied on `MODE="auto"` with an `OWNER_URL` in its environment now fails E003 — set `MODE="owner"`. A `SILENCED_SYSTEM_CHECKS` entry for `W004` no longer silences anything.
2. **Reporters**, in any order.

A fleet with mixed versions:

- **New owner, 0.5.2-or-older reporter:** behaves as today. Its events carry no id, so they are stored without the duplicate check (a batch re-sent after a lost answer can still be counted twice, as before), an invalid event still refuses its batch with a 400, and the answer is always a 202 (or the old 400/422): neither list can name an event without an id, so such a reporter never sees a 207.
- **New reporter, 0.5.2-or-older owner:** the old receiver ignores `event_id` (no duplicate check, so a lost answer can still double), names nothing, so nothing is dropped and a refused batch is held whole, as 0.5.2 does. Reporter-side redaction and the byte bound with 413 halving work against any receiver.

### Known limits

- The duplicate check covers `INTAKE_LEDGER_DAYS`: an event re-delivered later than that (an owner unreachable for longer after a lost answer) is stored again.
- The key is scoped per reporting service, not per instance: replicas of one service share a namespace (uuid4 ids do not collide in practice). A holder of a service's key can suppress only that service's events, and only ids it knows; a staff session can replay under any service name.
- An event the store cannot write, a host serializer refuses on every replica, or a proxy's permanent limit refuses alone (fitting `BATCH_MAX_BYTES`) is parked after `PARK_AFTER_ATTEMPTS` spaced attempts and `PARK_AFTER_MINUTES` (a day): named in a digest and not stored. `BUFFER_MAX` does not evict it while the rest is delivered. Set `BATCH_MAX_BYTES` to a proxy's permanent limit to have such an event cut and stored instead. While nothing else is captured, a held event waits for the next capture or `flush()`: an attempt needs other traffic to count toward parking.
- A chunk of one event refused `invalid` is held, not dropped (no sibling was stored beside it): it goes again with the next events and is dropped then. `capture()` never produces such an event.
- A cut copy of an event bigger than `BATCH_MAX_BYTES` can group into a different issue than its uncut siblings.
- An exception class with its own `__str__` is sent as that class prints it, so a secret inside its arguments is not masked, in the message and in the trace: `KeyError` (it prints its argument's repr), `OSError` and its subclasses, `ImportError`, `SyntaxError`, Django's and DRF's `ValidationError`, `subprocess.CalledProcessError` (its command line), or any host exception that formats its arguments (each checked by sending `{"password": ...}`). Also unmasked, in the trace only: the sub-exceptions of an `ExceptionGroup` and an exception's notes (`add_note`). Nor is a secret written literally in a source line a traceback quotes, or one already formatted into a message (`f"bad {payload}"`).
- An own repr is masked by reading its text (`redaction.mask_text`); a plain-text message or trace is not masked at all. In that text a value is replaced only after `name=` (a dotted `obj.password=` too) or a quoted `'name':`, whose name — at most 128 characters — is a secret by the context-key rule, up to the next `,` or space outside quotes and brackets. Not masked: `password: x` and `Authorization: Bearer x` (an unquoted name with a colon), URL credentials of any scheme (`postgres://user:secret@db`, `redis://:secret@cache`), prefixed or camelCase names the key rule does not match (`DB_PASSWORD=`, `dbPassword=`), `--password x` (no `=`), names written with look-alike characters, a longer name; of an unquoted multi-word value only the first token is replaced (`password=a b` keeps ` b`). A repr that raises is the type name.
- Under `REPEATABLE READ` (or `SERIALIZABLE`) a duplicate that arrives while the first copy is being stored may be answered as a retry (`store_failed`) instead of a duplicate: its existence check cannot see the other transaction's row. Exactly one row is stored; the reporter's next delivery is a duplicate.
- An unreachable store is recognised by its error class and, for a lock timeout, a deadlock or a `ProgrammingError`, its SQLSTATE (PostgreSQL) or its message (SQLite): on another backend a lock timeout is an `OperationalError` like an outage, and holds the rest of that attempt for one backoff step. The lock wait is bounded only on PostgreSQL; SQLite waits its busy timeout.
- `DELIVERY = "sync"` in owner mode: an event whose savepoint rolled back inside a transaction that then commits is held again at that thread's next capture (or after `IN_FLIGHT_STALE_SECONDS`), not at the commit. Held events are attempted only by a commit of a transaction that captured, a capture outside a transaction, or the worker; a process whose every capture is inside a transaction that rolls back holds them until one of those comes.
- A foreign `202` with any body counts as delivered (a proxy answering 202 for the store). Narrower than 0.5.2, where any 2xx did; a 200, 204 or an unreadable 207 now holds the chunk.
- Redaction reads key names only: a secret inside a value under an ordinary key (`{"note": "token=abc"}`), in `message`, `trace` or `request_path` is not redacted, on either side.
- 0.5.2's two known limits are closed for 0.6 reporters: an unrepairable event no longer holds its batch (it is refused by id), and a batch is bounded and split by bytes.
- In sync owner mode, an event captured inside a transaction that rolls back, on a thread that stays alive, is taken up at that thread's next capture or deliver: stored then, or held and stored later if that call is itself inside a transaction or a backoff window. Other threads pick it up only after `IN_FLIGHT_STALE_SECONDS` (300 s).
- A capture inside a transaction opened by hand with `set_autocommit(False)` rather than `atomic()` leaves `lock_timeout` at `STORE_LOCK_TIMEOUT_MS` for the rest of that transaction on PostgreSQL, and the event is not kept if that transaction rolls back.

## [0.5.2] — 2026-12-23

Patch. No migration, no new setting.

- **Fixed: one invalid event held the reporter's buffer (0.5.0, and 0.4.1 by reading).** A non-finite number in `context` (`inf`, `nan`), a NUL in `message`, `request_path` or `trace_id`, a lone surrogate in `message`, a blank `level`/`environment` or a non-uuid `user_id` (an integer user id) made the receiver refuse the WHOLE batch with a 400; the reporter re-buffered it and re-sent it with every later event, so nothing was stored and every `flush()` was False until `BUFFER_MAX` newer events evicted it. In owner mode the event itself was lost (PostgreSQL refuses `NaN` and NUL). A client could trigger it: `GET /<prefix>/%00/` on a DRF view with a path parameter that ends in a 5xx records the NUL in `request_path` (on PostgreSQL the NUL in the query is itself the 500).
- `capture()` now hands over an event that satisfies `ReportEventSerializer` and the store (`transport.wire_event`): NULs and lone surrogates replaced with U+FFFD in every text field and context string/key, non-finite floats as `"NaN"`/`"Infinity"`/`"-Infinity"`, blank `level`/`kind`/`environment` as the store's default, a non-uuid `user_id` as none. The body is strict JSON (`allow_nan=False`).
- Fixed: a lone surrogate in a message made the fingerprint raise and `capture()` dropped the alert; text is cleaned before it is hashed.
- **A refused batch is held whole, as in 0.5.1.** A 400 or 413 keeps the batch in the buffer, marks the owner unavailable and reaches the fallback; nothing is dropped on a refusal, because a refusal is no proof of which event is bad (an outage that starts or ends mid-attempt, or one misconfigured replica of two, refuses healthy events too). `BUFFER_MAX` eviction stays the only limiter. A 401, 403, 422, 429, 5xx or network failure behaves the same, as before.
- The receiver accepts what an older reporter holds: `POST /report` parses `NaN`/`Infinity` and repairs each event as a 0.5.2 reporter would (`wire_event`, `json_safe`) before validating it, so a 0.5.1-or-older reporter's poisoned batch is stored (sanitised) instead of refused.
- Fixed: an int of more than 4300 digits in a context made encoding raise, and the batch was held and re-sent for ever; ints wider than `transport.MAX_INT_BITS` (4096) travel as `"<int of N bits>"`.
- Redaction: `services.ALERTS_REDACT_FIELDS` adds `set-cookie`, `x-api-key`, `api-key`, `secret_key`, `proxy-authorization`, `x-auth-token`, `x-csrftoken`, `csrftoken`, `sessionid`, `session_id`, `accesstoken`, `new_password`, `password1`, `password2` to core's `REDACT_FIELDS`; matching treats `-` and `_` as the same character and a camelCase boundary as `_` (so `X-Api-Key`, `x_api_key`, `HTTP_X_API_KEY`, `xApiKey`, `secretKey` all match; `xapikey` does not).
- Django lazy strings and `ipaddress` values keep their text in a context instead of becoming `"<__proxy__>"` / `"<IPv4Address>"`.

### Changed

- The fallback digest names the cause: `the alert store refuses the batch (HTTP 400)` when the store was reached and refused (a broken `ALLOWED_HOSTS`, a key, a proxy), `the alert store fails (HTTP 5xx)`, and `cannot reach the alert store` only when nothing answered.
- `POST /report` no longer answers 400 to some bodies it refused before, because it repairs each event before validating: a non-string `message` (a dict) becomes its text, `occurrences: "abc"` becomes 1, a falsy non-dict `context` becomes `{}`, a non-uuid `user_id` becomes none, `NaN`/`Infinity` are parsed.
- `ReportView.parser_classes` is now fixed to (lenient JSON, Form, MultiPart): a host's custom `DEFAULT_PARSER_CLASSES` no longer apply to this view.

### Known limits

- An event the receiver refuses for a reason this version cannot repair holds its batch, and every later event, until `BUFFER_MAX` newer events evict it — as in 0.5.1. The fallback says so (`refuses the batch (HTTP 400)`). Dropping exactly the refused events needs the receiver to name them, which is the next minor.
- A batch is up to 100 events with no bound on its size in bytes, and it is not split on a 413: a body limit between the reporter and the owner that is smaller than a batch (a proxy's default, for example) holds it the same way. The fallback says `refuses the batch (HTTP 413)`; raise the limit.

## [0.5.1] — 2026-12-23

Patch, security. No migration, no new setting.

- **Fixed: 0.5.0 could send a non-dict mapping's content unredacted.** The capture-time copy treated any `Mapping` that is not a `dict` (`types.MappingProxyType`, Django `request.headers`, `ChainMap`, `UserDict`, `os.environ`-like objects) as a leaf and flattened it to its `repr`, so in reporter mode the secrets inside travelled to the owner, and were stored, as one string that key-name redaction cannot see (0.4.1 failed to encode such a context and sent nothing). Every `Mapping` is now walked, in the copy and in `services.redact`.
- Fixed: keys are normalised to plain `str`. An Enum key whose value is `"password"` was redacted on the wire but stored in clear in owner mode; an Enum key is now its value when that equals its name, else `Cls.NAME=value` (string value) or `Cls.NAME`, so both name and value are matched.
- Redaction matching (`services.is_secret_key`): core's exact, case-insensitive rule is applied to the whole key AND to each segment of it, segments split on anything but letters, digits, `_` and `-`; a segment with Django's `HTTP_` META prefix also matches without it. So `('user', 'password')`, `Cls.TOKEN`, `user.password` and `HTTP_AUTHORIZATION` are redacted; `password_hint`, `token_count`, `passwords` still are not.
- Fixed: a two-item list whose first item is a secret key name (`request.META.items()`, a set of pairs) has its second item redacted.
- Walked with their field names: dataclasses, namedtuples (were lists without names) and pydantic-shaped models. **Changed:** any other object in a context is its type name (`"<Foo>"`) instead of its `repr`; uuid, Decimal, date/time, timedelta, paths, bytes, classes and Enum values keep a bounded text. Generators and iterators are not consumed.
- The copy is bounded before it is queued: `transport.JSON_SAFE_MAX_NODES` (2000 values), `JSON_SAFE_MAX_STRING` (2000 characters per string), `JSON_SAFE_MAX_CHARS` (256 000 in all), with a visible `"<truncated>"`; a key too long to keep whole drops its entry rather than being cut.
- Known limits: A non-finite float, a NUL character or a lone surrogate in an event, or a `user_id` that is not a UUID, makes the owner refuse the report; in reporter mode the refused batch is kept and resent with later events until newer events displace it. Fixed in the next patch.

## [0.5.0] — 2026-12-23

Minor: delivery moves to the background, a behaviour change. No migration. The stapel-core floor does not move.

- **Delivery is in the background:** `capture()` enqueues and returns; one worker thread per process delivers (owner and reporter), backoff is worker state instead of a sleep in the caller (an unreachable owner stalled every capture ~36 s). Lost on process death: what is still queued when exit hooks do not run (SIGKILL, OOM, `os._exit`) or the exit flush (`FLUSH_ON_EXIT_SECONDS`) runs out. `DELIVERY="sync"` delivers in the caller's thread again; it is NOT the 0.4.1 behaviour: one attempt per capture with the backoff as state (no sleeping retries), the context copied, `occurred_at` added. Tests call `stapel_alerts.flush()`. New keys `DELIVERY`, `QUEUE_MAX`, `FLUSH_ON_EXIT_SECONDS`; metric `alerts_dropped_total{reason}`; events carry `occurred_at`.
- **Boot warning `stapel_alerts.W004`:** a process that serves the report endpoint but resolves as a reporter under `MODE="auto"` (an owner with the fleet's `OWNER_URL` in its env); fix: set `MODE="owner"` explicitly. Becomes an error in the next minor. The receiver logs once when it gets reports under its own `SERVICE` name. Known limits: a per-request URLconf is not seen by the check; a self-post that is refused at the connection never reaches the receiver, so only the check speaks — and only the background worker waits on it, never a caller.
- **`CDN_EXEMPT_FIELDS`** on `Issue` and `ErrorEvent`: error text that quotes a CDN ref is no longer a `cdn_claims_audit` finding.
- Contract regenerated under stapel-core 0.107.0.
- Owner mode: the delivery worker closes its database connection when its queue is empty and when it stops (no idle backend held for the process's life under `CONN_MAX_AGE`), and holds no transaction between events. Verified on PostgreSQL; CI gains a PostgreSQL job and a stapel-core floor job.
- Known: a batch re-delivered after a timeout can be stored twice — as before; closed in the next version.
- **Behaviour change, owner mode:** the store is written on the worker's own connection, outside the caller's transaction. An alert raised inside a transaction that later rolls back is now KEPT (before, it was rolled back with the caller's work, or lost).
- Fixed in review: the caller's `context` is copied at capture time instead of queued by reference — a walked, JSON-safe deep copy in which keys become strings, cycles become `"<cycle>"` and only leaf objects become their `repr`, so every key still reaches the store's redaction; an event json cannot encode is sanitised instead of losing the batch drained with it; a late fork repair is done once under a lock.
- `Issue.note` stays visible to `cdn_claims_audit`: it is human-written, and a ref pasted there is genuinely held.

### For tests

- `flush()` returns False when any delivery failed since the previous `flush()` (including a batch the worker finished before the call); each failure is reported once.
- Consumer tests asserting alert rows need `stapel_alerts.flush()` and `django_db(transaction=True)`: delivery runs on a background thread with its own database connection. **Django `TestCase` (and plain `django_db`) tests that assert alert rows break**: the rows commit outside the test's rollback, so they are not visible inside it and they outlive it.

## [0.4.1] — 2026-11-20

Patch. No migration. Requires stapel-core 0.99.3.

- **Contract profile 2:** `docs/schema.v2.json` beside the unchanged-profile
  `docs/schema.json`, for a native client generator; `make contract-check`
  runs in CI.
- `errors.json` regenerated under stapel-core 0.99.3 (`error.429.rate_limit`
  text and params, `param_types`, core's `error.400.too_many_ids`).
- Gates: `tests/test_contract_profile2.py` on stapel-tools 0.84.0's
  `contract_gates` (profile 2 of the same surface, bound codes from
  `errors.json`, every example valid, no dead `@action` declaration).
- Fixed: `POST /report` declared `202` with no body while it answers
  `{accepted, ignored, unstorable}`; it now declares `ReportResult`, and the
  wire gate drives it.

All notable changes to stapel-alerts are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Pre-1.0 semver: **minor = breaking**, patch = compatible.

## [0.4.0] — 2026-10-22

Minor: an enum component is renamed in `docs/schema.json`.

### Changed — the issue status enum has a stable name

The issue status set is carried by two fields (the model choices on reads,
the settable subset on PATCH), so drf-spectacular named the full set with a
collision name, `Status295Enum`, which moves with unrelated edits and
generator versions. The contract harness now pins `IssueStatusEnum` (the
model's `IssueStatus`) and `IssuePatchStatusEnum` through
`ENUM_NAME_OVERRIDES` (`_codegen_settings.enum_name_overrides`). The wire
values are unchanged; a generated client reads `IssueStatusEnum` instead of
`Status295Enum`.

## [0.3.2] — 2026-10-14

0.3.1 was tagged with README.md still at 0.3.0 and never published; the
code is 0.3.1's.

## [0.3.1] — 2026-10-14

### Fixed — a Celery worker's ERROR lines reach the store

A Celery worker rebuilds the root logger after Django is ready
(`worker_hijack_root_logger`, on by default) and dropped the handler
`ready()` installed, so every ERROR a beat task or worker logged reached
stdout and never the store — an invariants sweep paged into nothing for
days on a client fleet. `connect_celery()` now also connects
`after_setup_logger` to `reinstall_log_handler()`.

## [0.3.0] — 2026-09-20

Minor: `alerts_open_total` declares how several workers combine. Floor
`stapel-core>=0.88.0`.

### Fixed — N workers reported N times the open issues

Under `PROMETHEUS_MULTIPROC_DIR` every gunicorn worker that refreshed the
gauge wrote its own copy of a count over the SAME rows of the same table.
Without a declared `multiprocess_mode`, `prometheus_client` emits one series
per pid — a panel that was one line becomes one per worker, labelled by a
number that means nothing and vanishes on the next recycle — and the obvious
fix, `livesum`, would report the store's open issues multiplied by the number
of workers that happened to refresh.

`livemostrecent`: the freshest reading is the truth, because every worker is
reading the same thing. The "a fixed service reports 0, not nothing" property
is unchanged.

Inert in a single-process deployment; a deployment that does not set
`PROMETHEUS_MULTIPROC_DIR` sees no change.

## [0.2.4] — 2026-09-20

### `from stapel_alerts import capture` handed back a module, and the fleet's alerts stopped existing

The one function this library has was defined in a submodule with the same
name as the export. `__init__.py` exports lazily (PEP 562), and PEP 562's
`__getattr__` runs only when normal attribute lookup FAILS — so the moment
anything in the process imported the submodule `stapel_alerts.capture`, Python
bound the module object onto the package attribute and the export was gone for
the life of that process. `from stapel_alerts import capture` then returned a
module and `capture(...)` raised `TypeError: 'module' object is not callable`.

Deterministically, under two import orders in a clean interpreter:

```
from stapel_alerts import capture            # -> <class 'function'>
```
```
import stapel_alerts.capture
from stapel_alerts import capture            # -> <class 'module'>   (0.2.3)
```

And the second order is the one a real deployment takes, not the rare one: the
log handler this package installs in `AppConfig.ready` does
`from .capture import capture` inside `emit()`, so every service that installed
the app bound the submodule on its FIRST WARNING record — before any library
reached for the export. A caller of an alert library is on a failure path and
guards the call, so nothing crashed. The alerts simply were not filed, and no
symptom said so. Found on a production host where a "LLM provider out of
credits" alert had reached the tracker zero times while the provider had been
refusing for two days.

The suite could not see it: `conftest.py` imported the submodule first as well,
so every test in this repo ran in the working order.

**The module `stapel_alerts.capture` is now `stapel_alerts._capture`.** The
public name is and always was the FUNCTION `stapel_alerts.capture`, which is
now the callable under every import order. There is no compatibility shim,
deliberately: a module that keeps the old name back is the defect. A sweep of
the fleet found no importer of the old module path outside this repo, and an
importer that does exist now gets a loud `ModuleNotFoundError` at import time
instead of a silent `TypeError` on a failure path. If you imported
`stapel_alerts.capture` as a module, import `stapel_alerts._capture` — or,
better, the export: `from stapel_alerts import capture`.

`tests/test_import_surface.py` is the gate that keeps it fixed: it asserts the
export is callable under three import orders in clean subprocesses, and fails
if ANY name in `__all__` is also the name of a submodule.

## [0.2.3] — 2026-09-16

Adopting 0.2.2 on the same fleet found two more, and both are the shape this
library keeps producing: a mechanism that was right for a monolith and wrong
the moment the app also runs in a process that does not own the store.

### A reporter certified GDPR erasure over tables it does not have

`AppConfig.ready` registered `AlertsGDPRProvider` unconditionally, so every
REPORTER registered it too. stapel-gdpr infers an owner's kind rather than
taking a declaration — local iff a provider with that section is registered in
this process — so a reporter made itself the LOCAL owner of a store held
somewhere else. An account closure would run `erase_subject` over the
reporter's own empty alerts tables, return a receipt, and leave the real rows,
the ones carrying `user_id`, untouched in the owner's database.

The deployment that hit this had no honest answer available: name it and
certify nothing, opt out and claim the store holds no personal data, or list it
as a remote owner nobody answers and have erasure time out in silence. The
defect was here, so the fix is here — the provider registers only in owner
mode. A process that cannot erase does not claim it can.

### The wire serializer refused what the store was about to fit

0.2.2 bounded the columns and left `max_length` on the report serializer, so a
batch carrying a 4000-character `request_path` — a URL a CLIENT chose — was
refused whole with a 400 naming `request_path` and `release`. Every genuine
alert travelling in that batch was lost to protect a column `bounds` was about
to truncate anyway. Measured against the live store, which answered
`error.400.alerts_invalid_report` to the exact payload 0.2.2 was released to
accept.

A reporter is not a user agent filling in a form; it is a process on a failure
path handing over the only record of a defect, and the store's job is to keep
that record rather than grade the submission. Length is now repaired, never
refused. What cannot be repaired — a `user_id` that is not a uuid, an
`occurrences` below 1 — is still refused, because coercing those would be
inventing data.

### `title_for` truncated a second time, silently

It ended in `title[:255]`, in front of the marked cut `bounds.fit` makes — so a
long title was stored shortened with no ellipsis and a reader could not tell
whether they were seeing the whole message. Two places that both know the
column's width is one too many. The normaliser produces the text; `bounds` is
the single boundary that makes it fit and says so.

## [0.2.2] — 2026-09-15

Four defects, all found within the first hour of the first real mount — an
eight-service fleet on a client fleet. Every one of them is the same shape:
the library worked, and what it produced was not usable.

### `POST /report` answered 500 on a long title

A title longer than 255 characters reached a `varchar(255)`. Postgres does not
truncate, it raises `StringDataRightTruncation`, the ingest's transaction rolled
back, and the endpoint answered 500 — eight times in twenty minutes. That is
the worst available failure for this library: the report that was lost was a
report ABOUT a defect, and the 500 made the alert store the loudest error on
the host, with every other service a retrying, logging client complaining
about it.

Fixed structurally rather than on the field that blew up. `stapel_alerts.bounds`
reads each limit off the model field itself — typing the numbers a second time
would make a future `max_length` change a silent data-loss bug — and `record`
fits every value from a payload before it reaches a column. Cuts are MARKED
with an ellipsis, because a silent truncation is a lie about the data. A
`choices` field (`level`, `kind`) falls back to its default instead of being
cut into nonsense: `"screaming"[:16]` is not a level.

The ordering matters and is the subtle half: `service` and `exception_class`
are fitted BEFORE the fingerprint is taken, so the hash is computed over
exactly the values that will be stored. Truncation is deterministic, so two
identical errors still truncate identically and still group — the property the
whole arrangement exists to protect. The fingerprint itself is never fitted.

And the endpoint no longer 500s on anything: a report it cannot store answers
422 `error.422.alerts_report_not_storable` and is logged locally.

### The channel was a mirror of the store, not an escalation of it

Every first-seen issue was announced, warnings included — so the channel
duplicated the thing it exists to escalate, and a channel that repeats the
store is one people mute. Owner's ruling: Telegram carries only what should
wake a person. `NOTIFY_MIN_LEVEL` (default `error`) is a floor on every
reason, not just on new issues — a warning that regressed is still a warning —
and the three thresholds (`NOTIFY_ON_NEW`, `NOTIFY_ON_REGRESSION`,
`NOTIFY_ON_SPIKE`) are configuration rather than constants.

### The noise it did announce was not ours

Four issues in the first hour, and four of them were Django's own
permission/ContentType bootstrap chatter and an internet scanner's
`Invalid HTTP_HOST header`. `stapel_alerts.ignore` ships a default set for
both, extended (never replaced) by `IGNORE_PATTERNS` and
`IGNORE_EXCEPTION_CLASSES`, and applied at BOTH ends: in `capture` so a
reporter never spends an HTTP request on it, and in `record` so the store
drops it at the door even from a reporter that has not been redeployed.

### Grouping failed on the shape it exists for

Three permission warnings differing by one word — `add_` / `change_` /
`view_` inside an identical template — became three issues. The normaliser
absorbed varying NUMBERS and not varying WORDS; that was the known limit when
0.2 shipped and this was it biting.

Now a mapping literal printed into a message has its VALUES replaced and its
KEYS kept, so `{'app_label': …}` and `{'user_id': …}` stay different payloads.
Deliberately scoped to braces and nothing else: the first version of this rule
was global, and it folded two different unique-constraint violations into one
issue — same frames, same class, two different bugs, one hidden behind the
other's "fixed". That is `test_a_different_constraint_is_a_different_issue`,
the case the README leads with, and the suite caught it. A quoted identifier
standing alone in a message is usually what TELLS two bugs apart; inside a
printed dict it is usually what varies between two occurrences of one.

### The Telegram digest went to General instead of the topic

A forum group routes a message into a topic only when the send carries
`message_thread_id`. The sender did not, so every digest landed in the group's
General tab while the deployment's Grafana contact point — which does send the
parameter — had been posting into the topic all along. The chat id was never
wrong. `FALLBACK["TELEGRAM_THREAD_ID"]` is now read and passed through, as an
integer, and offered to stapel-notifications' channel when its signature
accepts one (feature-detected, so an older channel keeps working).

## [0.2.1] — 2026-09-14

Four defects the frontend pair (`@stapel/alerts-react` 0.1.0) found while
consuming `docs/schema.json`. No wire change; the contract now tells the truth
about the wire, and a gate proves it does.

### The schema said `Issue[]`; the wire carried a page

`GET /issues` has always answered `{count, offset, limit, results}`. The schema
declared `Issue[]`, because the view's `@extend_schema(responses=
IssueSerializer(many=True))` was a hand-written claim the generator had no way
to check against the method body — and the drift gate compared the committed
schema with a fresh emission of the same claim, so it was green while both
were wrong. The response is now a named `IssuePage` component, and the view
renders its body THROUGH `IssuePageSerializer` and declares the same object,
so the contract and the wire are one thing.

The mechanism that catches the class: `tests/test_contract_wire.py` performs
every operation the committed schema declares with a JSON response, on every
interpreter, and validates the body it gets against the schema it was
promised. An operation with a response body and no recipe fails loudly
rather than being skipped. The operationIds the pair's client is keyed on
(`alerts_api_v1_issues_list` / `_retrieve`) are pinned by a test; the list is
named explicitly, because drf-spectacular derives `_list` only from a
`many=True` response and a page envelope is one object.

### `?limit=`

The page size was a server constant. It is now an optional `limit` query
parameter, `1..200`, default 50 (`views.PAGE_SIZE` / `views.MAX_PAGE_SIZE`).
Out-of-range values are clamped and the envelope echoes the limit that was
applied, so a clamp is never silent; garbage is the default.

### A mute deadline alone is a mute

`PATCH /issues/{id}` with only `muted_until` answered 200 and wrote nothing
unless the patch also carried `status`. A 200 that changes nothing is a lie.
`muted_until` has no meaning in any other status, so a patch carrying only
the deadline now sets `status=muted` (`null` mutes with no deadline); with any
status other than `muted` the deadline is ignored and cleared.

### Leaving `muted` drops the deadline

`set_status` never cleared `muted_until`, so an issue reopened or fixed after
a mute kept a stale deadline that read as "muted" to anything checking the
timestamp before the status. Every transition out of `muted` — `set_status`
to `new`/`fixed`, and `mark_fixed` — now clears it.

## [0.2.0] — 2026-09-14

The blind spot in the monitoring, the fact on the bus, and the six refusals
that stopped speaking English.

### The watchdog that watches the watchman

Every other input here reports a failure the fleet HAD. This one reports a
failure the fleet cannot see — and the reason it belongs in an alert store is
that a monitoring stack with a blind spot and a healthy fleet produce the same
picture: no alerts. "Nothing is firing" is the observable state of both, and
the only way to tell them apart is for something outside the stack to ask.

`manage.py alerts_watch_monitoring`, and `stapel_alerts.beat` for the beat
entry (`alerts-watch-monitoring`, every five minutes, shipped as a splat a
host merges into `CELERY_BEAT_SCHEDULE`). Six checks: `up == 0` on each
configured scrape target; a target with **no** `up` series at all — dropped
from the scrape config or renamed, which is strictly worse, because every
expression over its metrics now returns no data and an alert on no data does
not fire; `absent()` on named metrics; a dead-man's-switch alert that stopped
firing; Alertmanager's active silences; and an Alertmanager or Prometheus that
does not answer. A 200 whose body says `status != success` counts as blind,
not as an empty result — reading it as "no series" would make every check
report health at exactly the moment nothing could be seen.

Each finding is a `kind="monitoring"` issue **and** a message on the `NOTIFY`
seam, on every run that has one. Both channels, per the owner's rule: the
notification thresholds (new / regressed / spike) would be silent on a blind
spot's ninth consecutive run, which is not less urgent than its first. If the
cadence is too loud the cadence is a setting; silence is not.

A finding's message is fixed per `(check, target)` and the run's numbers live
in the context, so a scrape gap that recurs every night is one issue with a
count of ninety. A check that stops failing closes its issue with
`fixed_in_version = "recovered <ts>"` — a watchdog that can only open issues
produces a tracker full of blind spots that were fixed weeks ago. A check that
is no longer **configured** is not closed: nothing recovered, nobody looked,
and the lie would be repeated forever. An Alertmanager silence is keyed by its
matchers rather than its id, which is fresh every time somebody re-silences
the same alert.

`stapel_alerts.W003` fires when the watchdog is configured, this process runs
beat, and nothing schedules it — the one misconfiguration in this module whose
symptom is indistinguishable from health.

### Two facts on the comm bus

`alerts.issue.opened` and `alerts.issue.regressed`, with schemas in
`schemas/emits/` that core's autoloader registers and validates on every emit.
A host pages, opens a ticket or posts to a channel off these instead of
polling `GET /issues`. `regressed` carries the release that claimed the fix
next to the release that is running — the pair that separates "the fix is
wrong" from "the fix is not deployed".

Two facts, never one per occurrence: an event per occurrence would put a
failing loop's whole traffic on the bus and make every subscriber re-derive
the grouping this module already did.

They are emitted **after** the issue has committed, in a transaction of their
own, and not in the ingest's atomic block where the rest of the fleet emits.
`emit` marks its transaction rollback-only when it fails, so emitting inside
the ingest would mean a broken outbox DELETES the alert row. The bus is the
thing whose failures this store records; it has to record them on the day the
bus is what is broken.

### The six keys speak ru and es

`translations/errors.{ru,es}.json` with the shared `.state.json` provenance
sidecar, `docs/errors.{en,ru,es}.md`, and the coverage/staleness/params/
byte-stability gate in `tests/test_error_i18n.py`. Every string is a machine
translation (`origin: llm`, the gate's unreviewed counter) — the builtin
corpus carries none of these keys.

This also silences `[warning:unshipped]`, which `make contract` printed on
every emission of 0.1: a translated deployment rendered this module's
refusals in English next to everything else's Russian, and the person reading
a 403 at 3am had to work out that the mismatch was the library and not the
bug.

### The DLQ input has no fallback left

Core floor `>=0.68.1` — the release that announces a park rather than only
counting it. `connect_dlq()` is unconditional; the `try/except ImportError`
and its log-line fallback are gone. On a 0.67 core that path was reachable; on
every core this now supports it was present, untried and believed to work,
which is the shape of a gate that proves nothing.

`superseded_loggers()` **stays**, and is not vestigial: `record_parked` still
writes its ERROR line beside the signal (the line is for the human reading
container output, the signal for a listener), and `deliver_to_subscribers`
logs a handler failure it also returns. Without the supersession one park is
two issues with two fingerprints.

### Contract artifacts

`docs/capabilities.json` (six axes: topology, the fallback channel, the three
input switches, the watchdog), `docs/llms.txt`, and a generated `README.md`
assembled from `docs/readme.md` plus the artifacts — the sibling-library
pipeline, emitted by `make contract` and drift-gated by `make contract-check`
and the suite. `docs/capabilities.meta.json` is the hand-curated half.

### Requires

`stapel-core>=0.68.1,<1.0`.

## [0.1.0] — 2026-09-13

First release. An alert store for a fleet that has no Sentry — and the same
`capture()` call whether one is connected or not.

### Why

A production incident read out of container logs, one day, by hand. Every
signal was already there: a foreign key violation repeating on three accounts,
twenty-two events parked in a dead-letter queue, and a JWT refusal that turned
out to be correct behaviour behind a log line naming a cause it had never
checked. Nothing collected any of it, so finding it cost a day and the
counting was limited to what `docker logs --since` could still reach.

### The tracker

**Two models.** `Issue` — one row per bug: fingerprint, service, environment,
level, status, `count`, `count_since_fix`, first/last seen, `fixed_in_version`
/ `fixed_in_sha`, `regressed_at`. `ErrorEvent` — one occurrence: the full
trace, the redacted context, the request path, the trace id, the user id as a
plain uuid with no foreign key. `Service` — who may report, with the key
stored only as a sha256.

**Statuses come from evidence.** `new` → `fixed` (an API call or CI, carrying
the version and sha that claim the fix) → `regressed`, which **only the store
sets**, when a fixed issue receives a new event. A caller able to assert a
regression would be a caller able to decline to.

### Grouping

Normalise, then compare. uuids, bare hex uuids, long hex tokens, integers, ISO
timestamps and memory addresses become placeholders; a deploy-specific path
head is stripped; generated and interpreter frames are dropped; a frame's LINE
NUMBER is dropped and its source line kept. Fingerprint over service +
exception class + top frame + the escaping exception's normalised message.
A near-duplicate scoring ≥ 0.9 over normalised frames joins the existing issue.

A trace under four frames groups only on an exact match after normalisation.
Two four-line traces reach 0.9 by coincidence, and a wrong merge hides a live
bug behind one somebody has already closed.

Tested on real production traces, including the case that must NOT group: a
different constraint on the same table, raised from the same frames, with the
same exception class and the same length.

### Inputs, none of which a host wires

A WARNING+ logging handler (rate-limited per fingerprint, with what it dropped
carried into the next accepted event's `occurrences`); a DRF exception handler
for 5xx that delegates the envelope to core; Celery's `task_failure`; core's
`bus_event_parked` for DLQ parks and task-ledger `unprocessable` records;
a wrapper around `deliver_to_subscribers` that reports the exceptions it
RETURNS — the ones no `except` clause anywhere will ever see; and explicit
`capture()`.

An input that duplicates a log line registers the logger it supersedes, so one
park is one issue rather than two with different fingerprints.

### Reporting by topology

Monoliths call the store in process. Microservices `POST /alerts/api/v1/report`
with `X-Service-Key`, retried with backoff, buffered (bounded, oldest dropped)
while the owner is down, and digested to the `NOTIFY` seam — Telegram by
default, through stapel-notifications' channel when that is configured and a
direct Bot API call otherwise — once the owner has been unreachable for
`FALLBACK_AFTER_MINUTES`. Not the bus, in either direction: the bus is the
thing whose failures this records.

### API

`GET /issues` (status/level/service/since/open filters, newest activity first,
ETag), `GET /issues/{id}` with the last events, `PATCH /issues/{id}`,
`POST /issues/{id}/fix`, `POST /report`. Staff session for the tracker,
service key for reports, and not the other way round — a reporter's key lives
in every container in the fleet.

`POST /report` accepts `kind="monitoring"`, the Prometheus blind-spot
watchdog's entry: a monitoring stack that cannot see something is itself an
issue in the tracker.

### The rest

Threshold notifications (new issue, regression, count spike — never a repeat
occurrence) with quiet hours, off by default. `alerts_new_total` and
`alerts_open_total`, the gauge declared at zero for every known pair so an
alert expression has a series to fire on. `manage.py alerts_sweep` (an OPEN
issue is never swept, however old). `erase_subject` through the GDPR seam,
which drops the link and keeps the failure. Sentry export behind an optional
extra, storing the event id back and never conditioning the local row on it.

### Requires

`stapel-core>=0.67.0,<1.0` at the time. The structured DLQ input needed
`stapel_core.signals.bus_event_parked` (core 0.68.1); below that a park was
still captured, through the ERROR line `record_parked` writes. 0.2 raises the
floor and drops that fallback.
