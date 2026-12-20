import React from 'react'
import SampleOrgCard from './SampleOrg'

// What the tree is, for an install that has only the placeholder department (General) and workspace (Default): the levels in three plain lines and
// the sample organization to see them filled in. The server says when (viewer.placeholder, Rust cc-policy org_tree); this only words it.
export const TREE_LEVELS = [
  ['Organization', 'the company or team that owns this install; its settings are the defaults for everything below.'],
  ['Department', 'a group of workspaces with its own administrators; a setting made here applies to its workspaces.'],
  ['Workspace', 'where agents and workflows run, with its own members, catalogs, budget and tokens.'],
]

export function OrgTreeIntroView({ sample = null }) {
  return (
    <section className="glass-card p-4 space-y-2" aria-labelledby="org-tree-intro-h" data-testid="org-tree-intro">
      <h2 id="org-tree-intro-h" className="text-sm font-bold text-white">This is your organization: Organization &gt; Department &gt; Workspace &gt; Agents</h2>
      <p className="cc-text-meta text-gray-400">Right now it holds only the starting department (General) and workspace (Default). Load a sample organization to see it filled in.</p>
      <ul className="cc-text-meta text-gray-300 space-y-0.5" data-testid="org-tree-levels">
        {TREE_LEVELS.map(([name, text]) => <li key={name}><span className="font-semibold text-gray-100">{name}</span>: {text}</li>)}
      </ul>
      {sample}
    </section>
  )
}

/** The connected card: shown on the tree page while the install has only the placeholder levels. */
export default function OrgTreeIntro() {
  return <OrgTreeIntroView sample={<SampleOrgCard compact />} />
}
