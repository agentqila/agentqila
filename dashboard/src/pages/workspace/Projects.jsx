import { useState } from 'react'
import { useParams } from 'react-router-dom'
import useLoad from '../../components/ds/useLoad'
import LoadNotes from '../../components/ds/LoadNotes'
import useTableFilter from '../../components/ds/TableFilter'
import Collapsible from '../../components/ds/Collapsible'
import InfoTip from '../../components/ds/InfoTip'
import PageFrame from '../../components/ds/PageFrame'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import EmptyState from '../../components/ds/EmptyState'
import NoData from '../../components/ds/NoData'
import { useStore } from '../../store'
import { wsApi } from '../../workspaceApi'
import { BTN } from './panels'
import {
  projectRows, projectDetail, canEdit, canCreate, nameError, createBody, memberChoices, catalogChoices, errorWords,
} from '../../ds/projectsView'
import Alert from '../../components/ds/Alert'

// Projects (C3 v3, shared mode): the projects of this workspace I may enter. A team project has members and bound
// catalogs, which a workspace admin edits here; a personal project is mine alone and is not editable. Everything shown
// and every permission is the server's answer; read-only users get no buttons.

const LINK_BTN = 'text-[11px] font-mono text-cyan-300 hover:text-cyan-200'
const DANGER_BTN = 'text-[11px] font-mono text-red-300 hover:text-red-200'

function Detail({ ws, row, editable, summary, onChanged }) {
  const [state, reload] = useLoad(() => wsApi.project(ws, row.id).then(projectDetail), [ws, row.id])
  const [members] = useLoad(() => (editable ? wsApi.members(ws) : Promise.resolve([])), [ws, editable], { soft: [] })
  const [adding, setAdding] = useState(null) // 'member' | 'catalog'
  const [removing, setRemoving] = useState(null) // {kind, id}
  const [msg, setMsg] = useState('')
  const d = state.data
  const done = text => { setMsg(text); reload(); onChanged && onChanged() }
  if (state.loading && !d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading the project…</div>
  if (state.error || !d) return <Alert  testid="project-error">Could not load this project: {errorWords(state.error || 'project_not_found')}</Alert>
  const can = editable && canEdit({ myRole: summary && summary.my_role, orgRole: summary && summary.orgRole }, d)
  return (
    <div className="space-y-3" data-testid="project-detail">
      <LoadNotes loads={[['members', members]]} />
      <div className="text-[11px] font-mono text-gray-400">
        {d.kind === 'team' ? 'Team project' : 'Personal project'}{d.runs !== null ? ` · ${d.runs.toLocaleString('en-US')} run${d.runs === 1 ? '' : 's'}` : ''}{d.archived ? ' · archived' : ''}
        <InfoTip label="What a project is">A project groups runs and decides who sees them. A team project is open to its members and uses the catalogs bound to it. A personal project is yours alone.</InfoTip>
      </div>
      {msg ? <div role="status" className="text-xs font-mono text-cyan-300" data-testid="project-msg">{msg}</div> : null}
      <Collapsible title="Members" summary={`${d.members.length}`} testid="project-members"
        actions={can ? <button type="button" className={BTN} onClick={() => setAdding('member')}>+ Add member</button> : null}>
        {d.kind === 'personal' ? <div className="text-xs text-gray-500">A personal project has no other members.</div>
          : !d.members.length ? <div className="text-xs text-gray-500">No members yet.</div> : (
            <ul className="space-y-1">{d.members.map(m => (
              <li key={m} className="flex items-center gap-3 text-xs font-mono text-gray-300" data-testid="project-member">
                <span>{m}</span>
                {can ? <button type="button" className={DANGER_BTN} aria-label={`Remove ${m}`} onClick={() => setRemoving({ kind: 'member', id: m })}>Remove</button> : null}
              </li>))}</ul>)}
      </Collapsible>
      <Collapsible title="Catalogs" summary={`${d.catalogs.length}`} testid="project-catalogs"
        actions={can ? <button type="button" className={BTN} onClick={() => setAdding('catalog')}>+ Bind catalog</button> : null}>
        {d.kind === 'personal' ? <div className="text-xs text-gray-500">A personal project uses what you may already enter.</div>
          : !d.catalogs.length ? <div className="text-xs text-gray-500">No catalogs bound.</div> : (
            <ul className="space-y-1">{d.catalogs.map(c => (
              <li key={c} className="flex items-center gap-3 text-xs font-mono text-gray-300" data-testid="project-catalog">
                <span>{c}</span>
                {can ? <button type="button" className={DANGER_BTN} aria-label={`Unbind ${c}`} onClick={() => setRemoving({ kind: 'catalog', id: c })}>Unbind</button> : null}
              </li>))}</ul>)}
      </Collapsible>
      {can ? <div className="text-[11px] font-mono text-gray-500" data-testid="project-delete-gap"><NoData id="projects.delete" compact /></div> : null}
      {adding === 'member' ? (
        <CreateDialog title="Add a member" submitLabel="Add" onClose={out => { setAdding(null); if (out) done('Member added') }}
          fields={[{ name: 'principal', label: 'Member', type: 'select', required: true, options: memberChoices(members.data, d),
            help: 'Workspace members and groups not yet in this project.' }]}
          onSubmit={v => wsApi.setProjectMember(ws, d.id, v.principal).catch(e => { throw new Error(errorWords(e)) })} />
      ) : null}
      {adding === 'catalog' ? (
        <CreateDialog title="Bind a catalog" submitLabel="Bind" onClose={out => { setAdding(null); if (out) done('Catalog bound') }}
          fields={[{ name: 'catalog', label: 'Catalog', type: 'select', required: true, options: catalogChoices(summary && summary.bindings, d),
            help: 'Catalogs bound to this workspace and not yet used by the project.' }]}
          onSubmit={v => wsApi.bindProjectCatalog(ws, d.id, v.catalog).catch(e => { throw new Error(errorWords(e)) })} />
      ) : null}
      {removing ? (
        <ConfirmDialog danger title={removing.kind === 'member' ? 'Remove this member?' : 'Unbind this catalog?'}
          confirmLabel={removing.kind === 'member' ? 'Remove' : 'Unbind'}
          body={removing.kind === 'member' ? <><b>{removing.id}</b> no longer sees the runs of <b>{d.name}</b>.</> : <>Runs of <b>{d.name}</b> stop using <b>{removing.id}</b>.</>}
          onConfirm={() => (removing.kind === 'member' ? wsApi.removeProjectMember(ws, d.id, removing.id) : wsApi.unbindProjectCatalog(ws, d.id, removing.id)).catch(e => { throw new Error(errorWords(e)) })}
          onClose={out => { const r = removing; setRemoving(null); if (out) done(r.kind === 'member' ? 'Member removed' : 'Catalog unbound') }} />
      ) : null}
    </div>
  )
}

export default function Projects({ ws: wsProp } = {}) {
  const params = useParams()
  const ws = wsProp || params.ws
  const summary = useStore(s => s.workspaceSummary)
  const ctx = useStore(s => s.catalogContext)
  const [list, reload] = useLoad(() => wsApi.projects(ws).then(projectRows), [ws])
  const rows = list.data || []
  const f = useTableFilter(rows, ['name', 'word'], { noun: 'project', label: 'Filter projects' })
  const [open, setOpen] = useState('')
  const [creating, setCreating] = useState(false)
  const [msg, setMsg] = useState('')
  const roles = { myRole: summary && summary.id === ws ? summary.my_role : null, orgRole: ctx && ctx.role }
  const sum = summary && summary.id === ws ? { ...summary, orgRole: roles.orgRole } : { orgRole: roles.orgRole }
  const mayCreate = canCreate(roles)
  return (
    <div className="space-y-4" data-testid="projects-page">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Projects</h1>}
        about={<>Groups of runs and the people and catalogs behind them.{' '}
          <InfoTip label="Who can change projects">Workspace admins create projects and change their members and catalogs. Everyone else can open the projects they belong to.</InfoTip></>} />
      <LoadNotes loads={[['projects', list]]} />
      {msg ? <div role="status" className="text-xs font-mono text-cyan-300" data-testid="projects-msg">{msg}</div> : null}
      {mayCreate ? <div><button type="button" className={BTN} onClick={() => setCreating(true)} data-testid="project-create">+ New project</button></div> : null}
      {list.loading && !list.data ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading projects…</div> : null}
      {list.error && !list.data ? <Alert  testid="projects-error">Could not load projects: {errorWords(list.error)}</Alert> : null}
      {!list.loading && !list.error && !rows.length ? <EmptyState testid="projects-empty" title="No projects yet" body={mayCreate ? 'Create the first project for this workspace.' : 'You are not a member of any project in this workspace.'} /> : null}
      {rows.length ? (
        <div className="space-y-2" data-testid="projects-list">
          {f.bar}
          {f.shown.map(r => (
            <div key={r.id} className="glass-card p-3 space-y-2" data-testid="project-row">
              <button type="button" aria-expanded={open === r.id} onClick={() => setOpen(open === r.id ? '' : r.id)} className="flex items-center gap-3 text-left w-full">
                <span aria-hidden="true" className={`text-gray-500 text-xs ${open === r.id ? 'rotate-90' : ''}`}>▶</span>
                <span className="text-sm font-bold text-white">{r.name}</span>
                <span className="text-[11px] font-mono text-gray-500">{r.word}</span>
              </button>
              {open === r.id ? <Detail ws={ws} row={r} editable={mayCreate} summary={sum} onChanged={reload} /> : null}
            </div>))}
        </div>
      ) : null}
      {creating ? (
        <CreateDialog title="New project" submitLabel="Create project" onClose={out => { setCreating(false); if (out) { setMsg(`Project ${out.name} created`); reload() } }}
          note="You can add members and catalogs after it exists."
          fields={[{ name: 'name', label: 'Name', type: 'text', required: true, validate: nameError, placeholder: 'e.g. Data platform' }]}
          onSubmit={v => wsApi.createProject(ws, createBody(v)).then(r => ({ ...r, name: v.name.trim() })).catch(e => { throw new Error(errorWords(e)) })} />
      ) : null}
    </div>
  )
}
