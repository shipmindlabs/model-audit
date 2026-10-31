"""Correlation: one id across a request record and the saves it caused."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory

from model_audit import (
    AuditMiddleware,
    audit_routes,
    correlation_context,
    current_correlation,
    register,
    subscribe_requests,
    unsubscribe_requests,
)
from tests.models import Customer


@pytest.fixture(autouse=True)
def _clean_routes() -> Iterator[None]:
    yield
    audit_routes({})


@pytest.fixture
def requests_log() -> Iterator[list[Any]]:
    collected: list[Any] = []
    subscribe_requests(collected.append)
    try:
        yield collected
    finally:
        unsubscribe_requests(collected.append)


def serve(view: Any, path: str = "/api/customers") -> HttpResponse:
    request: HttpRequest = RequestFactory().post(path)
    return AuditMiddleware(view)(request)


def create_ada(request: HttpRequest) -> HttpResponse:
    Customer.objects.create(name="Ada")
    return HttpResponse(status=201)


def test_a_save_inside_an_audited_request_shares_its_id(records, requests_log):
    register(Customer)
    audit_routes({"POST /api/customers": True})

    serve(create_ada)

    (model_record,) = records
    (request_record,) = requests_log
    assert request_record.correlation is not None
    assert model_record.correlation == request_record.correlation
    assert model_record.as_dict()["correlation"] == request_record.as_dict()["correlation"]


def test_a_save_outside_a_request_carries_no_id(records):
    register(Customer)

    Customer.objects.create(name="Ada")

    (record,) = records
    assert record.correlation is None
    assert record.as_dict()["correlation"] is None


def test_an_unaudited_path_binds_nothing(records, requests_log):
    register(Customer)
    audit_routes({"POST /api/orders": True})

    serve(create_ada)

    (record,) = records
    assert record.correlation is None
    assert requests_log == []


def test_two_requests_do_not_share_an_id(records, requests_log):
    register(Customer)
    audit_routes({"POST /api/customers": True})

    serve(create_ada)
    serve(create_ada)

    first, second = records
    assert first.correlation != second.correlation
    assert [record.correlation for record in requests_log] == [
        first.correlation,
        second.correlation,
    ]


def test_the_id_is_released_once_the_request_is_served(requests_log):
    audit_routes({"POST /api/customers": True})

    serve(lambda request: HttpResponse(status=204))

    assert current_correlation() is None
    assert requests_log[0].correlation is not None


def test_a_failing_view_keeps_the_id_on_both_records(records, requests_log):
    register(Customer)
    audit_routes({"POST /api/customers": True})

    def view(request):
        Customer.objects.create(name="Ada")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        serve(view)

    (model_record,) = records
    (request_record,) = requests_log
    assert request_record.error == "RuntimeError"
    assert request_record.status is None
    assert model_record.correlation == request_record.correlation
    assert current_correlation() is None


def test_a_job_can_bind_an_id_of_its_own(records):
    register(Customer)

    with correlation_context("nightly-reconcile") as identifier:
        assert identifier == "nightly-reconcile"
        assert current_correlation() == "nightly-reconcile"
        customer = Customer.objects.create(name="Ada")
        customer.delete()

    assert current_correlation() is None
    assert [record.correlation for record in records] == [
        "nightly-reconcile",
        "nightly-reconcile",
    ]
