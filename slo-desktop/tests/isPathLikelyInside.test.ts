import { describe, expect, it } from 'vitest'
import { isPathLikelyInside } from '../src/renderer/src/editor/isPathLikelyInside'

/** 114.a.6 §6.7: the renderer's advisory check that decides whether an Open button shows. The helper decides for real. */
describe('isPathLikelyInside (114.a.6)', () => {
  const workdir: string = '/work/slo'

  it('accepts a relative path without ..', () => {
    expect(isPathLikelyInside({ path: 'src/a.ts', workdir })).toBe(true)
    expect(isPathLikelyInside({ path: './src/a.ts', workdir })).toBe(true)
  })

  it('refuses a relative path with a .. component', () => {
    expect(isPathLikelyInside({ path: '../other/a.ts', workdir })).toBe(false)
    expect(isPathLikelyInside({ path: 'src/../../a.ts', workdir })).toBe(false)
  })

  it('accepts an absolute path under the worktree, with or without a trailing slash on the worktree', () => {
    expect(isPathLikelyInside({ path: '/work/slo/src/a.ts', workdir })).toBe(true)
    expect(isPathLikelyInside({ path: '/work/slo/src/a.ts', workdir: '/work/slo/' })).toBe(true)
  })

  it('refuses an absolute path elsewhere, a sibling folder with the same prefix, and an escape through ..', () => {
    expect(isPathLikelyInside({ path: '/etc/hosts', workdir })).toBe(false)
    expect(isPathLikelyInside({ path: '/work/slo-other/a.ts', workdir })).toBe(false)
    expect(isPathLikelyInside({ path: '/work/slo/../x/a.ts', workdir })).toBe(false)
  })

  it('refuses everything without a worktree, and an empty path', () => {
    expect(isPathLikelyInside({ path: 'src/a.ts', workdir: null })).toBe(false)
    expect(isPathLikelyInside({ path: '', workdir })).toBe(false)
  })
})
