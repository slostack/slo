/**
 * Lets mermaid's own styles apply while it measures a diagram (113.a.2.10 §3).
 *
 * Mermaid lays a diagram out in the page: it adds a `<style>` element and `style` attributes, then asks the
 * browser how large each label is. This module was written when the CSP was `style-src 'self'`, which blocked both,
 * so labels were measured in the page font and boxes came out the wrong size; it moves both kinds of style onto
 * CSSOM, which every CSP allows. Since 114.a.4 the CSP has `style-src 'self' 'unsafe-inline'` (for Monaco, D17), so
 * the inline styles would now apply anyway; this path keeps mermaid's CSS scoped to its diagram and independent of
 * that choice.
 */

export interface AdoptCssInput {
  /** The CSS mermaid wrote for one diagram. */
  readonly css: string
  /** The id selector of the diagram's `<svg>`, such as `#slo-diagram-0`. Rules outside it are dropped. */
  readonly scopeSelector: string
}

export interface StyleAttributesInput<TResult> {
  /** The element mermaid measures in. Only style attributes set inside it are applied. */
  readonly container: Element
  readonly render: () => Promise<TResult>
}

/** How the diagram renderer makes mermaid's styles count during a measure. */
export interface MeasuringStyles {
  /** Replaces the CSS the page applies for measuring. */
  adoptCss(input: AdoptCssInput): void
  /** Runs `render` while `style` attributes written inside `container` take effect. */
  whileStyleAttributesApply<TResult>(input: StyleAttributesInput<TResult>): Promise<TResult>
}

/**
 * The production measuring styles, or null where the platform has no constructed stylesheets (jsdom, which
 * lays nothing out, so nothing is lost there).
 *
 * @returns {MeasuringStyles | null} Styles applied through CSSOM only.
 */
export function createMeasuringStyles(): MeasuringStyles | null {
  if (!supportsConstructedStyleSheets()) return null
  return new CssomMeasuringStyles()
}

function supportsConstructedStyleSheets(): boolean {
  return typeof CSSStyleSheet === 'function' && 'replaceSync' in CSSStyleSheet.prototype && 'adoptedStyleSheets' in document
}

class CssomMeasuringStyles implements MeasuringStyles {
  /** One sheet for the life of the page. It is added to the document on first use and then only refilled. */
  private readonly sheet: CSSStyleSheet = new CSSStyleSheet()
  private isAdopted: boolean = false

  adoptCss({ css, scopeSelector }: AdoptCssInput): void {
    this.sheet.replaceSync(css)
    removeUnscopedRules({ sheet: this.sheet, scopeSelector })
    if (this.isAdopted) return
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, this.sheet]
    this.isAdopted = true
  }

  /**
   * A strict CSP blocks `setAttribute('style', …)` and allows `element.style` (today's CSP allows both, see the
   * module comment). For the length of the render, a style attribute set inside the container is written through
   * `element.style` instead. Renders run one
   * at a time, and the original method is put back even when the render fails or times out.
   */
  async whileStyleAttributesApply<TResult>({ container, render }: StyleAttributesInput<TResult>): Promise<TResult> {
    const setAttribute: typeof Element.prototype.setAttribute = Element.prototype.setAttribute
    Element.prototype.setAttribute = function (this: Element, name: string, value: string): void {
      if (name === 'style' && hasInlineStyle(this) && container.contains(this)) this.style.cssText = value
      else setAttribute.call(this, name, value)
    }
    try {
      return await render()
    } finally {
      Element.prototype.setAttribute = setAttribute
    }
  }
}

function hasInlineStyle(element: Element): element is HTMLElement | SVGElement {
  return element instanceof HTMLElement || element instanceof SVGElement
}

/**
 * The sheet applies to the whole document, and a diagram's source can add CSS of its own (mermaid's
 * `themeCSS`). Only plain rules whose every selector starts at the diagram keep their place, so no diagram
 * can restyle the app.
 */
function removeUnscopedRules({ sheet, scopeSelector }: { readonly sheet: CSSStyleSheet; readonly scopeSelector: string }): void {
  for (let index: number = sheet.cssRules.length - 1; index >= 0; index -= 1) {
    const rule: CSSRule = sheet.cssRules[index]
    const isScoped: boolean = rule instanceof CSSStyleRule && isScopedSelectorText({ selectorText: rule.selectorText, scopeSelector })
    if (!isScoped) sheet.deleteRule(index)
  }
}

const IDENTIFIER_CHARACTER: RegExp = /[\w-]/

/**
 * True when every selector in the list starts with the scope selector as a whole id. A list is split at
 * each comma, so a selector with a comma inside brackets counts as unscoped and its rule is dropped.
 *
 * @param {string} options.selectorText - A rule's selector list, such as `#a .node, #a .label`.
 * @param {string} options.scopeSelector - The id selector every selector must start with.
 * @returns {boolean} False when any selector could match outside the scope.
 */
export function isScopedSelectorText({ selectorText, scopeSelector }: { readonly selectorText: string; readonly scopeSelector: string }): boolean {
  return selectorText.split(',').every((selector: string): boolean => {
    const trimmed: string = selector.trim()
    return trimmed.startsWith(scopeSelector) && !IDENTIFIER_CHARACTER.test(trimmed.charAt(scopeSelector.length))
  })
}
