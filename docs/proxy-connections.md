# Proxy connections: keep-alive from clients, reuse to providers

The request-path proxy (`aq proxy`, `aq up`) reuses connections on both sides. Before this, every request cost two
new TCP connections (the client's, closed after one response, and a new one to the provider with a new TLS handshake).
Both behaviours have a switch that restores the old one exactly. Measured effect: `docs/proxy-capacity.md`.

| Setting | Default | Meaning |
|---|---|---|
| `CC_PROXY_KEEPALIVE` | `1` | `0`: answer HTTP/1.0 and close the client connection after every response (the old behaviour; no idle timeout, no request cap). |
| `CC_PROXY_KEEPALIVE_IDLE_S` | `30` | Seconds a client connection may wait for its next request before the proxy closes it (0.1 to 3600). The same limit applies to a new connection that has not sent a complete request line and headers yet. |
| `CC_PROXY_KEEPALIVE_MAX_REQUESTS` | `1000` | Requests served on one client connection; the last response carries `Connection: close`. |
| `CC_PROXY_UPSTREAM_POOL` | `1` | `0`: open a new connection to the provider for every call (the old behaviour). |
| `CC_PROXY_UPSTREAM_POOL_PER_HOST` | `32` | Idle provider connections kept per scheme, host and port (1 to 1024). |
| `CC_PROXY_UPSTREAM_POOL_TOTAL` | `128` | Idle provider connections kept in all (1 to 4096). |
| `CC_PROXY_UPSTREAM_POOL_IDLE_S` | `30` | An idle provider connection older than this is closed, never reused (0.1 to 600). Keep it below the idle timeout of the provider or of a balancer in between. |

`GET /__cc_status` shows the values in force and the pool's counters under `connections` (`opened`, `reused`,
`retried`, `discarded`, `idle`).

## Client side: HTTP/1.1 keep-alive

The proxy answers HTTP/1.1. Whether a connection may carry another request is decided in one place in the handler
(`CCProxyHandler.end_headers` and the check after each request), not by the code that writes an answer, so a new answer
path cannot leave a connection half-defined. After every response the connection is in one of two states:

- **Kept.** The response carried a `Content-Length` (or is a 204 / 304), the request's body was read to its end, and
  nothing asked for a close.
- **Closed, and said so.** The response carries `Connection: close` and the proxy closes after the body. This is what
  happens for: every streamed answer (SSE from the provider, MCP and A2A streams: their end is the end of the
  connection); every MCP, A2A and federation gateway answer; the proxy's own errors in the public shape (502 / 503 /
  504 / 408 / 413); any answer sent before the request body was read (a refusal before the body, a body over the cap,
  a `GET` that carried a body); a request sent with both `Transfer-Encoding` and `Content-Length`, or a repeated or
  malformed `Content-Length`; any answer without a `Content-Length`; a request from an HTTP/1.0 client that did not ask
  for keep-alive, or with `Connection: close`; the last request allowed on the connection; and every answer while the
  proxy is draining or stopping.

Two more safeguards close the connection without a notice in the headers, because the headers were already out: an
answer whose body is not exactly the length it announced, and a handler that returned without answering. A connection
closed with request body still unread is drained (at most 64 KB, 0.5 s) first, so the client reads the answer rather
than a reset. An upstream's own `Connection` and `Keep-Alive` headers are never passed to the client.

Timeouts: an idle connection is closed after `CC_PROXY_KEEPALIVE_IDLE_S`; the idle limit does not apply while a
request is being handled (the body has its own deadline, `CC_PROXY_BODY_READ_TIMEOUT`; the provider call has the
`CC_UPSTREAM_*` budgets). When the proxy stops or starts draining, idle connections are closed at once.

Each request after the first on a connection runs on a thread of its own (about 0.1 ms), so nothing kept per thread
by one request (the caller's identity, the workspace) is ever seen by the next; a balancer may send different callers
down one connection.

## Provider side: a pool of idle connections

After a call, the connection to the provider goes back into a pool keyed by (scheme, host, port) and the next call to
the same key takes it instead of connecting (and, for HTTPS, instead of a new TLS handshake). The pool holds sockets
only. The provider key and the request are not part of the pool key: the key and every header travel with each
request, as before; a connection is only ever reused for the host and port it was opened and (for TLS) verified for.
TLS server name and certificate verification are unchanged.

A connection goes back into the pool only when all of these hold; otherwise it is closed:

- a reply was received and it was not an interim (1xx) one;
- the reply body was read to its end (a stream the client abandoned, a call that timed out and a stream the proxy cut
  for policy are closed, never pooled);
- the provider did not send `Connection: close`, and the body did not end at the close;
- no byte beyond the reply had arrived;
- the pool is not full for that host (the oldest idle connection is closed to make room) and the proxy is not
  stopping.

On reuse a connection is checked first: one that is older than `CC_PROXY_UPSTREAM_POOL_IDLE_S`, was closed by the
provider, or has unread bytes is closed and the next one is tried; with none left, a new connection is opened.

### The retry rule

A reused connection can be closed by the provider at the moment the proxy writes to it. The proxy retries **once, on
a new connection, only when the provider cannot have acted on the request**:

1. **The write failed** (reset or broken pipe while sending, on a reused connection): the request did not arrive
   whole (headers and body go out in one write, with a `Content-Length`), so it is sent again, whatever the method.
2. **The request was written whole and the connection ended before any reply**: the provider may have processed it.
   `GET` and `HEAD` are sent again. **`POST` and `DELETE` are never sent twice**: the client gets the usual 502 and
   decides (the provider SDKs retry on their own, with their own idempotency rules).

Never retried: a timeout, any failure on a new connection, any failure after a reply started. A retry does not open
the circuit breaker; the failure of the retry does.

Because of rule 2, a `POST` can very occasionally get a 502 that it would not have got without the pool (the provider
closed an idle connection in the same instant). The age limit and the check on reuse make that window a few
milliseconds wide; set `CC_PROXY_UPSTREAM_POOL=0` if even that is not acceptable.

## Behaviour changes when upgrading

- Responses are `HTTP/1.1` and connections stay open: a reverse proxy in front should use keep-alive to the proxy
  (nginx: `proxy_http_version 1.1; proxy_set_header Connection "";` with an `upstream { keepalive N; }` block) and an
  idle timeout at or below `CC_PROXY_KEEPALIVE_IDLE_S`.
- A client that connects and sends nothing is closed after 30 s (it used to hold a thread until it went away).
- A client sending `Expect: 100-continue` now gets `100 Continue` before its body.
- The provider sees fewer, longer-lived connections.
