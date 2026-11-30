// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { DiagramViewer } from '../src/renderer/src/markdown/diagramViewer'

/** The enlarged diagram view (113.a.2.10 §8): one diagram over the whole window, at any zoom. */

const IMAGE_SOURCE: string = 'data:image/svg+xml;base64,PHN2Zy8+'
const DIAGRAM_WIDTH_PX: number = 400

function drawnImage(): HTMLImageElement {
  const image: HTMLImageElement = document.createElement('img')
  image.setAttribute('src', IMAGE_SOURCE)
  image.setAttribute('width', String(DIAGRAM_WIDTH_PX))
  image.setAttribute('height', '200')
  return image
}

function overlay(): HTMLElement | null {
  return document.querySelector<HTMLElement>('.diagram-viewer')
}

function viewerImage(): HTMLImageElement {
  return overlay()!.querySelector<HTMLImageElement>('img.diagram-viewer__image')!
}

function press({ action }: { readonly action: string }): void {
  overlay()!.querySelector<HTMLButtonElement>(`button[data-viewer-action="${action}"]`)!.click()
}

describe('DiagramViewer', (): void => {
  afterEach((): void => {
    document.body.replaceChildren()
  })

  it('WHEN a drawn diagram is opened THEN a modal over the window shows the same image, fitted to the view', (): void => {
    const viewer: DiagramViewer = new DiagramViewer()

    viewer.open({ image: drawnImage() })

    expect(overlay()?.getAttribute('role')).toBe('dialog')
    expect(overlay()?.getAttribute('aria-modal')).toBe('true')
    expect(viewerImage().getAttribute('src')).toBe(IMAGE_SOURCE)
    expect(overlay()?.getAttribute('data-zoom')).toBe('fit')
    expect(viewerImage().style.width).toBe('')
  })

  it('WHEN Actual size is pressed THEN the image is shown at the diagram width, and Zoom in enlarges it by a quarter', (): void => {
    const viewer: DiagramViewer = new DiagramViewer()
    viewer.open({ image: drawnImage() })

    press({ action: 'actual-size' })
    expect(overlay()?.getAttribute('data-zoom')).toBe('scaled')
    expect(viewerImage().style.width).toBe(`${DIAGRAM_WIDTH_PX}px`)

    press({ action: 'zoom-in' })
    expect(viewerImage().style.width).toBe(`${DIAGRAM_WIDTH_PX * 1.25}px`)

    press({ action: 'zoom-out' })
    press({ action: 'zoom-out' })
    expect(viewerImage().style.width).toBe(`${DIAGRAM_WIDTH_PX * 0.75}px`)
  })

  it('WHEN Fit is pressed after zooming THEN the image fits the view again', (): void => {
    const viewer: DiagramViewer = new DiagramViewer()
    viewer.open({ image: drawnImage() })
    press({ action: 'zoom-in' })

    press({ action: 'fit' })

    expect(overlay()?.getAttribute('data-zoom')).toBe('fit')
    expect(viewerImage().style.width).toBe('')
  })

  it.each<{ readonly name: string; readonly close: () => void }>([
    { name: 'the Close button is pressed', close: (): void => press({ action: 'close' }) },
    { name: 'Escape is pressed', close: (): void => void overlay()!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })) },
    { name: 'the backdrop is clicked', close: (): void => overlay()!.click() }
  ])('WHEN $name THEN the viewer closes and leaves nothing in the page', ({ close }): void => {
    const viewer: DiagramViewer = new DiagramViewer()
    viewer.open({ image: drawnImage() })

    close()

    expect(overlay()).toBeNull()
  })

  it('WHEN the image itself is clicked THEN the viewer stays open', (): void => {
    const viewer: DiagramViewer = new DiagramViewer()
    viewer.open({ image: drawnImage() })

    viewerImage().click()

    expect(overlay()).not.toBeNull()
  })

  it('WHEN a second diagram is opened THEN it replaces the first', (): void => {
    const viewer: DiagramViewer = new DiagramViewer()
    viewer.open({ image: drawnImage() })

    viewer.open({ image: drawnImage() })

    expect(document.querySelectorAll('.diagram-viewer')).toHaveLength(1)
  })
})
