// Server render of the admin Setup page parts and the wizard's two administrator steps: every fixed-set field is a select whose options
// come from the API object it is given, adopter actions are the exact `aq adopt` command, steps are skippable, the live panel says
// "governed: yes" only after a request. Same esbuild render as firstAgentRender.test.js.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('setup page parts and wizard steps', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-setup-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ModePicker, PresetPanel, AdoptersTable, GovernedPanel, SetupForbidden, refusalWords } from ${P('pages', 'Setup.jsx')}
import { FirstAgentView } from ${P('pages', 'connect', 'firstAgent', 'FirstAgent.jsx')}
import SetupSteps from ${P('pages', 'connect', 'firstAgent', 'SetupSteps.jsx')}
const noop = () => {}
const W = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
// the choices are invented ones: the render may not carry a list of its own
const mode = { mode: 'zeta', choices: ['zeta', 'omega', 'sigma'], default: 'zeta', source: 'default', locked: false, pending_restart: false }
const adopters = { modes: ['omega', 'zeta'], host_state: 'this_machine', adopters: [
  { id: 'claude-code', label: 'Claude Code', kind: 'client', modes: ['zeta'], status: 'ga', mode: 'zeta', installed: true, applied: false, verified: null, command: 'aq adopt apply claude-code --mode zeta --yes', diff_command: 'aq adopt plan claude-code --mode zeta' },
  { id: 'cursor', label: 'Cursor', kind: 'client', modes: ['zeta'], status: 'queued', mode: 'zeta', installed: null, applied: null, verified: null, command: null, diff_command: null },
  { id: 'langchain', label: 'LangChain', kind: 'framework', modes: ['omega'], status: 'ga', mode: 'zeta', installed: false, applied: true, verified: 'routed', command: null, diff_command: null }] }
const preset = { choices: ['alpha', 'beta'], default: 'alpha', presets: [] }
const plan = { preset: 'beta', applied: false, changes: [{ name: 'CC_DEPLOYMENT_MODE', from: 'zeta', to: 'omega', changed: true, locked: false }], info: { governance: 'observe' } }
const fresh = { families: [{ family: 'anthropic', label: 'Anthropic', set: false, source_in_use: 'none' }], can_store: true }
const sp = { mode: { view: mode, draft: '', onDraft: noop, onSave: noop, busy: false, error: '', saved: false, onConfirm: noop, onSkip: noop }, adopters: { data: adopters, mode: 'zeta', onMode: noop, onConfirm: noop, onSkip: noop } }
const out = {
  mode: W(<ModePicker view={mode} draft="" onDraft={noop} onSave={noop} />),
  modeDraft: W(<ModePicker view={mode} draft="omega" onDraft={noop} onSave={noop} />),
  modeLocked: W(<ModePicker view={{ ...mode, locked: true, source: 'env var' }} draft="" onDraft={noop} onSave={noop} />),
  modeRestart: W(<ModePicker view={{ ...mode, pending_restart: true }} draft="" onDraft={noop} onSave={noop} />),
  preset: W(<PresetPanel view={preset} draft="" onDraft={noop} plan={null} onPlan={noop} onApply={noop} />),
  presetPlan: W(<PresetPanel view={preset} draft="beta" onDraft={noop} plan={plan} onPlan={noop} onApply={noop} />),
  adopters: W(<AdoptersTable data={adopters} mode="zeta" onMode={noop} />),
  adoptersRemote: W(<AdoptersTable data={{ ...adopters, host_state: 'not_reported' }} mode="zeta" onMode={noop} />),
  waiting: W(<GovernedPanel answer={null} />),
  governed: W(<GovernedPanel answer={{ seen: true, first_after: { route: '/v1/messages', status: 200 } }} />),
  forbidden: W(<SetupForbidden />),
  words: [refusalWords(422, { choices: ['a', 'b'] }), refusalWords(409, {}), refusalWords(403, {}), refusalWords(500, {})],
  wizard: W(<FirstAgentView keys={fresh} tokens={[]} lastSeen={null} view="mode" onOpen={noop} stepProps={sp} setup={{ confirmed: {}, governed: { answer: null } }} />),
  wizardAdopters: W(<FirstAgentView keys={fresh} tokens={[]} lastSeen={null} view="adopters" onOpen={noop} stepProps={sp} setup={{ confirmed: { mode: true }, governed: { answer: null } }} />),
  wizardTest: W(<FirstAgentView keys={fresh} tokens={[]} lastSeen={null} view="test" onOpen={noop} stepProps={{ test: { waitState: 'idle', answer: null, onWait: noop, testing: false, testResult: null, onTest: noop } }} setup={{ confirmed: {}, governed: { answer: { seen: true } } }} />),
  plain: W(<FirstAgentView keys={fresh} tokens={[]} lastSeen={null} view={null} onOpen={noop} stepProps={{}} />),
}
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map()
global.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x', origin: 'http://x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    const opts = (html, id) => [...html.match(new RegExp('<select[^>]*data-testid="' + id + '"[^>]*>([\\s\\S]*?)</select>'))[1].matchAll(/<option[^>]*value="([^"]*)"/g)].map(m => m[1])

    // every fixed-set field is a select, options exactly the API's
    assert.match(h.mode, /<select[^>]*id="setup-mode"[^>]*data-testid="setup-mode-select"|<select[^>]*data-testid="setup-mode-select"/)
    assert.deepEqual(opts(h.mode, 'setup-mode-select'), ['zeta', 'omega', 'sigma'])
    assert.deepEqual(opts(h.preset, 'setup-preset-select'), ['alpha', 'beta'])
    assert.deepEqual(opts(h.adopters, 'setup-adopter-mode'), ['omega', 'zeta'])
    assert.ok(!/<input[^>]*type="text"/.test(h.mode + h.preset + h.adopters), 'no free-text field for a fixed set')
    assert.ok(h.mode.includes('for="setup-mode"') && h.preset.includes('for="setup-preset-select"') && h.adopters.includes('for="setup-adopter-mode"'), 'each select has a label')
    // save is off until the draft differs; a draft enables it; env lock disables the select; restart note
    assert.match(h.mode, /<button[^>]*disabled=""[^>]*data-testid="setup-mode-save"/)
    assert.doesNotMatch(h.modeDraft, /<button[^>]*disabled=""[^>]*data-testid="setup-mode-save"/)
    assert.match(h.modeLocked, /<select[^>]*disabled=""/)
    assert.ok(h.modeLocked.includes('An environment variable sets it'))
    assert.ok(h.modeRestart.includes('A restart applies the change.') && !h.mode.includes('A restart applies'))
    // preset: diff lists the registry change; apply needs a plan for that preset
    assert.match(h.preset, /<button[^>]*disabled=""[^>]*data-testid="setup-preset-apply"/)
    assert.ok(h.presetPlan.includes('CC_DEPLOYMENT_MODE') && h.presetPlan.includes('zeta to omega') && h.presetPlan.includes('governance: observe'))
    assert.doesNotMatch(h.presetPlan, /<button[^>]*disabled=""[^>]*data-testid="setup-preset-apply"/)
    // adopters: the exact command; queued and unsupported rows have none; remote install says detection is not shown
    assert.ok(h.adopters.includes('aq adopt apply claude-code --mode zeta --yes'))
    assert.ok(h.adopters.includes('queued') && h.adopters.includes('not for zeta') && h.adopters.includes('routed'))
    assert.equal(h.adopters.split('data-testid="setup-adopter-command"').length - 1, 1)
    assert.ok(h.adoptersRemote.includes('not on your machine') && !h.adopters.includes('not on your machine'))
    // the live panel
    assert.ok(h.waiting.includes('governed: not yet') && !h.waiting.includes('governed: yes'))
    assert.ok(h.governed.includes('governed: yes') && h.governed.includes('/v1/messages'))
    // plain words
    assert.ok(h.words[0].includes('a, b') && h.words[1].includes('environment variable') && h.words[2].includes('administrator') && !/500|undefined/.test(h.words[3]))
    assert.ok(h.forbidden.includes('Ask an administrator'))
    // wizard: six steps for an administrator with mode and adopters first, both skippable; four for anyone else
    assert.ok(h.wizard.includes('Step 1 of 6') && h.wizard.includes('data-testid="first-agent-mode"'))
    for (const n of ['Mode', 'Adopters', 'Provider key', 'Workspace token', 'Connect your agent', 'Test it']) assert.ok(h.wizard.includes(n), n)
    assert.ok(h.wizard.includes('data-testid="first-agent-mode-skip"') && h.wizard.includes('data-testid="first-agent-mode-confirm"'))
    assert.ok(h.wizardAdopters.includes('Step 2 of 6') && h.wizardAdopters.includes('data-testid="first-agent-adopters-skip"'))
    assert.match(h.wizardAdopters, /data-step="mode" data-status="done"/)
    assert.ok(h.wizardTest.includes('governed: yes'))
    assert.ok(h.plain.includes('Step 1 of 4') && !h.plain.includes('data-step="mode"') && !h.plain.includes('governed:'))
    // no secret-looking text anywhere
    assert.ok(!/sk-|ccwt_/.test(JSON.stringify(h)))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
