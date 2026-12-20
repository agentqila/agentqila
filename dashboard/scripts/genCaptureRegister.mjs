// Writes docs/reference/data-capture-register.md from the register in src/ds/capture/registry.js.
import { writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { registerMarkdown, registerProblems } from '../src/ds/capture/registry.js'
const problems = registerProblems()
if (problems.length) { console.error(problems.join('\n')); process.exit(1) }
const out = fileURLToPath(new URL('../../docs/reference/data-capture-register.md', import.meta.url))
writeFileSync(out, registerMarkdown() + '\n')
console.log('wrote', out)
