import test from 'node:test'
import assert from 'node:assert/strict'
import { BUNDLE_VERSION, footerLine, versionProblems } from './versionInfo.js'

const server = { version: '0.2.0-alpha.1', core: '0.2.0-alpha.1', commit: '0123456789ab', match: true }

test('outside a vite build the bundle version is dev', () => {
  assert.equal(BUNDLE_VERSION, 'dev')
})

test('one version everywhere shows no problem and the full footer', () => {
  assert.deepEqual(versionProblems('0.2.0-alpha.1', { server, mismatches: [] }), [])
  assert.equal(footerLine('0.2.0-alpha.1', { server }), 'v0.2.0-alpha.1 · core 0.2.0-alpha.1 · 0123456789ab')
})

test('an old bundle and the server mismatches are listed', () => {
  const api = { server, mismatches: ['proxy 0.1.0 and dashboard 0.2.0-alpha.1 differ: restart the older one', 7] }
  assert.deepEqual(versionProblems('0.1.0', api), [
    'proxy 0.1.0 and dashboard 0.2.0-alpha.1 differ: restart the older one',
    'dashboard page 0.1.0 and server 0.2.0-alpha.1 differ: rebuild the dashboard bundle',
  ])
})

test('no answer yet: the bundle version alone, no problems', () => {
  assert.deepEqual(versionProblems('0.2.0-alpha.1', null), [])
  assert.equal(footerLine('0.2.0-alpha.1', null), 'v0.2.0-alpha.1')
})
