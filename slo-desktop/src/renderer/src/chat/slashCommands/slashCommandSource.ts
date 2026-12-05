import type { NodeId, SlashCommand } from '../../../../shared/contract'
import {
  EMPTY_SLASH_COMPLETION,
  buildArgumentCompletion,
  buildCommandCompletion,
  findSlashCommand,
  parseSlashDraft,
  type SlashCompletion,
  type SlashDraft
} from './slashCompletion'

/** Loads the argument choices that depend on the session, such as the signed-in models for `/model`. */
export type SessionArgumentChoicesLoader = () => Promise<readonly string[]>

export interface SlashCommandSourceOptions {
  /** Lists one node's commands: its helper's registry (114.b.P §2). */
  readonly listCommands: (input: { readonly nodeId: NodeId }) => Promise<SlashCommand[]>
  /** The node of the session the composer sends to, read at the time of asking. */
  readonly nodeIdOf: () => NodeId
  /** Session choices by command name, offered after the registry's own choices. */
  readonly sessionArgumentChoices?: Readonly<Record<string, SessionArgumentChoicesLoader>>
}

/**
 * The slash commands the composer offers, and what to offer for a draft (114.b.P §4.3).
 *
 * The list is loaded once per node and kept for the window's life: a helper's registry does not change while it
 * runs. A failed load is not kept, so the next ask retries. Every failure reads as "nothing to offer": typing a
 * command still works without the list.
 */
export class SlashCommandSource {
  private readonly listCommands: SlashCommandSourceOptions['listCommands']
  private readonly nodeIdOf: SlashCommandSourceOptions['nodeIdOf']
  private readonly sessionArgumentChoices: Readonly<Record<string, SessionArgumentChoicesLoader>>
  /** One load per node; a rejected load is removed when it fails. */
  private readonly commandsByNodeId: Map<NodeId, Promise<SlashCommand[]>> = new Map()

  constructor({ listCommands, nodeIdOf, sessionArgumentChoices = {} }: SlashCommandSourceOptions) {
    this.listCommands = listCommands
    this.nodeIdOf = nodeIdOf
    this.sessionArgumentChoices = sessionArgumentChoices
  }

  /**
   * Return the current node's commands in display order.
   *
   * @returns {Promise<readonly SlashCommand[]>} The commands.
   * @throws {DesktopBridgeError} When the helper could not list them, for example an older helper (`unknown_operation`).
   */
  commands(): Promise<readonly SlashCommand[]> {
    const nodeId: NodeId = this.nodeIdOf()
    const known: Promise<SlashCommand[]> | undefined = this.commandsByNodeId.get(nodeId)
    if (known !== undefined) return known
    const loading: Promise<SlashCommand[]> = this.listCommands({ nodeId })
    this.commandsByNodeId.set(nodeId, loading)
    loading.catch((): void => {
      if (this.commandsByNodeId.get(nodeId) === loading) this.commandsByNodeId.delete(nodeId)
    })
    return loading
  }

  /**
   * Return what the autocomplete offers for a draft. Never rejects.
   *
   * @param {{ draft: string }} options - The composer's text as typed.
   * @returns {Promise<SlashCompletion>} The rows, or none when the draft is no slash line or a load failed.
   */
  async completionFor({ draft }: { readonly draft: string }): Promise<SlashCompletion> {
    const slashDraft: SlashDraft = parseSlashDraft({ draft })
    if (slashDraft.kind === 'none') return EMPTY_SLASH_COMPLETION
    const commands: readonly SlashCommand[] | null = await this.commandsOrNull()
    if (commands === null) return EMPTY_SLASH_COMPLETION
    if (slashDraft.kind === 'command') return buildCommandCompletion({ draft, query: slashDraft.query, commands })
    const command: SlashCommand | null = findSlashCommand({ token: slashDraft.commandToken, commands })
    if (command === null) return EMPTY_SLASH_COMPLETION
    const choices: readonly string[] = await this.argumentChoicesOf({ command })
    return buildArgumentCompletion({ draft, command, query: slashDraft.query, choices })
  }

  private async commandsOrNull(): Promise<readonly SlashCommand[] | null> {
    try {
      return await this.commands()
    } catch {
      return null
    }
  }

  /** The registry's choices, then the session's, each once. A session load that fails adds none. */
  private async argumentChoicesOf({ command }: { readonly command: SlashCommand }): Promise<readonly string[]> {
    const loadSessionChoices: SessionArgumentChoicesLoader | undefined = Object.hasOwn(this.sessionArgumentChoices, command.name)
      ? this.sessionArgumentChoices[command.name]
      : undefined
    const sessionChoices: readonly string[] = loadSessionChoices === undefined ? [] : await loadSessionChoices().catch((): readonly string[] => [])
    return [...new Set([...command.argumentChoices, ...sessionChoices])]
  }
}
