// The breakpoint WebSocket. The dashboard accepts it only from its own origin, with the HttpOnly session cookie that
// sign-in and each page load set for this path (never a token in the URL); it closes refused sockets with 4401
// (not signed in) or 4403 (cross-origin, or the role cannot resume breakpoints).

export const BREAKPOINT_SOCKET_PATH = '/api/breakpoints/ws'

/** Same-origin socket URL: always this page's own host, so the browser sends the cookie and a matching Origin. */
export function breakpointSocketUrl(location) {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${location.host}${BREAKPOINT_SOCKET_PATH}`
}

/** The sentence to show for a close code, or '' when the close was not a refusal. */
export function socketRefusal(code) {
  if (code === 4401) return 'Live breakpoints need a signed-in session. Sign in again to connect.'
  if (code === 4403) return 'Your role cannot resume breakpoints (operator or admin needed).'
  if (code === 4429) return 'Too many requests. Live breakpoints will reconnect on the next page load.'
  return ''
}
