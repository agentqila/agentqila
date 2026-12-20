import test from 'node:test'
import assert from 'node:assert/strict'
import { setScopeSidebarActive, isScopeSidebarActive, requestScope } from './scopeSidebarActive.js'

test('the sidebar flag is off until a tree sidebar sets it, and off again when it goes', () => {
  assert.equal(isScopeSidebarActive(), false)
  setScopeSidebarActive(true); assert.equal(isScopeSidebarActive(), true)
  setScopeSidebarActive(false); assert.equal(isScopeSidebarActive(), false)
})
test('requestScope does not throw with no subscribers', () => { requestScope('eng-prod'); requestScope('') })
