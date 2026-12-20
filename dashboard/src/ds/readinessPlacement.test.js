// The readiness mode panel edits ONE workspace (GET/PUT /api/settings/readiness is workspace-scoped). It must not render on
// the org-level Account Settings page (no X-CC-Workspace there: the server would fall back to the default workspace), and the
// workspace Settings page must carry it instead. Source-level checks (no DOM in the node runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const src = p => readFileSync(new URL(p, import.meta.url), 'utf8')

test('Settings renders the readiness panel only when asked (default on, for /settings in local mode)', () => {
  const s = src('../pages/Settings.jsx')
  assert.match(s, /export default function Settings\(\{\s*readiness\s*=\s*true\s*\}/)
  assert.match(s, /\{readiness \? <ReadinessSettings \/> : null\}/)
})

test('the org-level Account Settings page does not render the workspace readiness panel', () => {
  assert.match(src('../pages/account/AccountSettings.jsx'), /<Settings readiness=\{false\} \/>/)
})

test('the workspace Settings page renders the readiness panel (sent with that workspace)', () => {
  const s = src('../pages/workspace/WorkspaceSettings.jsx')
  assert.match(s, /import \{ ReadinessSettings \} from '\.\.\/\.\.\/components\/ds\/Readiness'/)
  assert.match(s, /<ReadinessSettings \/>/)
})
