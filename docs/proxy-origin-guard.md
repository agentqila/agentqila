# Proxy Host and Origin guard

AgentQila's proxy adds the machine's provider key to requests that carry no credential (local mode). A web
page you merely visit could reach a loopback port in two ways, so the proxy checks two headers before it reads,
forwards or records anything. Neither header can be forged by a page; command-line tools and SDKs send no `Origin`.

## Host (DNS rebinding): `host_not_allowed`

A page can point its own DNS name at `127.0.0.1`; the browser then sends that name as `Host`.

- Local mode: only `localhost` and IP address literals (`127.0.0.1`, `[::1]`, `192.168.1.20`) pass, on any port.
- Names you add in `CC_PROXY_ALLOWED_HOSTS` also pass (comma list, `name` for any port or `name:port` for one port).
  Use it for a public name behind a reverse proxy, or a container service name such as `proxy:8760`.
- Shared mode: the Host check is off until `CC_PROXY_ALLOWED_HOSTS` is set, because the public name is known only to
  you and callers are identified by token.
- Two `Host` headers are always refused. No `Host` header (HTTP/1.0 tools) passes.
- Wildcards are not supported; an invalid entry is ignored, logged and shown in `/__cc_status` under `origin_guard`.

## Origin (cross-site requests): `origin_not_allowed`

- A request with no `Origin` header passes (CLI clients, SDKs, servers), unless `Sec-Fetch-Site` is `cross-site` or
  `same-site` (a browser request from another site that carries no Origin).
- A request with one `Origin` passes only if it is listed in `CC_PROXY_ALLOWED_ORIGINS` (comma list of
  `scheme://host[:port]`, `null` allowed). Default: none.
- Applies in both modes. The MCP and A2A gateway routes keep their own lists (`CC_MCP_ALLOWED_ORIGINS`,
  `CC_A2A_ALLOWED_ORIGINS`); the Host rule still applies to them.

## The refusal

HTTP 403 with a fixed message that names AgentQila and the code; the offending header value is never echoed.
The response closes the connection and carries `x-should-retry: false`. Nothing is forwarded.

## Seeing it

`GET /__cc_status` returns `origin_guard`: whether the Host check is on, how many names and origins are allowed, which
variables held an invalid entry, and refusal counts by code.

## Upgrade note

Local installs reached by a name other than `localhost` or an address (for example a docker-compose service name) now
get `host_not_allowed` until that name is in `CC_PROXY_ALLOWED_HOSTS`. Browser apps that call the proxy directly need
their origin in `CC_PROXY_ALLOWED_ORIGINS`.
