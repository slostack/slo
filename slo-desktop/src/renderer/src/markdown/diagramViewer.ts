import { buildElement } from '../dom/buildElement'
import '../styles/diagram.css'

/**
 * Shows one drawn diagram over the whole window (113.a.2.10 §8). The chat column is narrow, so a large
 * diagram is scaled down there until its text is hard to read. Here it fits the window, or is shown at any zoom
 * and scrolled. The image is the same `data:` image the chat shows, so nothing new reaches the page.
 */

/** How the image is sized: to fit the view, or at a zoom factor of its own size. */
type ViewerZoom = { readonly kind: 'fit' } | { readonly kind: 'scaled'; readonly factor: number }

type ViewerAction = 'fit' | 'actual-size' | 'zoom-in' | 'zoom-out' | 'close'

const VIEWER_ACTION_ATTRIBUTE: string = 'data-viewer-action'
const ZOOM_ATTRIBUTE: string = 'data-zoom'
/** One press of Zoom in or Zoom out changes the factor by this much. */
const ZOOM_STEP: number = 0.25
const MIN_ZOOM_FACTOR: number = 0.25
const MAX_ZOOM_FACTOR: number = 8
const FIT_ZOOM: ViewerZoom = { kind: 'fit' }
/** Used when the drawn image carries no width: the default width of an image without a size. */
const FALLBACK_WIDTH_PX: number = 300

const TOOLBAR_BUTTONS: readonly { readonly action: ViewerAction; readonly label: string }[] = [
  { action: 'fit', label: 'Fit' },
  { action: 'actual-size', label: 'Actual size' },
  { action: 'zoom-out', label: 'Zoom out' },
  { action: 'zoom-in', label: 'Zoom in' },
  { action: 'close', label: 'Close' }
]

/** The open view: its overlay, its image, the diagram's own width and the current zoom. */
interface OpenDiagram {
  readonly overlayElement: HTMLElement
  readonly imageElement: HTMLImageElement
  readonly naturalWidthPx: number
  zoom: ViewerZoom
}

/** The enlarged view of a diagram. At most one is open; opening another replaces it. */
export class DiagramViewer {
  private openDiagram: OpenDiagram | null = null

  /**
   * Opens the diagram over the window, fitted to it. Close with the Close button, Escape or a click on the backdrop.
   *
   * @param {HTMLImageElement} options.image - The drawn image in the chat. Its source and width are read; it is not moved.
   */
  open({ image }: { readonly image: HTMLImageElement }): void {
    this.close()
    const imageElement: HTMLImageElement = buildElement({
      tagName: 'img',
      className: 'diagram-viewer__image',
      attributes: { alt: 'Diagram', src: image.getAttribute('src') ?? '' }
    })
    const overlayElement: HTMLElement = buildOverlay({ imageElement })
    overlayElement.addEventListener('click', (event: Event): void => this.handleClick({ event }))
    overlayElement.addEventListener('keydown', (event: KeyboardEvent): void => {
      if (event.key === 'Escape') this.close()
    })
    this.openDiagram = { overlayElement, imageElement, naturalWidthPx: widthOf({ image }), zoom: FIT_ZOOM }
    document.body.append(overlayElement)
    this.showZoom({ zoom: FIT_ZOOM })
    overlayElement.focus()
  }

  /** Removes the view from the page. Safe to call when nothing is open. */
  close(): void {
    this.openDiagram?.overlayElement.remove()
    this.openDiagram = null
  }

  private handleClick({ event }: { readonly event: Event }): void {
    const target: EventTarget | null = event.target
    if (!(target instanceof Element) || this.openDiagram === null) return
    // A click on the backdrop itself, outside the toolbar and the image, closes the view.
    if (target === this.openDiagram.overlayElement || target.classList.contains('diagram-viewer__stage')) {
      this.close()
      return
    }
    const action: string | null = target.closest(`[${VIEWER_ACTION_ATTRIBUTE}]`)?.getAttribute(VIEWER_ACTION_ATTRIBUTE) ?? null
    if (action !== null) this.perform({ action: action as ViewerAction })
  }

  private perform({ action }: { readonly action: ViewerAction }): void {
    switch (action) {
      case 'close':
        this.close()
        return
      case 'fit':
        this.showZoom({ zoom: FIT_ZOOM })
        return
      case 'actual-size':
        this.showZoom({ zoom: { kind: 'scaled', factor: 1 } })
        return
      case 'zoom-in':
        this.showZoom({ zoom: this.steppedZoom({ step: ZOOM_STEP }) })
        return
      case 'zoom-out':
        this.showZoom({ zoom: this.steppedZoom({ step: -ZOOM_STEP }) })
        return
    }
  }

  /** The next zoom factor. Stepping from the fitted view starts at the diagram's own size. */
  private steppedZoom({ step }: { readonly step: number }): ViewerZoom {
    const currentFactor: number = this.openDiagram?.zoom.kind === 'scaled' ? this.openDiagram.zoom.factor : 1
    return { kind: 'scaled', factor: Math.min(MAX_ZOOM_FACTOR, Math.max(MIN_ZOOM_FACTOR, currentFactor + step)) }
  }

  /**
   * Sizes the image for the zoom. The width is set through `element.style`, which the CSP allows; a fitted image
   * has no width of its own and is sized by CSS.
   */
  private showZoom({ zoom }: { readonly zoom: ViewerZoom }): void {
    if (this.openDiagram === null) return
    this.openDiagram.zoom = zoom
    this.openDiagram.overlayElement.setAttribute(ZOOM_ATTRIBUTE, zoom.kind)
    this.openDiagram.imageElement.style.width = zoom.kind === 'fit' ? '' : `${this.openDiagram.naturalWidthPx * zoom.factor}px`
  }
}

function buildOverlay({ imageElement }: { readonly imageElement: HTMLImageElement }): HTMLElement {
  const toolbarElement: HTMLElement = buildElement({
    tagName: 'div',
    className: 'diagram-viewer__bar',
    children: TOOLBAR_BUTTONS.map(
      ({ action, label }: { readonly action: ViewerAction; readonly label: string }): HTMLElement =>
        buildElement({ tagName: 'button', className: 'btn btn--ghost', attributes: { type: 'button', [VIEWER_ACTION_ATTRIBUTE]: action }, text: label })
    )
  })
  const stageElement: HTMLElement = buildElement({ tagName: 'div', className: 'diagram-viewer__stage', children: [imageElement] })
  return buildElement({
    tagName: 'div',
    className: 'diagram-viewer',
    attributes: { role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Diagram', tabindex: '-1' },
    children: [toolbarElement, stageElement]
  })
}

function widthOf({ image }: { readonly image: HTMLImageElement }): number {
  const width: number = Number(image.getAttribute('width'))
  return width > 0 ? width : FALLBACK_WIDTH_PX
}
