"""
WebSocket handler for individual realtime connections.

Handles the lifecycle of a single WebSocket connection including:
- Connection registration and cleanup
- Authentication flow
- Message routing between client and Redis
- Topic subscription management
- Heartbeat/ping handling

All connection state is stored in Redis for scalability.
"""

import asyncio
import json
import threading
import time
import uuid
from mojo.helpers import logit
from mojo.helpers.async_db import database_thread_target
from mojo.helpers.redis.client import get_async_connection, get_connection
from mojo.helpers.request import normalize_ip
from mojo.helpers.settings import settings
from .access import TopicAccess, changes_access, is_chat_topic
from .auth import async_validate_bearer_token
from .channels import broadcast_channel, topic_channel, messages_channel
from .permissions import can_access_group_topic, get_group_topic_permissions
from .signals import realtime_connection_changed
from . import presence

logger = logit.get_logger("realtime", "realtime.log")

# Presence/connection/topic TTLs (seconds)
CONNECTION_TTL_SECONDS = 300         # connection record TTL
ONLINE_TTL_SECONDS = 300             # user online presence TTL
TOPIC_TTL_SECONDS = 300              # topic membership TTL
PRESENCE_REFRESH_MIN_INTERVAL = 30   # throttle presence refreshes

# Returned by a guarded write that wrote nothing because the handler is closing.
_WRITE_SKIPPED = object()
# Close codes that mean no close frame was received (RFC 6455 7.4.1):
# abnormal closure, TLS failure. Logged as connection_lost (#10231).
NO_CLOSE_FRAME_CODES = (1006, 1015)
# 1005 is "no status": a close frame without a code (a browser's plain
# close()), but uvicorn's wsproto backend also reports a dropped transport
# as 1005. Logged as no_status with no initiator (#10231).
NO_STATUS_CODE = 1005
ACTIVITY_CHECK_SECONDS = 5           # longest gap between idle checks
WS_CONNECT_WINDOW_SECONDS = 60       # fixed window for the pre-accept rate check

# Deployment knobs, read ONCE when the handler is first imported (on the first
# socket, after Django is set up) — never per connection (#6562). They come from
# Django settings only; a DB-backed Setting row is not consulted, so change one
# in the settings file and restart the ASGI process.
WS_IDLE_TIMEOUT = settings.get_static("WS_IDLE_TIMEOUT", 90, kind="int")
WS_SERVER_PING_SECONDS = settings.get_static("WS_SERVER_PING_SECONDS", 20, kind="int")
WS_UNAUTH_TIMEOUT = settings.get_static("WS_UNAUTH_TIMEOUT", 10, kind="int")
WS_CONNECT_RATE_LIMIT = settings.get_static("WS_CONNECT_RATE_LIMIT", 30, kind="int")
WS_MAX_CONNECTIONS = settings.get_static("WS_MAX_CONNECTIONS", 10, kind="int")


def resolve_scope_ip(scope):
    """Resolve the client IP from an ASGI scope. Prefer the proxy-authoritative
    X-Real-IP; never trust the client-controllable X-Forwarded-For / Forwarded.
    Falls back to the ASGI transport peer (empty over a unix socket)."""
    headers = {}
    for k, v in scope.get("headers", []):
        try:
            headers[k.decode().lower()] = v.decode()
        except Exception:
            pass

    ip = normalize_ip(headers.get("x-real-ip"))
    if ip:
        return ip

    client = scope.get("client")
    if client and client[0]:
        return normalize_ip(client[0])

    return None


def _connect_rate_check_sync(ip, limit=None):
    """Fixed-window per-IP connection-rate check (DM-042). Returns True when
    the connection may proceed. Disabled with WS_CONNECT_RATE_LIMIT <= 0.
    Fail-open on Redis errors — an outage must never refuse all sockets.
    `limit` overrides WS_CONNECT_RATE_LIMIT (tests)."""
    if limit is None:
        limit = WS_CONNECT_RATE_LIMIT
    try:
        if limit <= 0 or not ip:
            return True
        r = get_connection()
        now = int(time.time())
        window_start = now // WS_CONNECT_WINDOW_SECONDS * WS_CONNECT_WINDOW_SECONDS
        key = f"rl:ws_connect:{ip}:{window_start}"
        count = r.incr(key)
        if count == 1:
            r.expire(key, WS_CONNECT_WINDOW_SECONDS * 2)
        if count <= limit:
            return True
        # First engagement per IP per window reports one incident event —
        # never one per refused handshake (no self-amplification).
        if r.set(f"rl:ws_connect:blocked:{ip}:{window_start}", 1, nx=True,
                 ex=WS_CONNECT_WINDOW_SECONDS * 2):
            from mojo.apps import incident
            incident.report_event(
                f"WebSocket connect storm: {ip} exceeded {limit} connects/{WS_CONNECT_WINDOW_SECONDS}s",
                category="traffic:ws_connect",
                scope="realtime",
                level=6,
                source_ip=ip,
            )
        return False
    except Exception:
        logger.exception("ws connect rate check failed — failing open")
        return True


async def check_connect_rate(scope):
    """Async pre-accept gate: one Redis INCR per connection attempt, run off
    the event loop. A refused storm costs a rejected handshake, not pub/sub +
    tasks + 30s of connection state."""
    ip = resolve_scope_ip(scope)
    return await asyncio.get_event_loop().run_in_executor(
        None, database_thread_target(_connect_rate_check_sync), ip
    )


class WebSocketHandler:
    def __init__(self, websocket, path, *, idle_timeout=None, ping_seconds=None,
                 max_connections=None, redis_client=None):
        self.websocket = websocket
        self.path = path
        self.connection_id = str(uuid.uuid4())
        self.authenticated = False
        self.user = None
        self.user_type = None
        # The session id (`sid` claim) of the token this socket authenticated
        # with, so one session's sockets can be closed alone (#13119).
        self.session_id = None
        # The credential prefix this socket actually authenticated with, stamped
        # onto every message the user hook receives. See handle_custom_message.
        self.bearer_prefix = None
        self.subscribed_topics = set()
        # Remembered chat access decisions, so delivery needs no SQL per frame.
        self.topic_access = TopicAccess()

        # Capture remote IP and User-Agent from helpers (KISS)
        self.remote_ip = self.resolve_remote_ip()
        self.user_agent = self.resolve_user_agent()

        # Redis clients - separate for pub/sub. Keyed commands use the sync
        # client in the executor; pub/sub is async on the event loop (#5750),
        # so a socket waiting for messages holds no executor thread.
        # pubsub stays None until authentication succeeds (DM-042): an
        # unauthenticated socket must not hold a dedicated Redis pub/sub
        # connection — that's exactly the cost a reconnect storm multiplies.
        self.redis_client = get_connection() if redis_client is None else redis_client
        self.pubsub = None
        self._redis_task = None
        self._ping_task = None
        # handle_connection's two child tasks, kept so its finally can cancel
        # them when the handler itself is cancelled (#4567).
        self._child_tasks = ()

        # Unauthenticated sockets get a short window to send their token;
        # authenticated ones the idle timeout, kept alive by server pings.
        # The keyword arguments override the settings (tests).
        self.unauth_timeout = WS_UNAUTH_TIMEOUT
        self.idle_timeout = WS_IDLE_TIMEOUT if idle_timeout is None else idle_timeout
        self.ping_seconds = WS_SERVER_PING_SECONDS if ping_seconds is None else ping_seconds
        self.max_connections = WS_MAX_CONNECTIONS if max_connections is None else max_connections

        # Presence (#4567). The online key is saved once this socket is a
        # member of it. `_closing` is set first thing in cleanup; a presence
        # refresh still running in the executor checks it under the lock, so
        # it cannot write a closed connection back.
        self._online_key = None
        self._closing = False
        self._presence_lock = threading.Lock()
        # Topics whose Redis membership is being written but that are not in
        # `subscribed_topics` yet; cleanup removes these too (#4567).
        self._pending_topics = set()

        # Control flags
        self.running = True
        self.connected_at = time.time()
        self.last_activity = time.time()
        self.last_presence_refresh = 0
        # Why the socket closed (#10231). The first cause recorded wins and
        # cleanup_connection logs it once. last_inbound counts every frame
        # received, valid JSON or not; last_activity counts handled ones.
        self.last_inbound = self.connected_at
        self.close_reason = None
        self.close_initiator = None

    def _log(self, message):
        try:
            rip = self.remote_ip
            if self.user and self.user_type:
                rip = f"{self.user_type}:{self.user.id} -> {rip}"
        except Exception:
            rip = None
        logger.info(f"[{self.connection_id} -> {rip}]: {message}")

    def _note_close(self, reason, initiator=None):
        """Record why this socket is closing, unless a cause is already
        recorded. `reason` is always one of this module's own fixed words,
        never client input, so the close line stays bounded (#10231).
        The socket may have ended first, by a disconnect event or a failed
        send, while receive was still pending: that earlier cause wins."""
        if getattr(self, "close_reason", None) is not None:
            return
        ended_by = getattr(getattr(self, "websocket", None), "ended_by", None)
        if ended_by in ("event", "send_error"):
            reason, initiator = self._stream_end_cause()
        self.close_reason = reason
        self.close_initiator = initiator

    def _stream_end_cause(self):
        """(reason, initiator) for a receive stream that ended, from what the
        socket recorded (#10231). ASGI sends websocket.disconnect for a client
        close, a lost transport and a server shutdown alike, so only an
        ordinary close-frame code is called the client's."""
        ended_by = getattr(self.websocket, "ended_by", None)
        code = getattr(self.websocket, "close_code", None)
        if ended_by == "send_error":
            return "send_failed", None
        if ended_by == "server":
            return "server_close", "server"
        if ended_by != "event":
            return "stream_ended", None
        if code == 1012:
            # Uvicorn sends it when the worker shuts down; a peer may too.
            return "service_restart", None
        if code == NO_STATUS_CODE:
            return "no_status", None
        if not isinstance(code, int) or code in NO_CLOSE_FRAME_CODES:
            return "connection_lost", None
        return "client_closed", "client"

    def _close_line(self):
        """The one line cleanup writes per socket. It carries no frame
        content, token or client-supplied close text."""
        now = time.time()
        connected_at = getattr(self, "connected_at", now)
        code = getattr(getattr(self, "websocket", None), "close_code", None)
        if not isinstance(code, int) or isinstance(code, bool):
            code = None
        return (
            f"disconnected reason={getattr(self, 'close_reason', None) or 'unknown'} "
            f"code={'none' if code is None else code} "
            f"initiator={getattr(self, 'close_initiator', None) or 'unknown'} "
            f"connected={now - connected_at:.1f}s "
            f"idle={now - getattr(self, 'last_inbound', connected_at):.1f}s "
            f"auth={'yes' if getattr(self, 'authenticated', False) else 'no'}")

    def user_online_key(self):
        return f"realtime:online:{self.user_type}:{self.user.id}"

    def resolve_remote_ip(self):
        """
        Resolve the remote IP. Prefer the proxy-authoritative X-Real-IP; never trust the
        client-controllable X-Forwarded-For / Forwarded. Fall back to the transport peer
        only when X-Real-IP is absent.
        """
        try:
            scope = getattr(self.websocket, "scope", None)
            if scope:
                ip = self.get_remote_ip(scope)
                if ip:
                    return ip
            # Fallback to wrapper-provided request headers: X-Real-IP only.
            headers = getattr(self.websocket, "request_headers", None)
            if headers:
                ip = normalize_ip(headers.get("x-real-ip") or headers.get("X-Real-IP"))
                if ip:
                    return ip
            # Final fallback to transport peername (empty over a unix socket).
            transport = getattr(self.websocket, "transport", None)
            if transport and hasattr(transport, "get_extra_info"):
                peer = transport.get_extra_info("peername")
                if peer:
                    raw = peer[0] if isinstance(peer, (tuple, list)) else str(peer)
                    return normalize_ip(raw)
        except Exception:
            self._log_exception("resolve_remote_ip")
        return None

    def get_remote_ip(self, scope):
        # Prefer the proxy-authoritative X-Real-IP (set by asgi.inc, overwriting any
        # client value). Never trust X-Forwarded-For / RFC 7239 Forwarded — both are
        # client-controllable and spoofable.
        return resolve_scope_ip(scope)

    def resolve_user_agent(self):
        """
        Resolve the User-Agent from ASGI scope headers or request_headers.
        """
        try:
            scope = getattr(self.websocket, "scope", None)
            if scope:
                for k, v in scope.get("headers", []):
                    try:
                        if k.decode().lower() == "user-agent":
                            return v.decode()
                    except Exception:
                        pass
            headers = getattr(self.websocket, "request_headers", None)
            if headers:
                return headers.get("user-agent") or headers.get("User-Agent")
        except Exception:
            pass
        return None

    def _log_exception(self, message):
        try:
            rip = self.remote_ip
        except Exception:
            rip = None
        logger.exception(f"[{self.connection_id} -> {rip}]: {message}")

    async def handle_connection(self):
        """Main connection handler - manages entire connection lifecycle"""
        self._log("connected")

        try:
            # Register connection in Redis
            await self.register_connection()

            # Send auth required message
            await self.send_message({
                "type": "auth_required",
                "timeout": self.unauth_timeout
            })

            # Start background tasks. handle_redis_messages (the dedicated
            # pub/sub connection) starts only after successful auth — see
            # start_redis_messages() called from handle_authenticate.
            self._child_tasks = (
                asyncio.create_task(self.activity_timeout()),
                asyncio.create_task(self.handle_client_messages())
            )

            # Wait for any task to complete (usually means connection ended)
            await asyncio.wait(
                self._child_tasks,
                return_when=asyncio.FIRST_COMPLETED
            )

        except Exception as e:
            self._note_close("error")
            self._log_exception("connection error")
        finally:
            # No cause yet: the handler itself was cancelled (a worker
            # shutting down, for one).
            self._note_close("handler_stopped", "server")
            # Cancel the remaining child tasks here, not after the wait: a
            # cancelled handler never reaches the line after it (#4567).
            pending = [task for task in getattr(self, "_child_tasks", ()) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await self.cleanup_connection()

    def _write_unless_closing(self, write):
        """Run a Redis write that adds this connection. Called in the
        executor thread, by every such write.

        Cancelling a task does not stop a call already running in the
        executor, so without this such a write could land after cleanup's
        removals (#4567). Under the presence lock, like the refresh: the
        write either finishes before cleanup removes anything, or runs after
        it and writes nothing. Returns _WRITE_SKIPPED in that case; the
        caller then does nothing more, with no error and no incident."""
        with getattr(self, "_presence_lock", None) or threading.Lock():
            if getattr(self, "_closing", False):
                return _WRITE_SKIPPED
            return write()

    async def register_connection(self):
        """Register connection in Redis with TTL"""
        connection_data = {
            "connection_id": self.connection_id,
            "authenticated": False,
            "connected_at": time.time(),
            "last_ping": time.time(),
            "topics": [],
            "remote_ip": self.remote_ip
        }

        key = f"realtime:connections:{self.connection_id}"
        try:
            await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: self._write_unless_closing(
                    lambda: self.redis_client.setex(key, CONNECTION_TTL_SECONDS, json.dumps(connection_data)))
            )
        except Exception as e:
            self._log_exception("registration failed")

    async def update_connection_auth(self):
        """Update connection with authentication info"""
        self._log("authenticated")
        connection_data = {
            "connection_id": self.connection_id,
            "user_id": self.user.id if self.user else None,
            "user_type": self.user_type,
            "sid": self.session_id,
            "authenticated": True,
            "connected_at": time.time(),
            "last_ping": time.time(),
            "topics": list(self.subscribed_topics),
            "remote_ip": self.remote_ip,
            "user_agent": self.user_agent
        }

        key = f"realtime:connections:{self.connection_id}"
        try:
            await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: self._write_unless_closing(
                    lambda: self.redis_client.setex(key, CONNECTION_TTL_SECONDS, json.dumps(connection_data)))
            )
        except Exception as e:
            self._log_exception("update failed")

    async def register_user_online(self):
        """Register user as online in Redis.

        The connection was admitted a moment ago, so normally it is already a
        member and this only renews the set's expiry. It still goes through
        the admission script: a prune can have removed this connection since
        its admission, and another may hold its place by now (#4567). Returns
        False when the set is full without it; the caller refuses the socket.
        Returns _WRITE_SKIPPED when the handler is closing: nothing is written
        and nobody is refused.
        A Redis error stays fail-open: when the script itself fails, the
        plain add, so the socket is still registered.
        """
        if not self.user or not self.user_type:
            return True

        key = self.user_online_key()
        max_connections = getattr(self, "max_connections", WS_MAX_CONNECTIONS)

        def register():
            try:
                return presence.admit(
                    self.redis_client, key, self.connection_id,
                    max_connections, ONLINE_TTL_SECONDS)
            except Exception:
                self._log_exception("ws connection admission failed at registration — failing open")
            try:
                # Add this connection to the user's online set and refresh TTL
                self.redis_client.sadd(key, self.connection_id)
                self.redis_client.expire(key, ONLINE_TTL_SECONDS)
            except Exception:
                self._log_exception("Failed to register user online")
            return True

        def get_and_update():
            return self._write_unless_closing(register)

        return await asyncio.get_event_loop().run_in_executor(None, get_and_update)

    def _activity_threshold(self):
        return self.idle_timeout if self.authenticated else self.unauth_timeout

    async def activity_timeout(self):
        """Handle both auth and activity timeouts. Unauthenticated sockets get
        the short WS_UNAUTH_TIMEOUT window; authenticated ones WS_IDLE_TIMEOUT.
        Only an inbound frame counts as activity — a server ping the client
        never answers does not keep its socket open."""
        while self.running:
            # Every ACTIVITY_CHECK_SECONDS, or twice per window when either
            # window is shorter than that (a socket can authenticate mid-sleep).
            shortest = min(self.idle_timeout, self.unauth_timeout)
            await asyncio.sleep(max(0.05, min(ACTIVITY_CHECK_SECONDS, shortest / 2)))

            time_since_activity = time.time() - self.last_activity
            connected_duration = time.time() - self.connected_at
            threshold = self._activity_threshold()

            if time_since_activity >= threshold:
                if not self.authenticated:
                    await self.report_incident("auth timeout", "auth", 6)
                    await self.send_error("Authentication timeout")
                    reason = "auth_timeout"
                else:
                    self._log(f"timeout due to no activity for {time_since_activity:.2f} seconds, connected for {connected_duration:.2f} seconds")
                    reason = "idle_timeout"
                await self.close_connection(reason)
                break

    async def handle_client_messages(self):
        """Handle messages from WebSocket client"""
        try:
            async for message in self.websocket:
                self.last_inbound = time.time()
                if not self.running:
                    break

                try:
                    data = json.loads(message)
                    await self.process_client_message(data)
                except json.JSONDecodeError:
                    await self.send_error("Invalid JSON")
                except Exception as e:
                    self._log_exception("message processing error")
                    await self.send_error("Message processing error")
            # The stream ended. If the server closed first, its cause is
            # already recorded and wins.
            self._note_close(*self._stream_end_cause())

        except Exception as e:
            if "closed" in str(e).lower():
                # Logged once, by cleanup_connection (#10231).
                self._note_close("connection_lost")
            else:
                self._note_close("error")
                self._log_exception("client message handler error")
        finally:
            self.running = False

    async def start_redis_messages(self):
        """Create the pub/sub connection and start the delivery task.

        Called from handle_authenticate AFTER a successful auth (and before
        any topic subscription — subscribe_to_topic needs self.pubsub). The
        pub/sub connection is subscribed before this returns so there is no
        race between auth completing and the first topic subscribe."""
        if self.pubsub is not None:
            return

        pubsub = get_async_connection().pubsub()
        try:
            # Subscribe to connection-specific channel
            await pubsub.subscribe(messages_channel(self.connection_id))
            await pubsub.subscribe(broadcast_channel())
        except BaseException:
            await pubsub.aclose()
            raise
        self.pubsub = pubsub
        self._redis_task = asyncio.create_task(self.handle_redis_messages())

    def start_server_pings(self):
        """Start the server->client keepalive after authentication (#6562).
        WS_SERVER_PING_SECONDS <= 0 disables it."""
        if self.ping_seconds and self.ping_seconds > 0 and self._ping_task is None:
            self._ping_task = asyncio.create_task(self.send_server_pings())

    async def send_server_pings(self):
        """Send `{"type": "ping", "ts": <epoch>}` every WS_SERVER_PING_SECONDS.

        This is an application frame on purpose: uvicorn answers protocol-level
        pings itself, so they never reach the app and cannot count as activity.
        A client that echoes `{"type": "pong"}` (or sends any frame) resets
        its idle clock, so a socket that only listens stays open."""
        while self.running:
            await asyncio.sleep(self.ping_seconds)
            if not self.running:
                break
            await self.send_message({"type": "ping", "ts": int(time.time())})
            # The server's own timer is the heartbeat (#4567): a live handler
            # keeps its record and prunes its identity whatever the client sends.
            await self.refresh_presence(force=True)

    async def handle_redis_messages(self):
        """Handle messages from Redis pub/sub (started post-auth)"""
        try:
            # Listen for messages
            while self.running:
                message = await self.pubsub.get_message(timeout=1.0)

                if message and message['type'] == 'message':
                    try:
                        data = json.loads(message['data'])
                        await self.process_redis_message(data)
                    except Exception as e:
                        self._log(f"Error processing Redis message: {e}")

        except Exception as e:
            self._log_exception(f"Error in Redis message handler: {e}")
        finally:
            if self.pubsub:
                try:
                    await self.pubsub.aclose()
                except Exception as e:
                    self._log(f"Failed to close pubsub: {e}")



    async def process_client_message(self, data):
        """Process message from client"""
        # Reset activity timeout on any incoming message
        self.last_activity = time.time()

        # Support both "type" and "action" fields for backward compatibility
        message_type = data.get("type") or data.get("action")

        if message_type == "authenticate":
            await self.handle_authenticate(data)
        elif message_type == "subscribe":
            await self.handle_subscribe(data)
        elif message_type == "unsubscribe":
            await self.handle_unsubscribe(data)
        elif message_type == "response":
            await self.handle_response(data)
        elif message_type == "ping":
            await self.handle_ping(data)
        elif message_type == "pong":
            await self.handle_pong(data)
        else:
            # Handle custom messages if authenticated
            if self.authenticated:
                await self.handle_custom_message(data)
            else:
                await self.send_error("Authentication required")

    @staticmethod
    def _session_id(prefix, token):
        """The `sid` claim of an already validated session token, or None.

        The prefix is matched the way `resolve_bearer_handler` matches it, so
        every form authentication accepts records its session id."""
        if (prefix or "").lower() != "bearer":
            return None
        try:
            from mojo.apps.account.utils.jwtoken import JWToken
            return JWToken().decode(token, validate=False).get("sid") or None
        except Exception:
            return None

    async def handle_authenticate(self, data):
        """Handle authentication request"""
        if self.authenticated:
            await self.send_error("Already authenticated")
            return

        token = data.get("token")
        prefix = data.get("prefix", "bearer")

        if not token:
            await self.report_incident("auth with no token", "auth", 8)
            await self.send_error("Missing token")
            return

        # Use existing auth logic
        user, error, key_name = await async_validate_bearer_token(prefix, token)

        if error or not user:
            await self.report_incident("auth failed", "auth", 4)
            await self.send_error(f"Authentication failed: {error}")
            return

        # The identity is set before admission, so nothing between here and
        # cleanup can leave a member behind that cleanup does not know.
        self.user = user
        self.user_type = key_name
        self.session_id = self._session_id(prefix, token)
        online_key = self.user_online_key()

        # Per-identity concurrency cap (DM-042): a reconnect loop that leaks
        # sockets (or an agent opening one per scrape) is bounded here. The cap
        # counts members that still have a connection record (#4567): members
        # without one are pruned first, then one script counts and adds, so
        # simultaneous connects cannot pass the cap between them.
        max_connections = getattr(self, "max_connections", WS_MAX_CONNECTIONS)

        def admit():
            try:
                current = presence.prune(self.redis_client, online_key)
                admitted = presence.admit(
                    self.redis_client, online_key, self.connection_id,
                    max_connections, ONLINE_TTL_SECONDS)
                return admitted, current
            except Exception:
                # Fail open: a Redis error must never refuse every socket.
                self._log_exception("ws connection admission failed — failing open")
                return True, 0

        def admit_connection():
            return self._write_unless_closing(admit)
        admission = await asyncio.get_event_loop().run_in_executor(None, admit_connection)
        if admission is _WRITE_SKIPPED:
            # The handler is closing: nothing was written, nobody is refused.
            return
        admitted, current = admission
        if admitted:
            self._online_key = online_key
            # Update Redis state. Still before `authenticated`: a prune can
            # remove this connection between its admission above and its
            # registration here, and another may hold its place by then. So
            # registration is a second admission, and a connection refused
            # there was never announced as connected.
            await self.update_connection_auth()
            registered = await self.register_user_online()
            if registered is _WRITE_SKIPPED:
                return
            if not registered:
                admitted, current = False, max_connections
        if not admitted:
            self.user = None
            self.user_type = None
            self.session_id = None
            self._online_key = None
            # One incident event per identity per minute — never one per
            # rejected attempt.
            def report_once():
                try:
                    return self.redis_client.set(
                        f"rl:ws_maxconn:{key_name}:{user.id}", 1, nx=True, ex=60)
                except Exception:
                    return False
            if await asyncio.get_event_loop().run_in_executor(None, report_once):
                await self.report_incident(
                    f"too many connections for {key_name}:{user.id} "
                    f"({current} >= {max_connections})",
                    "traffic:ws_maxconn", 6)
            await self.send_error("Too many connections")
            await self.close_connection("too_many_connections")
            return

        self.bearer_prefix = str(prefix or "").strip().lower()
        self.authenticated = True

        # Start pub/sub delivery now that the socket is authenticated —
        # must happen before any topic subscription.
        await self.start_redis_messages()

        # Auto-subscribe to user's own topic
        user_topic = f"{self.user_type}:{self.user.id}"
        await self.subscribe_to_topic(user_topic)

        # Presence is the Redis set written above; products that need the
        # edge listen for the signal instead of a User save (#6562).
        await self.send_connection_changed(True)

        # Call user's connected hook if available
        if hasattr(self.user, 'on_realtime_connection'):
            connection_data = {
                "connection_id": self.connection_id,
                "remote_ip": self.remote_ip,
                "user_agent": self.user_agent
            }
            def call_hook():
                return self.user.on_realtime_connection(connection_data)
            result = await asyncio.get_event_loop().run_in_executor(
                None, database_thread_target(call_hook))
            # Process hook response
            if result:
                await self._process_hook_response(result)
        elif hasattr(self.user, 'on_realtime_connected'):
            def call_hook():
                return self.user.on_realtime_connected()
            result = await asyncio.get_event_loop().run_in_executor(
                None, database_thread_target(call_hook))

            # Process hook response
            if result:
                await self._process_hook_response(result)

        await self.send_message({
            "type": "auth_success",
            "user_type": self.user_type,
            "user_id": self.user.id
        })
        self.start_server_pings()

    async def handle_subscribe(self, data):
        """Handle topic subscription"""
        if not self.authenticated:
            await self.send_error("Authentication required")
            return

        topic = data.get("topic")
        if not topic:
            await self.send_error("Missing topic")
            return

        # Topic authorization check
        chat_topic = is_chat_topic(topic)
        chat_checked = False
        if hasattr(self.user, 'on_realtime_can_subscribe'):
            def check_permission():
                if chat_topic:
                    # The same current-row check delivery runs: its answer is
                    # remembered below, so it must not trust the connect-time User.
                    return self._can_receive_chat(topic)
                return self.user.on_realtime_can_subscribe(topic)

            try:
                can_subscribe = await asyncio.get_event_loop().run_in_executor(
                    None, database_thread_target(check_permission)
                )
                if not can_subscribe:
                    await self.report_incident(f"access denied for topic {topic}", "permission_denied", 4)
                    await self.send_error(f"Access denied to topic: {topic}")
                    return
                chat_checked = chat_topic
            except Exception as e:
                self._log_exception(f"Error checking topic permission for {topic}: {e}")
                await self.send_error("Authorization check failed")
                return

        if await self.subscribe_to_topic(topic) is False:
            return
        if chat_checked:
            self.topic_access.allow(topic)

        await self.send_message({
            "type": "subscribed",
            "topic": topic
        })

    async def handle_unsubscribe(self, data):
        """Handle topic unsubscription"""
        if not self.authenticated:
            await self.send_error("Authentication required")
            return

        topic = data.get("topic")
        if not topic:
            await self.send_error("Missing topic")
            return

        await self.unsubscribe_from_topic(topic)

        await self.send_message({
            "type": "unsubscribed",
            "topic": topic
        })

    async def handle_ping(self, data):
        """Handle ping request"""
        if not self.authenticated:
            await self.send_error("Authentication required")
            return

        # Refresh presence TTLs on ping (throttled)
        await self.refresh_presence()

        await self.send_message({
            "type": "pong",
            "user_type": self.user_type,
            "user_id": self.user.id if self.user else None
        })

    async def handle_pong(self, data):
        """A client's answer to a server ping. The idle clock was already reset
        in process_client_message; nothing is sent back and no user hook runs.
        Presence is refreshed (throttled) so a socket whose only traffic is
        pongs keeps its online TTL."""
        if not self.authenticated:
            await self.send_error("Authentication required")
            return
        await self.refresh_presence()

    async def send_connection_changed(self, connected):
        """Send `realtime_connection_changed` for this socket (#6562).

        Runs off the event loop (receivers may use the ORM) and never raises
        into the socket's auth or teardown; a receiver's exception is logged.
        Skipped entirely when nothing is listening."""
        if self.user is None:
            return
        sender = type(self.user)
        if not realtime_connection_changed.has_listeners(sender):
            return

        def send():
            results = realtime_connection_changed.send_robust(
                sender=sender, user=self.user, connected=connected,
                connection_id=self.connection_id)
            for receiver, result in results:
                if isinstance(result, Exception):
                    self._log(f"realtime_connection_changed receiver {receiver!r} failed: {result!r}")

        try:
            await asyncio.get_event_loop().run_in_executor(
                None, database_thread_target(send))
        except Exception:
            self._log_exception("realtime_connection_changed send failed")

    async def handle_response(self, data):
        """Handle client response to a request() call from Django."""
        if not self.authenticated:
            await self.send_error("Authentication required")
            return

        request_id = data.get("request_id")
        if not request_id:
            await self.send_error("Missing request_id")
            return

        response_data = data.get("data", {})
        response_key = f"realtime:response:{request_id}"

        def push_response():
            self.redis_client.lpush(response_key, json.dumps(response_data))
            self.redis_client.expire(response_key, 120)

        await asyncio.get_event_loop().run_in_executor(None, push_response)

    async def check_waiters(self, data):
        """Check if any active wait_for_event() waiters match this message."""
        if not self.user or not self.user_type:
            return

        waiters_key = f"realtime:waiters:{self.user_type}:{self.user.id}"

        def do_check():
            if not self.redis_client.exists(waiters_key):
                return

            waiter_ids = self.redis_client.smembers(waiters_key) or set()
            for waiter_id in waiter_ids:
                if isinstance(waiter_id, (bytes, bytearray)):
                    waiter_id = waiter_id.decode()

                match_raw = self.redis_client.get(f"realtime:waiter:{waiter_id}")
                if not match_raw:
                    continue
                if isinstance(match_raw, (bytes, bytearray)):
                    match_raw = match_raw.decode()

                try:
                    match = json.loads(match_raw)
                except (json.JSONDecodeError, ValueError):
                    continue

                # All match fields must be present with equal values
                if all(data.get(k) == v for k, v in match.items()):
                    result_key = f"realtime:waiter:{waiter_id}:result"
                    self.redis_client.lpush(result_key, json.dumps(data))
                    # Remove satisfied waiter
                    self.redis_client.srem(waiters_key, waiter_id)
                    self.redis_client.delete(f"realtime:waiter:{waiter_id}")

        await asyncio.get_event_loop().run_in_executor(None, do_check)

    async def handle_custom_message(self, data):
        """Handle custom message - delegate to user's hook if available"""

        # Check if any wait_for_event() calls match this message
        await self.check_waiters(data)

        if hasattr(self.user, 'on_realtime_message'):
            # Stamp the credential this socket really authenticated with,
            # ALWAYS overwriting whatever the client sent. A hook that gates on
            # "an interactive bearer session is driving this" (the assistant's
            # approval resolution does) cannot ask request.user what kind of
            # credential it is: an ApiKey with override_user hands back a
            # literal User (mojo/apps/account/models/api_key.py:754-758), and WS
            # api-key auth is dead today only by the request=None accident at
            # api_key.py:748 — a future fix there must not silently open this.
            if isinstance(data, dict):
                data["_bearer"] = self.bearer_prefix

            def call_hook():
                return self.user.on_realtime_message(data)

            try:
                response = await asyncio.get_event_loop().run_in_executor(
                    None, database_thread_target(call_hook)
                )

                if response:
                    await self._process_hook_response(response)
                else:
                    self._log("No response from user hook")
            except Exception as e:
                self._log_exception(f"Error in user message hook: {e}")
                await self.send_error("Message processing error")
        else:

            await self.send_error("Unsupported message type")

    async def _process_hook_response(self, response):
        """Process unified response from user hooks"""


        if isinstance(response, dict):
            # Send response message to client
            if "response" in response:

                await self.send_message(response["response"])

            # Process subscription requests
            if "subscriptions" in response:

                for topic in response["subscriptions"]:
                    if topic and isinstance(topic, str):
                        try:
                            await self.subscribe_to_topic(topic)
                        except Exception as e:
                            self._log(f"Failed to subscribe to topic {topic}: {e}")
        else:
            # Backward compatibility - treat non-dict as direct response

            await self.send_message(response)

    async def _can_access_protected_group_topic(self, topic):
        try:
            permissions = get_group_topic_permissions(topic)
            if permissions is None:
                return True
            return await asyncio.get_running_loop().run_in_executor(
                None, database_thread_target(can_access_group_topic),
                self.user, topic, permissions
            )
        except Exception:
            # Authorization errors must never turn into delivery of the payload.
            self._log_exception("Protected group topic authorization failed")
            return False

    def _can_receive_chat(self, topic):
        """Check chat access against the current account row, not the socket's
        User loaded at connect: permission removal and deactivation must stop
        delivery on an already-open socket."""
        from mojo.apps.account.models import User
        from mojo.db import use_primary

        if not isinstance(self.user, User) or self.user.pk is None:
            return self.user.on_realtime_can_subscribe(topic)
        with use_primary():
            user = User.objects.filter(pk=self.user.pk, is_active=True).first()
            return user is not None and user.on_realtime_can_subscribe(topic)

    async def subscribe_to_topic(self, topic):
        """Subscribe connection to a topic"""
        # Hooks can request subscriptions directly, bypassing handle_subscribe.
        if not await self._can_access_protected_group_topic(topic):
            await self.unsubscribe_from_topic(topic)
            await self.send_error("Access denied to topic")
            return False
        if topic in self.subscribed_topics:
            return

        def add_subscriber():
            try:
                # Add to topic subscribers (storage key — no isolation prefix)
                self.redis_client.sadd(f"realtime:topic:{topic}", self.connection_id)
                self.redis_client.expire(f"realtime:topic:{topic}", TOPIC_TTL_SECONDS)
            except Exception as e:
                self._log(f"Failed to subscribe to topic {topic}: {e}")
                raise

        # Pending from before the Redis write until the topic is in
        # `subscribed_topics`: a handler stopped in between still has the
        # membership removed by cleanup (#4567).
        pending = self.__dict__.setdefault("_pending_topics", set())
        pending.add(topic)

        def subscribe():
            return self._write_unless_closing(add_subscriber)

        if await asyncio.get_event_loop().run_in_executor(None, subscribe) is _WRITE_SKIPPED:
            return
        try:
            # Subscribe to Redis channel
            await self.pubsub.subscribe(topic_channel(topic))
        except Exception as e:
            self._log(f"Failed to subscribe to topic {topic}: {e}")
            raise
        self.subscribed_topics.add(topic)
        pending.discard(topic)

    async def unsubscribe_from_topic(self, topic):
        """Unsubscribe connection from a topic"""
        # A later hook-driven resubscribe must check again, not inherit this.
        self.topic_access.forget(topic)
        if topic not in self.subscribed_topics:
            return

        def unsubscribe():
            try:
                # Remove from topic subscribers (storage key — no isolation prefix)
                self.redis_client.srem(f"realtime:topic:{topic}", self.connection_id)
            except Exception as e:
                self._log(f"Failed to unsubscribe from topic {topic}: {e}")

        await asyncio.get_event_loop().run_in_executor(None, unsubscribe)
        try:
            # Unsubscribe from Redis channel
            await self.pubsub.unsubscribe(topic_channel(topic))
        except Exception as e:
            self._log(f"Failed to unsubscribe from topic {topic}: {e}")
        self.subscribed_topics.discard(topic)

    async def process_redis_message(self, data):
        """Process message from Redis pub/sub"""
        message_type = data.get("type")

        topic = data.get("topic")
        if message_type == "topic_message":
            if not await self._can_access_protected_group_topic(topic):
                await self.unsubscribe_from_topic(topic)
                return

        if message_type == "topic_message" and is_chat_topic(topic):
            # Drop queued frames after a successful local unsubscribe.
            if topic not in self.subscribed_topics:
                return
            # Membership can change after subscribe, and disconnect is only
            # best-effort. A remembered allow decision delivers without SQL; a
            # frame announcing an access change for this user forgets it, so
            # that very frame is re-checked (see realtime/access.py).
            if changes_access(data.get("data"), self.user):
                self.topic_access.forget(topic)
            if not (self.authenticated and self.topic_access.allows(topic)):
                allowed = False
                try:
                    if self.authenticated and callable(getattr(self.user, "on_realtime_can_subscribe", None)):
                        allowed = await asyncio.get_event_loop().run_in_executor(
                            None, database_thread_target(self._can_receive_chat), topic)
                except Exception:
                    self._log_exception("Chat delivery authorization failed")
                if not allowed:
                    self.topic_access.forget(topic)
                    await self.unsubscribe_from_topic(topic)
                    return
                # The client may have unsubscribed while the check ran.
                if topic in self.subscribed_topics:
                    self.topic_access.allow(topic)

        if message_type in ["broadcast", "topic_message", "direct_message"]:
            # Forward to client wrapped in {"type": "message", "data": ...}
            client_message = {
                "type": "message",
                "data": data.get("data", {}),
                "timestamp": data.get("timestamp")
            }

            if message_type == "topic_message":
                client_message["topic"] = data.get("topic")

            await self.send_message(client_message)
        elif message_type == "direct_event":
            # Forward payload directly — no wrapping. The payload's own
            # "type" field (e.g., "assistant_response") becomes the
            # top-level type the client sees.
            await self.send_message(data.get("data", {}))
        elif message_type == "disconnect":
            await self.send_message(data)
            await self.close_connection("server_disconnect")

    async def send_message(self, message):
        """Send message to WebSocket client"""
        # logger.debug(f"Sending WebSocket message to {self.connection_id}: {message}")
        try:
            await self.websocket.send(json.dumps(message))
        except Exception as e:
            self._note_close("send_failed")
            if "closed" in str(e).lower():
                self.running = False
            else:
                self._log_exception(f"Error sending message: {e}")
                self.running = False

    async def send_error(self, error_message):
        """Send error message to client"""
        await self.send_message({
            "type": "error",
            "message": error_message
        })

    def _connection_record(self):
        return {
            "connection_id": self.connection_id,
            "user_id": self.user.id if self.user else None,
            "user_type": self.user_type,
            "sid": self.session_id,
            "authenticated": self.authenticated,
            "connected_at": self.connected_at,
            "last_ping": time.time(),
            "topics": list(self.subscribed_topics),
            "remote_ip": self.remote_ip,
            "user_agent": self.user_agent
        }

    async def refresh_presence(self, force=False):
        """
        Refresh connection and online presence without blocking the event loop.
        Throttled by PRESENCE_REFRESH_MIN_INTERVAL unless force=True. The
        server ping timer forces one every WS_SERVER_PING_SECONDS (#4567).

        Extends this connection's record, writing it again if it is gone, keeps
        this connection in its identity's online set, and prunes that set of
        members with no record. Does nothing once the handler is closing.

        A connection that is no longer in the set (a prune removed it) goes
        back in through the admission script, so the set never passes the
        cap. If the set is full by then, this connection is over the cap and
        is closed with "Too many connections".
        """
        if getattr(self, "_closing", False):
            return
        now = time.time()
        if not force and (now - getattr(self, "last_presence_refresh", 0)) < PRESENCE_REFRESH_MIN_INTERVAL:
            return

        self.last_presence_refresh = now
        conn_key = f"realtime:connections:{self.connection_id}"
        online_key = getattr(self, "_online_key", None)
        # Built here, on the event loop: the executor thread must not read
        # the topic set while the loop changes it.
        record = json.dumps(self._connection_record())
        lock = getattr(self, "_presence_lock", None) or threading.Lock()
        max_connections = getattr(self, "max_connections", WS_MAX_CONNECTIONS)

        def do_refresh():
            """Returns True when this connection was refused its place in the
            online set."""
            with lock:
                if getattr(self, "_closing", False):
                    return False
                try:
                    # Extend the connection record, or write it again
                    if not self.redis_client.expire(conn_key, CONNECTION_TTL_SECONDS):
                        self.redis_client.setex(conn_key, CONNECTION_TTL_SECONDS, record)
                    # Stay in the online set and extend it, if authenticated.
                    # Through the admission script: a member stays one, a
                    # removed connection is counted against the cap again.
                    if online_key and not presence.admit(
                            self.redis_client, online_key, self.connection_id,
                            max_connections, ONLINE_TTL_SECONDS):
                        return True
                except Exception:
                    # Keep presence refresh best-effort
                    pass
            if online_key:
                try:
                    presence.prune(self.redis_client, online_key, keep=self.connection_id)
                except Exception:
                    self._log_exception("presence prune failed")
            return False

        refused = await asyncio.get_event_loop().run_in_executor(None, do_refresh)
        # Decided here, on the event loop, not in the executor thread.
        if refused and not getattr(self, "_closing", False):
            self._log("removed from the online set and the cap is full: closing")
            await self.send_error("Too many connections")
            await self.close_connection("too_many_connections")

    async def report_incident(self, details, event_type="info", level=1, scope="realtime", **context):
        """
        Report an incident (audit/event) from any websocket event without blocking the event loop.
        Captures connection/user context and executes the synchronous reporter in a thread pool.
        """
        try:
            payload = dict(context or {})
            payload.setdefault("connection_id", self.connection_id)
            payload.setdefault("user_type", self.user_type)
            payload.setdefault("source_ip", self.remote_ip)
            payload.setdefault("request_ip", self.remote_ip)
            payload.setdefault("http_protocol", "websocket")
            payload.setdefault("http_user_agent", self.user_agent)
            if self.subscribed_topics:
                payload.setdefault("topics", list(self.subscribed_topics))
            if self.user and "uid" not in payload:
                payload["uid"] = self.user.id

            # Local import to avoid top-level dependency changes
            from mojo.apps import incident

            loop = asyncio.get_event_loop()
            await loop.run_in_executor(
                None,
                database_thread_target(lambda: incident.report_event(
                    details,
                    title=details[:80],
                    category=event_type,
                    level=level,
                    request=None,   # no HTTP request in websocket context
                    scope=scope,
                    **payload
                ))
            )
        except Exception as e:
            self._log_exception("failed to report incident")

    async def close_connection(self, reason="server_close"):
        """Close WebSocket connection. `reason` is a fixed word naming why
        the server is closing it; it is logged on cleanup (#10231)."""
        self._note_close(reason, "server")
        self.running = False
        try:
            await self.websocket.close()
        except:
            pass

    async def cleanup_connection(self):
        """Clean up connection state in Redis"""
        # First, so a presence refresh still in flight writes nothing after this.
        self._closing = True
        self._log(self._close_line())

        # Stop the post-auth pub/sub and ping tasks if they were started (they
        # are not in handle_connection's task set, so they are cancelled here).
        for task in (self._ping_task, self._redis_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        # The key saved at admission; the identity covers a handler stopped
        # between admission and saving it. Not gated on `authenticated`.
        online_key = getattr(self, "_online_key", None)
        if not online_key and self.user and self.user_type:
            online_key = self.user_online_key()
        # Snapshot on the event loop: the executor thread must not iterate
        # the topic set.
        topics = list(self.subscribed_topics | getattr(self, "_pending_topics", set()))
        record_key = f"realtime:connections:{self.connection_id}"

        def cleanup():
            # Under the presence lock: a refresh already in the executor has
            # either finished its writes or will see _closing and write nothing.
            # Each removal in its own try, so one failure skips nothing else
            # (#4567). The online set first: it is what the cap counts.
            with getattr(self, "_presence_lock", None) or threading.Lock():
                if online_key:
                    try:
                        self.redis_client.srem(online_key, self.connection_id)
                    except Exception:
                        self._log_exception("redis cleanup failed: online set")
                try:
                    self.redis_client.delete(record_key)
                except Exception:
                    self._log_exception("redis cleanup failed: connection record")
                for topic in topics:
                    try:
                        self.redis_client.srem(f"realtime:topic:{topic}", self.connection_id)
                    except Exception:
                        self._log_exception(f"redis cleanup failed: topic {topic}")
                if online_key:
                    try:
                        # Drop siblings with no record too. Redis removes
                        # the set itself with its last member, so an identity
                        # with nobody live left is offline without a delete.
                        presence.prune(self.redis_client, online_key)
                    except Exception:
                        self._log_exception("redis cleanup failed: online set prune")

        await asyncio.get_event_loop().run_in_executor(None, cleanup)

        if self.authenticated:
            await self.send_connection_changed(False)

        # Call user's disconnected hook if available
        if self.authenticated and hasattr(self.user, 'on_realtime_disconnected'):
            def call_hook():
                self.user.on_realtime_disconnected()
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, database_thread_target(call_hook))
            except Exception as e:
                self._log_exception("user disconnect hook failed")

        # Close pubsub
        if self.pubsub:
            try:
                await self.pubsub.aclose()
            except Exception as e:
                self._log(f"Failed to close pubsub: {e}")
