import { LOCAL_NODE_ID, type ModelOption, type NodeId, type SidebarSession, type SloDesktopBridge } from '../../../shared/contract'
import type { ComposerSlashCommands } from '../chat/composer'
import type { SettingsChipName } from '../chat/settingsChips'
import { SlashCommandSource } from '../chat/slashCommands/slashCommandSource'

export interface BuildComposerSlashCommandsOptions {
  readonly bridge: Pick<SloDesktopBridge, 'listSlashCommands' | 'listModels'>
  /** The selected root session: the composer sends to it, so its node lists the commands. Null before a selection. */
  readonly selectedSession: () => SidebarSession | null
  /** The model the selected session runs or is switching to; null while its settings are unread. */
  readonly selectedModelName: () => string | null
  /** Opens a settings chip's menu; false when that chip cannot open now. */
  readonly openSettingsPicker: (input: { readonly picker: SettingsChipName }) => boolean
}

/**
 * Build the composer's slash-command help for the app (114.b.P §4.3). Commands come from the selected session's
 * node; `/model` adds the signed-in models and `/reasoning` the levels of the session's model, the same lists the
 * settings chips show.
 *
 * @returns {ComposerSlashCommands} The source and the settings-picker hook the composer takes.
 */
export function buildComposerSlashCommands({
  bridge,
  selectedSession,
  selectedModelName,
  openSettingsPicker
}: BuildComposerSlashCommandsOptions): ComposerSlashCommands {
  const nodeIdOf = (): NodeId => selectedSession()?.nodeId ?? LOCAL_NODE_ID
  const listModels = (): Promise<ModelOption[]> => bridge.listModels({ nodeId: nodeIdOf() })
  return {
    source: new SlashCommandSource({
      listCommands: (input: { readonly nodeId: NodeId }) => bridge.listSlashCommands(input),
      nodeIdOf,
      sessionArgumentChoices: {
        model: async (): Promise<readonly string[]> => (await listModels()).map((model: ModelOption): string => model.modelName),
        reasoning: async (): Promise<readonly string[]> => {
          const modelName: string | null = selectedModelName()
          return (await listModels()).find((model: ModelOption): boolean => model.modelName === modelName)?.reasoningLevels ?? []
        }
      }
    }),
    openSettingsPicker
  }
}
