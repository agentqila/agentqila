'use strict'
// Builds crates/cc-node (cargo, release) and copies the addon to native/cc_rules.<platform>-<arch>.node.
const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')

const root = path.resolve(__dirname, '..', '..', '..')
execFileSync('cargo', ['build', '-p', 'cc-node', '--release'], { cwd: root, stdio: 'inherit' })
const file = process.platform === 'win32' ? 'cc_node.dll' : process.platform === 'darwin' ? 'libcc_node.dylib' : 'libcc_node.so'
const outDir = path.join(__dirname, '..', 'native')
fs.mkdirSync(outDir, { recursive: true })
const out = path.join(outDir, `cc_rules.${process.platform}-${process.arch}.node`)
fs.copyFileSync(path.join(root, 'target', 'release', file), out)
console.log(`wrote ${out}`)
