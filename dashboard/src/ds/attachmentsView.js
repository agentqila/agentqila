// The Attachments view: how often files were uploaded and included in requests, from GET /api/attachments/summary.
// Token figures are estimates (the server says so in `note`); an unavailable estimate is never shown as zero.

const TILES = [
  ['uploads', 'Uploads', 'Files sent to the model'],
  ['repeat_uploads', 'Repeat uploads', 'The same file uploaded again'],
  ['inclusions', 'Inclusions', 'Times a file was part of a request'],
  ['repeat_inclusions', 'Repeat inclusions', 'A file resent in later requests'],
  ['unique_attachments', 'Distinct files', 'By content digest'],
  ['reference_only', 'Reference only', 'Mentioned by id, content not sent'],
]

const n = v => (typeof v === 'number' ? v.toLocaleString('en-US') : null)

/** The page model from a summary; null when the answer is not one. */
export function attachmentsModel(d) {
  if (!d || typeof d !== 'object' || typeof d.uploads !== 'number') return null
  const tiles = TILES.map(([key, label, sub]) => ({ key, label, sub, value: n(d[key]) }))
  const blocks = (Array.isArray(d.by_block) ? d.by_block : []).map(b => ({ block: String(b.block), n: b.n }))
  const repeatShare = d.inclusions > 0 ? d.repeat_inclusions / d.inclusions : null
  return {
    tiles, blocks, empty: !d.uploads && !d.inclusions, note: d.note || '',
    raw: { uploads: d.uploads, inclusions: d.inclusions, repeatInclusions: d.repeat_inclusions, unique: d.unique_attachments },
    estimate: {
      tokens: d.mapped > 0 || d.est_tokens > 0 ? n(d.est_tokens) : null,
      mapped: d.mapped || 0, estimated: d.estimated || 0, unavailable: d.unavailable || 0,
    },
    repeatShare: repeatShare === null ? null : `${(repeatShare * 100).toFixed(0)}%`,
  }
}
