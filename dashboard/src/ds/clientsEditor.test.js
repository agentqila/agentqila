// Models of the Clients & routing editor (docs/handoff/clients-editor): form <-> table, list, diff, Save reasons, issue
// sentences, the match result and the after-save sentence.
import test from 'node:test'
import assert from 'node:assert/strict'
import { formFromProfile, profileFromForm, withProfile, withoutProfile, profileList, diffView, saveBlock, issueSentence,
  idProblem, addToken, matchView, proxyAfterSave, RESTART_NOTE, FIELDS, backupLabel, DASH } from './clientsEditor.js'

const CODEX = { agents: { max_depth: 0, may_be_called_by: [], may_call: [], peers: { allow: [], reach: 'none' }, reach: 'none' },
  auth: 'passthrough', content_storage: true, debug_logs: true, id: 'codex', level: 'O0',
  match: { routes: ['/v1/responses'], user_agent: ['codex'] }, mcp: { mode: 'deny', servers: [] }, prompt_scoring: 'workspace',
  tools: { additional_tools: 'gate', allow: [], mode: 'gate' }, upstream: 'openai' }

test('form <-> file object round trip keeps every enforced field and drops the id', () => {
  const f = formFromProfile(CODEX)
  assert.equal(f.level, 'O0'); assert.deepEqual(f.routes, ['/v1/responses']); assert.equal(f.tools_mode, 'gate')
  const o = profileFromForm(f)
  const { id, ...want } = CODEX
  assert.equal(o.id, undefined)
  assert.deepEqual(JSON.parse(JSON.stringify(o)), JSON.parse(JSON.stringify(want)))
  assert.equal(profileFromForm({ ...f, upstream: ' ', auth: '' }).upstream, null)
  assert.equal(profileFromForm(f, true).match, undefined)
  assert.equal(formFromProfile({ prompt_scoring: true }).prompt_scoring, 'on')
  // a profile without a level edits as Light (O1), what the built-ins use (diagnosis 2026-12-14, fix round 1)
  assert.equal(formFromProfile(null).level, 'O1')
})

test('add, edit, delete and reset change only the one profile', () => {
  const t0 = { clients: { aider: { level: 'O1' } } }
  const t1 = withProfile(t0, 'codex', { level: 'O2' })
  assert.deepEqual(Object.keys(t1.clients).sort(), ['aider', 'codex'])
  assert.deepEqual(t0, { clients: { aider: { level: 'O1' } } })  // not mutated
  assert.deepEqual(withoutProfile(t1, 'codex'), t0)
  assert.deepEqual(withoutProfile(t0, 'aider'), {})
  const d = withProfile({}, 'default', { level: 'O0' })
  assert.deepEqual(d, { default_client: { level: 'O0' } })
  assert.deepEqual(withoutProfile(d, 'default'), {})
})

test('profile list: built-ins first, override and file kinds, delete only for file profiles', () => {
  const cfg = { built_in: ['claude_code', 'codex'], content: { clients: { codex: {}, aider: {} } },
    effective: { clients: { aider: {}, claude_code: {}, codex: CODEX }, default_client: {} } }
  const rows = profileList(cfg)
  assert.deepEqual(rows.map((r) => [r.id, r.kind, r.canDelete, r.canReset]), [
    ['claude_code', 'built_in', false, false], ['codex', 'override', false, true], ['aider', 'file', true, false],
    ['default', 'default', false, false]])
  assert.deepEqual(profileList(null), [])
})

test('diff shows old and new of the changed profile only', () => {
  const d = diffView({ clients: { a: { level: 'O1' } } }, { clients: { a: { level: 'O2' } } }, 'a')
  assert.equal(d.changed, true); assert.match(d.old, /O1/); assert.match(d.new, /O2/)
  assert.equal(diffView({}, { clients: { b: {} } }, 'b').old, '(none)')
  assert.equal(diffView({ clients: { a: {} } }, { clients: { a: {} } }, 'a').changed, false)
})

test('Save says why it is off', () => {
  const ok = { canConfig: true, envFileInUse: false, validation: { ok: true }, saving: false, changed: true }
  assert.equal(saveBlock(ok), '')
  assert.match(saveBlock({ ...ok, canConfig: false }), /config privilege/)
  assert.match(saveBlock({ ...ok, envFileInUse: true }), /CC_CLIENTS_FILE/)
  assert.match(saveBlock({ ...ok, validation: { ok: false } }), /not valid/)
  assert.match(saveBlock({ ...ok, saving: true }), /Saving/)
  assert.match(saveBlock({ ...ok, changed: false }), /Nothing changed/)
})

test('issue codes read as sentences, unknown codes are named', () => {
  assert.match(issueSentence({ code: 'secret_in_profile', client: 'aider', field: 'auth' }), /^Profile aider .*credential.*\(field auth\)\.$/)
  assert.match(issueSentence({ code: 'zzz' }), /^The table was refused \(zzz\)\.$/)
})

test('ids and tokens', () => {
  assert.equal(idProblem('aider', ['codex']), '')
  assert.match(idProblem('Aider', []), /lowercase/)
  assert.match(idProblem('default', []), /reserved/)
  assert.match(idProblem('codex', ['codex']), /already/)
  assert.deepEqual(addToken(['a'], ' b '), ['a', 'b']); assert.deepEqual(addToken(['a'], 'a'), ['a']); assert.deepEqual(addToken(['a'], ' '), ['a'])
})

test('match result: profile, why, settings; non-profile routes and dashes', () => {
  const m = matchView({ applies: true, client: 'claude_code', matched_by: 'user_agent', profile: { level: 'O2', content_storage: true } })
  assert.equal(m.id, 'claude_code'); assert.match(m.why, /User-Agent token matched/)
  assert.deepEqual(m.rows.find((r) => r[0] === 'Upstream'), ['Upstream', DASH])
  assert.match(matchView({ applies: false, route: '/v1/chat/completions' }).why, /only/)
  assert.match(matchView({ applies: true, client: 'default', matched_by: 'default', default_applied: false, profile: {} }).why, /global behaviour/)
  assert.equal(matchView(null), null)
})

test('after save: same table, the restart note, unknown', () => {
  assert.match(proxyAfterSave({ table: { matches_proxy: true } }), /in force/)
  assert.ok(proxyAfterSave({ table: { matches_proxy: false } }).includes(RESTART_NOTE))
  assert.match(proxyAfterSave(null), /not known/)
})

test('every field has help; closed lists name an API list and copy none', () => {
  for (const f of FIELDS) assert.ok(f.help && f.help.length > 20, f.key)
  for (const f of FIELDS) assert.equal(f.options, undefined, f.key)
  assert.equal(FIELDS.find((f) => f.key === 'level').opt, 'level')
  assert.equal(backupLabel({ at: 0 }), '1970-01-01 00:00:00 UTC'); assert.equal(backupLabel({}), DASH)
})


// ---- protection (plan 2026-11-10-client-profile-protection) ----
import { PROTECTION_FIELDS, protectionFromForm, protectionImpact, protectionSources, protectionSummary, protectionRows, captureRows,
  fieldRows, routeRows, upstreamRows, authMode, authRows, suggestions } from './clientsEditor.js'
// What GET /api/connect/clients/config sends as `options` (from cc-policy clients::field_options).
const OPTS = { level: ['O0', 'O1', 'O2', 'O3'], prompt_scoring: ['off', 'workspace', 'on'], tools_mode: ['gate', 'deny_all'],
  tools_additional: ['gate', 'deny_all'], mcp_mode: ['deny', 'allow_listed'], agents_reach: ['none', 'listed', 'all'],
  peers_reach: ['none', 'listed', 'all'], max_depth: [0, 1, 2, 3], auth: ['passthrough', 'proxy_key'], auth_ref_prefix: 'ref:',
  routes: ['/v1/messages', '/v1/responses'],
  protection: { privacy_mode: ['standard', 'encrypted', 'sealed'], content_storage: ['on', 'off'], debug_logs: ['on', 'off'],
    workflow_capture: ['off', 'metadata', 'content'] } }

test('protection: inherit by default, round trip, and the object is left out when nothing is set', () => {
  const f = formFromProfile(CODEX)
  assert.equal(f.prot_privacy_mode, ''); assert.equal(f.prot_content_storage, ''); assert.equal(f.prot_debug_logs, '')
  assert.equal(profileFromForm(f).protection, undefined)
  const g = { ...f, prot_content_storage: 'off' }
  assert.deepEqual(profileFromForm(g).protection, { content_storage: 'off' })
  const back = formFromProfile({ ...CODEX, protection: { privacy_mode: 'sealed', content_storage: 'off' } })
  assert.equal(back.prot_content_storage, 'off'); assert.equal(back.prot_debug_logs, '')
})

test('protection: privacy mode is editable, stricter values only, and round trips', () => {
  assert.ok(PROTECTION_FIELDS.some((p) => p.key === 'privacy_mode'))
  for (const pm of ['encrypted', 'sealed']) {
    const f = formFromProfile({ ...CODEX, protection: { privacy_mode: pm, debug_logs: 'off' } })
    assert.equal(f.prot_privacy_mode, pm)
    assert.deepEqual(profileFromForm({ ...f, prot_debug_logs: '' }).protection, { privacy_mode: pm })
    assert.deepEqual(profileFromForm({ ...f, prot_privacy_mode: '' }).protection, { debug_logs: 'off' })
  }
  // a hand-edited loosest value is kept as written (never silently dropped)
  const std = formFromProfile({ ...CODEX, protection: { privacy_mode: 'standard' } })
  assert.equal(std.prot_privacy_mode, 'standard'); assert.deepEqual(profileFromForm(std).protection, { privacy_mode: 'standard' })
})

test('protection: only stricter values are offered, a saved loosest one stays shown', () => {
  for (const p of PROTECTION_FIELDS) {
    assert.ok(p.help.length > 20)
    const vals = protectionRows(p, OPTS, '').map((r) => r.value)
    assert.ok(vals[0] === '' && !vals.includes('standard') && !vals.includes('on'), p.key)
  }
  assert.deepEqual(protectionRows(PROTECTION_FIELDS[0], OPTS, '').map((r) => r.value), ['', 'encrypted', 'sealed'])
  assert.deepEqual(PROTECTION_FIELDS.map((p) => p.key), ['privacy_mode', 'content_storage', 'debug_logs'])
  // a hand-edited loosest flag is kept and shown selected, not flagged unknown (it is a known value)
  const f = formFromProfile({ ...CODEX, protection: { debug_logs: 'on' } })
  assert.equal(f.prot_debug_logs, 'on')
  assert.deepEqual(profileFromForm(f).protection, { debug_logs: 'on' })
  const rows = protectionRows(PROTECTION_FIELDS[2], OPTS, 'on')
  assert.ok(rows.some((r) => r.value === 'on' && !r.unknown))
  assert.deepEqual(protectionFromForm({ prot_content_storage: 'off', prot_debug_logs: '' }), { content_storage: 'off' })
})

test('protection: a save that newly tightens asks for confirmation, an unchanged one does not', () => {
  const t0 = { clients: { codex: { level: 'O0' } } }
  const t1 = withProfile(t0, 'codex', { level: 'O0', protection: { content_storage: 'off', privacy_mode: 'sealed' } })
  const s = protectionImpact(t0, t1, 'codex')
  assert.ok(s.includes('privacy mode sealed') && s.includes('content storage off') && s.includes('Requests already stored are not changed'))
  assert.equal(protectionImpact(t1, t1, 'codex'), '')
  assert.equal(protectionImpact(t1, withProfile(t1, 'codex', { level: 'O1', protection: { content_storage: 'off', privacy_mode: 'sealed' } }), 'codex'), '')
  assert.equal(protectionImpact(t1, t0, 'codex'), '')  // removing a tightening has nothing to confirm here
})

test('protection: the source line names the level that binds', () => {
  const view = { clients: { codex: {

    content_storage: { effective: 'off', source: 'client_profile', raised: false, client_profile: 'off' },
    debug_logs: { effective: 'off', source: 'this_workspace', raised: true, client_profile: 'off' },
    privacy_mode: { effective: 'sealed', source: 'install_floor', raised: false, client_profile: null } } } }
  const lines = protectionSources(view, 'codex', { content_storage: 'off', debug_logs: 'off' })
  const by = Object.fromEntries(lines.map((l) => [l.key, l.text]))
  assert.equal(by.content_storage, 'Runs under off: set by this client profile.')
  assert.ok(by.debug_logs.includes('this workspace is stricter') || by.debug_logs.includes('this workspace'))
  assert.equal(by.privacy_mode, 'Runs under sealed: from the install floor; this profile sets nothing.')
  // no database: the value only
  assert.equal(protectionSources(null, 'codex', { content_storage: 'off' }).find((l) => l.key === 'content_storage').text, 'This profile asks for off.')
  assert.equal(protectionSources(null, 'codex', {}).find((l) => l.key === 'debug_logs').text, 'This profile sets nothing: it inherits.')
})

test('protection: list summary and the issue sentence', () => {
  assert.equal(protectionSummary({}), DASH)
  assert.equal(protectionSummary({ protection: { content_storage: 'off', privacy_mode: 'sealed' } }), 'store off · sealed')
  // workflow capture is part of the summary, so a profile with capture on never reads as "—"
  assert.equal(protectionSummary({ protection: { workflow_capture: 'metadata' } }), 'capture metadata')
  assert.equal(protectionSummary({ protection: { workflow_capture: 'off' } }), DASH)
  assert.equal(protectionSummary({ protection: { content_storage: 'off', privacy_mode: 'encrypted', workflow_capture: 'metadata' } }), 'store off · encrypted · capture metadata')
  assert.ok(issueSentence({ code: 'bad_protection', client: 'codex', field: 'privacy_mode' }).includes('standard, encrypted or sealed'))
})

test('workflow capture round-trips off / metadata / content; off is left out of the file', () => {
  assert.equal(formFromProfile(CODEX).prot_workflow_capture, 'off')
  assert.equal(profileFromForm(formFromProfile(CODEX)).protection, undefined)
  for (const m of ['metadata', 'content']) {
    const f = formFromProfile({ ...CODEX, protection: { workflow_capture: m } })
    assert.equal(f.prot_workflow_capture, m)
    assert.deepEqual(profileFromForm(f).protection, { workflow_capture: m })
  }
  // an unknown saved value is kept, shown selected and flagged, and written back unchanged
  const b = formFromProfile({ ...CODEX, protection: { workflow_capture: 'bogus' } })
  assert.equal(b.prot_workflow_capture, 'bogus')
  assert.deepEqual(profileFromForm(b).protection, { workflow_capture: 'bogus' })
  assert.ok(captureRows(OPTS, 'bogus', false).some((r) => r.value === 'bogus' && r.unknown))
})

// ---- enumerated inputs (plan 2026-11-12): lists from the API, unknown values kept and flagged ----
test('closed-list fields take their rows from the API options; an unknown saved value is flagged and kept', () => {
  const level = FIELDS.find((f) => f.key === 'level')
  assert.deepEqual(fieldRows(level, OPTS, 'O2').map((r) => r.value), ['O0', 'O1', 'O2', 'O3'])
  const odd = fieldRows(level, OPTS, 'O9')
  assert.deepEqual(odd.map((r) => [r.value, r.unknown]).at(-1), ['O9', true])
  assert.equal(fieldRows(level, {}, 'O1').length, 1)  // no list from the API: only the saved value
  const f = { ...formFromProfile(CODEX), level: 'O9', tools_mode: 'weird' }
  const back = profileFromForm(f)
  assert.equal(back.level, 'O9'); assert.equal(back.tools.mode, 'weird')
})

test('Sealed disables workflow capture content with the reason', () => {
  const rows = captureRows(OPTS, 'off', true)
  const c = rows.find((r) => r.value === 'content')
  assert.ok(c.disabled && c.reason === 'not available under Sealed')
  assert.ok(!captureRows(OPTS, 'off', false).find((r) => r.value === 'content').disabled)
  // a saved content value under Sealed stays selectable as saved (the validator refuses it)
  assert.ok(!captureRows(OPTS, 'content', true).find((r) => r.value === 'content').disabled)
})

test('routes are a multi-select of the proxy routes plus custom ones; upstream and auth are selects', () => {
  const r = routeRows(OPTS, ['/v1/messages', '/custom'])
  assert.deepEqual(r.map((x) => [x.value, x.checked, x.custom]), [['/v1/messages', true, false], ['/v1/responses', false, false], ['/custom', true, true]])
  const up = upstreamRows([{ id: 'anthropic', family: 'anthropic', enabled: true }, { id: 'old', family: 'openai_chat', enabled: false }], 'gone')
  assert.deepEqual(up.map((x) => x.value), ['', 'anthropic', 'old', 'gone'])
  assert.ok(up.find((x) => x.value === 'old').disabled && up.find((x) => x.value === 'old').reason === 'disabled')
  assert.ok(up.find((x) => x.value === 'gone').unknown)
  assert.equal(authMode('ref:team'), 'ref')
  assert.deepEqual(authRows(OPTS, 'ref:team').map((x) => x.value), ['', 'passthrough', 'proxy_key', 'ref'])
  assert.ok(authRows(OPTS, 'weird').find((x) => x.value === 'weird').unknown)
  assert.deepEqual(suggestions(FIELDS.find((f) => f.key === 'may_call'), { effective: { clients: { a: {}, b: {} } } }, 'a'), ['b'])
})

test('simplified page: settings summary, file line wording, groups and the Advanced non-default count', async () => {
  const m = await import('./clientsEditor.js')
  assert.equal(m.settingsSummary({ level: 'O2', protection: { content_storage: 'off', privacy_mode: 'encrypted', workflow_capture: 'metadata' } }, 'O2'),
    'O2 · store off · encrypted · capture metadata')
  assert.equal(m.settingsSummary({ level: 'O1' }), 'O1')
  // (with CC_CLIENTS_FILE) only when the variable is really in use; a managed file says where it is saved
  const managed = m.fileLine({ env_file_in_use: false, exists: true, file_name: 'clients.json' })
  assert.equal(managed, 'Saved in clients.json.'); assert.ok(!managed.includes('CC_CLIENTS_FILE'))
  assert.ok(!m.fileLine({ env_file_in_use: false, exists: false }).includes('CC_CLIENTS_FILE'))
  assert.match(m.fileLine({ env_file_in_use: true, file_name: 'c.yaml' }), /c\.yaml \(with CC_CLIENTS_FILE\)/)
  // every field sits in exactly one group
  const all = [...m.GROUPS.basics, ...m.GROUPS.privacy, ...m.GROUPS.advanced]
  assert.equal(new Set(all).size, all.length)
  assert.deepEqual([...all].sort(), m.FIELDS.map((f) => f.key).sort())
  assert.deepEqual(m.GROUPS.basics, ['upstream', 'level', 'routes', 'user_agent'])
  assert.equal(m.advancedChanges(m.formFromProfile({})), 0)
  assert.equal(m.advancedChanges(m.formFromProfile({ tools: { mode: 'gate' }, mcp: { mode: 'allow_listed' }, auth: 'passthrough' })), 3)
})

test('Add provider from a client: after the save the new provider is preselected in Sends to', async () => {
  const m = await import('./clientsEditor.js')
  const form = m.formFromProfile({ upstream: 'anthropic' })
  assert.equal(m.afterProviderSave(form, { id: '', isNew: true }, 'fresh').upstream, 'fresh')
  assert.equal(m.afterProviderSave(form, { id: 'anthropic', isNew: false }, 'anthropic').upstream, 'anthropic')
  assert.equal(m.afterProviderSave(form, { id: 'anthropic', isNew: false }, null).upstream, 'anthropic')
  assert.equal(m.PROTECTION_FIELDS.length > 0, true)
})

test('unknown items: a select from the API options with a Built-in default row, kept out of the file when unset', async () => {
  const m = await import('./clientsEditor.js')
  const f = m.FIELDS.find((x) => x.key === 'unknown_items')
  assert.equal(f.kind, 'select'); assert.equal(f.opt, 'unknown_items')
  assert.ok(m.GROUPS.advanced.includes('unknown_items'))
  const rows = m.fieldRows(f, { unknown_items: ['refuse', 'scan_and_forward'] }, '')
  assert.deepEqual(rows.map((r) => r.value), ['', 'refuse', 'scan_and_forward'])
  assert.equal(m.fieldRows(f, { unknown_items: ['refuse'] }, 'open').at(-1).unknown, true)  // a saved unknown value is kept, flagged
  assert.equal(formFromProfile(CODEX).unknown_items, '')
  assert.equal(profileFromForm(formFromProfile(CODEX)).unknown_items, undefined)
  assert.equal(profileFromForm({ ...formFromProfile(CODEX), unknown_items: 'refuse' }).unknown_items, 'refuse')
  assert.equal(m.settingsSummary({ level: 'O0', unknown_items_effective: 'scan_and_forward' }), 'O0 · unknown items scan_and_forward')
  assert.equal(m.settingsSummary({ level: 'O0', unknown_items_effective: 'refuse' }), 'O0')
})

test('profileLabel: a built-in label from the core options, nothing for other ids', async () => {
  const { profileLabel } = await import('./clientsEditor.js')
  const cfg = { options: { builtin_labels: { claude_code: 'Claude Code', codex: 'Codex', embedded_sdk: 'Embedded SDK' } } }
  assert.equal(profileLabel(cfg, 'embedded_sdk'), 'Embedded SDK')
  assert.equal(profileLabel(cfg, 'aider'), '')
  assert.equal(profileLabel(null, 'embedded_sdk'), '')
})
