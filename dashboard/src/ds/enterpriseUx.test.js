import test from 'node:test'
import assert from 'node:assert/strict'
import { revisionGate } from './requestRevision.js'
import { tableCsv } from './tableExport.js'

test('obsolete validation and connection results cannot replace a newer revision', async () => {
  const gate = revisionGate()
  let finishOld
  const old = gate.next()
  const response = new Promise(resolve => { finishOld = resolve })
  const newer = gate.next()
  const shown = { ok: false }
  finishOld({ ok: true })
  const stale = await response
  assert.equal(gate.current(old), false)
  assert.equal(gate.current(newer), true)
  assert.deepEqual(gate.current(old) ? stale : shown, { ok: false })
  gate.invalidate()
  assert.equal(gate.current(newer), false)
})

test('CSV exports only selected scalar columns and neutralizes spreadsheet formulas', () => {
  const csv = tableCsv([{ key: 'name', label: 'Name' }, { key: '_secret', label: 'hidden' }],
    [{ name: '=IMPORTXML("bad")', _secret: 'must-not-export' }, { name: 'a,b\n"quoted"' }])
  assert.match(csv, /'=IMPORTXML/)
  assert.doesNotMatch(csv, /must-not-export|hidden/)
  assert.match(csv, /a,b\n""quoted""/)
})
