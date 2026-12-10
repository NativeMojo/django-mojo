from testit import helpers as th
from testit.ws_client import WsClient

TESTIT_TIER = "bug"
TEST_PWORD = "testit##mojo"


@th.django_unit_test("ws_manager_disconnect_user")
def test_ws_manager_disconnect_user(opts):
    import time

    from mojo.apps import realtime
    from mojo.apps.account.models import User

    usernames = ("ws_disconnect_4519_target", "ws_disconnect_4519_other")
    User.objects.filter(username__in=usernames).delete()
    ws_url = WsClient.build_url_from_host(opts.host, path="ws/realtime/")
    targets = [WsClient(ws_url, logger=opts.logger) for _ in range(2)]
    other = WsClient(ws_url, logger=opts.logger)
    sockets = targets + [other]
    try:
        users = []
        for username in usernames:
            user = User(username=username, display_name=username,
                        email=f"{username}@example.com", is_email_verified=True)
            user.save_password(TEST_PWORD)
            users.append(user)
        target_user, other_user = users
        target_topic = f"user:{target_user.id}"
        other_topic = f"user:{other_user.id}"

        assert opts.client.login(target_user.username, TEST_PWORD), "target login failed"
        for ws in targets:
            ws.connect(timeout=10.0)
            auth = ws.authenticate(opts.client.access_token, timeout=10.0)
            assert auth.get("user_id") == target_user.id, "wrong target socket identity"
            ws.send_json({"type": "subscribe", "topic": target_topic})
            subscribed = ws.wait_for_type("subscribed", timeout=5.0)
            assert subscribed.data.get("topic") == target_topic, "target subscription failed"

        assert opts.client.login(other_user.username, TEST_PWORD), "unrelated login failed"
        other.connect(timeout=10.0)
        auth = other.authenticate(opts.client.access_token, timeout=10.0)
        assert auth.get("user_id") == other_user.id, "wrong unrelated socket identity"
        other.send_json({"type": "subscribe", "topic": other_topic})
        subscribed = other.wait_for_type("subscribed", timeout=5.0)
        assert subscribed.data.get("topic") == other_topic, "unrelated subscription failed"

        connection_ids = set(realtime.get_user_connections("user", target_user.id))
        other_ids = set(realtime.get_user_connections("user", other_user.id))
        assert len(connection_ids) == 2, f"expected two target connections: {connection_ids}"
        assert len(other_ids) == 1, f"expected one unrelated connection: {other_ids}"
        assert connection_ids <= set(realtime.get_topic_subscribers(target_topic)), \
            "both target connections must be registered on their topic"
        for connection_id in connection_ids | other_ids:
            assert realtime.get_redis_info(connection_id) is not None, \
                f"missing live connection record: {connection_id}"

        # Application data resembling a control command must remain ordinary data.
        payload = {"type": "disconnect", "reason": "forced_disconnect"}
        for connection_id in connection_ids:
            realtime.send_to_connection(connection_id, payload)
        for ws in targets:
            message = ws.wait_for_type("message", timeout=5.0)
            assert message.data.get("data") == payload, "disconnect payload must stay wrapped"
            ws.send_json({"type": "ping"})
            pong = ws.wait_for_type("pong", timeout=5.0)
            assert pong.data.get("user_type") == "user", "ordinary payload broke socket ping"
            assert not ws._closed_event.is_set(), "ordinary data must not close the socket"

        realtime.disconnect_user("user", target_user.id)
        for ws in targets:
            message = ws.wait_for_type("disconnect", timeout=5.0)
            assert message.data.get("reason") == "forced_disconnect", \
                f"expected top-level forced disconnect reason: {message.data}"
            # This must precede finally/close(): the server must close each socket.
            assert ws._closed_event.wait(timeout=5.0), "server did not close target socket"

        deadline = time.monotonic() + 5.0
        while True:
            remaining_ids = realtime.get_user_connections("user", target_user.id)
            online = realtime.is_online("user", target_user.id)
            topic_ids = set(realtime.get_topic_subscribers(target_topic))
            records = [connection_id for connection_id in connection_ids
                       if realtime.get_redis_info(connection_id) is not None]
            if not remaining_ids and not online and not (connection_ids & topic_ids) and not records:
                break
            assert time.monotonic() < deadline, (
                f"forced disconnect cleanup incomplete: connections={remaining_ids}, "
                f"online={online}, topic_members={topic_ids}, records={records}")
            time.sleep(0.05)

        # Repeating the command for an offline identity is harmless.
        assert realtime.disconnect_user("user", target_user.id) is None, \
            "offline disconnect should be a no-op"
        assert not realtime.is_online("user", target_user.id), "offline disconnect restored presence"
        assert realtime.get_user_connections("user", target_user.id) == [], \
            "offline disconnect created a connection"

        assert not other._closed_event.is_set(), "disconnect closed an unrelated user"
        other.send_json({"type": "ping"})
        pong = other.wait_for_type("pong", timeout=5.0)
        assert pong.data.get("user_type") == "user", "unrelated socket must still answer ping"
        delivered = {"message": "unrelated user remains connected"}
        realtime.send_to_user("user", other_user.id, delivered)
        message = other.wait_for_type("message", timeout=5.0)
        assert message.data.get("data") == delivered, "unrelated direct delivery failed"
        assert realtime.is_online("user", other_user.id), "unrelated user lost online presence"
        assert set(realtime.get_user_connections("user", other_user.id)) == other_ids, \
            "unrelated online membership changed"
        assert other_ids <= set(realtime.get_topic_subscribers(other_topic)), \
            "unrelated topic membership was removed"
        for connection_id in other_ids:
            assert realtime.get_redis_info(connection_id) is not None, \
                "unrelated connection record was removed"
    finally:
        for ws in sockets:
            ws.close()
        opts.client.logout()
        User.objects.filter(username__in=usernames).delete()


def _revoke_one_session(opts, username, prefixes):
    """Sign in twice, open one socket per session with the given bearer
    prefixes, revoke the first session and check only its socket closes."""
    import uuid

    from testit.client import RestClient
    from mojo.apps import realtime
    from mojo.apps.account.models import User

    User.objects.filter(username=username).delete()
    ws_url = WsClient.build_url_from_host(opts.host, path="ws/realtime/")
    ws_a = WsClient(ws_url, logger=opts.logger)
    ws_b = WsClient(ws_url, logger=opts.logger)
    ws_again = WsClient(ws_url, logger=opts.logger)
    sockets = [ws_a, ws_b, ws_again]

    def client():
        rest = RestClient(opts.client.host)
        octets = uuid.uuid4().int
        rest.headers["X-Real-IP"] = "10.%d.%d.%d" % (
            (octets >> 16) & 0xFF, (octets >> 8) & 0xFF, octets & 0xFF)
        return rest

    def sign_in():
        resp = client().post("/api/login", {"username": username, "password": TEST_PWORD})
        assert resp.status_code == 200, f"sign-in failed: {resp.status_code} {resp.response}"
        return resp.response.data

    try:
        user = User(username=username, display_name=username,
                    email=f"{username}@example.com", is_email_verified=True)
        user.save_password(TEST_PWORD)
        topic = f"user:{user.id}"
        a, b = sign_in(), sign_in()
        for ws, pair, prefix in ((ws_a, a, prefixes[0]), (ws_b, b, prefixes[1])):
            ws.connect(timeout=10.0)
            auth = ws.authenticate(pair.access_token, prefix=prefix, timeout=10.0)
            assert auth.get("user_id") == user.id, "wrong socket identity"
            ws.send_json({"type": "subscribe", "topic": topic})
            subscribed = ws.wait_for_type("subscribed", timeout=5.0)
            assert subscribed.data.get("topic") == topic, "subscription failed"

        revoker = client()
        revoker.access_token = a.access_token
        revoker.is_authenticated = True
        resp = revoker.post("/api/auth/session/revoke", {})
        assert resp.status_code == 200, f"revoke failed: {resp.status_code} {resp.json}"
        assert resp.json["data"]["revoked"] is True, f"session not revoked: {resp.json}"

        message = ws_a.wait_for_type("disconnect", timeout=5.0)
        assert message.data.get("reason") == "session_revoked", \
            f"the revoked session's socket must hear why: {message.data}"
        assert ws_a._closed_event.wait(timeout=5.0), "the server must close the revoked session's socket"

        assert not ws_b._closed_event.is_set(), "the other session's socket must stay open"
        ws_b.send_json({"type": "ping"})
        pong = ws_b.wait_for_type("pong", timeout=5.0)
        assert pong.data.get("user_type") == "user", "the other session's socket must still answer"
        delivered = {"message": "other session still subscribed"}
        realtime.publish_topic(topic, delivered)
        received = ws_b.wait_for_type("message", timeout=5.0)
        assert received.data.get("data") == delivered, "the other session must stay subscribed"

        ws_again.connect(timeout=10.0)
        try:
            ws_again.authenticate(a.access_token, timeout=10.0)
        except RuntimeError:
            pass
        else:
            raise AssertionError("a new socket must not authenticate with the revoked session's token")
    finally:
        for ws in sockets:
            ws.close()
        User.objects.filter(username=username).delete()


@th.django_unit_test("ws session revoke closes that session's socket only (#13119)")
def test_ws_session_revoke_closes_one_session(opts):
    _revoke_one_session(opts, "ws_session_revoke_13119", ("bearer", "bearer"))


@th.django_unit_test("ws session revoke honours any accepted bearer prefix case (#13119)")
def test_ws_session_revoke_prefix_case(opts):
    # Authentication accepts the prefix in any case, so the socket must record
    # its session id the same way, or a revoked session's socket stays open.
    _revoke_one_session(opts, "ws_session_revoke_case_13119", ("Bearer", "BEARER"))
