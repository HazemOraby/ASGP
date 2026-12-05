import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { readFileSync } from 'node:fs'

// Supply a locally trusted certificate; never bypass TLS verification.
const https = process.env.ASGP_TLS_CERT && process.env.ASGP_TLS_KEY
  ? { cert:readFileSync(process.env.ASGP_TLS_CERT), key:readFileSync(process.env.ASGP_TLS_KEY) }
  : undefined
const proxy={'/api':{target:process.env.ASGP_API_PROXY_TARGET || 'http://127.0.0.1:8000',headers:https?{'X-Forwarded-Proto':'https'}:{}}}
export default defineConfig({
  plugins:[react()],
  server:{https,proxy},
  preview:{https,proxy},
})
