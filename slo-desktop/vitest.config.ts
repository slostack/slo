import { defineConfig } from 'vitest/config'

// Main-process and domain tests run under Node (node:sqlite, child processes).
// Renderer tests opt into jsdom with a `// @vitest-environment jsdom` file header.
export default defineConfig({
  test: {
    include: ['tests/**/*.test.ts'],
    environment: 'node'
  }
})
