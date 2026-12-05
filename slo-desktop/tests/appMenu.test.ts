import type { MenuItemConstructorOptions } from 'electron'
import { describe, expect, it } from 'vitest'
import { appMenuTemplate } from '../src/main/appMenu'

/**
 * 114.a.4 PR 2: ⌘W (Ctrl+W) belongs to the editor panel, which closes its active file tab. Electron's default menu
 * binds it to Close Window, which would close the window before the page sees the key.
 */

function menuItemsOf({ template }: { readonly template: readonly MenuItemConstructorOptions[] }): MenuItemConstructorOptions[] {
  return template.flatMap((item: MenuItemConstructorOptions) => [item, ...(Array.isArray(item.submenu) ? menuItemsOf({ template: item.submenu }) : [])])
}

describe('appMenuTemplate', () => {
  it.each([['darwin' as const], ['linux' as const], ['win32' as const]])('leaves CmdOrCtrl+W to the page and closes the window with Shift+CmdOrCtrl+W on %s', (platform: NodeJS.Platform) => {
    const items: MenuItemConstructorOptions[] = menuItemsOf({ template: appMenuTemplate({ platform }) })

    expect(items.filter((item: MenuItemConstructorOptions) => item.role === 'close')).toEqual([{ role: 'close', accelerator: 'Shift+CmdOrCtrl+W' }])
    expect(items.some((item: MenuItemConstructorOptions) => item.role === 'windowMenu' || item.role === 'fileMenu')).toBe(false)
  })

  it('keeps the standard edit and view menus, and the app menu on macOS only', () => {
    expect(appMenuTemplate({ platform: 'darwin' }).map((item: MenuItemConstructorOptions) => item.role ?? item.label)).toEqual(['appMenu', 'File', 'editMenu', 'viewMenu', 'Window'])
    expect(appMenuTemplate({ platform: 'linux' }).map((item: MenuItemConstructorOptions) => item.role ?? item.label)).toEqual(['File', 'editMenu', 'viewMenu', 'Window'])
  })
})
