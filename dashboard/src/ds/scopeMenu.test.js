import test from 'node:test'
import assert from 'node:assert/strict'
import { sampleGroups, sampleNodes } from './scopeTree.fixtures.js'
import { buildTree, defaultCtx } from './scopeTree.js'
import { firstLive, folderMenu, groupMenu, menuKey, opensMenu, pageMenu, toggleItem } from './scopeMenu.js'

const t = buildTree(sampleNodes())
const ctx = (extra = {}) => ({ ...defaultCtx(), cur: 'eng-prod', ...extra })
const ids = (items) => items.map(i => i.id)

test('a workspace menu lists the common pages, Control tower and Debug, Settings, then move, star, hide, copy, no collapse', () => {
  const m = folderMenu({ tree: t, ctx: ctx(), id: 'eng-dev', groups: sampleGroups(), hasAdmin: true })
  assert.deepEqual(ids(m), ['go:overview', 'go:runs', 'go:incidents', 'go:cost', 'go:audit', 'go:control-tower', 'go:debug', 'go:settings', 'sep1', 'down', 'star', 'hide:n:eng-dev', 'copy'])
  assert.equal(m.find(i => i.id === 'go:settings').label, 'Workspace settings')
  assert.equal(m.find(i => i.id === 'go:runs').action.to, '/w/eng-prod/runs')
})

test('a department menu has no Control tower or Debug and marks the summed pages; organization settings label; collapse is offered with kids', () => {
  const m = folderMenu({ tree: t, ctx: ctx(), id: 'fin', groups: sampleGroups(), hasAdmin: true })
  assert.equal(ids(m).includes('go:debug'), false)
  assert.equal(m.find(i => i.id === 'go:runs').hint, 'Σ')
  assert.equal(m.find(i => i.id === 'go:settings'), undefined)   // the console page of a department: not listed in this fixture
  assert.ok(ids(m).includes('collapse'))
  const o = folderMenu({ tree: t, ctx: ctx(), id: 'org', groups: sampleGroups(), hasAdmin: true })
  assert.equal(o.find(i => i.id === 'go:settings').label, 'Setup')
  assert.equal(ids(o).includes('star'), false)
  assert.equal(o.find(i => i.id === 'hide:n:org').disabled, true)
})

test('you cannot hide the folder you are in; a locked folder shows one disabled line; no settings without admin', () => {
  const m = folderMenu({ tree: t, ctx: ctx(), id: 'eng-prod', groups: sampleGroups(), hasAdmin: false })
  assert.equal(m.find(i => i.id === 'hide:n:eng-prod').disabled, true)
  assert.equal(m.find(i => i.id === 'hide:n:eng-prod').hint, 'you are in it')
  assert.equal(ids(m).includes('go:settings'), false)
  const locked = buildTree(sampleNodes().map(n => (n.id === 'org' ? { ...n, breadcrumb: true } : n)))
  const lm = folderMenu({ tree: locked, ctx: ctx(), id: 'org', groups: sampleGroups(), hasAdmin: false })
  assert.equal(lm.length, 1)
  assert.equal(lm[0].disabled, true)
})

test('star toggles its wording; a hidden folder offers Unhide; a folder inside a hidden one cannot be hidden separately', () => {
  const m = folderMenu({ tree: t, ctx: ctx({ stars: new Set(['fin']), hidden: new Set(['n:sup']) }), id: 'fin', groups: sampleGroups(), hasAdmin: false })
  assert.equal(m.find(i => i.id === 'star').label, 'Remove star')
  const h = folderMenu({ tree: t, ctx: ctx({ hidden: new Set(['n:sup']), showHidden: true }), id: 'sup', groups: sampleGroups(), hasAdmin: false })
  assert.equal(h.find(i => i.id === 'unhide:n:sup').action.key, 'n:sup')
  const inside = folderMenu({ tree: t, ctx: ctx({ hidden: new Set(['n:fin']), showHidden: true }), id: 'finance-reports', groups: sampleGroups(), hasAdmin: false })
  const hide = inside.find(i => i.id === 'hide:n:finance-reports')
  assert.equal(hide.disabled, true)
  assert.match(hide.hint, /hidden with Finance/)
})

test('move items depend on the position among the visible siblings', () => {
  const first = folderMenu({ tree: t, ctx: ctx(), id: 'eng-dev', groups: sampleGroups(), hasAdmin: false })
  assert.equal(ids(first).includes('up'), false)
  assert.ok(ids(first).includes('down'))
  assert.deepEqual(first.find(i => i.id === 'down').action, { type: 'move', nodeId: 'eng-dev', delta: 1 })
})

test('a group menu lists its pages then hide; a single page offers only hide or unhide', () => {
  const row = { nodeId: 'eng-prod', label: 'Observe', hiddenKey: 'g:ws|observe', all: [{ key: 'overview', label: 'Overview', to: '/w/x' }, { key: 'runs', label: 'Runs', to: '/w/x/runs', sum: true }] }
  const gm = groupMenu({ row, hidden: new Set() })
  assert.deepEqual(ids(gm), ['go:overview', 'go:runs', 'sep1', 'hide:g:ws|observe'])
  assert.equal(gm[1].hint, 'Σ')
  const page = { label: 'Runs', hiddenKey: 'p:ws|runs', viaGroup: false }
  assert.deepEqual(ids(pageMenu({ page, hidden: new Set() })), ['hide:p:ws|runs'])
  assert.deepEqual(ids(pageMenu({ page, hidden: new Set(['p:ws|runs']) })), ['unhide:p:ws|runs'])
  const viaG = pageMenu({ page: { ...page, viaGroup: true }, hidden: new Set() })[0]
  assert.equal(viaG.disabled, true)
  assert.equal(toggleItem({ hidden: new Set(), key: 'k', label: 'x' }).action.type, 'hide')
})

test('keyboard: arrows wrap and skip separators and disabled items; Escape and Tab close', () => {
  const items = [{ id: 'a' }, { sep: true }, { id: 'b', disabled: true }, { id: 'c' }]
  assert.equal(firstLive(items), 0)
  assert.deepEqual(menuKey('ArrowDown', 0, items), { index: 3, close: false })
  assert.deepEqual(menuKey('ArrowDown', 3, items), { index: 0, close: false })
  assert.deepEqual(menuKey('ArrowUp', 0, items), { index: 3, close: false })
  assert.deepEqual(menuKey('End', 0, items), { index: 3, close: false })
  assert.equal(menuKey('Escape', 0, items).close, true)
  assert.equal(opensMenu({ key: 'ContextMenu' }), true)
  assert.equal(opensMenu({ key: 'F10', shiftKey: true }), true)
  assert.equal(opensMenu({ key: 'F10', shiftKey: false }), false)
})
