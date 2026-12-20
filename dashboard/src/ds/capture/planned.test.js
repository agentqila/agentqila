import test from 'node:test'
import assert from 'node:assert/strict'
import { REGISTER, noDataText, captureEntry } from './registry.js'
import { isPlanned, showPlanned, setShowPlanned, hiddenPlanned, subscribePlanned } from './planned.js'
import { USER_WORDS } from './userWords.js'

test('planned: an element is planned unless data, traffic or a setting can fill it', () => {
  for (const id of ['chg.rollback', 'replay-engine', 'rogue.kill_switch', 'incident-record', 'prov-signature', 'ins.suggestion']) assert.equal(isPlanned(id), true, id)
  for (const id of ['overview.budget-share', 'prov-agent', 'eta-history', 'compare.quality', 'inc.detector', 'compare.content', 'connect-recent-unreachable', 'overview.overhead-trend']) assert.equal(isPlanned(id), false, id)
  assert.equal(isPlanned('not.registered'), false, 'an unregistered id is never hidden (the register test catches it)')
})

test('planned: most of the register is planned, and every fillable entry has user words', () => {
  const planned = REGISTER.filter((e) => isPlanned(e.id))
  assert.ok(planned.length > REGISTER.length / 2)
  for (const e of REGISTER.filter((x) => !isPlanned(x.id))) assert.ok(USER_WORDS[e.id], `${e.id} stays visible, so it needs a sentence in user language`)
})

test('user words: no table, column, endpoint or developer term reaches the screen, and each reason starts with No or Not', () => {
  for (const id of Object.keys(USER_WORDS)) {
    assert.ok(REGISTER.some((e) => e.id === id), `${id} is not registered`)
    const t = noDataText(id)
    assert.match(t.why, /^(No|Not)\b/, id)
    assert.doesNotMatch(`${t.why} ${t.enable} ${captureEntry(id).reason}`, /\bcc_[a-z_]+|\bendpoint\b|\bcolumn\b|\bmigration\b|\brecord:|\bschema\b/i, id)
  }
})

test('the switch is off by default, can be turned on, tells its listeners, and hides planned ids only while off', () => {
  assert.equal(showPlanned(), false)
  assert.equal(hiddenPlanned('chg.rollback'), true)
  assert.equal(hiddenPlanned('eta-history'), false)
  let n = 0
  const off = subscribePlanned(() => { n++ })
  setShowPlanned(true)
  assert.equal(showPlanned(), true); assert.equal(hiddenPlanned('chg.rollback'), false); assert.equal(n, 1)
  setShowPlanned(false); off()
  assert.equal(showPlanned(), false)
})
