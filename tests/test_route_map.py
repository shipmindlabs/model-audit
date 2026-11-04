"""The route map resolution ladder, read without a request in sight.

``RouteMap.match`` answers "is this endpoint audited, and what does it keep?"
on its own, so the ladder it documents -- more literal segments first, then an
explicit method list, then a pattern without ``**`` -- is exercised here
against plain paths and verbs rather than through the middleware.
"""

from __future__ import annotations

import pytest

from model_audit import AuditRoute, Capture, RouteMap


def test_an_empty_map_matches_nothing():
    routes = RouteMap()

    assert not routes
    assert len(routes) == 0
    assert routes.patterns == ()
    assert routes.match("/api/orders") is None


def test_a_path_outside_the_map_is_not_audited():
    routes = RouteMap({"/api/orders/**": True})

    assert len(routes) == 1
    assert repr(routes) == "RouteMap(['/api/orders/**'])"
    assert routes.match("/admin/login") is None
    assert routes.match("/api") is None


def test_a_segment_wildcard_stands_for_exactly_one_segment():
    routes = RouteMap({"/api/orders/*": AuditRoute(label="one")})

    assert routes.match("/api/orders/7").label == "one"
    assert routes.match("/api/orders") is None
    assert routes.match("/api/orders/7/items") is None


def test_a_trailing_wildcard_stands_for_any_number_of_segments_including_none():
    routes = RouteMap({"/api/orders/**": AuditRoute(label="tree")})

    assert routes.match("/api/orders").label == "tree"
    assert routes.match("/api/orders/").label == "tree"
    assert routes.match("/api/orders/7/items").label == "tree"


def test_more_literal_segments_win():
    routes = RouteMap(
        {
            "/api/**": AuditRoute(label="api"),
            "/api/orders/**": AuditRoute(label="orders"),
        }
    )

    assert routes.match("/api/orders/7").label == "orders"
    assert routes.match("/api/invoices/7").label == "api"


def test_literal_segments_outrank_an_explicit_method_list():
    routes = RouteMap(
        {
            "POST /api/**": AuditRoute(label="writes"),
            "/api/orders/*": AuditRoute(label="order"),
        }
    )

    assert routes.match("/api/orders/7", "POST").label == "order"
    assert routes.match("/api/invoices/7", "POST").label == "writes"


def test_an_explicit_method_list_wins_at_equal_depth():
    routes = RouteMap(
        {
            "/api/orders": AuditRoute(label="any-verb"),
            "POST /api/orders": AuditRoute(label="create"),
        }
    )

    assert routes.match("/api/orders", "POST").label == "create"
    assert routes.match("/api/orders", "GET").label == "any-verb"


def test_an_explicit_method_list_outranks_a_pattern_without_a_trailing_wildcard():
    routes = RouteMap(
        {
            "POST /api/**": AuditRoute(label="writes"),
            "/api/*": AuditRoute(label="read"),
        }
    )

    assert routes.match("/api/orders", "POST").label == "writes"
    assert routes.match("/api/orders", "GET").label == "read"


def test_a_pattern_without_a_trailing_wildcard_wins_last():
    routes = RouteMap(
        {
            "/api/orders/**": AuditRoute(label="tree"),
            "/api/orders/*": AuditRoute(label="leaf"),
        }
    )

    assert routes.match("/api/orders/7").label == "leaf"
    assert routes.match("/api/orders/7/items").label == "tree"


def test_a_verb_prefix_reads_as_the_routes_method_list():
    routes = RouteMap(
        {"POST,DELETE /api/sessions": AuditRoute(Capture.HEADERS, label="sign-in")}
    )

    assert routes.match("/api/sessions", "POST").capture is Capture.HEADERS
    assert routes.match("/api/sessions", "DELETE").capture is Capture.HEADERS
    assert routes.match("/api/sessions", "GET") is None


def test_the_prefix_and_the_queried_verb_are_read_case_insensitively():
    routes = RouteMap({"post /api/orders": True})

    assert routes.match("/api/orders", "post") is not None
    assert routes.match("/api/orders", "POST") is not None
    assert routes.match("/api/orders", "get") is None


def test_a_pattern_without_a_prefix_applies_to_every_verb():
    routes = RouteMap({"/api/orders": True})

    for verb in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        assert routes.match("/api/orders", verb) is not None


def test_a_lookup_without_a_verb_asks_about_get():
    assert RouteMap({"GET /api/orders": True}).match("/api/orders") is not None
    assert RouteMap({"POST /api/orders": True}).match("/api/orders") is None


def test_methods_declared_on_the_route_win_over_the_prefix():
    routes = RouteMap({"POST /api/orders": AuditRoute(methods=[" get "], label="read")})

    route = routes.match("/api/orders", "GET")
    assert route.label == "read"
    assert route.methods == frozenset({"GET"})
    assert routes.match("/api/orders", "POST") is None


def test_a_matched_route_names_the_declaration_it_came_from():
    routes = RouteMap({"  POST /api/orders/**  ": Capture.QUERY})

    route = routes.match("/api/orders/7", "POST")
    assert route.pattern == "POST /api/orders/**"
    assert route.name == "POST /api/orders/**"
    assert routes.patterns == ("POST /api/orders/**",)


def test_a_broad_off_route_is_a_default_rather_than_a_veto():
    routes = RouteMap(
        {
            "/api/**": False,
            "/api/orders/**": Capture.QUERY,
            "POST /api/sessions": AuditRoute(Capture.HEADERS, label="sign-in"),
        }
    )

    assert routes.match("/api/health") is None
    assert routes.match("/api/orders/7").capture is Capture.QUERY
    assert routes.match("/api/sessions", "POST").label == "sign-in"
    assert routes.match("/api/sessions", "GET") is None


def test_false_and_off_declare_the_same_thing():
    assert RouteMap({"/api/**": False}).match("/api/health") is None
    assert RouteMap({"/api/**": AuditRoute.off()}).match("/api/health") is None


def test_a_route_restricted_to_one_verb_leaves_the_others_to_the_broader_rule():
    routes = RouteMap(
        {
            "/api/**": False,
            "POST,PUT,PATCH,DELETE /api/orders/*": AuditRoute(Capture.BODY, label="write"),
        }
    )

    assert routes.match("/api/orders/7", "PATCH").label == "write"
    assert routes.match("/api/orders/7", "GET") is None


def test_a_capture_flag_declares_a_route_that_only_sets_capture():
    route = RouteMap({"/api/orders": Capture.QUERY | Capture.BODY}).match("/api/orders")

    assert route.capture == Capture.QUERY | Capture.BODY
    assert route.methods is None
    assert route.audit


def test_true_declares_a_route_that_keeps_nothing_beyond_the_fact():
    route = RouteMap({"/api/orders": True}).match("/api/orders")

    assert route.capture is Capture.NOTHING
    assert route.audit


def test_a_value_that_is_not_a_route_is_refused():
    with pytest.raises(TypeError):
        RouteMap({"/api/orders": "yes"})


def test_extend_keeps_the_earlier_rules_and_leaves_the_original_alone():
    base = RouteMap({"/api/**": False, "/api/orders/**": Capture.QUERY})
    extended = base.extend(
        {"POST /api/sessions": AuditRoute(Capture.HEADERS, label="sign-in")}
    )

    assert extended.patterns == ("/api/**", "/api/orders/**", "POST /api/sessions")
    assert extended.match("/api/health") is None
    assert extended.match("/api/orders/7").capture is Capture.QUERY
    assert extended.match("/api/sessions", "POST").label == "sign-in"

    assert base.patterns == ("/api/**", "/api/orders/**")
    assert base.match("/api/sessions", "POST") is None


def test_a_route_added_by_extend_can_narrow_a_broad_default():
    base = RouteMap({"/api/**": False})
    extended = base.extend({"/api/orders/*": Capture.BODY})

    assert base.match("/api/orders/7") is None
    assert extended.match("/api/orders/7").capture is Capture.BODY
    assert extended.match("/api/orders/7/items") is None
