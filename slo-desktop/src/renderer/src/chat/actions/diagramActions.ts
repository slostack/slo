import { DIAGRAM_EXPAND_ACTION } from '../../markdown/diagramRenderer'
import type { DiagramViewer } from '../../markdown/diagramViewer'
import type { ChatActionContext, ChatActionRegistry } from '../chatActionRegistry'

/** Diagram actions (113.a.2.10 §3): the drawn image or its Expand button opens the diagram over the window. */

export interface RegisterDiagramActionsOptions {
  readonly registry: ChatActionRegistry
  readonly diagramViewer: DiagramViewer
}

/** Register the diagram actions on the chat's registry. A slot without a drawn image is ignored. */
export function registerDiagramActions({ registry, diagramViewer }: RegisterDiagramActionsOptions): void {
  registry.register({
    action: DIAGRAM_EXPAND_ACTION,
    handler: ({ trigger }: ChatActionContext): void => {
      const image: HTMLImageElement | null = trigger.closest('figure.diagram')?.querySelector<HTMLImageElement>('img.diagram__image') ?? null
      if (image !== null) diagramViewer.open({ image })
    }
  })
}
