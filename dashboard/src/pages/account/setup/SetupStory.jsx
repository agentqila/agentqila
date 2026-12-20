import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import useLoad from '../../../components/ds/useLoad'
import Alert from '../../../components/ds/Alert'
import { fetchJson } from '../../../runsShared'
import { forbiddenWords } from '../../../ds/errorWords'
import { accountApi } from '../../../workspaceApi'
import { chapterStatus, firstRun, nextChapterId } from '../../../ds/settingsStory'
import { PageHeader } from '../common'
import ChapterView from './ChapterView'
import ReviewStep from './ReviewStep'

// The Setup page: the settings as a story of ordered chapters (GET /api/settings/story). A first run opens chapter 1; later
// visits open on the chapter list with each chapter's status. A step bar jumps to any chapter; the last step is Review.

const MARK = { done: { sym: '✓', cls: 'text-emerald-300', word: 'Done' }, attention: { sym: '◐', cls: 'text-amber-300', word: 'Needs attention' }, todo: { sym: '○', cls: 'text-gray-500', word: 'Not checked yet' } }
const hasEssentials = c => (c.items || []).some(i => i.essential)

function StepBar({ story, org, view, onOpen }) {
  const tab = (active) => `inline-flex items-center gap-1.5 rounded px-2 py-1 text-xs whitespace-nowrap ${active ? 'bg-white/10 text-white' : 'text-gray-400 hover:text-gray-200 hover:bg-white/5'}`
  return (
    <nav aria-label="Setup steps" data-testid="setup-stepbar" className="flex flex-wrap items-center gap-1 border-b border-white/10 pb-2">
      <button type="button" className={`${tab(view === 'list')} font-semibold`} onClick={() => onOpen('list')}>Setup</button>
      {story.chapters.map((c, i) => {
        const st = hasEssentials(c) ? chapterStatus(c, org) : null
        const m = st && MARK[st]
        return (
          <button key={c.id} type="button" data-chapter={c.id} {...(st ? { 'data-status': st } : {})} className={tab(view === c.id)}
            aria-current={view === c.id ? 'step' : undefined} onClick={() => onOpen(c.id)} title={m ? m.word : undefined}>
            <span className="text-gray-500">{i + 1}</span> {c.title}
            {m && <span className={m.cls} aria-label={m.word}>{m.sym}</span>}
          </button>
        )
      })}
      <button type="button" className={tab(view === 'review')} onClick={() => onOpen('review')}>Review</button>
    </nav>
  )
}

function ChapterCard({ c, i, org, onOpen }) {
  const st = hasEssentials(c) ? chapterStatus(c, org) : null
  const m = st && MARK[st]
  return (
    <li>
      <button type="button" onClick={() => onOpen(c.id)} data-testid="setup-chapter-card"
        className="w-full text-left rounded-lg border border-white/10 hover:border-cyan-500/30 hover:bg-white/[0.02] px-4 py-3 flex items-start gap-3">
        <span className="text-sm text-gray-500 w-5">{i + 1}</span>
        <span className="flex-1">
          <span className="block text-sm text-gray-100">{c.title}</span>
          {c.intro && <span className="block text-xs text-gray-500 mt-0.5">{c.intro}</span>}
        </span>
        {m && <span className={`text-xs ${m.cls}`}>{m.sym} {m.word}</span>}
      </button>
    </li>
  )
}

function ChapterList({ story, org, onOpen }) {
  const idx = c => story.chapters.indexOf(c)
  const main = story.chapters.filter(c => !c.collapsed)
  const folded = story.chapters.filter(c => c.collapsed)
  return (
    <div className="space-y-3" data-testid="setup-chapter-list">
      <p className="text-sm text-gray-400">Go through the steps in order, or open any step to change it.</p>
      <ol className="space-y-2">{main.map(c => <ChapterCard key={c.id} c={c} i={idx(c)} org={org} onOpen={onOpen} />)}</ol>
      {folded.length > 0 && (
        <details className="rounded border border-white/5 px-3">
          <summary className="cursor-pointer select-none py-2 text-xs text-gray-400 hover:text-gray-200">Optional steps ({folded.length})</summary>
          <ol className="space-y-2 pb-3">{folded.map(c => <ChapterCard key={c.id} c={c} i={idx(c)} org={org} onOpen={onOpen} />)}</ol>
        </details>
      )}
      <div className="flex justify-end"><button type="button" className="text-xs text-cyan-300 hover:underline" onClick={() => onOpen('review')}>Review what changed</button></div>
    </div>
  )
}

/** The page body for a loaded story. view: 'list' | 'review' | a chapter id. */
export function SetupStoryView({ story, org, orgError = '', view, onOpen, onReload }) {
  const chapter = story.chapters.find(c => c.id === view)
  const i = chapter ? story.chapters.indexOf(chapter) : -1
  return (
    <div className="space-y-5 max-w-4xl" data-testid="setup-story">
      <PageHeader title="Setup">
        <Link to="/account/settings/all" className="text-xs text-cyan-300 hover:underline" data-testid="setup-all-settings">All settings (search) ↗</Link>
      </PageHeader>
      {orgError && <Alert tone="warn" testid="setup-org-error">{`Organization fields could not be loaded: ${orgError.replace(/[.\s]+$/, '')}. They are shown read-only.`}</Alert>}
      <StepBar story={story} org={org} view={view} onOpen={onOpen} />
      {chapter ? (
        <ChapterView key={chapter.id} chapter={chapter} story={story} org={org} orgError={orgError} onSaved={onReload}
          onNext={() => onOpen(nextChapterId(story, chapter.id) || 'review')} onBack={() => onOpen(i > 0 ? story.chapters[i - 1].id : 'list')} />
      ) : view === 'review' ? (
        <ReviewStep story={story} onBack={() => onOpen(story.chapters.length ? story.chapters[story.chapters.length - 1].id : 'list')} onDone={() => onOpen('list')} />
      ) : (
        <ChapterList story={story} org={org} onOpen={onOpen} />
      )}
    </div>
  )
}

export const FORBIDDEN_TEXT = 'Only admins with configuration access can change setup.'

/** The page when the story itself could not be loaded: the reason (a plain sentence for a 403) and a way onward. */
export function SetupStoryError({ error, forbidden = false, code = '' }) {
  return (
    <Alert title="The setup steps could not be loaded" testid="setup-story-error">
      <p>{forbidden ? forbiddenWords(code, FORBIDDEN_TEXT) : String(error)}</p>
      <p className="mt-2"><Link to="/account/settings/all" className="text-cyan-300 hover:underline">Open All settings</Link></p>
    </Alert>
  )
}

const loadStory = () => fetchJson('/api/settings/story').catch(e => { if (e && e.status === 403) return { forbidden: true, code: e.code || '' }; throw e })

export default function SetupStory() {
  const [{ data: loaded, error }, reloadStory] = useLoad(loadStory, [])
  const [orgQ, reloadOrg] = useLoad(() => accountApi.settings(), [])
  const forbidden = !!(loaded && loaded.forbidden)
  const story = forbidden ? null : loaded
  const org = orgQ.data
  const orgError = orgQ.error ? String(orgQ.error) : ''
  const [view, setView] = useState(null)
  useEffect(() => {
    if (story && view === null && !orgQ.loading) setView(!orgError && firstRun(story, org) && story.chapters.length ? story.chapters[0].id : 'list')
  }, [story, org, orgError, orgQ.loading, view])
  if (error || forbidden) return <SetupStoryError error={error} forbidden={forbidden} code={loaded && loaded.code} />
  if (!story || view === null) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  return <SetupStoryView story={story} org={org} orgError={orgError} view={view} onOpen={setView} onReload={() => { reloadStory(); reloadOrg() }} />
}
