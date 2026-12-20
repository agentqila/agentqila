import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { OBSERVED_ONLY_LABEL, OBSERVED_ONLY_TIP, OBSERVE_ONLY_REASON, isObservedOnly } from './observedOnly.js'
import { reasonText } from './capabilityCoverageView.js'

const dash = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(dash, 'package.json'))

const TIP = 'Seen after the fact from AWS traces or OpenTelemetry. AgentQila did not sit in front of these model calls, so it could not block, redact or compress them. Tool calls checked from your Bedrock action-group Lambda were governed.'

test('fixed wording', () => {
  assert.equal(OBSERVED_ONLY_LABEL, 'Observed only')
  assert.equal(OBSERVED_ONLY_TIP, TIP)
  assert.equal(OBSERVE_ONLY_REASON, 'Observe-only source: model calls run outside AgentQila and cannot be blocked, redacted or compressed.')
  for (const a of ['data_guard', 'compression', 'tool_governance']) assert.equal(reasonText('observe_only', a), OBSERVE_ONLY_REASON)
})

test('which rows are observed only', () => {
  assert.ok(isObservedOnly({ observe_only: true }) && isObservedOnly({ mode: 'observe_only' }))
  assert.ok(isObservedOnly({ client: 'bedrock_agent' }) && isObservedOnly({ client: 'otlp:support' }))
  assert.ok(!isObservedOnly({ client: 'claude_code' }) && !isObservedOnly({ observe_only: false, mode: 'proxy' }) && !isObservedOnly(null))
})

test('the badge reads Observed only with the exact tooltip, and nothing for other rows', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-obs-'))
  try {
    const src = join(dash, 'src', 'components', 'ds', 'ObservedOnlyBadge.jsx').split(String.fromCharCode(92)).join('/')
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import {renderToString} from 'react-dom/server'
import B from ${JSON.stringify(src)}
console.log('@@'+JSON.stringify({yes: renderToString(<B of={{client:'otlp:svc'}} />), no: renderToString(<B of={{client:'claude_code'}} />)}))`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'),
      platform: 'node', format: 'cjs', jsx: 'automatic', logLevel: 'error', nodePaths: [join(dash, 'node_modules')] })
    const out = JSON.parse(execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8' }).split('@@').pop())
    assert.ok(out.yes.includes('>Observed only<'))
    assert.ok(out.yes.includes(`title="${TIP}"`))
    assert.equal(out.no, '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
