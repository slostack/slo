/** Schemes that open in the user's default app: web pages and mail. Every other link stays out of the default app. */
const EXTERNAL_LINK_PROTOCOLS: readonly string[] = ['https:', 'http:', 'mailto:']

/**
 * True when a link may be handed to the operating system's default app. Anything that does not parse,
 * and any other scheme (`file:`, `javascript:`, a custom app scheme), is refused.
 *
 * @param {{ url: string }} input - The link the window tried to open.
 * @returns {boolean} True for `https:`, `http:` and `mailto:` links.
 */
export function isExternalLinkUrl({ url }: { readonly url: string }): boolean {
  if (!URL.canParse(url)) return false
  return EXTERNAL_LINK_PROTOCOLS.includes(new URL(url).protocol)
}

/** Schemes of a page a browser shows. A sign-in page is always one of these (113.a.2.8 §8). */
const WEB_PAGE_PROTOCOLS: readonly string[] = ['https:', 'http:']

/**
 * True when a link is a web page. Narrower than {@link isExternalLinkUrl}: a mail link is refused, because
 * a sign-in page that main opens by itself must be a page in the browser.
 *
 * @param {{ url: string }} input - The page link a helper sent.
 * @returns {boolean} True for `https:` and `http:` links only.
 */
export function isWebPageUrl({ url }: { readonly url: string }): boolean {
  if (!URL.canParse(url)) return false
  return WEB_PAGE_PROTOCOLS.includes(new URL(url).protocol)
}
