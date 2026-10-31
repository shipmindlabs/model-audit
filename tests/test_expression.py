"""A query expression assigned to a field is recorded as a marker, never as the object.

Django 4.2 leaves ``instance.views`` holding a ``CombinedExpression`` after
``save()``; newer releases resolve it. The recorder must survive both, so the
post-save path is driven directly with the expression still in place.
"""

from __future__ import annotations

import json

from django.db.models import F, Value

from model_audit import EXPRESSION, REDACTED, register
from model_audit.recorder import _on_post_save, _registrations, _snapshot
from tests.models import Counter


def _saved_counter(views: int = 1) -> Counter:
    register(Counter)
    return Counter.objects.create(label="hits", views=views)


def test_an_assigned_expression_is_recorded_as_a_marker(records):
    counter = _saved_counter(views=1)
    records.clear()
    counter.views = F("views") + 1

    _on_post_save(Counter, counter, created=False)

    (record,) = records
    change = record.changes["views"]
    assert change.old == 1
    assert change.new is EXPRESSION
    assert str(change.new) == "[expression]"
    assert change.new is not REDACTED


def test_a_record_carrying_an_expression_still_serializes(records):
    counter = _saved_counter(views=1)
    records.clear()
    counter.views = F("views") + 1

    _on_post_save(Counter, counter, created=False)

    (record,) = records
    payload = json.dumps(record.as_dict())
    assert '"views": [1, "[expression]"]' in payload


def test_a_bare_field_reference_and_a_wrapped_value_are_markers_too():
    counter = _saved_counter(views=1)
    counter.views = F("views")
    counter.label = Value("renamed")

    snapshot = _snapshot(counter, _registrations[Counter])

    assert snapshot["views"] is EXPRESSION
    assert snapshot["label"] is EXPRESSION
    # the stored snapshot is a marker as well, so the next plain save diffs against it
    assert _snapshot(counter, _registrations[Counter])["id"] == counter.pk


def test_a_plain_value_is_recorded_as_itself(records):
    counter = _saved_counter(views=1)
    records.clear()

    counter.views = 7
    counter.save()

    (record,) = records
    assert record.changes["views"].new == 7
