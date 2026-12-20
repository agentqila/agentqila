import test from 'node:test'
import assert from 'node:assert/strict'
import { checkSource, totals, compare } from '../../scripts/page-contract.mjs'

const GOOD = `import PageStory from '../components/ds/PageStory'
import WhyDo from '../components/ds/WhyDo'
import EntityLink from '../components/ds/EntityLink'
export default function P({ r }) {
  return <div><PageStory data={r} /><WhyDo action={{ label: 'Open', to: '/runs' }} />
    <EntityLink kind="run" id={r.run_id} />
    <StatTile label="Runs" value={3} view="/runs" /></div>
}`
const BAD = `import { Link } from 'react-router-dom'
export default function P({ r }) {
  return <div><Link to={\`/runs/\${r.id}\`}>open</Link>
    <span>{r.run_id}</span>
    <StatTile label="Runs" value={3} /></div>
}`

test('a page that uses the kit passes the static contract', () => {
  const c = checkSource('pages/Good.jsx', GOOD)
  assert.deepEqual(c.violations, [])
  assert.equal(c.story && c.whyDo && c.entityLink, true)
})

test('a seeded bad page fails: hand-built entity link, entity as plain text, StatTile with no rows behind it, no story/why', () => {
  const c = checkSource('pages/Bad.jsx', BAD)
  const rules = c.violations.map((v) => v.rule).sort()
  assert.deepEqual(rules, ['hand-link', 'no-rows-behind', 'plain-entity'])
  assert.equal(c.story, false); assert.equal(c.whyDo, false)
  assert.ok(c.violations.every((v) => v.line > 0))
})

test('the route map itself may build entity routes', () => {
  assert.deepEqual(checkSource('ds/entityLinks.js', 'const x = <Link to={`/runs/${id}`} />').violations, [])
})

test('the baseline ratchets: counts may only improve', () => {
  const base = totals([checkSource('pages/Bad.jsx', BAD), checkSource('pages/Good.jsx', GOOD)])
  assert.deepEqual(compare(base, base), [])
  const worse = totals([checkSource('pages/Bad.jsx', BAD), checkSource('pages/Bad2.jsx', BAD)])
  const reg = compare(worse, base)
  assert.ok(reg.some((r) => r.startsWith('hand-link')), reg.join(';'))
  assert.ok(reg.some((r) => r.startsWith('story')))
  const better = totals([checkSource('pages/Good.jsx', GOOD), checkSource('pages/Good2.jsx', GOOD)])
  assert.deepEqual(compare(better, base), [])
})
