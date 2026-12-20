import { test } from 'node:test'
import assert from 'node:assert/strict'
import { breakpointSocketUrl, socketRefusal, BREAKPOINT_SOCKET_PATH } from './debuggerSocket.js'

test('socket URL is same-origin and carries no token', () => {
  assert.equal(breakpointSocketUrl({ protocol: 'http:', host: '127.0.0.1:8741' }), 'ws://127.0.0.1:8741/api/breakpoints/ws')
  assert.equal(breakpointSocketUrl({ protocol: 'https:', host: 'dash.example' }), 'wss://dash.example/api/breakpoints/ws')
  assert.ok(!breakpointSocketUrl({ protocol: 'http:', host: 'h' }).includes('?'))
  assert.equal(BREAKPOINT_SOCKET_PATH, '/api/breakpoints/ws')
})

test('refusal close codes explain themselves; normal closes say nothing', () => {
  assert.match(socketRefusal(4401), /signed-in/)
  assert.match(socketRefusal(4403), /role/)
  assert.match(socketRefusal(4429), /Too many/)
  assert.equal(socketRefusal(1000), '')
  assert.equal(socketRefusal(1006), '')
})
