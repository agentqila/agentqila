// Is the address fragment this section's anchor? (Collapsible opens, scrolls to and focuses the section that the address names.)
export const isAnchorTarget = (hash, anchor) => !!anchor && String(hash || '') === `#${anchor}`
