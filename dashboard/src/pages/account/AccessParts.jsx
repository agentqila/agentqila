import StatusBadge from '../../components/ds/StatusBadge'
import { credentialRows, matrixModel, nodeRows } from '../../ds/accessView'

const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'

export function ManagedPill() {
  return <span className="badge badge-info" data-testid="managed-pill" title="The identity provider decides this; change the group mapping">Managed by IdP</span>
}

function Actions({ groups }) {
  if (!groups.length) return <span className="text-gray-600">none</span>
  return (
    <div className="space-y-0.5">
      {groups.map(g => (
        <div key={g.group}><span className="text-gray-500">{g.group}: </span><span className="font-mono text-gray-300">{g.ids.join(', ')}</span></div>
      ))}
    </div>
  )
}

// The credential rows (kind, label, owner, scope, expiry, last use, status): never a secret. `creds` are credentialRows().
export function CredentialsTable({ creds }) {
  if (creds.length === 0) return <p className="text-gray-500">No credentials.</p>
  return (
    <table className="w-full">
      <thead><tr><th className={TH}>Kind</th><th className={TH}>Label</th><th className={TH}>Owner</th><th className={TH}>Scope</th>
        <th className={TH}>Expires</th><th className={TH}>Last used</th><th className={TH}>Status</th></tr></thead>
      <tbody>
        {creds.map(c => (
          <tr key={`${c.kind}:${c.id}`} className="border-t border-white/5">
            <td className={TD}>{c.kindLabel}</td>
            <td className={`${TD} text-gray-200`}>{c.label}</td>
            <td className={`${TD} font-mono text-gray-400`}>{c.owner}</td>
            <td className={`${TD} font-mono text-gray-400`}>{c.scope || '—'}</td>
            <td className={TD}>{c.expires}</td>
            <td className={TD}>{c.lastUsed}</td>
            <td className={TD}><StatusBadge status={c.status} /></td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

// The effective-access view of one person (GET /api/account/users/{id}/access): organization role with its source, the
// nodes they reach and what they may do there, and every credential they own. `defs` are the registry's action rows.
export function AccessDetail({ access, defs, now }) {
  const nodes = nodeRows(access.nodes, defs)
  const creds = credentialRows(access.credentials, now)
  const org = access.org_role || {}
  return (
    <div className="space-y-5 text-xs" data-testid="access-detail">
      <section className="space-y-1" data-testid="access-org-role">
        <h3 className="text-sm font-bold text-gray-200">Organization role</h3>
        <p className="text-gray-300">
          <span className="font-mono text-cyan-200">{org.role || 'none'}</span>
          <span className="text-gray-500"> · {org.source || 'unknown source'}</span>{' '}
          {org.managed ? <ManagedPill /> : null}
        </p>
        <p className="text-gray-500">{access.name || access.user} · {access.kind || 'user'} · {access.status || 'active'}{access.mode ? ` · ${access.mode} mode` : ''}</p>
        {(access.groups || []).length ? <p className="text-gray-500">Groups: {access.groups.map(g => g.name || g.id).join(', ')}</p> : null}
      </section>
      <section className="space-y-1" data-testid="access-nodes">
        <h3 className="text-sm font-bold text-gray-200">What they can reach</h3>
        {nodes.length === 0 ? <p className="text-gray-500">No node access.</p> : (
          <table className="w-full">
            <thead><tr><th className={TH}>Node</th><th className={TH}>Role</th><th className={TH}>Source</th><th className={TH}>Actions</th></tr></thead>
            <tbody>
              {nodes.map(n => (
                <tr key={`${n.kind}:${n.id}`} className="border-t border-white/5">
                  <td className={TD}><span className="text-gray-200">{n.name}</span> <span className="text-gray-600">{n.kind}</span></td>
                  <td className={`${TD} font-mono text-gray-300`}>{n.role}</td>
                  <td className={`${TD} text-gray-400`}>
                    {n.source}
                    {n.via.length > 1 ? <div className="text-gray-600">{n.via.map(v => `${v.role} ${v.source}`).join('; ')}</div> : null}
                    {n.cappedNote ? <div className="text-amber-300" data-testid="capped-note">{n.cappedNote}</div> : null}
                  </td>
                  <td className={TD}><Actions groups={n.groups} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      <section className="space-y-1" data-testid="access-credentials">
        <h3 className="text-sm font-bold text-gray-200">Credentials</h3>
        <p className="text-gray-500">Keys, tokens and sign-ins this person owns. Secrets are never shown.</p>
        <CredentialsTable creds={creds} />
      </section>
    </div>
  )
}

// The role matrix (GET /api/account/roles), read-only: one column per role, actions grouped by what they act on.
export function RolesMatrix({ data }) {
  const m = matrixModel(data)
  if (!m.roles.length) return <p className="text-xs text-gray-500" data-testid="roles-empty">No roles to show.</p>
  return (
    <div className="space-y-5" data-testid="roles-matrix">
      <table className="w-full text-xs">
        <thead>
          <tr><th className={TH}>Action</th>
            {m.roles.map(r => <th key={r.role} className={`${TH} text-center`} title={r.ceiling ? `Ceiling: ${r.ceiling}` : undefined}>{r.role}</th>)}
            <th className={TH}>What it does</th></tr>
        </thead>
        {m.groups.map(g => (
          <tbody key={g.group} data-testid={`roles-group-${g.group.toLowerCase()}`}>
            <tr><th colSpan={m.roles.length + 2} className="text-left text-cyan-300 font-mono pt-3 pb-1">{g.group}</th></tr>
            {g.rows.map(a => (
              <tr key={a.id} className="border-t border-white/5">
                <td className={`${TD} font-mono text-gray-300`}>{a.id}</td>
                {m.roles.map(r => (
                  <td key={r.role} className={`${TD} text-center`} data-held={a.cells[r.role] ? 'yes' : 'no'}>
                    {a.cells[r.role] ? <span className="text-emerald-300" aria-label="allowed">✓</span> : <span className="text-gray-700" aria-label="not allowed">–</span>}
                  </td>
                ))}
                <td className={`${TD} text-gray-400`}>{a.summary}</td>
              </tr>
            ))}
          </tbody>
        ))}
      </table>
      {m.delegated.length ? (
        <section className="space-y-1" data-testid="roles-delegated">
          <h3 className="text-sm font-bold text-gray-200">Delegated admin</h3>
          <p className="text-xs text-gray-500">Roles with delegated scope: {m.delegatedRoles.join(', ') || 'none'}. These actions are allowed inside the delegated scope only.</p>
          <ul className="text-xs space-y-0.5">
            {m.delegated.map(d => (
              <li key={d.id}><span className="font-mono text-gray-300">{d.id}</span> <span className="text-gray-500">{(d.roles || []).join(', ')}{d.write ? ' · write' : ''}</span> <span className="text-gray-400">{d.summary}</span></li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  )
}
