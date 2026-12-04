/**
 * Whether a path the agent or a reply wrote probably lies inside the viewed session's worktree (114.a.6 §6.7).
 *
 * Advisory and lexical only: it decides whether an "Open in editor" button shows, nothing else. Nothing here touches
 * the filesystem; the helper's `WorktreeConfinement` is the final word on every request (§6.3.2), so a wrong guess
 * costs one refused click, never access.
 *
 * @param {{ path: string; workdir: string | null }} options - The path as written, and the worktree (`projectPath`)
 * of the viewed session; null when no session is viewed.
 * @returns {boolean} True for a relative path without a `..` component, or an absolute path at or under `workdir`.
 */
export function isPathLikelyInside({ path, workdir }: { readonly path: string; readonly workdir: string | null }): boolean {
  if (workdir === null || path === '') return false
  if (!path.startsWith('/')) return !hasParentStep({ path })
  const root: string = workdir.replace(/\/+$/, '')
  const isUnderRoot: boolean = path === root || path.startsWith(`${root}/`)
  return isUnderRoot && !hasParentStep({ path: path.slice(root.length) })
}

function hasParentStep({ path }: { readonly path: string }): boolean {
  return path.split('/').includes('..')
}
