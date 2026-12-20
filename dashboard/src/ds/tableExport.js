// CSV of the visible columns and loaded records only. Spreadsheet formulae are data, never executable cells.
export function tableCsv(columns, rows) {
  const cols = columns.filter(c => c.key && !c.key.startsWith('_'))
  const cell = value => {
    let s = value == null ? '' : typeof value === 'object' ? '[structured value]' : String(value)
    if (/^[\s]*[=+\-@]/.test(s)) s = "'" + s
    return '"' + s.replaceAll('"', '""') + '"'
  }
  return '\ufeff' + [cols.map(c => cell(c.label)).join(','), ...rows.map(r => cols.map(c => cell(r[c.key])).join(','))].join('\r\n')
}
