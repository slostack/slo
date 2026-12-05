/**
 * Quick-open ranking (114.a.4 §6.5.4): pure, so it runs in the renderer over the helper's file index.
 *
 * A path matches when the query's characters appear in it in order, ignoring case. Matches inside the file
 * name rank above matches that need the folders; consecutive characters and characters at word boundaries
 * score higher; shorter paths win ties.
 */

export interface FuzzyPathMatch {
  readonly path: string
  /** Last path component. */
  readonly name: string
  /** Everything before the name; '' for a file at the root. */
  readonly directory: string
  /** Higher is better. 0 for an empty query. */
  readonly score: number
}

export interface FuzzyMatchPathsOptions {
  readonly query: string
  readonly paths: readonly string[]
  /** Most matches to return. */
  readonly limit: number
}

/** A match in the file name outranks any match that needs the folders. */
const NAME_MATCH_BONUS: number = 1_000
/** Worth more than a word start, so "auth" in auth.ts beats a_u_t_h.ts. */
const CONSECUTIVE_BONUS: number = 10
const BOUNDARY_BONUS: number = 8
const BOUNDARY_SEPARATORS: ReadonlySet<string> = new Set(['/', '_', '-', '.', ' '])

/**
 * Ranks paths against a query.
 *
 * @param {FuzzyMatchPathsOptions} options - The query, the candidate paths and the result limit.
 * @returns {FuzzyPathMatch[]} Best first; for an empty query, the first `limit` paths in their given order.
 */
export function fuzzyMatchPaths({ query, paths, limit }: FuzzyMatchPathsOptions): FuzzyPathMatch[] {
  if (query.trim() === '') return paths.slice(0, limit).map((path: string) => buildMatch({ path, score: 0 }))
  const needle: string = query.toLowerCase().replace(/\s+/g, '')
  const matches: FuzzyPathMatch[] = []
  for (const path of paths) {
    const score: number | null = scorePath({ needle, path })
    if (score !== null) matches.push(buildMatch({ path, score }))
  }
  matches.sort(
    (left: FuzzyPathMatch, right: FuzzyPathMatch) =>
      right.score - left.score || left.path.length - right.path.length || left.path.localeCompare(right.path)
  )
  return matches.slice(0, limit)
}

function buildMatch({ path, score }: { readonly path: string; readonly score: number }): FuzzyPathMatch {
  const slash: number = path.lastIndexOf('/')
  return { path, name: path.slice(slash + 1), directory: slash < 0 ? '' : path.slice(0, slash), score }
}

/** Scores the name first; only when the name cannot hold the query does the whole path count. */
function scorePath({ needle, path }: { readonly needle: string; readonly path: string }): number | null {
  const name: string = path.slice(path.lastIndexOf('/') + 1)
  const nameScore: number | null = scoreSubsequence({ needle, haystack: name })
  if (nameScore !== null) return NAME_MATCH_BONUS + nameScore
  return scoreSubsequence({ needle, haystack: path })
}

/** Greedy in-order match: one point per character, plus bonuses for runs and word starts. Null when it does not match. */
function scoreSubsequence({ needle, haystack }: { readonly needle: string; readonly haystack: string }): number | null {
  const lowered: string = haystack.toLowerCase()
  let score: number = 0
  let previousIndex: number = -2
  let searchFrom: number = 0
  for (const character of needle) {
    const index: number = lowered.indexOf(character, searchFrom)
    if (index < 0) return null
    score += 1
    if (index === previousIndex + 1) score += CONSECUTIVE_BONUS
    if (isWordStart({ text: haystack, index })) score += BOUNDARY_BONUS
    previousIndex = index
    searchFrom = index + 1
  }
  return score
}

/** True at the start, after a separator, or at a lower-to-upper case change (camelCase). */
function isWordStart({ text, index }: { readonly text: string; readonly index: number }): boolean {
  if (index === 0) return true
  const previous: string = text[index - 1]
  const current: string = text[index]
  if (BOUNDARY_SEPARATORS.has(previous)) return true
  return previous === previous.toLowerCase() && current !== current.toLowerCase()
}
