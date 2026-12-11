// clab-api-server の GET /api/v1/labs レスポンス形状を想定した型
// （実サーバー未接続のため containerlab inspect の一般的なフィールドから推定）
export type NodeState = 'running' | 'exited' | 'created' | 'paused'

export interface LabNode {
  name: string
  kind: string
  image: string
  state: NodeState
  ipv4_address?: string
}

export interface Lab {
  name: string
  owner: string
  nodes: LabNode[]
}

// パレットのノード種別。containerlab kind / image との対応は
// 設計メモ（非公開） セクション3の対応表を参照。
export type PaletteNodeKind = 'router' | 'l2-switch' | 'l3-switch' | 'pc' | 'radius' | 'server'

// スイッチ系のノード種別（swcliのCLIと、startup-configをホストに残す仕組みを持つもの）。
// 「スイッチなら」という判定は `=== 'l2-switch'` と書かず、これを使う（L3スイッチを足す時に直す所をここに集める）
export type SwitchKind = 'l2-switch' | 'l3-switch'

export function isSwitchKind(kind: string | undefined): kind is SwitchKind {
  return kind === 'l2-switch' || kind === 'l3-switch'
}

export interface PaletteNodeConfig {
  kind: PaletteNodeKind
  label: string
  // containerlab kind（api-contract.md 3章参照）
  clabKind: string
  image: string
}

export const PALETTE_NODE_CONFIGS: Record<PaletteNodeKind, PaletteNodeConfig> = {
  // ルーターはFRR公式イメージ＋サブインターフェース自動作成エージェント（backend/frr-router/、2026-10-14〜）
  router: { kind: 'router', label: 'ルーター', clabKind: 'linux', image: 'fnl/frr:11' },
  // L2スイッチはコンテナ内のLinuxブリッジ（backend/l2switch/、2026-10-13にovs-bridgeから変更）。
  // :2（2026-10-14〜）はCisco風CLI（swcli）入り。VLANはCLIで設定する。:3（同日〜）はmstpdでSTP/RSTP/MSTP
  'l2-switch': { kind: 'l2-switch', label: 'L2スイッチ', clabKind: 'linux', image: 'fnl/l2switch:18' },
  // L3スイッチ＝L2スイッチ＋FRR（backend/l2switch/Dockerfile.l3、2026-10-21〜）。ip routing・静的経路・ルーテッドポート（段階1）、:2＝OSPF等のパススルー（段階2）、:3＝BGP・RIPの翻訳（段階3）、:4＝route-map等のポリシー、:5＝VRRP・DHCPリレー、:6＝ACL、:7＝VRRPのtrack、:8＝起動時の表示、:9＝LLDPの名前
  'l3-switch': { kind: 'l3-switch', label: 'L3スイッチ', clabKind: 'linux', image: 'fnl/l3switch:16' },
  // PCは Alpine に wpa_supplicant（802.1X）を足したイメージ（backend/pc/、2026-11-26〜）。以前のラボの alpine:3.20 も PC と判定する
  pc: { kind: 'pc', label: 'PC', clabKind: 'linux', image: 'fnl/pc:4' },
  // RADIUSサーバー（FreeRADIUS＋Cisco風CLI rdcli、backend/radius/、2026-11-30〜）。スイッチの802.1Xの認証先。設定は write memory で保存する
  radius: { kind: 'radius', label: 'RADIUSサーバー', clabKind: 'linux', image: 'fnl/radius:2' },
  // サーバー（DHCP・DNS・Web・syslog受信・NTP・TFTP＋Cisco風CLI svcli、backend/server/、2026-12-02〜）。設定は write memory で保存する
  server: { kind: 'server', label: 'サーバー', clabKind: 'linux', image: 'fnl/server:2' },
}
