"""Stripe without a network. An instance is the `transport` of StripeApi.

It knows no endpoint. `_stripe_payments.py` and `_stripe_tax.py` add theirs:

    stripe = StandIn()
    stripe.route("POST refunds", make_refund, ("payment_intent", "amount", "metadata[*]"))
    api = StripeApi(KEY, transport=stripe)

`stripe.calls` has every request. `stripe.answers` is what Stripe keeps by
Idempotency-Key, for a day: clear it to play the next day.
"""
import json
import random
import re
import string

import requests
from objict import objict

URL = "https://api.stripe.com/v1/"
VERSION = "2026-12-16.endive"       # the answers here have the shapes of this version
KEY = "sk_test_stand_in"
PAGING = ("limit", "starting_after")
ID_LENGTHS = {"acct": 16, "cs_test": 58, "cus": 14, "tax_li": 14}
NO_ANSWER = "HTTPSConnectionPool(host='api.stripe.com', port=443): Read timed out."


class StripeError(Exception):
    """A route raises this to say no. `fields`: code, param, decline_code and
    whatever else Stripe sends with it."""

    def __init__(self, status, message, **fields):
        super().__init__(message)
        self.status = status
        self.body = {"error": {"type": "invalid_request_error", "message": message, **fields}}


def new_id(prefix):
    letters = random.choices(string.ascii_letters + string.digits, k=ID_LENGTHS.get(prefix, 24))
    return f"{prefix}_{''.join(letters)}"


def answer(status, body):
    """What requests returns. Text instead of a dict is an answer nobody can read."""
    response = requests.Response()
    response.status_code = status
    response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return response


def page(rows, params, path):
    """One page of a list, newest first. `rows` are oldest first. The route
    must allow PAGING."""
    rows = rows[::-1]
    if "starting_after" in params:
        rows = rows[[row["id"] for row in rows].index(params["starting_after"]) + 1:]
    limit = int(params.get("limit", 10))
    return {"object": "list", "data": rows[:limit], "has_more": len(rows) > limit, "url": f"/v1/{path}"}


def decode(fields):
    """Form fields as nested values again. Every value stays text, as Stripe gets it."""
    root = {}
    for name, value in fields:
        *parents, last = re.findall(r"[^\[\]]+", name)
        node = root
        for key in parents:
            node = node.setdefault(key, {})
        node[last] = value
    return _with_lists(root)


def _with_lists(node):
    if not isinstance(node, dict):
        return node
    values = {key: _with_lists(value) for key, value in node.items()}
    return list(values.values()) if values and all(key.isdigit() for key in values) else values


def _is_known(name, allowed):
    name = re.sub(r"\[\d+\]", "[]", name)
    return any(name == one or (one.endswith("[*]") and name.startswith(one[:-2]))
               for one in ("expand[]", *allowed))


class StandIn:
    def __init__(self, key=KEY):
        self.key = key
        self.calls = []
        self.answers = {}
        self._routes = []
        self._failures = []

    def route(self, name, work, allowed=()):
        """`name` is like "POST refunds/{id}/cancel". `work` gets the parameters,
        then the ids. It returns Stripe's object or raises StripeError. `allowed`
        are the parameters it knows: `amount`, `line_items[][quantity]`, `metadata[*]`."""
        pattern = re.compile(re.sub(r"\\{\w+\\}", "([^/]+)", re.escape(name)))
        self._routes.append(objict(name=name, pattern=pattern, work=work, allowed=allowed))

    def fail(self, status=None, on=None, **fields):
        """The next call does nothing. It gets no answer, or this status. `on` is
        the name of a route: the next call of that one."""
        error = StripeError(status, "Told to fail", **fields) if status else None
        self._failures.append(objict(on=on, error=error, is_lost=False))

    def lose(self, on=None):
        """The next call does its work, but its answer never arrives."""
        self._failures.append(objict(on=on, error=None, is_lost=True))

    def __call__(self, method, url, headers, timeout, params=(), data=()):
        assert url.startswith(URL), f"a call to another address: {url}"
        assert headers["Stripe-Version"] == VERSION, f"another version: {headers['Stripe-Version']}"
        assert timeout, "a call without a timeout can wait for ever"
        assert not (params if method == "POST" else data), f"{method} has its fields in the wrong place"
        fields = data if method == "POST" else params
        assert all(isinstance(value, str) for _, value in fields), f"not all text: {fields}"
        name = f"{method} {url[len(URL):]}"
        route, ids = self._find(name)
        call = objict(name=name, route=route.name, fields=fields, params=decode(fields),
                      key=headers.get("Idempotency-Key"))
        self.calls.append(call)
        failure = next((one for one in self._failures if one.on in (None, route.name)), None)
        if failure:
            self._failures.remove(failure)
        try:
            if failure and not failure.is_lost:
                raise failure.error or requests.ReadTimeout(NO_ANSWER)
            response = self._respond(call, route, ids, headers["Authorization"])
        except StripeError as error:
            response = answer(error.status, error.body)
        if failure and failure.is_lost:
            raise requests.ReadTimeout(NO_ANSWER)
        return response

    def _find(self, name):
        for route in self._routes:
            match = route.pattern.fullmatch(name)
            if match:
                return route, match.groups()
        raise AssertionError(f"the stand-in has no route for {name}")

    def _respond(self, call, route, ids, authorization):
        if authorization != f"Bearer {self.key}":
            raise StripeError(401, f"Invalid API Key provided: sk_test_****{authorization[-4:]}")
        unknown = [name for name, _ in call.fields if not _is_known(name, route.allowed)]
        if unknown:
            raise StripeError(400, f"Received unknown parameter{'s' * (len(unknown) > 1)}: {', '.join(unknown)}",
                              code="parameter_unknown", param=unknown[0])
        kept = self.answers.get(call.key)
        if kept is None:
            try:
                response = answer(200, route.work(decode(call.fields), *ids))
            except StripeError as error:
                response = answer(error.status, error.body)
            if call.key:        # Stripe keeps a refusal too
                self.answers[call.key] = objict(name=call.name, params=call.params, response=response)
            return response
        if (kept.name, kept.params) != (call.name, call.params):
            raise StripeError(400, "Keys for idempotent requests can only be used with the same parameters "
                                   f"they were first used with. Try using a key other than '{call.key}' if you "
                                   "meant to execute a different request.", type="idempotency_error")
        return kept.response
