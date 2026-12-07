import { useState } from 'react'
import { useAuthStore } from '../store/authStore'
import Brand from './Brand'
import './LoginForm.css'

export default function LoginForm() {
  const login = useAuthStore((s) => s.login)
  const isAuthenticating = useAuthStore((s) => s.isAuthenticating)
  const error = useAuthStore((s) => s.error)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(false)

  const onSubmit = (event: React.FormEvent) => {
    event.preventDefault()
    login(username, password, remember).catch(() => {
      // エラーメッセージは authStore 側の state に入るのでここでは握りつぶす
    })
  }

  return (
    <div className="login-form">
      <form className="login-form__card" onSubmit={onSubmit} aria-label="ログイン">
        <Brand size="login" />
        <label className="login-form__field">
          ユーザー名
          <input
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoComplete="username"
            required
          />
        </label>
        <label className="login-form__field">
          パスワード
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            required
          />
        </label>
        <label className="login-form__remember">
          <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
          このブラウザでログインを保つ
        </label>
        {error && <p className="login-form__error">{error}</p>}
        <button className="btn-primary" type="submit" disabled={isAuthenticating}>
          {isAuthenticating ? 'ログイン中...' : 'ログイン'}
        </button>
        <p className="login-form__version">{__APP_VERSION__}</p>
      </form>
    </div>
  )
}
