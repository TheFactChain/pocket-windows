import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  base: '/admin/',
  plugins: [react()],
  build: {
    rollupOptions: {
      input: { index: 'index.html', storefront: 'src/storefront.jsx' },
      output: { entryFileNames: chunk => chunk.name === 'storefront' ? 'assets/storefront.js' : 'assets/[name]-[hash].js' }
    }
  }
});
