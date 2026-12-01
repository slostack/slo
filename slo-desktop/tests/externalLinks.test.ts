import { describe, expect, it } from 'vitest'
import { isExternalLinkUrl } from '../src/main/externalLinks'

/** Electron hands these links to the user's default app. Every other scheme stays inside Electron. */
describe('isExternalLinkUrl', () => {
  it.each([
    ['https://example.com/docs'],
    ['http://example.com/'],
    ['mailto:support@example.com?subject=Slo']
  ])('opens %s outside the app', (url: string) => {
    expect(isExternalLinkUrl({ url })).toBe(true)
  })

  it.each([
    ['file:///Users/someone/secret.txt'],
    ['javascript:alert(1)'],
    ['data:text/html,hello'],
    ['slo-app://internal'],
    ['not a url']
  ])('keeps %s away from the default app', (url: string) => {
    expect(isExternalLinkUrl({ url })).toBe(false)
  })
})
