import test from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

// Every confirmation is the dashboard's own dialog (focus trap, Cancel first, focus returned), never the browser's window.confirm, and the
// three actions that used to run on one click now ask first and name what will be removed.
const SRC = fileURLToPath(new URL('..', import.meta.url))
function walk(dir, out = []) {
  for (const f of readdirSync(dir)) {
    if (f === 'wasm') continue
    const p = join(dir, f)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (/\.(jsx|js)$/.test(f) && !/\.test\.js$/.test(f)) out.push(p)
  }
  return out
}
const read = (rel) => readFileSync(join(SRC, rel), 'utf8')

test('no screen uses the browser window.confirm', () => {
  const bad = walk(SRC).filter((p) => readFileSync(p, 'utf8').split(/\r?\n/).some((l) => !/^\s*(\/\/|\/\*|\*)/.test(l) && /window\.confirm\(/.test(l)))
  assert.deepEqual(bad.map((p) => p.slice(SRC.length)), [])
})

test('delete a dataset, revoke a grant and remove a delegated administrator ask first and say what goes', () => {
  const ds = read('pages/Datasets.jsx')
  assert.match(ds, /await askConfirm\(\{ title: `Delete dataset \$\{ds\.name\}`[\s\S]{0,120}rows\. It cannot be undone[\s\S]{0,120}\)\) deleteDataset\(ds\.id\)/)
  const admin = read('pages/Admin.jsx')
  assert.match(admin, /await askConfirm\(\{ title: 'Revoke this grant\?', body: `\$\{g\.principal\} loses their access on \$\{g\.scope\}/)
  assert.doesNotMatch(admin, /throw new Error\(`HTTP \$\{r\.status\}`\)\n?\s*; ?reload/, 'a refusal reads as a sentence, not HTTP 403')
  const del = read('components/ds/DelegationsPanel.jsx')
  assert.match(del, /await askConfirm\(\{ title: `Remove \$\{r\.who\} as \$\{r\.role\}\?`/)
  assert.doesNotMatch(del, /onClick=\{\(\) => run\(\(\) => delegationApi\.revoke/)
})

test('askConfirm resolves true without a DOM, so a handler under test is not left waiting', async () => {
  const src = read('components/ds/askConfirm.jsx')
  assert.match(src, /typeof document === 'undefined'\) return Promise\.resolve\(true\)/)
})

test('disabling the encryption key asks for the key name before Confirm turns on', () => {
  const dialog = read('components/ds/ConfirmDialog.jsx')
  assert.match(dialog, /typedOk = !typeToConfirm \|\| typed\.trim\(\) === typeToConfirm/)
  assert.match(dialog, /confirmDisabled = confirmDisabled \|\| !typedOk/)
  assert.match(read('components/ds/askConfirm.jsx'), /typeToConfirm = ''[\s\S]{0,1500}typeToConfirm=\{typeToConfirm\}/)
  assert.match(read('pages/settings/KeyManagement.jsx'), /confirmLabel: 'Disable key', danger: true, typeToConfirm: keyConfirmName\(m\.keyId\)/)
})
