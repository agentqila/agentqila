// Settings story: pure model over GET /api/settings/story. Chapter order and ids come from the server.

const settingsOf = chapter => (chapter.items || []).filter(i => String(i.ref).startsWith('setting:') && i.setting)
/** True for a setting whose value must never be shown: only "set" / "not set". */
export const isSecret = s => !!(s && (s.secret || s.kind === 'secret_url'))

/** 'attention' | 'done' | 'todo' for one chapter. `org` is the org settings object. The row exists from install (updated_by 'system'), so it counts as saved only once a real actor wrote it. */
export function chapterStatus(chapter, org) {
  const essentials = (chapter.items || []).filter(i => i.essential)
  if (!essentials.length) return 'todo'
  const saved = !!(org && org.updated_at && org.updated_by && org.updated_by !== 'system')
  let counted = 0
  let done = true
  for (const it of essentials) {
    if (String(it.ref).startsWith('setting:') && it.setting) {
      const s = it.setting
      if (s.pending_restart) return 'attention'
      if (isSecret(s) && !s.has_value && !s.locked) return 'attention'
      counted++
      if (s.managed_at) continue
      if (s.source === 'default') done = false
    } else if (String(it.ref).startsWith('org:')) {
      // panels and links have no save or confirm step of their own, so they neither block nor count
      counted++
      if (!saved) done = false
    }
  }
  return done && counted > 0 ? 'done' : 'todo'
}

/** Settings changed through the UI or waiting on a restart, in story order. */
export function reviewList(story) {
  const out = []
  for (const c of (story && story.chapters) || []) {
    for (const it of settingsOf(c)) {
      const s = it.setting
      if (s.source === 'ui' || s.pending_restart) {
        out.push({ chapterId: c.id, title: c.title, ref: it.ref, plain: it.plain, value: s.value, restart: !!s.pending_restart })
      }
    }
  }
  return out
}

/** The id of the chapter after `currentId`, or null at the end (or if unknown). */
export function nextChapterId(story, currentId) {
  const cs = (story && story.chapters) || []
  const i = cs.findIndex(c => c.id === currentId)
  return i >= 0 && i + 1 < cs.length ? cs[i + 1].id : null
}

/** True when no chapter is done yet. */
export function firstRun(story, org) {
  return !((story && story.chapters) || []).some(c => chapterStatus(c, org) === 'done')
}
