'use strict'
// A local fake of Bedrock Runtime for the Converse adapter tests (no network): `POST /model/{id}/converse` answers a JSON
// reply, `POST /model/{id}/converse-stream` an AWS event stream (the binary framing the SDK parses), any other route 404.
// It records every request that arrives, so a test can prove a refused call never did. The counterpart of
// python/tests/bedrock_fake.py.
const http = require('node:http')

const TABLE = Array.from({ length: 256 }, (_, n) => { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; return c >>> 0 })
const crc32 = (buf) => { let c = 0xffffffff; for (const b of buf) c = TABLE[(c ^ b) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0 }

const header = (name, value) => {
  const n = Buffer.from(name)
  const v = Buffer.from(value)
  const len = Buffer.alloc(2)
  len.writeUInt16BE(v.length)
  return Buffer.concat([Buffer.from([n.length]), n, Buffer.from([7]), len, v])
}

function eventFrame(name, payload) {
  const headers = Buffer.concat([header(':message-type', 'event'), header(':event-type', name), header(':content-type', 'application/json')])
  const body = Buffer.from(JSON.stringify(payload))
  const total = 12 + headers.length + body.length + 4
  const prelude = Buffer.alloc(8)
  prelude.writeUInt32BE(total, 0)
  prelude.writeUInt32BE(headers.length, 4)
  const preludeCrc = Buffer.alloc(4)
  preludeCrc.writeUInt32BE(crc32(prelude) >>> 0)
  const msg = Buffer.concat([prelude, preludeCrc, headers, body])
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(msg) >>> 0)
  return Buffer.concat([msg, crc])
}

class FakeBedrock {
  constructor() {
    this.reply = {}
    this.events = [] // [name, payload]
    this.requests = [] // [path, body string]
    this.server = http.createServer((req, res) => {
      const chunks = []
      req.on('data', (c) => chunks.push(c))
      req.on('end', () => {
        const path = decodeURIComponent(req.url)
        this.requests.push([path, Buffer.concat(chunks).toString('utf8')])
        let data
        let type = 'application/json'
        if (path.endsWith('/converse-stream')) {
          data = Buffer.concat(this.events.map(([n, p]) => eventFrame(n, p)))
          type = 'application/vnd.amazon.eventstream'
        } else if (path.endsWith('/converse')) {
          data = Buffer.from(JSON.stringify(this.reply))
        } else {
          res.writeHead(404, { 'content-type': 'application/json' })
          res.end('{}')
          return
        }
        res.writeHead(200, { 'content-type': type, 'content-length': data.length })
        res.end(data)
      })
    })
  }

  async start() {
    await new Promise((r) => this.server.listen(0, '127.0.0.1', r))
    this.url = `http://127.0.0.1:${this.server.address().port}`
    return this
  }

  get arrived() { return this.requests.length }

  async close() {
    this.server.closeAllConnections()
    await new Promise((r) => this.server.close(r))
  }
}

module.exports = { FakeBedrock, eventFrame }
