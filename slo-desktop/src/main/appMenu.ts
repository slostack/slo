import type { MenuItemConstructorOptions } from 'electron'

/**
 * Close Window moves off ⌘W (Ctrl+W), as in VS Code: the editor panel uses ⌘W to close its active file tab
 * (114 §8.8), and a menu accelerator would close the window before the page saw the key.
 */
const CLOSE_WINDOW_ACCELERATOR: string = 'Shift+CmdOrCtrl+W'

/**
 * The application menu: Electron's default menu, except that Close Window is bound to {@link CLOSE_WINDOW_ACCELERATOR}.
 * The File and Window menus are spelled out because their built-in roles bind Close Window to CmdOrCtrl+W.
 *
 * @param {{ platform: NodeJS.Platform }} options - `darwin` adds the app menu and the Window menu's "Bring All to Front".
 * @returns {MenuItemConstructorOptions[]} A template for `Menu.buildFromTemplate`.
 */
export function appMenuTemplate({ platform }: { readonly platform: NodeJS.Platform }): MenuItemConstructorOptions[] {
  const isMac: boolean = platform === 'darwin'
  return [
    ...(isMac ? [{ role: 'appMenu' } as const] : []),
    { label: 'File', submenu: [{ role: 'close', accelerator: CLOSE_WINDOW_ACCELERATOR }, ...(isMac ? [] : [{ role: 'quit' } as const])] },
    { role: 'editMenu' },
    { role: 'viewMenu' },
    { label: 'Window', submenu: [{ role: 'minimize' }, { role: 'zoom' }, ...(isMac ? [{ type: 'separator' } as const, { role: 'front' } as const] : [])] }
  ]
}
