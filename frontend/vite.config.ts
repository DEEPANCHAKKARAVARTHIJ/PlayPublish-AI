import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

// The preview server (used by the browser acceptance tests) sends the same security headers
// as the production nginx image. connect-src allows only loopback API origins.
const securityHeaders = {
  'Content-Security-Policy': [
    "default-src 'self'", "script-src 'self'", "style-src 'self'", "img-src 'self' blob: data:",
    "font-src 'self'", "connect-src 'self' http://127.0.0.1:* http://localhost:*", "object-src 'none'",
    "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'",
  ].join('; '),
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'DENY',
  'Referrer-Policy': 'no-referrer',
  'Cross-Origin-Opener-Policy': 'same-origin',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=()',
}

export default defineConfig({
  plugins: [react()],
  server: { port: 5173 },
  preview: { headers: securityHeaders },
  test: { environment: 'jsdom' },
})
