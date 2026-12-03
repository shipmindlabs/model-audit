"""Actor resolution and the ambient binding: what is accepted, and what is refused.

The resolver takes whatever a call site already holds -- an ``Actor``, a service
name, a Django user, a request -- and records a missing actor instead of
raising; anything it cannot read is a ``TypeError`` at the call site rather than
an unattributed record. The ambient half is opt-in on both ends: it is bound
explicitly and read only when asked for, and it does not escape the block or
the thread that bound it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory

from model_audit import (
    ANONYMOUS,
    SYSTEM,
    UNKNOWN,
    Actor,
    ActorKind,
    actor_context,
    current_actor,
    reset_current_actor,
    resolve_actor,
    set_current_actor,
)


def test_a_user_actor_defaults_its_label_to_the_identifier():
    assert Actor.user(42).as_dict() == {"kind": "user", "id": "42", "label": "42"}
    assert Actor.user(42, "ada").as_dict() == {"kind": "user", "id": "42", "label": "ada"}
    assert Actor.user(None).as_dict() == {"kind": "user", "id": None, "label": ""}


def test_the_markers_name_the_party_they_stand_for():
    assert ANONYMOUS.kind is ActorKind.ANONYMOUS
    assert UNKNOWN.kind is ActorKind.UNKNOWN
    assert SYSTEM == Actor.service("system")
    assert ActorKind.USER == "user"
    assert UNKNOWN.as_dict() == {"kind": "unknown", "id": None, "label": "unknown"}


def test_only_a_user_or_a_service_counts_as_known():
    assert Actor.user(42).is_known
    assert Actor.service("billing-worker").is_known
    assert not ANONYMOUS.is_known
    assert not UNKNOWN.is_known


def test_the_string_form_falls_back_from_label_to_kind_and_id():
    assert str(Actor.user(42, "ada")) == "ada"
    assert str(Actor(ActorKind.USER, "42")) == "user:42"
    assert str(Actor(ActorKind.UNKNOWN)) == "unknown"
    assert str(SYSTEM) == "system"


def test_an_actor_is_frozen_and_usable_as_a_key():
    actor = Actor.user(42, "ada")

    with pytest.raises(dataclasses.FrozenInstanceError):
        actor.label = "grace"

    assert {actor, Actor.user(42, "ada")} == {actor}


def test_an_actor_passed_in_is_returned_as_it_is():
    actor = Actor.user(7, "ada")

    assert resolve_actor(actor) is actor
    assert resolve_actor(actor, ambient=True) is actor
    assert resolve_actor(SYSTEM, fallback=ANONYMOUS) is SYSTEM


def test_a_string_names_a_service():
    assert resolve_actor("billing-worker") == Actor.service("billing-worker")


def test_nothing_to_resolve_reads_as_the_fallback():
    assert resolve_actor() is UNKNOWN
    assert resolve_actor(None) is UNKNOWN
    assert resolve_actor(None, fallback=SYSTEM) is SYSTEM


def test_an_authenticated_user_is_read_from_its_pk_and_username():
    assert resolve_actor(User(pk=42, username="ada")) == Actor.user(42, "ada")


def test_an_unauthenticated_user_is_anonymous_rather_than_an_error():
    assert resolve_actor(AnonymousUser()) is ANONYMOUS


def test_a_request_is_resolved_through_its_user():
    request = RequestFactory().get("/api/orders")
    request.user = User(pk=42, username="ada")

    assert resolve_actor(request) == Actor.user(42, "ada")

    request.user = AnonymousUser()
    assert resolve_actor(request) is ANONYMOUS


def test_a_request_without_an_authenticated_user_attribute_is_refused():
    bare = RequestFactory().get("/api/orders")
    with pytest.raises(TypeError):
        resolve_actor(bare)

    emptied = RequestFactory().get("/api/orders")
    emptied.user = None
    with pytest.raises(TypeError):
        resolve_actor(emptied)


def test_a_value_that_is_not_an_actor_source_is_refused():
    with pytest.raises(TypeError, match="int"):
        resolve_actor(7)

    for value in (1.5, b"ada", ["ada"], {"id": 7}, object()):
        with pytest.raises(TypeError):
            resolve_actor(value)


def test_a_user_like_object_without_a_pk_is_known_by_its_label():
    class Principal:
        is_authenticated = True

        def __str__(self) -> str:
            return "billing-worker"

    actor = resolve_actor(Principal())

    assert actor.kind is ActorKind.USER
    assert actor.id is None
    assert actor.label == "billing-worker"
    assert actor.is_known


def test_authentication_is_read_as_a_truth_value():
    class Falsy:
        is_authenticated = ""

    class Truthy:
        is_authenticated = 1
        pk = 7

        def get_username(self) -> str:
            return "ada"

    assert resolve_actor(Falsy()) is ANONYMOUS
    assert resolve_actor(Truthy()) == Actor.user(7, "ada")


def test_a_username_that_is_not_callable_leaves_the_label_to_the_string_form():
    class Odd:
        is_authenticated = True
        get_username = "ada"
        pk = 7

        def __str__(self) -> str:
            return "principal-7"

    assert resolve_actor(Odd()) == Actor.user(7, "principal-7")


def test_no_binding_reads_as_unknown():
    assert current_actor() is UNKNOWN


def test_the_ambient_actor_is_read_only_when_it_is_asked_for():
    with actor_context("billing-worker") as actor:
        assert actor == Actor.service("billing-worker")
        assert current_actor() == actor
        assert resolve_actor(None) is UNKNOWN
        assert resolve_actor(None, ambient=True) == actor

    assert current_actor() is UNKNOWN


def test_the_fallback_is_not_consulted_once_the_ambient_actor_is_asked_for():
    assert resolve_actor(None, ambient=True, fallback=SYSTEM) is UNKNOWN

    with actor_context(SYSTEM):
        assert resolve_actor(None, ambient=True, fallback=ANONYMOUS) is SYSTEM


def test_nested_bindings_restore_the_outer_one():
    with actor_context(SYSTEM):
        with actor_context("billing-worker"):
            assert current_actor() == Actor.service("billing-worker")
        assert current_actor() is SYSTEM

    assert current_actor() is UNKNOWN


def test_a_binding_is_released_when_the_block_raises():
    with pytest.raises(RuntimeError):
        with actor_context(SYSTEM):
            raise RuntimeError("boom")

    assert current_actor() is UNKNOWN


def test_a_token_restores_the_actor_bound_before_it_was_issued():
    token = set_current_actor("billing-worker")
    try:
        assert current_actor() == Actor.service("billing-worker")
    finally:
        reset_current_actor(token)

    assert current_actor() is UNKNOWN


def test_binding_nothing_clears_attribution_instead_of_keeping_the_outer_actor():
    with actor_context(SYSTEM):
        token = set_current_actor(None)
        try:
            assert current_actor() is UNKNOWN
        finally:
            reset_current_actor(token)
        assert current_actor() is SYSTEM


def test_a_source_that_cannot_be_resolved_binds_nothing():
    with pytest.raises(TypeError):
        set_current_actor(7)
    assert current_actor() is UNKNOWN

    with pytest.raises(TypeError):
        with actor_context(7):
            pass
    assert current_actor() is UNKNOWN


def test_a_thread_started_inside_the_block_does_not_inherit_the_actor():
    seen: list[Actor] = []

    with actor_context(SYSTEM):
        thread = threading.Thread(target=lambda: seen.append(current_actor()))
        thread.start()
        thread.join()

    assert seen == [UNKNOWN]


def test_the_binding_follows_an_await_inside_a_task():
    async def read() -> Actor:
        await asyncio.sleep(0)
        return current_actor()

    with actor_context(SYSTEM):
        assert asyncio.run(read()) is SYSTEM

    assert asyncio.run(read()) is UNKNOWN
