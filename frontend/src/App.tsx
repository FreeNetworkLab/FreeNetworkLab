import { useCallback, useEffect, useRef, useState } from 'react'
import TopologyEditor from './components/TopologyEditor'
import Home from './components/Home'
import ConsolePane from './components/ConsolePane'
import LoginForm from './components/LoginForm'
import ShareViewer from './components/ShareViewer'
import { getSharedLab, shareIdFromHash, type ShareRole } from './api/collabClient'
import { listUsers, setShareRoute } from './api/client'
import AdminUsers from './components/AdminUsers'
import ChangePasswordDialog from './components/ChangePasswordDialog'
import Brand from './components/Brand'
import ServerStatusBar, {
  SERVER_STATUS_ITEMS,
  readServerStatusItems,
  saveServerStatusItems,
  type ServerStatusItem,
} from './components/ServerStatusBar'
import { useAuthStore } from './store/authStore'
import { useUiStore } from './store/uiStore'
import './App.css'
import { Icon } from './components/Icon'

type Theme = 'light' | 'dark'

// ナビのタブボタンは持たない（2026-10-06決定）。ロゴクリックで常にホームに戻れるので、
// 「ホーム」ボタンを別に置くのは冗長だった。トポロジエディタ（'editor'）・統合コンソールも
// 単独のタブは持たず、ホームからの導線経由でしか開けない専用画面（設計メモ（非公開）参照）

function readInitialTheme(): Theme {
  try {
    const saved = localStorage.getItem('theme')
    if (saved === 'light' || saved === 'dark') return saved
  } catch {
    // localStorageが使えない環境（プライベートブラウジング等）では無視してlightにフォールバック
  }
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

function App() {
  const view = useUiStore((s) => s.view)
  const editorTarget = useUiStore((s) => s.editorTarget)
  const setView = useUiStore((s) => s.setView)
  const consolePanelDocked = useUiStore((s) => s.consolePanelDocked)
  const consolePanelWidth = useUiStore((s) => s.consolePanelWidth)
  const setConsolePanelWidth = useUiStore((s) => s.setConsolePanelWidth)
  const [theme, setTheme] = useState<Theme>(readInitialTheme)
  // 共有リンク（#/share/<合言葉>）で開いた時は、ログイン後に閲覧専用画面を出す（2026-10-16）
  const [shareId, setShareId] = useState(() => shareIdFromHash(window.location.hash))
  useEffect(() => {
    const onHash = () => setShareId(shareIdFromHash(window.location.hash))
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])
  const username = useAuthStore((s) => s.username)
  const openEditor = useUiStore((s) => s.openEditor)
  // 共有リンクの権限を調べた結果。editなら、そのラボを通常のエディタで開く（APIはcollab-proxy経由、2026-10-17）
  const [shareState, setShareState] = useState<
    { shareId: string; role: ShareRole; labName: string; owner: string } | { shareId: string; error: string } | null
  >(null)
  useEffect(() => {
    if (!shareId || !username) {
      setShareRoute(null)
      setShareState(null)
      return
    }
    let cancelled = false
    getSharedLab(shareId).then(
      (lab) => {
        if (cancelled) return
        if (lab.role === 'edit') {
          setShareRoute(shareId)
          openEditor({ mode: 'edit', labName: lab.labName })
        }
        setShareState({ shareId, role: lab.role, labName: lab.labName, owner: lab.owner })
      },
      (e) => {
        if (!cancelled) setShareState({ shareId, error: e instanceof Error ? e.message : '共有を開けませんでした' })
      },
    )
    return () => {
      cancelled = true
      setShareRoute(null)
    }
  }, [shareId, username, openEditor])
  const leaveShare = () => {
    window.location.hash = ''
    setView('home')
  }
  const logout = useAuthStore((s) => s.logout)
  // 管理者（clab_admins）かどうか。ユーザー一覧のAPIは管理者だけが呼べる（一般の利用者は403）ので、
  // ログイン後に1回呼んで、通れば管理者としてナビに「ユーザー管理」を出す（2026-11-16）
  const [passwordDialogOpen, setPasswordDialogOpen] = useState(false)
  const [adminUser, setAdminUser] = useState<string | null>(null)
  useEffect(() => {
    if (!username || shareId) return
    let cancelled = false
    listUsers().then(
      () => !cancelled && setAdminUser(username),
      () => undefined,
    )
    return () => {
      cancelled = true
    }
  }, [username, shareId])
  // 別のアカウントでログインし直した時に、前の人の結果を引き継がないよう、ユーザー名で照合する
  const isAdmin = !!username && !shareId && adminUser === username
  const resizingRef = useRef(false)
  // 画面下部に出すサーバーの使用状況（2026-10-14追加、components/ServerStatusBar.tsx）
  const [statusItems, setStatusItems] = useState<ServerStatusItem[]>(readServerStatusItems)
  const [statusMenuOpen, setStatusMenuOpen] = useState(false)
  const statusMenuRef = useRef<HTMLDivElement>(null)
  const toggleStatusItem = (key: ServerStatusItem) => {
    setStatusItems((prev) => {
      const next = SERVER_STATUS_ITEMS.map((i) => i.key).filter((k) => (k === key ? !prev.includes(k) : prev.includes(k)))
      saveServerStatusItems(next)
      return next
    })
  }
  useEffect(() => {
    if (!statusMenuOpen) return
    const onDown = (e: MouseEvent) => {
      if (!statusMenuRef.current?.contains(e.target as Node)) setStatusMenuOpen(false)
    }
    window.addEventListener('mousedown', onDown)
    return () => window.removeEventListener('mousedown', onDown)
  }, [statusMenuOpen])

  useEffect(() => {
    document.documentElement.dataset.theme = theme
    try {
      localStorage.setItem('theme', theme)
    } catch {
      // 保存できなくても表示自体は問題ないので無視
    }
  }, [theme])

  // ドッキングパネルの幅をドラッグで調整できるようにする（2026-10-05追加：
  // 「右側コンソールのサイズが調整できない」という指摘に対応）。
  // パネルは右端固定・左端がハンドルなので、ポインタのX座標とウィンドウ幅の差がそのまま幅になる
  const onResizeStart = useCallback(
    (event: React.MouseEvent) => {
      event.preventDefault()
      resizingRef.current = true
      const onMove = (e: MouseEvent) => {
        if (!resizingRef.current) return
        setConsolePanelWidth(window.innerWidth - e.clientX)
      }
      const onUp = () => {
        resizingRef.current = false
        window.removeEventListener('mousemove', onMove)
        window.removeEventListener('mouseup', onUp)
      }
      window.addEventListener('mousemove', onMove)
      window.addEventListener('mouseup', onUp)
    },
    [setConsolePanelWidth],
  )

  // 共有リンクもログインが要る（ログイン後にそのまま閲覧画面へ。リンクのハッシュは残る）
  if (!username) {
    return <LoginForm />
  }

  const sharing = shareId && shareState && shareState.shareId === shareId ? shareState : null
  if (shareId && !sharing) return <div className="share-loading">共有を開いています…</div>
  if (sharing && 'error' in sharing) {
    return (
      <div className="share-loading">
        {sharing.error}
        <div>
          <button onClick={leaveShare}>ホームへ戻る</button>
        </div>
      </div>
    )
  }
  if (sharing && sharing.role === 'view') {
    return <ShareViewer shareId={sharing.shareId} />
  }
  const editing = sharing && !('error' in sharing) ? sharing : null

  const consoleDocked = consolePanelDocked && view === 'editor'

  return (
    <div className="app-shell">
      <nav className="app-nav">
        <Brand size="nav" onClick={() => (editing ? leaveShare() : setView('home'))} />
        {editing && (
          <span className="app-nav__share" title="共有されたラボを、持ち主のアカウントの権限で編集しています">
            共有を編集中：{editing.labName}（持ち主 @{editing.owner}）
          </span>
        )}
        <div className="app-nav__spacer" />
        {isAdmin && (
          <button
            className="app-nav__btn"
            onClick={() => setView(view === 'admin' ? 'home' : 'admin')}
            title="ユーザー管理（管理者だけ）"
            aria-label="ユーザー管理"
            aria-pressed={view === 'admin'}
          >
            <Icon name="users" />
          </button>
        )}
        <div className="server-status-menu" ref={statusMenuRef}>
          <button
            className="app-nav__btn"
            onClick={() => setStatusMenuOpen((v) => !v)}
            title="画面下部に出すサーバーの使用状況を選ぶ"
            aria-label="サーバーの使用状況の表示設定"
            aria-expanded={statusMenuOpen}
          >
            <Icon name="chart" />
          </button>
          {statusMenuOpen && (
            <div className="server-status-menu__panel">
              <h4>サーバーの使用状況を表示</h4>
              {SERVER_STATUS_ITEMS.map((item) => (
                <label key={item.key}>
                  <input
                    type="checkbox"
                    checked={statusItems.includes(item.key)}
                    onChange={() => toggleStatusItem(item.key)}
                  />
                  {item.label}
                </label>
              ))}
            </div>
          )}
        </div>
        <button
          className="app-nav__btn"
          onClick={() => setTheme((t) => (t === 'light' ? 'dark' : 'light'))}
          title={theme === 'light' ? 'ダークモードに切り替える' : 'ライトモードに切り替える'}
          aria-label={theme === 'light' ? 'ダークモードに切り替える' : 'ライトモードに切り替える'}
        >
          <Icon name={theme === 'light' ? 'moon' : 'sun'} />
        </button>
        <span className="app-nav__user">@{username}</span>
        <button className="app-nav__btn" onClick={() => setPasswordDialogOpen(true)} title="パスワードを変える" aria-label="パスワードの変更">
          <Icon name="key" />
        </button>
        <button className="app-nav__btn" onClick={logout} title="ログアウト" aria-label="ログアウト">
          <Icon name="logout" />
        </button>
      </nav>
      <div className="app-content">
        {view === 'home' && !editing && <Home />}
        {view === 'admin' && isAdmin && <AdminUsers />}
        {/* 対象のラボが変わる時（設定つきYAMLのインポートで新規→編集に切り替わる時など）は、作り直して読み込み直す */}
        {view === 'editor' && <TopologyEditor key={editorTarget.mode === 'edit' ? `edit:${editorTarget.labName}` : 'new'} />}
        {/* ConsolePane（xterm.js＋WebSocket接続を持つ）はApp直下にこの1箇所だけマウントする。
            トポロジエディタ側にもう1つ同じConsolePaneをマウントすると同じセッションへの接続が
            二重に張られてしまい片方が無反応になる不具合になっていたため（2026-09-29修正）、
            表示位置はCSSだけで切り替える：トポロジエディタ右側にドッキング／非表示
            （統合コンソールの単独タブは廃止済み、2026-10-05決定） */}
        <div
          className={`app-content__console app-content__console--${consoleDocked ? 'docked' : 'hidden'}`}
          style={consoleDocked ? { width: consolePanelWidth } : undefined}
          hidden={!consoleDocked}
        >
          {consoleDocked && (
            <div className="app-content__console-resizer" onMouseDown={onResizeStart} title="ドラッグして幅を調整" />
          )}
          <ConsolePane />
        </div>
      </div>
      {passwordDialogOpen && <ChangePasswordDialog onClose={() => setPasswordDialogOpen(false)} />}
      {!editing && <ServerStatusBar items={statusItems} />}
    </div>
  )
}

export default App
