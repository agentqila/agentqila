import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import {
  accessRows, failureWords, formatWhen, identityChanged, initials, landingPath, myRecentActions, passwordFormProblem, peoplePath,
  landingTarget, prefsChanged, ruleRows, shownName,
} from './profile.js'
import { legacyRedirect } from '../shell.js'

const SRC = fileURLToPath(new URL('..', import.meta.url))
const read = (p) => readFileSync(new URL(p, new URL('..', import.meta.url)), 'utf8')

test('initials and shown name: display name first, else username', () => {
  assert.equal(initials({ username: 'admin' }), 'AD')
  assert.equal(initials({ username: 'a', display_name: 'Ada Lovelace' }), 'AL')
  assert.equal(initials({ username: 'ann.lee' }), 'AL')
  assert.equal(initials(null), 'U')
  assert.equal(shownName({ username: 'x', display_name: 'Ex' }), 'Ex')
  assert.equal(shownName({ username: 'x' }), 'x')
})

test('only changed fields are sent', () => {
  const saved = { theme: 'system', ui_mode: 'default', landing_page: 'overview' }
  assert.deepEqual(prefsChanged(saved, { ...saved, theme: 'light' }), { theme: 'light' })
  assert.deepEqual(prefsChanged(saved, saved), {})
  assert.deepEqual(identityChanged({ display_name: 'A', email: '' }, { display_name: 'A', email: 'a@b.co' }), { email: 'a@b.co' })
  assert.deepEqual(identityChanged({ display_name: 'A' }, { display_name: 'A', email: '' }), {})
})

test('password rules come from the server; the broken ones are marked', () => {
  const rules = [{ id: 'too_short', label: 'At least 12' }, { id: 'repeated', label: 'Not repeated' }]
  assert.deepEqual(ruleRows(rules, ['too_short']).map(r => r.broken), [true, false])
  assert.deepEqual(ruleRows(rules, undefined).map(r => r.broken), [false, false])
  assert.deepEqual(ruleRows(undefined, []), [])
})

test('the form checks only what the client can know', () => {
  assert.match(passwordFormProblem({ current: '', next: 'x', confirm: 'x' }), /current/)
  assert.match(passwordFormProblem({ current: 'a', next: '', confirm: '' }), /new password/)
  assert.match(passwordFormProblem({ current: 'a', next: 'b', confirm: 'c' }), /differ/)
  assert.equal(passwordFormProblem({ current: 'a', next: 'b', confirm: 'b' }), '')
})

test('failure words never echo input and name the real cause', () => {
  assert.match(failureWords(429, {}), /Wait a minute/)
  assert.match(failureWords(403, { error: 'current_password_wrong' }), /current password/)
  assert.match(failureWords(422, { error: 'weak_password', broken: ['too_short'] }), /rules/)
  assert.equal(failureWords(422, { error: 'invalid', fields: { theme: 'theme: not one of the offered options' } }), 'theme: not one of the offered options')
  assert.match(failureWords(404, { error: 'no_profile' }), /no profile/)
  assert.match(failureWords(503, {}), /Nothing was changed/)
  assert.match(failureWords(500, null), /\(500\)/)
})

test('times follow the time zone and date format', () => {
  const t = Date.UTC(2026, 10, 21, 23, 30) / 1000  // 2026-11-21 23:30 UTC
  assert.equal(formatWhen(t, { time_zone: 'UTC', date_format: 'iso' }), '2026-11-21 23:30')
  assert.equal(formatWhen(t, { time_zone: 'UTC', date_format: 'dmy' }), '21/11/2026 23:30')
  assert.equal(formatWhen(t, { time_zone: 'UTC', date_format: 'mdy' }), '11/21/2026 23:30')
  assert.equal(formatWhen(t, { time_zone: 'Asia/Tokyo', date_format: 'iso' }), '2026-11-22 08:30')
  assert.ok(formatWhen(t, {}).length > 6)
  assert.equal(formatWhen(0, {}), '')
  assert.equal(formatWhen(t, { time_zone: 'Not/AZone', date_format: 'iso' }).startsWith('2026-11-21T'), true)  // a bad zone falls back, never throws
})

test('landing page: from the API list; opens once, only from the front page', () => {
  const options = { landing_page: { options: [{ value: 'overview', path: '/' }, { value: 'runs', path: '/runs' }] } }
  assert.equal(landingPath(options, 'runs'), '/runs')
  assert.equal(landingPath(options, 'nope'), '/')
  const profile = { preferences: { landing_page: 'runs' }, options }
  assert.equal(landingTarget(profile, '/'), '/runs')
  assert.equal(landingTarget(profile, '/cost'), null)
  assert.equal(landingTarget({ ...profile, preferences: { landing_page: 'overview' } }, '/'), null)
  assert.equal(landingTarget(null, '/'), null)
})

test('access rows: the organization role, then each workspace with the role in it', () => {
  const rows = accessRows({ role: 'operator', workspaces: [{ id: 'ws_a', name: 'A', ws_role: 'admin' }, { id: 'ws_b' }] })
  assert.deepEqual(rows.map(r => [r.scope, r.role]), [['Organization', 'operator'], ['A', 'admin'], ['ws_b', 'member']])
  assert.equal(rows[1].to, '/w/ws_a')
  assert.equal(accessRows({ role: 'viewer', workspaces: null }).length, 1)
})

test('recent actions are this person\'s, newest first, capped', () => {
  const rows = [{ actor: 'a', id: 1 }, { actor: 'b', id: 2 }, { actor: 'a', id: 3 }]
  assert.deepEqual(myRecentActions(rows, 'a', 1).map(r => r.id), [1])
  assert.deepEqual(myRecentActions(null, 'a'), [])
  assert.equal(peoplePath(true), '/account/users')
  assert.equal(peoplePath(false), '/admin/users')
})

test('/profile keeps its URL in shared mode (it is not a workspace page)', () => {
  const ctx = { mode: 'shared', remembered: 'ws_a', workspaces: [{ id: 'ws_a' }] }
  assert.equal(legacyRedirect('/profile', '', '', ctx), null)
  assert.equal(legacyRedirect('/profile/ann', '', '', ctx), null)
  assert.equal(legacyRedirect('/runs', '', '', ctx), '/w/ws_a/runs')
})

test('the page is wired: routes in both apps, a Profile item in both avatar menus, a People link', () => {
  const app = read('./App.jsx')
  assert.match(app, /<Route path="\/profile" element=\{<ProfilePage \/>\} \/>/)            // LegacyApp
  assert.match(app, /<Route path="\/profile" element=\{<AccountArea page=\{<ProfilePage \/>\} \/>\} \/>/)  // SharedApp
  assert.match(app, /\/profile\/:username/)
  assert.match(read('./components/TopBarRight.jsx'), /to="\/profile"[^>]*>|to="\/profile"/)
  assert.match(read('./shell-modern/ModernShell.jsx'), /to="\/profile"/)
  assert.match(read('./pages/account/UsersConsole.jsx'), /\/profile\/\$\{encodeURIComponent/)
  assert.ok(SRC.length > 0)
})

test('no fixed-set value is typed in the page: every preference select takes its options from the API', () => {
  const page = read('./pages/Profile.jsx')
  assert.match(page, /opts\[k\]\.options\.map/)
  for (const word of ['Pacific', 'Europe/London', 'Follow my system', 'Installation default']) assert.ok(!page.includes(word), word)
})

test('breadcrumb names the page Profile, for the own page and an admin view', async () => {
  const { breadcrumbs } = await import('../shell.js')
  assert.equal(breadcrumbs('/profile', null).at(-1).label, 'Profile')
  assert.equal(breadcrumbs('/profile/ann.lee', null).at(-1).label, 'Profile')
})
