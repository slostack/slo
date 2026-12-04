import { describe, expect, it } from 'vitest'
import { fuzzyMatchPaths, type FuzzyPathMatch } from '../src/renderer/src/editor/fuzzyMatch'

/** 114.a.4 §6.5.4: quick-open ranking. */

function rankedPaths({ query, paths, limit = 10 }: { readonly query: string; readonly paths: readonly string[]; readonly limit?: number }): string[] {
  return fuzzyMatchPaths({ query, paths, limit }).map((match: FuzzyPathMatch) => match.path)
}

describe('fuzzyMatchPaths', () => {
  it('ranks a match in the file name above a match spread over folders', () => {
    expect(rankedPaths({ query: 'app', paths: ['src/app/index.ts', 'lib/app.ts'] })).toEqual(['lib/app.ts', 'src/app/index.ts'])
  })

  it('ranks consecutive characters above scattered ones', () => {
    expect(rankedPaths({ query: 'auth', paths: ['src/a_u_t_h.ts', 'src/auth.ts'] })[0]).toBe('src/auth.ts')
  })

  it('ranks characters at word boundaries above characters inside words', () => {
    expect(rankedPaths({ query: 'ac', paths: ['src/abc.ts', 'src/apiClient.ts'] })[0]).toBe('src/apiClient.ts')
  })

  it('breaks ties with the shorter path', () => {
    expect(rankedPaths({ query: 'x', paths: ['a/b/x.ts', 'a/x.ts'] })).toEqual(['a/x.ts', 'a/b/x.ts'])
  })

  it('ignores case, drops paths without the characters in order, and keeps at most limit matches', () => {
    expect(rankedPaths({ query: 'SES', paths: ['src/session.ts', 'src/esx.ts', 'src/sessions.ts'], limit: 1 })).toEqual(['src/session.ts'])
    expect(rankedPaths({ query: 'zz', paths: ['src/session.ts'] })).toEqual([])
  })

  it('returns the first paths in order for an empty query, with name and folder split', () => {
    expect(fuzzyMatchPaths({ query: '', paths: ['src/auth/session.ts', 'README.md'], limit: 5 })).toEqual([
      { path: 'src/auth/session.ts', name: 'session.ts', directory: 'src/auth', score: 0 },
      { path: 'README.md', name: 'README.md', directory: '', score: 0 }
    ])
  })
})
