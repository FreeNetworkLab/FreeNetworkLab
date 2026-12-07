// 既存ラボをトポロジエディタで開くための、containerlabトポロジYAML→React Flowノード/エッジ変換。
// `GET /api/v1/labs/{labName}/topology/yaml`（2026-10-05、Swagger仕様で存在確認）が返す
// プレーンなcontainerlab YAMLをパースする。
//
// 制約（2026-10-05時点）:
// - ノードの座標情報は持っていないため、簡易的なグリッドレイアウトで配置する
//   （`GET .../topology/annotations` でノード座標を保存できる可能性があるが、
//   実際のフォーマットは未確認のため今回は見送り。設計メモ（非公開）参照）
// - ラベル/エリア（labelNode/areaNode）はcontainerlabのトポロジには存在しない注釈なので、
//   既存ラボを開いた直後は復元されない
// - 2026-10-13以前のl2-switch(ovs-bridge)のノード名はハッシュ化された名前のまま
//   （元のノード名は保存していないため復元できない）
import { load as loadYaml } from 'js-yaml'
import type { Node, Edge } from '@xyflow/react'
import type { TopoNodeData } from '../components/TopologyNode'
import { PALETTE_NODE_CONFIGS, type PaletteNodeKind } from '../types/lab'

// TopologyEditor.tsx内のEdgeIfaceData/SHORT_LABEL_PREFIXと同じ形。循環import を避けるため
// ここで定義を共有せず、同じ形を独立して持つ（キー自体は双方で固定・変更されない前提）
interface EdgeIfaceData {
  sourceIface: string
  targetIface: string
  [key: string]: unknown
}
const SHORT_LABEL_PREFIX: Record<PaletteNodeKind, string> = { router: 'R', 'l2-switch': 'SW', 'l3-switch': 'L3SW', pc: 'PC', radius: 'RAD', server: 'SRV' }

interface RawTopologyYaml {
  name?: string
  topology?: {
    nodes?: Record<string, { kind?: string; image?: string }>
    links?: { endpoints?: [string, string] }[]
  }
}

export interface ParsedTopology {
  nodes: Node[]
  edges: Edge[]
  // ロード後にドロップしたノードが既存ノードと番号が被らないよう、呼び出し側のカウンターを進める用
  counters: Record<PaletteNodeKind, number>
}

const GRID_COLUMNS = 4
const GRID_SPACING_X = 160
const GRID_SPACING_Y = 140

// containerlab側はrouter/pcともkind:'linux'なので、imageで見分ける
// （frontend/src/types/lab.tsのPALETTE_NODE_CONFIGSと対応）
function guessPaletteKind(clabKind: string | undefined, image: string | undefined): PaletteNodeKind {
  if (clabKind === 'ovs-bridge') return 'l2-switch' // 2026-10-13以前のラボ
  if (image?.startsWith('fnl/l3switch')) return 'l3-switch' // 2026-10-21〜
  if (image?.startsWith('fnl/l2switch')) return 'l2-switch' // :1（2026-10-13）も含む
  if (image?.startsWith('fnl/radius')) return 'radius' // 2026-11-30〜
  if (image?.startsWith('fnl/server')) return 'server' // 2026-12-02〜
  // ルーターのイメージのタグが上がっても（fnl/frr:1 → :2）古いラボのルーターをルーターと分かるよう、前方一致で見る。
  // 2026-10-15まで今のタグとの完全一致で見ていたため、タグを上げた時に古いルーターがPCと判定され、
  // 次の自動保存でルーター用のbind mountと権限が外れていた
  if (image?.startsWith('fnl/frr:')) return 'router'
  if (image?.startsWith('quay.io/frrouting/frr')) return 'router' // 2026-10-14以前のラボ（エージェント無し）
  return 'pc'
}

function splitEndpoint(endpoint: string): [string, string] {
  const idx = endpoint.lastIndexOf(':')
  if (idx === -1) return [endpoint, 'eth1']
  return [endpoint.slice(0, idx), endpoint.slice(idx + 1)]
}

export function parseTopologyYaml(yamlText: string): ParsedTopology {
  const parsed = (loadYaml(yamlText) as RawTopologyYaml) ?? {}
  const rawNodes = parsed.topology?.nodes ?? {}
  const rawLinks = parsed.topology?.links ?? []

  const counters: Record<PaletteNodeKind, number> = { router: 0, 'l2-switch': 0, 'l3-switch': 0, pc: 0, radius: 0, server: 0 }
  const nodes: Node[] = Object.entries(rawNodes).map(([clabName, def], i) => {
    const kind = guessPaletteKind(def?.kind, def?.image)
    const config = PALETTE_NODE_CONFIGS[kind]
    counters[kind] += 1
    const data: TopoNodeData = {
      kind,
      clabKind: def?.kind ?? config.clabKind,
      image: def?.image ?? config.image,
      shortLabel: `${SHORT_LABEL_PREFIX[kind]}${counters[kind]}`,
    }
    return {
      id: clabName,
      type: 'topoNode',
      position: { x: (i % GRID_COLUMNS) * GRID_SPACING_X, y: Math.floor(i / GRID_COLUMNS) * GRID_SPACING_Y },
      data,
    }
  })

  const nodeIds = new Set(nodes.map((n) => n.id))
  const edges: Edge[] = []
  rawLinks.forEach((link, idx) => {
    const endpoints = link.endpoints
    if (!endpoints || endpoints.length !== 2) return
    const [sourceName, sourceIface] = splitEndpoint(endpoints[0])
    const [targetName, targetIface] = splitEndpoint(endpoints[1])
    if (!nodeIds.has(sourceName) || !nodeIds.has(targetName)) return
    edges.push({
      id: `${sourceName}:${sourceIface}-${targetName}:${targetIface}-${idx}`,
      source: sourceName,
      target: targetName,
      sourceHandle: 'right',
      targetHandle: 'left',
      type: 'floating',
      data: { sourceIface, targetIface } satisfies EdgeIfaceData,
    })
  })

  return { nodes, edges, counters }
}
