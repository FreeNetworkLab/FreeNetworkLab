// backend/ovs-helper/ のクライアント。現在はルーターのFRR設定ファイル（daemons/frr.conf/vtysh.conf）を
// deploy前に用意する`/frr-config`と、スイッチの設定保存先を用意する`/switch-config`だけを使う（ラボのディレクトリはユーザーごとに分離されていて
// ブラウザやclab-api-serverのexecからは書けないため、JWTで認証する専用ヘルパーを立てている）。
//
// もともとはL2スイッチ（ovs-bridge kind）のブリッジ作成・VLAN設定用だったが、スイッチを
// コンテナ化した（2026-10-13、backend/l2switch/）ため、そちらのAPIは使わなくなった
// （サーバー側のエンドポイントは古いラボのために残している）。
import { ApiError, getAuthToken, routedOvsUrl } from './client'

const OVS_HELPER_BASE_URL = import.meta.env.VITE_OVS_HELPER_URL ?? 'http://localhost:8083'

async function postToHelper(path: string, body: Record<string, unknown>): Promise<void> {
  const token = getAuthToken()
  if (!token) throw new Error('ログインしていません')

  const res = await fetch(routedOvsUrl(OVS_HELPER_BASE_URL, path), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  })
  const text = await res.text()
  const resBody = text.length > 0 ? JSON.parse(text) : undefined
  if (!res.ok) {
    const message = (resBody && typeof resBody === 'object' && 'error' in resBody ? resBody.error : undefined) ?? `HTTP ${res.status}`
    throw new ApiError(res.status, message)
  }
}

// ルーターのFRR設定（daemons/frr.conf/vtysh.conf）をdeployより前に用意する（2026-10-07追加）。
// 「ルーターはCLIで設定しないと意味がない」指摘対応：元々はGUIがexec経由で直接
// `ip addr add`していたが、deployのたびに再投入が必要だった。この仕組みでは、
// ホスト側にbind mountするFRR設定ファイルを用意するだけで、実際のアドレス設定等は
// 学生がvtyshで行い`write memory`すれば再deployを越えて残るようにする（実機確認済み）。
// 既に存在するファイルは上書きしない（学生の設定を消さないため）ので、再deploy時も毎回呼んで安全
export function ensureFrrConfig(labName: string, routerName: string): Promise<void> {
  return postToHelper('/frr-config', { labName, routerName })
}

// L2スイッチのstartup-config（swcliの`write memory`）の保存先switch-config/<switch>/を
// deployより前に用意する（2026-10-14追加。/etc/fnl-switchにbind mountする）。既にあれば何もしない
export function ensureSwitchConfig(labName: string, switchName: string): Promise<void> {
  return postToHelper('/switch-config', { labName, switchName })
}

// RADIUSサーバーのstartup-config・証明書の保存先radius-config/<名前>/を、deployより前に用意する（2026-11-30追加。/etc/fnl-radiusにbind mountする）
export function ensureRadiusConfig(labName: string, radiusName: string): Promise<void> {
  return postToHelper('/radius-config', { labName, radiusName })
}

// サーバーノードのstartup-config・TFTPのファイルの保存先server-config/<名前>/を、deployより前に用意する（2026-12-02追加。/etc/fnl-serverにbind mountする）
export function ensureServerConfig(labName: string, serverName: string): Promise<void> {
  return postToHelper('/server-config', { labName, serverName })
}

// PCの設定の保存先pc-config/<名前>/を、deployより前に用意する（2026-12-02追加。/etc/fnl-pcにbind mountする）
export function ensurePcConfig(labName: string, pcName: string): Promise<void> {
  return postToHelper('/pc-config', { labName, pcName })
}

// 管理者が、ユーザーのラボのフォルダ（labs/<ユーザー名>/）をまるごと消す（2026-11-18）。ユーザーを消す「前」に呼ぶ。
// 止まっているラボのフォルダは、APIでは消せない。残すと、同じuidの新しいユーザーに見えるおそれがある。
// コンテナ方式のみ（従来の方式は501）。管理者でなければ403
export function purgeUserLabs(username: string): Promise<void> {
  return postToHelper('/purge-user-labs', { username })
}
