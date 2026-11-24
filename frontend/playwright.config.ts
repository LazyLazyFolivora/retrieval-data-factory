import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  outputDir: '../workspace/browser-tests',
  reporter: 'list',
  use: {
    baseURL: 'http://127.0.0.1:5198',
    viewport: { width: 1440, height: 1000 },
    launchOptions: process.env.BROWSER_EXECUTABLE ? { executablePath: process.env.BROWSER_EXECUTABLE } : {},
  },
  webServer: { command: 'npm run dev -- --port 5198 --strictPort', url: 'http://127.0.0.1:5198', reuseExistingServer: false },
})
