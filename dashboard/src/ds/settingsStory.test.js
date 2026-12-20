import test from 'node:test'
import assert from 'node:assert/strict'
import { chapterStatus, reviewList, nextChapterId, firstRun, isSecret } from './settingsStory.js'

const set = (name, extra = {}) => ({ ref: `setting:${name}`, plain: name, essential: true, setting: { name, kind: 'text', value: null, source: 'default', locked: false, pending_restart: false, secret: false, has_value: false, ...extra } })
const ch = (id, items) => ({ id, title: id.toUpperCase(), items })
const FRESH = { updated_at: '2026-12-10T00:00:00Z', updated_by: 'system' }   // the row is seeded at install

test('done requires a stored or env value, not the default', () => {
  assert.equal(chapterStatus(ch('a', [set('CC_A')]), FRESH), 'todo')
  assert.equal(chapterStatus(ch('a', [set('CC_A', { source: 'ui', has_value: true })]), FRESH), 'done')
})
test('a locked env value counts as done', () => {
  assert.equal(chapterStatus(ch('a', [set('CC_A', { source: 'env var', locked: true, has_value: true })]), FRESH), 'done')
})
test('non-essential items do not hold a chapter back', () => {
  const opt = { ...set('CC_B'), essential: false }
  assert.equal(chapterStatus(ch('a', [set('CC_A', { source: 'ui' }), opt]), FRESH), 'done')
})
test('org essentials need the org settings to have been saved by a real actor, not the install seed', () => {
  const c = ch('a', [{ ref: 'org:name', essential: true }])
  assert.equal(chapterStatus(c, FRESH), 'todo')
  assert.equal(chapterStatus(c, null), 'todo')
  assert.equal(chapterStatus(c, { updated_at: '2026-12-10T00:00:00Z', updated_by: 'alice' }), 'done')
})
test('panel and link essentials neither block done nor make a chapter done on their own', () => {
  const alice = { updated_at: '2026-12-10T00:00:00Z', updated_by: 'alice' }
  const c = ch('a', [{ ref: 'org:name', essential: true }, { ref: 'panel:org-name', essential: true }, { ref: 'link:/account/models', essential: true }])
  assert.equal(chapterStatus(c, alice), 'done')
  assert.equal(chapterStatus(c, FRESH), 'todo')
  assert.equal(chapterStatus(ch('a', [{ ref: 'panel:x', essential: true }, { ref: 'link:/x', essential: true }]), alice), 'todo')
  assert.equal(chapterStatus(ch('a', [set('CC_A', { source: 'ui' }), { ref: 'link:/x', essential: true }]), FRESH), 'done')
})
test('a fresh install (seeded org row, settings at default) is a first run and no chapter is done', () => {
  const s = { chapters: [ch('basics', [{ ref: 'org:proxy_public_url', essential: true }, { ref: 'panel:org-name', essential: true }, { ref: 'link:/account/models', essential: true }]), ch('b', [set('CC_B')])] }
  assert.equal(chapterStatus(s.chapters[0], FRESH), 'todo')
  assert.equal(firstRun(s, FRESH), true)
})
test('a managed setting never blocks done', () => {
  assert.equal(chapterStatus(ch('a', [set('CC_A', { managed_at: 'org' })]), FRESH), 'done')
})
test('pending restart on an essential means attention', () => {
  assert.equal(chapterStatus(ch('a', [set('CC_A', { source: 'ui', pending_restart: true })]), FRESH), 'attention')
})
test('an unset secret essential that is not locked means attention', () => {
  assert.equal(chapterStatus(ch('a', [set('CC_K', { secret: true })]), FRESH), 'attention')
  assert.equal(chapterStatus(ch('a', [set('CC_K', { secret: true, locked: true, source: 'env var' })]), FRESH), 'done')
  assert.equal(chapterStatus(ch('a', [set('CC_U', { kind: 'secret_url' })]), FRESH), 'attention')
})

test('reviewList lists ui-set and pending ones and flags restarts', () => {
  const story = { chapters: [
    ch('a', [set('CC_A', { source: 'ui', value: '1' }), set('CC_B'), set('CC_C', { source: 'env var', pending_restart: true, value: 'x' })]),
    ch('b', [{ ref: 'org:name', plain: 'n' }]),
  ] }
  const r = reviewList(story)
  assert.deepEqual(r.map(x => x.plain), ['CC_A', 'CC_C'])
  assert.deepEqual(r.map(x => x.ref), ['setting:CC_A', 'setting:CC_C'])
  assert.deepEqual(r.map(x => x.restart), [false, true])
  assert.equal(r[0].chapterId, 'a'); assert.equal(r[0].title, 'A'); assert.equal(r[0].value, '1')
})

test('nextChapterId follows server order and ends with null', () => {
  const s = { chapters: [ch('x', []), ch('y', []), ch('z', [])] }
  assert.equal(nextChapterId(s, 'x'), 'y')
  assert.equal(nextChapterId(s, 'z'), null)
  assert.equal(nextChapterId(s, 'nope'), null)
})

test('firstRun is true on a fresh install and false once a chapter is done', () => {
  const s = { chapters: [ch('a', [set('CC_A')]), ch('b', [set('CC_B')])] }
  assert.equal(firstRun(s, FRESH), true)
  assert.equal(firstRun({ chapters: [ch('a', [set('CC_A', { source: 'ui' })]), ch('b', [set('CC_B')])] }, FRESH), false)
})

test('isSecret: the secret flag or a secret_url kind, nothing else', () => {
  assert.equal(isSecret({ secret: true }), true)
  assert.equal(isSecret({ kind: 'secret_url' }), true)
  assert.equal(isSecret({ kind: 'url' }), false)
  assert.equal(isSecret({ kind: 'text' }), false)
  assert.equal(isSecret(null), false)
})
