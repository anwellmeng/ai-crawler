import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

// The service serves index.html at "/" and everything else under /static/app/.
export default defineConfig(({ command }) => ({
  base: command === 'build' ? '/static/app/' : '/',
  plugins: [react()],
  build: {
    outDir: '../src/author_crawler/web/static/app',
    emptyOutDir: true,
    // The service's content policy allows no data: URLs and no inline scripts.
    assetsInlineLimit: 0,
    modulePreload: { polyfill: false },
  },
  // `npm run dev` against dev/mock_server.py (python3 dev/mock_server.py).
  server: { proxy: { '/api': 'http://127.0.0.1:8765', '/auth': 'http://127.0.0.1:8765', '/__mock': 'http://127.0.0.1:8765' } },
}));
