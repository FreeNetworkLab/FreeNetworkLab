import react from '@vitejs/plugin-react'
import { execSync } from 'node:child_process'
import { defineConfig, loadEnv } from 'vite'

// 画面に出す版。リリースのビルドは FNL_VERSION（タグ名。release.yml と Dockerfile が渡す）、手元のビルドは git describe
function appVersion(): string {
  if (process.env.FNL_VERSION) return process.env.FNL_VERSION
  try {
    return execSync('git describe --tags --always --dirty', { stdio: ['ignore', 'pipe', 'ignore'] }).toString().trim()
  } catch {
    return 'dev'
  }
}

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  // 開発サーバーはHostヘッダーが許可リストに無いと403を返す（DNSリバインディング対策）。
  // IPアドレス・localhostは常に許可されるので、ホスト名でアクセスする場合はここに足す。
  // 追加は`.env`の`ALLOWED_HOSTS`（カンマ区切り、例: fnl,lab.example.local）で行う。
  const env = loadEnv(mode, process.cwd(), '')
  const extraHosts = (env.ALLOWED_HOSTS ?? '').split(',').map((s) => s.trim()).filter(Boolean)
  return {
    plugins: [react()],
    define: { __APP_VERSION__: JSON.stringify(appVersion()) },
    server: { allowedHosts: ['fnl', 'fnl.example.com', ...extraHosts] },
  }
})
