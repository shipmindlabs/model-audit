"""Correlation: one id across a request record and the saves it caused.

The id the middleware binds is its own unless the project names the headers it
trusts; the tests at the end drive both halves of that decision, including the
values a caller-supplied header is refused for.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, override_settings

from model_audit import (
    AuditMiddleware,
    audit_routes,
    clean_correlation_id,
    correlation_context,
    current_correlation,
    new_correlation_id,
    register,
    subscribe_requests,
    unsubscribe_requests,
)
from model_audit.correlation import MAX_CORRELATION_LENGTH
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


def no_content(request: HttpRequest) -> HttpResponse:
    return HttpResponse(status=204)


def serve(view: Any, path: str = "/api/customers") -> HttpResponse:
    request: HttpRequest = RequestFactory().post(path)
    return AuditMiddleware(view)(request)


def serve_request(request: HttpRequest, view: Any = no_content) -> HttpResponse:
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


def test_an_inbound_id_is_ignored_until_a_header_is_trusted(requests_log):
    audit_routes({"POST /api/customers": True})
    request = RequestFactory().post("/api/customers", HTTP_X_REQUEST_ID="gw-7f3a")

    serve_request(request)

    (record,) = requests_log
    assert record.correlation is not None
    assert record.correlation != "gw-7f3a"


def test_a_trusted_inbound_id_is_adopted_by_both_kinds_of_record(records, requests_log):
    register(Customer)
    audit_routes({"POST /api/customers": True})
    request = RequestFactory().post("/api/customers", HTTP_X_REQUEST_ID="gw-7f3a")

    with override_settings(MODEL_AUDIT_CORRELATION_HEADERS=["X-Request-ID"]):
        serve_request(request, create_ada)

    (model_record,) = records
    (request_record,) = requests_log
    assert request_record.correlation == "gw-7f3a"
    assert model_record.correlation == "gw-7f3a"


def test_the_first_trusted_header_present_wins(requests_log):
    audit_routes({"POST /api/customers": True})
    request = RequestFactory().post(
        "/api/customers",
        HTTP_X_REQUEST_ID="gw-7f3a",
        HTTP_X_CORRELATION_ID="upstream-1",
    )

    with override_settings(
        MODEL_AUDIT_CORRELATION_HEADERS=["X-Correlation-ID", "X-Request-ID"]
    ):
        serve_request(request)

    (record,) = requests_log
    assert record.correlation == "upstream-1"


def test_a_trusted_header_that_is_absent_still_gets_an_id(requests_log):
    audit_routes({"POST /api/customers": True})

    with override_settings(MODEL_AUDIT_CORRELATION_HEADERS=["X-Request-ID"]):
        serve_request(RequestFactory().post("/api/customers"))

    (record,) = requests_log
    assert record.correlation is not None


def test_a_header_that_does_not_read_like_an_id_is_refused(requests_log):
    audit_routes({"POST /api/customers": True})
    forged = "gw-7f3a\nlevel=critical"
    request = RequestFactory().post("/api/customers", HTTP_X_REQUEST_ID=forged)

    with override_settings(MODEL_AUDIT_CORRELATION_HEADERS=["X-Request-ID"]):
        serve_request(request)

    (record,) = requests_log
    assert record.correlation is not None
    assert record.correlation != forged
    assert "\n" not in record.correlation


def test_an_id_that_reads_like_a_token_is_kept():
    assert clean_correlation_id("gw-7f3a") == "gw-7f3a"
    assert clean_correlation_id("  trace/9f3:1  ") == "trace/9f3:1"
    assert clean_correlation_id(new_correlation_id()) is not None
    assert clean_correlation_id("x" * MAX_CORRELATION_LENGTH) is not None


def test_anything_that_does_not_read_like_an_id_is_refused():
    refused = (
        "",
        "   ",
        "gw 7f3a",
        "gw-7f3a\nlevel=critical",
        "gw-7f3a\x00",
        "x" * (MAX_CORRELATION_LENGTH + 1),
        None,
        7,
        b"gw-7f3a",
    )

    for value in refused:
        assert clean_correlation_id(value) is None


def test_a_refused_id_degrades_to_a_generated_one(records):
    register(Customer)

    with correlation_context(clean_correlation_id("from upstream")) as identifier:
        Customer.objects.create(name="Ada")

    (record,) = records
    assert record.correlation == identifier
    assert identifier != "from upstream"
