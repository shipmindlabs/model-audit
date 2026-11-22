# model-audit

Audit trail for Django models: field-level diffs on save, who changed what, and
declarative HTTP request logging.

## Status

Pre-alpha. The public API is not stable yet.

## Installation

```bash
pip install model-audit
```

## Requirements

- Python 3.10+
- Django 4.2+

## Quickstart

The library records; it never stores. Declare what is audited, subscribe a
receiver, and send the records wherever your project already keeps its logs.

```python
# billing/apps.py
import logging

from django.apps import AppConfig

log = logging.getLogger("audit")


def write(record):
    log.info("%s", record.as_dict())


class BillingConfig(AppConfig):
    name = "billing"

    def ready(self):
        from model_audit import audit_routes, register, subscribe, subscribe_requests

        from billing.models import Invoice

        register(Invoice, exclude=["search_vector"])
        audit_routes({"POST,PUT,PATCH,DELETE /api/invoices/**": True})

        subscribe(write)            # model saves and deletions
        subscribe_requests(write)   # http requests
```

```python
# settings.py
MIDDLEWARE = [
    ...,
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "model_audit.http.AuditMiddleware",
]
```

That is the whole integration. A saved invoice now emits a record naming the
fields that changed and the party the request was handled for; every other
model stays untouched, and a path the route map does not match costs a lookup
and nothing else.

The rest of this file is the detail behind those four calls: what a diff
counts as a change, how an actor is resolved, what a route captures, where the
records should land, and which fields must never reach them.

## Field-level diffs

The diff core is framework-free: it compares two mappings of field values and
returns a typed changeset.

```python
from model_audit import diff

stored = {"title": "Draft", "views": 10, "published": False}
incoming = {"title": "Release notes", "views": 10, "published": True}

changeset = diff(stored, incoming, exclude=["views"])

bool(changeset)          # True
changeset.fields         # ('title', 'published')
changeset.as_dict()      # {'title': ('Draft', 'Release notes'), 'published': (False, True)}

for change in changeset:
    print(change.field, change.old, "->", change.new)
```

Pass `fields=[...]` to restrict and order the comparison. A field present on
only one side is reported with `MISSING` on the other, which `FieldChange`
exposes as `is_addition` and `is_removal`.

## Who changed it

An actor is resolved from whatever the call site already has: a request, a
Django user, a service name, or an `Actor` built by hand.

```python
from model_audit import SYSTEM, Actor, resolve_actor

resolve_actor(request)            # Actor(kind=USER, id='42', label='ada')
resolve_actor(request.user)       # same
resolve_actor("billing-worker")   # Actor(kind=SERVICE, id='billing-worker', ...)
resolve_actor(None)               # UNKNOWN
resolve_actor(None, fallback=SYSTEM)

Actor.user(42, "ada").as_dict()   # {'kind': 'user', 'id': '42', 'label': 'ada'}
```

An unauthenticated user resolves to `ANONYMOUS`, an absent one to `UNKNOWN`;
neither is an error, so a missing actor is recorded rather than raised. Use
`actor.is_known` to tell an attributed change from an unattributed one.

### Ambient actor (opt-in)

When an actor cannot be threaded through — a model signal, a deep service call
— bind one for the duration of a block and ask for it explicitly:

```python
from model_audit import actor_context, current_actor, resolve_actor

with actor_context(request):
    current_actor()                  # the request's actor
    resolve_actor(None, ambient=True)  # same, via the resolver

current_actor()                      # UNKNOWN again
```

Middleware can use `set_current_actor()` / `reset_current_actor()` instead of
the context manager.

The trade-off is deliberate: the binding is context-local (`contextvars`), so it
follows `await` inside a task but is *not* inherited by threads or executor
workers started within the block, and it makes the actor invisible at the call
site. `resolve_actor()` therefore never reads it unless asked with
`ambient=True`.

## Recording changes on save

Recording is opt-in per model. `register()` connects the `post_init`,
`post_save` and `post_delete` signals for that model; every other model stays
untouched.

```python
from model_audit import register, subscribe

register(Invoice, exclude=["search_vector"])

@subscribe
def write_to_log(record):
    print(record.action, record.model, record.pk, record.changes.as_dict())

invoice.total = 120
invoice.save()
# updated app.Invoice 7 {'total': (100, 120)}
```

A record carries the model label, the primary key, the `Action` (`CREATED`,
`UPDATED` or `DELETED`), the actor, the `Changeset`, a timestamp and the
correlation id of the request that caused it — see [one id across a request and
its saves](#one-id-across-a-request-and-its-saves);
`record.as_dict()` flattens all of it for logging. Since signals carry no
call-site actor, the recorder reads the ambient one — wrap the request or job
in `actor_context()` to attribute the change, otherwise it is recorded as
`UNKNOWN`.

The fields being compared are chosen at registration:

- `exclude=[...]` drops single fields, `fields=[...]` narrows to an allow-list.
  A foreign key can be named either way (`author` or `author_id`).
- Timestamps that every save touches (`updated_at`, `modified`, …) are dropped
  by default; they are listed in `NOISY_FIELDS` and kept with
  `ignore_noisy=False`.
- Deferred fields are skipped, and relations are read by their stored id, so
  snapshotting never issues an extra query.
- Values that look sensitive are withheld before the record is handed out; see
  [Redaction](#redaction).

A creation reports every audited field as an addition. An update with
`save(update_fields=[...])` is narrowed to those fields, and an update that
changed nothing emits no record at all. `unregister(Invoice)` stops recording,
`is_registered()` and `registered_models()` report the current state.

### Deletions

A deletion is the mirror of a creation: one record per removed row, with every
audited field reported as a removal — its stored value on the old side,
`MISSING` on the new one — redacted and attributed exactly like a save.

```python
invoice.delete()
# deleted app.Invoice 7 {'id': (7, MISSING), 'total': (120, MISSING), ...}
```

The primary key is still readable when the signal fires, so the record names
the row that is gone. `QuerySet.delete()` emits one record per row rather than
one per query, and a cascade emits one for each audited row it takes with it.

## Redaction

An audit trail records *that* a field changed; it must not become a second copy
of the data it watches. Values of fields whose name reads like a secret, a
phone number or an identity document are replaced by `REDACTED` before a record
reaches any receiver.

```python
from model_audit import REDACTED, Redactor, redact_data, register

register(Customer)

customer.phone = "+31 6 1234 5678"
customer.auth_token = "tok_live_9f3"
customer.save()
# updated app.Customer 7 {'phone': (REDACTED, REDACTED), 'auth_token': (REDACTED, REDACTED)}
```

`REDACTED` is a `str` (`"[redacted]"`), so a record still serializes to JSON
without special-casing, while `value is REDACTED` separates it from a value
that merely looks like one. A field absent from one side keeps its `MISSING`,
so an addition still reads as one.

Matching is a case-insensitive substring test against `SENSITIVE_FIELDS` —
`token`, `password`, `secret`, `phone`, `passport`, `document`, `iban`, `ssn`
and their neighbours. Personal data that no default can guess is named per
model, and a field caught by mistake is released:

```python
register(Customer, redact=["nickname", "birthday"])
register(Shipment, redact=Redactor(allow=["document_type"]))
```

`exclude` and `redact` answer different questions: an excluded field is not
audited at all, a redacted one is audited by name with its values withheld.
Redaction is the safer default of the two — an excluded field leaves no trace
that it was ever touched.

Nothing here is tied to models. `redact()` takes a `Changeset`, and
`redact_data()` walks nested mappings and lists, which is the shape a request
or response body has on its way to a log sink:

```python
redact_data({"user": {"phone": "+31 6 1234 5678", "city": "Utrecht"}})
# {'user': {'phone': '[redacted]', 'city': 'Utrecht'}}
```

Email addresses are not redacted by default, since many trails are read by
them; add `redact=["email"]` where they count as personal data.

## HTTP requests

Which endpoints are audited, and how much of each request is kept, is declared
in one map. The middleware only looks the request up there, so the answer to
"is this endpoint audited, and what does it record?" is read in a single place
instead of reconstructed from conditions inside the middleware.

```python
from model_audit import AuditRoute, Capture, audit_routes, subscribe_requests

audit_routes({
    "/api/**": False,                                   # audited by exception
    "/api/orders/**": Capture.QUERY,
    "POST /api/orders/*/refund": AuditRoute(Capture.FULL, label="refund"),
    "POST,DELETE /api/sessions": AuditRoute(Capture.HEADERS, label="sign-in"),
})

@subscribe_requests
def write_to_log(record):
    print(record.method, record.path, record.status, record.label, record.payload)
```

Then add the middleware, after the authentication one:

```python
MIDDLEWARE = [
    ...,
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "model_audit.http.AuditMiddleware",
]
```

The map may also live in settings as `MODEL_AUDIT_ROUTES`, in the same shape;
the middleware reads it once when Django builds the chain. Declaring it from
code instead (an `AppConfig.ready()`) keeps route objects and their redactors
out of the settings module.

### Reading the map

- A pattern matches by path segment: `*` stands for one segment, `**` for any
  number of trailing ones.
- A key may name the verbs it applies to (`"POST,DELETE /api/sessions"`), which
  is the same as passing `methods=[...]` to the route; `WRITE_METHODS` is
  `POST`, `PUT`, `PATCH` and `DELETE`.
- The most specific declaration wins — more literal segments first, then an
  explicit method list, then a pattern without `**`. A broad `"/api/**": False`
  is therefore a default, not a veto: any endpoint below it can opt back in.
- `False` and `AuditRoute.off()` mean the same thing: matched in order to be
  left out. An unmatched path costs the lookup and nothing else — no body is
  read, no actor is resolved.

### What a route captures

`Capture.NOTHING` (the default) still records that the request happened: verb,
path, matched pattern, label, status, actor, duration and timestamp. The flags
add payloads — `QUERY`, `BODY`, `HEADERS`, `RESPONSE`, or `FULL` for all four —
under `record.payload`, and `record.as_dict()` flattens the lot.

Captured payloads go through [redaction](#redaction) first, with `Cookie` and
`Authorization` withheld from headers; pass `redactor=` on the route where an
endpoint carries personal data the defaults cannot guess. Bodies are read only
for form and JSON content types and only up to 64 KB (`MAX_BODY_BYTES`);
anything else is recorded as an `{"omitted": ...}` note rather than dropped
silently, so the trail says why a body is not there.

A view that raises is recorded too, with `status=None` and `error` naming the
exception class, before the exception continues on its way.

For the duration of an audited request the actor is bound as the ambient one,
so model records written by the view are attributed to the same party without
threading anything through. The record's own actor is resolved after the view,
which is what makes a sign-in endpoint report the user it authenticated.

### One id across a request and its saves

A request record and the model records written while serving it are joinable
only if they share an id. The middleware binds one for the duration of the
request, next to the ambient actor, and both kinds of record carry it as
`correlation`:

```python
request_record.correlation   # '9f3c0b1e...'
audit_record.correlation     # the same id
```

Outside a request there is nothing to correlate and the field is `None`. A job
that wants the same join binds an id of its own:

```python
from model_audit import correlation_context

with correlation_context("nightly-reconcile-2026-05-04"):
    reconcile()
```

The binding is context-local like the actor's, with the same caveat: it follows
`await` inside a task but is not inherited by threads started within the block.

#### An id that arrives in a header

The id is the middleware's own by default, because an id that arrives in a
header is caller-controlled: anyone can repeat one and make two unrelated
requests read as a single piece of work. Where a gateway or an upstream service
already stamps a request id, name the headers worth trusting and the trail
joins the logs that carry it:

```python
# settings.py
MODEL_AUDIT_CORRELATION_HEADERS = ["X-Request-ID"]
```

The first header present wins, and its value is adopted only if it reads like
an id — at most 128 characters of letters, digits and `-._:+=/@`. Anything
empty, longer or carrying control characters is refused and a fresh id is
generated instead, so a caller cannot write a newline into a log line or an
oversized value into a column. `clean_correlation_id()` applies the same check
to an id taken from anywhere else, such as a message attribute:

```python
from model_audit import clean_correlation_id, correlation_context

with correlation_context(clean_correlation_id(message.headers.get("request-id"))):
    handle(message)
```

It returns `None` for a value it will not carry, and `correlation_context(None)`
generates an id, so a refused value costs the join with the upstream log rather
than the trail itself.

## Where the records go

There is no audit table here, no storage setting and no migration: the library
builds records and hands them to the receivers you subscribed. Three
destinations cover most projects.

**A log sink.** `record.as_dict()` is plain JSON-serializable data, so a
structured logger is the whole integration, and retention is whatever your log
pipeline already enforces. This is the right default when the trail is read
during an incident rather than queried per row.

```python
import logging

from model_audit import subscribe

log = logging.getLogger("audit")

@subscribe
def write_to_log(record):
    log.info("audit", extra={"audit": record.as_dict()})
```

**A table.** A model holding `model`, `pk`, `actor`, `changes` (a `JSONField`)
and `at`, indexed on `(model, pk, at)`, answers "what happened to this row, and
who did it" in one query. Receivers run inside `post_save`, so the insert joins
whatever transaction the caller opened: a rolled-back save leaves no trail
entry either. The price is that the trail now lives in the database it audits,
inherits its backups and its exports, and grows faster than the rows it
watches — see [retention](#retention) before choosing this one.

**A queue.** Receivers are called synchronously, on the thread that saved the
row or served the request. When the destination is a broker, a search cluster
or a third-party API, enqueue the record and let a worker do the delivery;
anything that can block or fail slowly does not belong on the request path.

Two properties are worth knowing before writing a receiver: they are called in
subscription order, and their exceptions are not swallowed. A receiver that
raises takes the `save()` — or the already-successful request — down with it.
Keep it to a serialize-and-hand-off and let the sink's own client retry.

## What to audit, and what never to

Audit **decisions**: state transitions, role and permission grants, amounts and
currencies, ownership changes, consent flags, sign-in and sign-out, anything an
administrator can do to someone else's data. These are the facts a trail exists
to answer for, and their values are small, stable and safe to keep.

Never audit **content that can stand in for the person**: credentials, tokens
and anything else that lets a reader act as the user; identity documents and
payment instruments; free-text fields that users fill with whatever they like;
special-category data such as health, biometrics or beliefs. For these, either
exclude the field — it leaves no trace at all — or redact it, which keeps the
fact that it changed without keeping the value. Prefer redaction: "the passport
number was edited on Tuesday by an agent" is exactly the sentence a trail is
for, and it does not need the number to say it.

Two further rules earned the hard way. Do not audit a table that is already a
log — sessions, events, outbox rows — or the trail doubles the traffic it was
meant to summarize. And do not audit a model "for now, we will trim it later":
the trimming is a data migration over history, which is far more work than the
narrower registration would have been.

### The mistake the defaults are built around

The code this package grew out of did the obvious thing first: on every save of
the customer profile it serialized the whole row into a JSON column on an
`audit_log` table. It worked, it was one function, and for a year nobody looked
at it. The profile carried a phone number, a passport number and a support
agent's free-text notes, so every edit wrote another full copy of all three.

The bill arrived with the first deletion request. The profile row was deleted
in seconds — and the audit table still held every value that row had ever had,
including the ones the deletion was supposed to remove. The trail had quietly
become the last remaining copy of the data. Worse, it was the copy nobody had
classified, because it looked like infrastructure rather than personal data.
The fix was a migration that rewrote two years of history in place, reviewed by
people who had not asked for an audit trail in the first place.

Three defaults here come straight out of that:

- Redaction is on by name and by default, not opt-in. A field called
  `passport_number` is withheld whether or not anyone remembered to declare it.
- Auditing is opt-in per model, and the compared fields are chosen at
  registration. "Everything, just in case" is not available on purpose.
- Every record carries `at`, and nothing is stored for you. The trail's
  lifetime is a decision the project has to make, not one the library makes by
  quietly inserting rows forever.

### Retention

Give the trail a retention window no longer than the data it watches, and a job
that enforces it — a `DELETE` by `at` on the table, or an expiry policy on the
log index. Decide it when you subscribe the receiver, while the trail is empty
and the decision is one line; after a year it is a migration. If subject-access
or deletion requests apply to the audited data, they apply to the trail too:
keep the record's `actor.id` and `pk` indexed so a subject's entries can be
found and removed without a table scan.

## License

MIT — see [LICENSE](LICENSE).

Maintained by [Shipmind Labs](https://shipmindlabs.com).
