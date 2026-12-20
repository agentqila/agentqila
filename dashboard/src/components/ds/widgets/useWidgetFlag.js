import useLoad from '../useLoad'
import { fetchJson } from '../../../runsShared'

export const WIDGET_FLAG = 'CC_WIDGET_DASHBOARDS'

/** The flag from the answer of GET /api/settings/instance: on / 1 / true / yes. Anything else (or no answer) is off. */
export function flagFrom(body) {
  const item = body && Array.isArray(body.items) ? body.items.find((i) => i && i.name === WIDGET_FLAG) : null
  return !!item && ['1', 'true', 'yes', 'on'].includes(String(item.value).trim().toLowerCase())
}

/* Is CC_WIDGET_DASHBOARDS on? It only picks the default view of Overview, Control Tower and Cost (a remembered choice wins).
   The instance settings are an admin read: a caller who may not read them (or a failed read) gets the Classic default. */
export default function useWidgetFlag() {
  const [q] = useLoad(() => fetchJson('/api/settings/instance').catch(() => null), [])
  return flagFrom(q.data)
}
