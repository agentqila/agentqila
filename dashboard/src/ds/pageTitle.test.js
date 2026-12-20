import test from 'node:test'
import assert from 'node:assert/strict'
import { pageTitle, DEFAULT_TITLE } from './pageTitle.js'

test('the title names the page, its parent when it is a tab, then the product', () => {
  assert.equal(pageTitle('/'), 'Overview · AgentQila')
  assert.equal(pageTitle('/runs'), 'Runs · AgentQila')
  assert.equal(pageTitle('/guard'), 'Safety · AgentQila')
  assert.equal(pageTitle('/incidents/feed'), 'Anomaly feed · Incidents · AgentQila')
  assert.equal(pageTitle('/connect'), 'Connect an agent · AgentQila')
  assert.equal(pageTitle('/cost/limits'), 'Limits · Cost and savings · AgentQila')
})

test('workspace paths are titled by the page and the workspace; two pages never share one title; an unknown path still has a title', () => {
  assert.equal(pageTitle('/w/ws_a/runs'), 'Runs · ws_a · AgentQila', 'the workspace tells two tabs apart')
  const paths = ['/', '/runs', '/guard', '/cost', '/quality', '/incidents', '/connect', '/settings', '/guard/alerts', '/cost/savings']
  const titles = paths.map(pageTitle)
  assert.equal(new Set(titles).size, titles.length, titles.join(' | '))
  assert.ok(pageTitle('/definitely/not/a/page').endsWith('AgentQila') || pageTitle('/definitely/not/a/page') === DEFAULT_TITLE)
  assert.equal(pageTitle(undefined), 'Overview · AgentQila')
})
