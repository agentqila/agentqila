import test from 'node:test'
import assert from 'node:assert/strict'
import { ADMIN_PAGES, ADMIN_GROUPS } from './adminLayout.js'
import { criterionChip, enableAction, enableConfirm, enableDoneWords, enableFailWords, evidenceLine, fixTarget, groupByArea, postureState, riskCards, riskChip, riskTags, riskTally, tallyLine } from './agenticPosture.js'

const c = (o) => ({ id: 'agentic.x', area: 'tools', statement: 'S', check: 'automatic', fix: 'tools', risks: ['ASI02', 'ASI01'], status: 'met', why: 'w', evidence_key: 'tools.unregistered_policy', evidence_value: 'withhold', attestation: null, ...o })

test('risk and criterion wording is Covered / Partial / Gap / Not assessed, never compliant or passed', () => {
  assert.deepEqual(riskChip('covered'), { label: 'Covered', tone: 'ok' })
  assert.equal(riskChip('partial').label, 'Partial')
  assert.equal(riskChip('gap').label, 'Gap')
  assert.equal(riskChip('nope').label, 'Not assessed')
  for (const s of ['met', 'partly_met', 'not_met', 'attested', 'not_attested', 'not_assessed']) assert.doesNotMatch(criterionChip(s).label, /compliant|passed/i)
  assert.equal(criterionChip('not_attested').tone, 'bad', 'an unattested manual criterion is a gap, not neutral')
  assert.notEqual(criterionChip('not_assessed').tone, 'ok')
})

test('criteria group by area in the pack order, empty areas dropped, work first', () => {
  const scan = { areas: [{ id: 'tools', title: 'Tools' }, { id: 'spend', title: 'Spend' }, { id: 'memory', title: 'Memory' }],
    criteria: [c({ id: 'a', status: 'met' }), c({ id: 'b', status: 'not_met' }), c({ id: 'd', area: 'spend', status: 'partly_met' })] }
  const g = groupByArea(scan)
  assert.deepEqual(g.map(x => x.id), ['tools', 'spend'])
  assert.deepEqual(g[0].rows.map(r => r.id), ['b', 'a'])
  assert.deepEqual(groupByArea(null), [])
})

test('evidence line says what backs a status and never invents one', () => {
  assert.equal(evidenceLine(c({})), 'tools.unregistered_policy = withhold')
  assert.match(evidenceLine(c({ status: 'not_assessed', evidence_value: null })), /no evidence available/)
  assert.match(evidenceLine(c({ check: 'manual', status: 'not_attested', evidence_key: null, evidence_value: null })), /No automatic evidence exists/)
  assert.equal(evidenceLine(c({ check: 'manual', status: 'attested', attestation: { by: 'ana' } })), 'Attested by ana')
})

test('a fix link only where work is needed, and never for a manual criterion', () => {
  assert.equal(fixTarget(c({}), 'shared'), null)
  assert.equal(fixTarget(c({ status: 'attested' }), 'shared'), null)
  assert.equal(fixTarget(c({ check: 'manual', status: 'not_attested' }), 'shared'), null)
  assert.equal(fixTarget(c({ status: 'not_met', fix: 'incident-detector' }), 'shared').to, ADMIN_PAGES['incident-detector'].shared)
  assert.equal(fixTarget(c({ status: 'not_assessed', fix: 'cost' }), 'local').label, ADMIN_PAGES.cost.label)
})

test('risk tags are sorted ASI ids', () => {
  assert.deepEqual(riskTags(c({ risks: ['ASI10', 'ASI02', 'ASI01'] })), ['ASI01', 'ASI02', 'ASI10'])
  assert.deepEqual(riskTags(null), [])
})

test('risk cards are in ASI order and say how many criteria hold; the tally is honest', () => {
  const scan = { risks: [
    { id: 'ASI10', title: 'Rogue', status: 'partial', criteria: [{ id: 'a', status: 'met', statement: 's' }, { id: 'b', status: 'not_met', statement: 't' }] },
    { id: 'ASI02', title: 'Tool', status: 'covered', criteria: [{ id: 'a', status: 'met', statement: 's' }] },
    { id: 'ASI06', title: 'Memory', status: 'gap', criteria: [{ id: 'm', status: 'not_attested', statement: 'u' }] },
    { id: 'ASI04', title: 'Chain', status: 'not_assessed', criteria: [] }] }
  const cards = riskCards(scan)
  assert.deepEqual(cards.map(x => x.id), ['ASI02', 'ASI04', 'ASI06', 'ASI10'])
  assert.equal(cards[0].line, '1 of 1 criteria holds')
  assert.equal(cards[3].line, '1 of 2 criteria hold')
  assert.equal(cards[2].chip.label, 'Gap')
  assert.deepEqual(riskTally(cards), { covered: 1, partial: 1, gap: 1, other: 1 })
  assert.equal(tallyLine(riskTally(cards)), '1 covered, 1 partial, 1 gap, 1 not assessed')
  assert.deepEqual(riskCards(null), [])
})

test('page state: loading, error, empty, ready', () => {
  assert.equal(postureState({}), 'loading')
  assert.equal(postureState({ err: 'x' }), 'error')
  assert.equal(postureState({ data: { criteria: [] } }), 'empty')
  assert.equal(postureState({ data: { criteria: [c({})] } }), 'ready')
})

test('the page is one row of the Security group and has a path in shared and local installs, none in a plain install', () => {
  const p = ADMIN_PAGES['agentic-posture']
  assert.equal(p.label, 'Agentic security posture')
  assert.equal(p.shared, '/account/agentic-posture'); assert.equal(p.local, '/account/agentic-posture'); assert.equal(p.plain, undefined)
  const sec = ADMIN_GROUPS.find(g => g.id === 'security')
  assert.ok(sec.pages.includes('agentic-posture'))
  assert.equal(ADMIN_GROUPS.filter(g => g.pages.includes('agentic-posture')).length, 1)
})

// ---- "Turn on": a not-met criterion that ONE registry setting satisfies (Task 2 of posture enable + admin order) ----
const EN = { setting: 'CC_ANOMALY', value: 'on', label: 'Turn on the incident detector' }
const det = (o) => c({ id: 'agentic.monitoring.detector', status: 'not_met', enable: EN, ...o })
const item = (o) => ({ name: 'CC_ANOMALY', value: 'off', source: 'default', locked: false, editable: true, applies: 'live', env_role: 'ceiling', ...o })

test('enableAction: a not-met criterion with enable, a writable setting and a writer shows Turn on with the applies word', () => {
  const a = enableAction(det(), item(), true)
  assert.equal(a.show, true); assert.equal(a.label, 'Turn on'); assert.equal(a.applies, 'live'); assert.ok(!a.why)
  assert.equal(enableAction(det({ status: 'partly_met' }), item({ applies: 'restart' }), true).applies, 'restart')
})

test('enableAction: met, attested, not applicable or no enable => no button', () => {
  for (const s of ['met', 'attested', 'not_applicable']) assert.equal(enableAction(det({ status: s }), item(), true).show, false, s)
  assert.equal(enableAction(c({ status: 'not_met' }), item(), true).show, false, 'no enable')
  assert.equal(enableAction(c({ status: 'not_met', enable: null }), item(), true).show, false)
})

test('enableAction: locked by the environment => no button and a plain reason', () => {
  const a = enableAction(det(), item({ locked: true, source: 'env var' }), true)
  assert.equal(a.show, false); assert.match(a.why, /environment variable/); assert.doesNotMatch(a.why, /CC_|409|locked/)
})

test('enableAction: a viewer (no settings permission) or no setting answer => no button, no reason', () => {
  const a = enableAction(det(), item(), false)
  assert.equal(a.show, false); assert.ok(!a.why)
  assert.equal(enableAction(det(), null, true).show, false)
  assert.equal(enableAction(det(), item({ editable: false }), true).show, false)
})

test('enableFailWords: every refusal maps to plain words, never the raw developer text', () => {
  assert.match(enableFailWords(409, 'locked'), /environment variable/)
  assert.match(enableFailWords(409, 'managed_elsewhere'), /its own page/)
  assert.match(enableFailWords(422, 'the installation allows at most off'), /installation/)
  assert.match(enableFailWords(422, 'not_editable'), /refused/)
  assert.match(enableFailWords(503, ''), /database/)
  assert.match(enableFailWords(403, ''), /administrator/)
  for (const [s, r] of [[409, 'locked'], [409, 'managed_elsewhere'], [422, 'x'], [503, ''], [403, ''], [500, ''], [0, '']]) {
    const w = enableFailWords(s, r)
    assert.match(w, /nothing was changed/i, `${s} ${r}`); assert.doesNotMatch(w, /CC_|HTTP|reason|try again/i)
  }
})

test('enableConfirm: the detector says what changes, live or restart, and that the address is set separately', () => {
  const live = enableConfirm(det(), item())
  assert.match(live.title, /incident detector/i)
  const t = live.lines.join(' ')
  assert.match(t, /checking for unusual agent behaviour every few minutes and open incidents/)
  assert.match(t, /right away/); assert.match(t, /Admin console > Incident detector/)
  assert.match(enableConfirm(det(), item({ applies: 'restart' })).lines.join(' '), /after a restart/)
})

test('enableDoneWords: built from how the setting applies', () => {
  const d = det()
  assert.equal(enableDoneWords(d, item({ label: 'Incident detector' })), 'The incident detector is on. The posture check was run again and the change is in the audit log.')
  assert.equal(enableDoneWords(d, item({ applies: 'restart' })), 'The setting was saved and takes effect after a restart. The change is in the audit log.')
  assert.match(enableDoneWords(d, null), /is on\. The posture check was run again/)
})

test('enableAction: a flag ceiling forced off by the environment is already locked (resolve returns value off, source env var, locked true), so no button', () => {
  // exactly the GET item crates/cc-safety resolve() yields for CC_ANOMALY=off in the environment
  const a = enableAction(det(), item({ value: 'off', source: 'env var', locked: true, env_role: 'ceiling' }), true)
  assert.equal(a.show, false); assert.match(a.why, /environment variable/)
  // an unlocked ceiling (env unset or env on) still offers it
  assert.equal(enableAction(det(), item({ env_role: 'ceiling', locked: false }), true).show, true)
})
