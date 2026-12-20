// The words of the Connect hub, once: the page title, its one-line description, and each tab's label and description.
// ConnectHub.jsx draws them and shell.js (route titles, breadcrumb parents) reads them, so a rename is one edit here.
// Route ids, URLs and test ids do not change with a label.
export const CONNECT_TITLE = 'Connect an agent'
export const CONNECT_DESC = 'Get an agent or tool talking to AgentQila, then check it works.'

export const CONNECT_TABS = {
  applications: { label: 'Applications', desc: 'Deployments you registered, with their credentials, use lists and connection state.' },
  connect: { label: 'Copy settings', desc: 'Copy the settings for Claude Code, Codex or the SDK, then run the check.' },
  sources: { label: 'Sources', desc: 'Which parts of the plumbing are reporting data to this dashboard.' },
  routing: { label: 'Clients & routing', desc: 'Which client goes to which provider, and the rules that apply.' },
  playground: { label: 'Playground', desc: 'Try a request and see what AgentQila does to it.' },
}
