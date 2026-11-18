"""The middleware: what a route captures, and how capture fails safely.

The resolution ladder of the route map is covered in ``test_route_map``; here
real requests are driven through the middleware -- bodies it may not read,
responses it cannot parse, views that raise -- and the records that come out
the other side are inspected.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from django.http import (
    HttpRequest,
    HttpResponse,
    JsonResponse,
    StreamingHttpResponse,
)
from django.test import RequestFactory, override_settings

from model_audit import (
    ANONYMOUS,
    DEFAULT_REDACTOR,
    REDACTED,
    UNKNOWN,
    Actor,
    AuditMiddleware,
    AuditRoute,
    Capture,
    RouteMap,
    audit_routes,
    current_actor,
    current_correlation,
    register,
    routes,
    subscribe_requests,
    unsubscribe_requests,
)
from model_audit.http import MAX_BODY_BYTES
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


class Authenticated:
    is_authenticated = True
    pk = 42

    def get_username(self) -> str:
        return "ada"


class Anonymous:
    is_authenticated = False
    pk = None


def no_content(request: HttpRequest) -> HttpResponse:
    return HttpResponse(status=204)


def serve(request: HttpRequest, view: Any = no_content) -> HttpResponse:
    return AuditMiddleware(view)(request)


def json_post(path: str = "/api/orders", **body: Any) -> HttpRequest:
    return RequestFactory().post(
        path, data=json.dumps(body), content_type="application/json"
    )


def test_an_unmatched_request_is_neither_read_nor_bound(requests_log):
    audit_routes({"POST /api/orders": Capture.FULL})
    request = json_post("/api/invoices", total=120)
    seen: dict[str, Any] = {}

    def view(request: HttpRequest) -> HttpResponse:
        seen["actor"] = current_actor()
        seen["correlation"] = current_correlation()
        return HttpResponse(status=204)

    serve(request, view)

    assert requests_log == []
    assert seen["actor"] is UNKNOWN
    assert seen["correlation"] is None
    # ``_body`` is Django's cache of the consumed stream: absent until read.
    assert not hasattr(request, "_body")


def test_a_route_declared_off_is_matched_in_order_to_be_skipped(requests_log):
    audit_routes({"/api/**": False})

    serve(RequestFactory().get("/api/orders"))

    assert requests_log == []


def test_the_fact_of_a_request_is_recorded_without_any_payload(requests_log):
    audit_routes({"GET /api/orders/*": AuditRoute(label="order")})

    serve(RequestFactory().get("/api/orders/7"), lambda request: HttpResponse())

    (record,) = requests_log
    assert record.method == "GET"
    assert record.path == "/api/orders/7"
    assert record.route == "GET /api/orders/*"
    assert record.label == "order"
    assert record.status == 200
    assert record.payload == {}
    assert record.error is None
    assert record.duration_ms >= 0


def test_a_record_without_a_label_names_the_pattern_it_matched(requests_log):
    audit_routes({"/api/orders/**": True})

    serve(RequestFactory().get("/api/orders/7/items"))

    (record,) = requests_log
    assert record.route == "/api/orders/**"
    assert record.label == "/api/orders/**"


def test_query_capture_keeps_repeated_keys_and_withholds_secrets(requests_log):
    audit_routes({"/api/orders": Capture.QUERY})

    serve(
        RequestFactory().get(
            "/api/orders", {"tag": ["a", "b"], "q": "shoes", "token": "tok_live_9f3"}
        )
    )

    (record,) = requests_log
    assert set(record.payload) == {"query"}
    assert record.payload["query"] == {
        "tag": ["a", "b"],
        "q": "shoes",
        "token": "[redacted]",
    }
    assert record.payload["query"]["token"] is REDACTED


def test_a_json_body_is_parsed_and_redacted_in_depth(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})

    serve(
        json_post(
            total=120,
            card_number="4111111111111111",
            customer={"phone": "+31 6 1234 5678", "city": "Utrecht"},
        )
    )

    (record,) = requests_log
    assert record.payload["body"] == {
        "total": 120,
        "card_number": "[redacted]",
        "customer": {"phone": "[redacted]", "city": "Utrecht"},
    }


def test_a_form_body_keeps_repeated_keys(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})

    serve(
        RequestFactory().post(
            "/api/orders", {"tag": ["a", "b"], "phone": "+31 6 1234 5678"}
        )
    )

    (record,) = requests_log
    assert record.payload["body"] == {"tag": ["a", "b"], "phone": "[redacted]"}


def test_a_json_content_type_with_no_body_records_no_body(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})
    # RequestFactory only fills CONTENT_TYPE when there is data to send, so the
    # declared type is passed through as well.
    request = RequestFactory().post(
        "/api/orders",
        data="",
        content_type="application/json",
        CONTENT_TYPE="application/json",
    )

    serve(request)

    (record,) = requests_log
    assert record.payload["body"] is None


def test_a_body_in_an_unsupported_content_type_says_why(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})

    serve(
        RequestFactory().post(
            "/api/orders", data="<order/>", content_type="application/xml"
        )
    )

    (record,) = requests_log
    assert record.payload["body"] == {
        "omitted": "unsupported content type",
        "content_type": "application/xml",
    }


def test_an_unparsable_json_body_says_why(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})

    serve(
        RequestFactory().post(
            "/api/orders", data="{not json", content_type="application/json"
        )
    )

    (record,) = requests_log
    assert record.payload["body"] == {"omitted": "unparsable body"}


def test_a_body_over_the_limit_is_measured_rather_than_kept(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})
    oversized = json.dumps({"notes": "x" * (MAX_BODY_BYTES + 1)})

    serve(
        RequestFactory().post(
            "/api/orders", data=oversized, content_type="application/json"
        )
    )

    (record,) = requests_log
    assert record.payload["body"] == {
        "omitted": "body too large",
        "bytes": len(oversized.encode()),
    }


def test_a_body_django_refuses_to_hand_over_is_noted(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})

    with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=10):
        serve(json_post(total=120))

    (record,) = requests_log
    assert record.payload["body"] == {"omitted": "body unavailable"}
    assert record.status == 204


def test_a_body_already_read_from_the_stream_is_noted(requests_log):
    audit_routes({"POST /api/orders": Capture.BODY})
    request = json_post(total=120)
    request.read(4)

    serve(request)

    (record,) = requests_log
    assert record.payload["body"] == {"omitted": "body unavailable"}


def test_header_capture_withholds_credentials(requests_log):
    audit_routes({"/api/orders": Capture.HEADERS})
    request = RequestFactory().get(
        "/api/orders",
        HTTP_AUTHORIZATION="Bearer tok_live_9f3",
        HTTP_COOKIE="sessionid=abc",
        HTTP_X_REQUEST_ID="r-1",
        HTTP_USER_AGENT="pytest",
    )

    serve(request)

    (record,) = requests_log
    headers = record.payload["headers"]
    assert headers["Authorization"] is REDACTED
    assert headers["Cookie"] is REDACTED
    assert headers["X-Request-Id"] == "r-1"
    assert headers["User-Agent"] == "pytest"


def test_response_capture_parses_json_and_redacts(requests_log):
    audit_routes({"POST /api/sessions": Capture.RESPONSE})

    serve(
        RequestFactory().post("/api/sessions"),
        lambda request: JsonResponse({"id": 7, "token": "tok_live_9f3"}),
    )

    (record,) = requests_log
    assert record.payload["response"] == {"id": 7, "token": "[redacted]"}


def test_a_streaming_response_is_noted_rather_than_consumed(requests_log):
    audit_routes({"/api/orders": Capture.RESPONSE})
    chunks = iter([b'{"id": 7}'])

    serve(
        RequestFactory().get("/api/orders"),
        lambda request: StreamingHttpResponse(chunks, content_type="application/json"),
    )

    (record,) = requests_log
    assert record.payload["response"] == {"omitted": "streaming response"}
    assert next(chunks, None) == b'{"id": 7}'


def test_a_response_in_an_unsupported_content_type_is_noted(requests_log):
    audit_routes({"/api/orders": Capture.RESPONSE})

    serve(RequestFactory().get("/api/orders"), lambda request: HttpResponse("<html/>"))

    (record,) = requests_log
    assert record.payload["response"] == {"omitted": "unsupported content type"}


def test_an_empty_response_records_no_response_body(requests_log):
    audit_routes({"/api/orders": Capture.RESPONSE})

    serve(RequestFactory().get("/api/orders"))

    (record,) = requests_log
    assert record.payload["response"] is None
    assert record.status == 204


def test_an_unparsable_json_response_is_noted(requests_log):
    audit_routes({"/api/orders": Capture.RESPONSE})

    serve(
        RequestFactory().get("/api/orders"),
        lambda request: HttpResponse(b"{nope", content_type="application/json"),
    )

    (record,) = requests_log
    assert record.payload["response"] == {"omitted": "unparsable response"}


def test_a_response_over_the_limit_is_measured_rather_than_kept(requests_log):
    audit_routes({"/api/orders": Capture.RESPONSE})
    oversized = json.dumps({"notes": "x" * (MAX_BODY_BYTES + 1)})

    serve(
        RequestFactory().get("/api/orders"),
        lambda request: HttpResponse(oversized, content_type="application/json"),
    )

    (record,) = requests_log
    assert record.payload["response"] == {
        "omitted": "response too large",
        "bytes": len(oversized.encode()),
    }


def test_full_capture_fills_every_slot_and_still_serializes(requests_log):
    audit_routes(
        {"POST /api/orders/*/refund": AuditRoute(Capture.FULL, label="refund")}
    )
    request = RequestFactory().post(
        "/api/orders/7/refund?dry_run=1",
        data=json.dumps({"amount": 10}),
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer tok_live_9f3",
    )

    serve(request, lambda request: JsonResponse({"ok": True}))

    (record,) = requests_log
    assert set(record.payload) == {"query", "body", "headers", "response"}
    assert record.payload["query"] == {"dry_run": "1"}
    assert record.payload["body"] == {"amount": 10}
    assert record.payload["headers"]["Authorization"] is REDACTED
    assert record.payload["response"] == {"ok": True}
    assert record.label == "refund"

    flat = json.loads(json.dumps(record.as_dict()))
    assert flat["route"] == "POST /api/orders/*/refund"
    assert flat["status"] == 200
    assert flat["error"] is None
    assert flat["payload"]["headers"]["Authorization"] == "[redacted]"
    assert flat["correlation"] == record.correlation


def test_a_route_redactor_adds_to_the_defaults(requests_log):
    audit_routes(
        {
            "POST /api/orders": AuditRoute(
                Capture.BODY, redactor=DEFAULT_REDACTOR.extend(["nickname"])
            )
        }
    )

    serve(json_post(nickname="ada", phone="+31 6 1234 5678", city="Utrecht"))

    (record,) = requests_log
    assert record.payload["body"] == {
        "nickname": "[redacted]",
        "phone": "[redacted]",
        "city": "Utrecht",
    }


def test_a_failing_view_is_recorded_with_the_payload_it_already_had(requests_log):
    audit_routes({"POST /api/orders": AuditRoute(Capture.FULL, label="create")})

    def view(request: HttpRequest) -> HttpResponse:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        serve(json_post(amount=10), view)

    (record,) = requests_log
    assert record.status is None
    assert record.error == "RuntimeError"
    assert record.label == "create"
    assert record.payload["body"] == {"amount": 10}
    assert "response" not in record.payload
    assert current_actor() is UNKNOWN
    assert current_correlation() is None


def test_a_view_that_answers_with_an_error_status_is_not_an_error(requests_log):
    audit_routes({"POST /api/orders": True})

    serve(json_post(amount=10), lambda request: HttpResponse(status=500))

    (record,) = requests_log
    assert record.status == 500
    assert record.error is None


def test_the_actor_is_bound_for_the_view_and_credited_on_both_records(
    records, requests_log
):
    register(Customer)
    audit_routes({"POST /api/customers": True})
    request = RequestFactory().post("/api/customers")
    request.user = Authenticated()

    def view(request: HttpRequest) -> HttpResponse:
        Customer.objects.create(name="Ada")
        return HttpResponse(status=201)

    serve(request, view)

    (model_record,) = records
    (request_record,) = requests_log
    assert request_record.actor == Actor.user(42, "ada")
    assert model_record.actor == Actor.user(42, "ada")
    assert current_actor() is UNKNOWN


def test_an_unauthenticated_caller_is_recorded_as_anonymous(requests_log):
    audit_routes({"/api/orders": True})
    request = RequestFactory().get("/api/orders")
    request.user = Anonymous()

    serve(request)

    (record,) = requests_log
    assert record.actor is ANONYMOUS
    assert not record.actor.is_known


def test_a_request_without_authentication_middleware_is_unattributed(requests_log):
    audit_routes({"/api/orders": True})

    serve(RequestFactory().get("/api/orders"))

    (record,) = requests_log
    assert record.actor is UNKNOWN


def test_the_actor_is_resolved_after_the_view_so_a_sign_in_reports_the_user(
    requests_log,
):
    audit_routes({"POST /api/sessions": AuditRoute(label="sign-in")})
    request = RequestFactory().post("/api/sessions")
    request.user = Anonymous()
    ambient: list[Any] = []

    def view(request: HttpRequest) -> HttpResponse:
        ambient.append(current_actor())
        request.user = Authenticated()
        return HttpResponse(status=200)

    serve(request, view)

    (record,) = requests_log
    assert ambient == [ANONYMOUS]
    assert record.actor == Actor.user(42, "ada")


def test_routes_declared_in_settings_are_read_when_the_chain_is_built(requests_log):
    with override_settings(MODEL_AUDIT_ROUTES={"POST /api/orders": Capture.QUERY}):
        middleware = AuditMiddleware(no_content)

    assert routes().patterns == ("POST /api/orders",)

    middleware(RequestFactory().post("/api/orders", {"dry_run": "1"}))

    (record,) = requests_log
    assert record.route == "POST /api/orders"
    assert record.payload["query"] == {}


def test_a_route_map_object_is_kept_as_it_was_declared():
    declared = RouteMap({"/api/orders": True})

    assert audit_routes(declared) is declared
    assert routes() is declared


def test_audit_routes_without_an_argument_clears_the_declaration(requests_log):
    audit_routes({"/api/orders": True})

    audit_routes()

    assert not routes()
    serve(RequestFactory().get("/api/orders"))
    assert requests_log == []


def test_receivers_are_called_in_order_and_each_one_only_once():
    audit_routes({"/api/orders": True})
    seen: list[str] = []

    def first(record: Any) -> None:
        seen.append("first")

    def second(record: Any) -> None:
        seen.append("second")

    assert subscribe_requests(first) is first
    subscribe_requests(first)
    subscribe_requests(second)
    try:
        serve(RequestFactory().get("/api/orders"))
    finally:
        unsubscribe_requests(first)
        unsubscribe_requests(second)
        unsubscribe_requests(second)

    assert seen == ["first", "second"]


def test_a_receiver_that_raises_takes_the_request_down_but_releases_the_bindings():
    audit_routes({"/api/orders": True})

    def broken_sink(record: Any) -> None:
        raise ValueError("sink down")

    subscribe_requests(broken_sink)
    try:
        with pytest.raises(ValueError):
            serve(RequestFactory().get("/api/orders"))
    finally:
        unsubscribe_requests(broken_sink)

    assert current_actor() is UNKNOWN
    assert current_correlation() is None
