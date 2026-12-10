# WebSocket Protocol — REST API Reference

## Connection

Connect to the WebSocket endpoint:

```
ws://api.example.com/ws/realtime/
wss://api.example.com/ws/realtime/   (production — always use TLS)
```

## Client IP

The server records a client IP for every WebSocket connection (used in connection logs and security events). It is derived from the `X-Real-IP` header set by the reverse proxy — **not** from `X-Forwarded-For`, `Forwarded`, or the raw ASGI transport peer. Sending forged `X-Forwarded-For` or `Forwarded` headers has no effect on the recorded IP.

---

## Connection Limits

- **Connect rate:** connecting too fast from one IP gets the handshake
  closed with code **`4429`** before the connection is even accepted. Treat
  this as a deliberate rejection, not a network error — back off
  exponentially before reconnecting.
- **Concurrent sockets:** each authenticated account may hold a limited
  number of live connections at once (default 10). Share one connection per
  tab/app rather than opening one per widget.
- **Auth window:** you must authenticate within the advertised timeout (see
  below) or the socket is closed.
- **Idle window:** once authenticated, the socket is closed after 90 seconds
  (server-configured) with no frame from you. Answer the server's `ping` with
  a `pong` and it stays open — see [Ping / Keep-Alive](#ping-keep-alive).

See [Rate Limits & Client Backoff](../security/rate_limits.md#websocket-rules)
for the full client contract.

## Authentication Flow

### Step 1: Server sends auth challenge

```json
{"type": "auth_required", "timeout": 10}
```

The timeout is server-configured (default **10 seconds**) — always read it
from the message rather than assuming a fixed value.

### Step 2: Client authenticates

```json
{
  "type": "authenticate",
  "token": "eyJhbGci...",
  "prefix": "bearer"
}
```

`prefix` is optional and defaults to `"bearer"`. Use the same JWT token as HTTP requests.

### Step 3: Server confirms

```json
{
  "type": "auth_success",
  "instance_kind": "user",
  "instance_id": 42,
  "available_topics": [
    "user:42",
    "general_announcements"
  ]
}
```

You are automatically subscribed to `user:<your_id>`.

### Authentication Failure

```json
{"type": "error", "message": "Invalid token"}
```

Connection is closed after failure or timeout.

---

## Subscribing to Topics

```json
{"action": "subscribe", "topic": "user:42"}
```

**Response:**

```json
{"type": "subscribed", "topic": "user:42"}
```

Subscription access is decided by the server's authorization policy and subscription hook.

### Protected group topics

A deployment may opt into permissions for `group:<id>` topics. This is disabled by default; existing behavior remains when the server setting is unset or `None`.

When enabled, use a canonical positive numeric topic such as `group:7`. The server requires an active User, an active group with active ancestors, and at least one deployment-configured permission. Membership alone does not suffice. Non-User bearer identities cannot subscribe to protected group topics. Invalid topic names or invalid server permission configuration are denied.

The server rechecks current access before each protected topic message. If access has been revoked or cannot be checked, it drops that message and unsubscribes the connection from that topic. The socket and other topics stay usable. This check occurs on delivery, without waiting for a TTL. Messages already received remain received; dropped messages are not replayed. After access is restored, subscribe again.

Allowed topic messages retain the existing envelope:

```json
{
  "type": "message",
  "topic": "group:7",
  "data": {"event": "updated"},
  "timestamp": 1712345678.9
}
```

### Chat topics

`chat:<room_id>` access is checked when you subscribe, against the room's
membership and group permissions. The server then trusts that answer until the
room announces a membership change for you (you leave, are removed or banned,
or the room is deleted) or until its re-check window passes (300 seconds by
default). When access is gone it drops the message and unsubscribes the
connection from that topic, exactly as for protected group topics above. See
[Chat](../chat/README.md#incoming-events-subscribe-to-chatroom_id).

An app's server may also apply its own rule for who takes part in a topic (for
example, an account limited to support chat). A subscribe it refuses gets the
same `Access denied to topic: ...` error, and an open chat subscription it
stops is dropped and unsubscribed at the next re-check, or the server closes
the socket. Your own `user:<id>` channel, subscribed at connect, is not
affected.

## Unsubscribing

```json
{"action": "unsubscribe", "topic": "user:42"}
```

**Response:**

```json
{"type": "unsubscribed", "topic": "user:42", "group": "user_42"}
```

## Ping / Keep-Alive

An authenticated socket is closed after **90 seconds** (server-configured)
without a frame from the client. Messages the server sends you do not count.
Keep-alive works in both directions:

**Server → client.** Every **20 seconds** (server-configured; a deployment may
turn it off) the server sends:

```json
{"type": "ping", "ts": 1712345678}
```

Answer it:

```json
{"type": "pong", "ts": 1712345678}
```

Echoing `ts` is optional. The server sends nothing back for a `pong`; it only
resets your idle timer. A client that answers every server ping stays connected
even if it never sends anything else — useful for a background tab whose own
timers the browser throttles, as long as its message handler still runs.

**Client → server.** You may also ping on your own schedule:

```json
{"type": "ping"}
```

**Response:**

```json
{"type": "pong", "user_type": "user", "user_id": 42}
```

---

## Receiving Messages

Notifications are delivered as:

```json
{
  "type": "notification",
  "topic": "user:42",
  "title": "Your order shipped",
  "message": "Order #123 is on its way!",
  "priority": "normal",
  "timestamp": 1712345678.9
}
```

Custom message types depend on your app's implementation.

---

## Server-Initiated Disconnect

When the backend calls `disconnect_user()`, each current connection that receives the Redis control command is sent this top-level frame:

```json
{"type": "disconnect", "reason": "forced_disconnect"}
```

The server then closes the socket without requiring the client to reply or close it. Clients can use the frame to display the reason and handle connection cleanup in `onclose`.

This is a best-effort action delivered through Redis pub/sub to the user's currently registered connections. It does not persistently revoke credentials or prevent a new connection from authenticating; connections opened after the backend's lookup are not covered.

When a session is signed out with `POST /api/auth/session/revoke`, only that session's sockets (the ones authenticated with its tokens) receive:

```json
{"type": "disconnect", "reason": "session_revoked"}
```

and are closed; the same user's other sessions stay connected. The revoked session's token is refused if it tries to authenticate a new socket.

Ordinary direct messages retain their `{"type": "message", "data": ...}` envelope. A `disconnect` type nested inside `data` is application data, not this server control frame.

---

## Sending Custom Messages

Send any JSON payload with a `message_type` field:

```json
{"message_type": "echo", "payload": {"foo": "bar"}}
```

The server routes it to a registered handler or the model's `on_realtime_message` hook. The response (if any) is sent back to your connection.

---

## Standard Message Reference

### Server → Client

| Type | Trigger |
|---|---|
| `auth_required` | Connection established |
| `auth_success` | Authentication succeeded |
| `auth_timeout` | Authentication not received in time |
| `error` | Auth failed or invalid operation |
| `subscribed` | Subscribe action succeeded |
| `unsubscribed` | Unsubscribe action succeeded |
| `notification` | Push message from server |
| `ping` | Server keep-alive (every 20 s by default) — answer with `pong` |
| `pong` | Response to your ping |
| `disconnect` | Server closes the socket (`reason: "forced_disconnect"`, or `"session_revoked"` when the socket's session was signed out) |

### Client → Server

| Field | Description |
|---|---|
| `type: "authenticate"` | Authentication with token |
| `action: "subscribe"` | Subscribe to a topic |
| `action: "unsubscribe"` | Unsubscribe from a topic |
| `action: "ping"` | Keep-alive ping (answered with `pong`) |
| `type: "pong"` | Answer to a server `ping` (no reply) |
| `message_type: "<custom>"` | App-specific message |

---

## JavaScript Example

```javascript
const ws = new WebSocket("wss://api.example.com/ws/realtime/");
let token = "<your-jwt-token>";

ws.onmessage = (event) => {
  const msg = JSON.parse(event.data);

  if (msg.type === "auth_required") {
    ws.send(JSON.stringify({type: "authenticate", token: token}));

  } else if (msg.type === "auth_success") {
    console.log("Connected as", msg.instance_kind, msg.instance_id);

  } else if (msg.type === "notification") {
    console.log("Notification:", msg.title, msg.message);
  }
};

ws.onclose = () => console.log("Disconnected");
```
