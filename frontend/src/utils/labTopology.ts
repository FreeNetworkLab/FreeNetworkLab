// トポロジ（React Flowのnodes/edges）とcontainerlabのトポロジ・各ノードの設定コマンドの相互変換。
// 元はTopologyEditor.tsxの中にあったが、自動保存＋差分反映（2026-10-14）でホーム画面の「起動」からも
// 同じ設定投入を行う必要が出たため切り出した（utils/labRuntime.ts参照）。
import type { Node, Edge } from '@xyflow/react'
import { dump as dumpYaml, load as loadYaml } from 'js-yaml'
import type { TopoNodeData } from '../components/TopologyNode'
import { PALETTE_NODE_CONFIGS, isSwitchKind, type PaletteNodeKind } from '../types/lab'
import { parseTopologyYaml } from './topologyFromYaml'
import { applyAnnotations, applyPortAnnotations, restoreSwitchIdentities } from './annotations'
import type { ExecResponse, TopologyContent } from '../api/client'
import { linkDownEnd, netemParams, normalizeCondition, type LinkCondition, type NetemParams } from './linkCondition'

// リンクの両端に割り当てるインターフェース名。エッジの `data` にノードごとの
// 実際のインターフェース名を保持する（CMLのようにユーザーが接続時に選べるようにするため、
// 配列の並び順から機械的に決めるのではなく、エッジ自身のデータとして持たせる）。
export interface EdgeIfaceData {
  sourceIface: string
  targetIface: string
  // スイッチのVLANは2026-10-14からスイッチのCLI（swcli）で設定する。それ以前に作ったラボの
  // エッジにはsourceVlan/targetVlanが残っていることがあるが、使わない
  // PC/ルーター側にだけ意味がある（L2スイッチ側は常にundefined。スイッチはL2なのでIPは持たない）。
  // "10.0.0.1/24"形式のCIDR文字列。アドレス設定もトポロジYAMLには無く、deploy後に
  // clab-api-serverのexec経由で`ip addr add`して別途投入する（2026-10-07追加、
  // 「PCのアドレシングが面倒」指摘対応。設計メモ（非公開）参照）
  sourceAddress?: string
  targetAddress?: string
  // PC側だけ意味がある。デフォルトゲートウェイ（単純なIPv4アドレス、プレフィックス無し）。設定するとdeploy後に
  // `ip route add default via <gateway>`を実行する（2026-10-07追加。「ラボ内の宛先が
  // 自動的に外部に飛んでしまう」指摘対応。設計メモ（非公開）参照）
  sourceGateway?: string
  targetGateway?: string
  // PC側だけ意味がある。IPv6（2026-12-10追加）。IPv4と同じく、deploy後にexecで`ip -6 addr add`・
  // `ip -6 route add default via`する。"2001:db8::1/64"形式のCIDRと、プレフィックス無しのゲートウェイ
  sourceAddress6?: string
  targetAddress6?: string
  sourceGateway6?: string
  targetGateway6?: string
  // リンクの品質・ケーブルの抜き差し（2026-10-14追加、utils/linkCondition.ts）
  condition?: LinkCondition
  [key: string]: unknown
}

// containerlabの`linux` kindはデフォルトでDockerの`--privileged`相当（全capability付与・
// AppArmor/seccomp無効）でコンテナを起動することが判明（2026-10-07実機確認：
// `docker inspect`で`Privileged: true`、`CapEff`が全capability）。PC/ルーターのコンソールは
// 単なるroot権限のシェルなので、このままだとコンソールから特権コンテナ由来のホスト侵害
// （release_agent等のcgroup経由のコンテナエスケープ手法等）を試みられてしまう
// （「PCでeth0を触れる」指摘から発覚した、より深刻な問題）。
// `privileged: false` + 必要最小限の`cap-add`に絞ることで、host deviceへのアクセスや
// AppArmor/seccomp無効化は解消される。実機検証の結果：
// - PC（ip addr/link操作のみ）: NET_ADMINのみで十分（ping含め動作確認済み）
// - ルーター（FRR）: zebra/ospfdがNET_ADMIN+NET_RAWだけでは
//   `privs_init: initial cap_set_proc failed: Operation not permitted`で起動せず、
//   SYS_ADMINも追加して初めて起動した（FRR自体が要求するcapability）。
//   SYS_ADMIN自体は軽くはないが、`--privileged`全体（host device直接アクセス・
//   AppArmor/seccomp無効化等）とは別物で、それらは引き続き防げる。
//   OSPF隣接形成・loopback間pingまで実機確認済み
export const CONTAINER_CAPABILITIES: Partial<Record<PaletteNodeKind, { privileged: false; capAdd: string[] }>> = {
  pc: { privileged: false, capAdd: ['NET_ADMIN'] },
  router: { privileged: false, capAdd: ['NET_ADMIN', 'NET_RAW', 'SYS_ADMIN'] },
  // L2スイッチ（コンテナ内のLinuxブリッジ、2026-10-13〜）はブリッジ/VLANの操作にNET_ADMINが要る
  'l2-switch': { privileged: false, capAdd: ['NET_ADMIN'] },
  // L3スイッチのFRR（zebra）がSYS_ADMINを要求する（無いとzebraが起動しない。ルーターと同じ）
  'l3-switch': { privileged: false, capAdd: ['NET_ADMIN', 'NET_RAW', 'SYS_ADMIN'] },
  // RADIUSサーバー：自分のIPアドレスの設定（ip addr）にNET_ADMINが要る
  radius: { privileged: false, capAdd: ['NET_ADMIN'] },
  // サーバー：自分のIPアドレスの設定（ip addr）にNET_ADMINが要る
  server: { privileged: false, capAdd: ['NET_ADMIN'] },
}

// ルーター・L3スイッチは IPv6 の転送を、起動時に有効にする（2026-12-09）。コンテナの中の /proc/sys は読み取り専用で、
// 起動したあとに書けない（FRR の `ipv6 forwarding` も効かない）。IPv4 の転送は、ホストの値を引き継ぐので要らないが、
// IPv6 は引き継がず 0 のままで、ルーターを越える IPv6 の通信が通らなかった（router-ipv6-spike.sh で確認）。
export const CONTAINER_SYSCTLS: Partial<Record<PaletteNodeKind, Record<string, number>>> = {
  router: { 'net.ipv6.conf.all.forwarding': 1 },
  'l3-switch': { 'net.ipv6.conf.all.forwarding': 1 },
}

// コンテナを持つノードか。L2スイッチは2026-10-13からコンテナになったが、それ以前に作られた
// ラボを開いた直後はまだホストのOVS（ovs-bridge kind）のままでコンテナが無い
// （次にdeployした時点でコンテナのスイッチに置き換わる。buildTopologyContent参照）
export function hasContainer(data: Partial<TopoNodeData> | undefined): boolean {
  return !(data?.kind === 'l2-switch' && data.clabKind === 'ovs-bridge')
}

// React Flowのノード/エッジから、POST /api/v1/labs に渡す topologyContent を組み立てる。
// L2スイッチはコンテナになったため（2026-10-13）、ovs-bridge時代のようなホスト全体で共有の
// ブリッジ名・ポート名のハッシュ化は不要になり、全ノードともnode.idとUI上のI/F名をそのまま使う。

export interface AddressTask {
  nodeName: string
  iface: string
  address: string
}

// デプロイ後、トポロジYAMLをGETして再構築する時に備えて、ハッシュ化された実名（L2スイッチの
// ブリッジ名・ポート名）から、UI上で使っていた分かりやすい名前・VLAN・アドレス設定を
// 引き戻すためのマップ。`${実際にYAMLに書かれるclabName}:${実際のポート名}`をキーにする
// （endpointsの文字列そのものと同じ形なので、再読み込み時にそのまま突き合わせられる）。
// containerlabのトポロジYAML自体にはこれらの情報を置けないため、annotations.tsの保存先に
// 載せて一緒に永続化する（2026-10-07追加。再読み込み後にL2スイッチ接続のI/F名が
// 文字化けのように見える・VLAN/アドレス設定が消える、の両方の修正）
export interface PortAnnotation {
  iface: string
  address?: string
  // デフォルトゲートウェイ（2026-10-07追加）
  gateway?: string
  // IPv6のアドレス・デフォルトゲートウェイ（2026-12-10追加。IPv4と同じ扱い）
  address6?: string
  gateway6?: string
  // リンクの品質・ケーブルの抜き差し（2026-10-14追加）。リンクのsource側のポートにだけ入れる
  link?: LinkCondition
}

// containerlabのトポロジYAML（＋任意でannotations JSON）からReact Flowのnodes/edgesを復元する。
// 「既存ラボをエディタで開く」（サーバーから取得）と「YAMLファイルをインポート」（ローカルの
// ファイルを読む）の両方で同じ復元ロジックを使うため共通化した（2026-10-08追加、YAML
// export/import機能）。annotationsが無い場合は座標・VLAN/アドレス設定の復元をスキップし、
// グリッド配置のまま進める（他ユーザーが作ったYAMLをインポートする場合、annotationsは
// 無いのが普通）
export function parseImportedTopology(
  yamlText: string,
  annotationsText: string | null,
): { nodes: Node[]; edges: Edge[]; counters: Record<PaletteNodeKind, number> } {
  const parsed = parseTopologyYaml(yamlText)
  let nodes = parsed.nodes
  let edges = parsed.edges
  if (annotationsText) {
    try {
      // 順序の理由はuseEffect側の読み込み処理と同じ（restoreSwitchIdentitiesより先にport
      // annotationsを引く、座標復元は最後）
      edges = applyPortAnnotations(edges, annotationsText)
      ;({ nodes, edges } = restoreSwitchIdentities(nodes, edges, annotationsText))
      nodes = applyAnnotations(nodes, annotationsText)
    } catch {
      // 想定外のフォーマットの場合は無視してグリッド配置のまま進める
    }
  }
  return { nodes, edges, counters: parsed.counters }
}

// execInLab()の結果を見てエラーなら投げる。execはコマンド自体が失敗してもHTTPとしては200で
// 返ってくるため`return-code`で判定する必要がある（ノードごとの設定コマンド等/
// routeResultsで共通して必要なロジックなのでまとめた、2026-10-08レビュー指摘対応）。
// 対象ノードが見つからず`result`が空オブジェクトになるケース（firstResultがundefined）も
// 「結果が取れなかった＝失敗」として扱う（以前はここが抜けていて、execが実質的に
// 何も実行できなかった場合でも静かに成功扱いになっていた）
export function assertExecOk(result: ExecResponse, failureMessage: string) {
  const [firstResult] = Object.values(result).flat()
  if (!firstResult || firstResult['return-code'] !== 0) {
    throw new Error((firstResult?.stderr ?? '').trim() || failureMessage)
  }
}

export function buildTopologyContent(
  nodes: Node[],
  edges: Edge[],
  labName: string,
): {
  topologyContent: TopologyContent
  addressTasks: AddressTask[]
  // PC/ルーター（L2スイッチ以外）の全clabName。containerlabが自動設定するeth0の
  // デフォルトルートはmgmtネットワークのゲートウェイを指しており、ラボ内に存在しない
  // 宛先への経路が無いとそのまま実際の外部ネットワークに出てしまう（2026-10-07実機確認）。
  // deploy後に全ノードでこのデフォルトルートを削除する
  linuxNodeNames: string[]
  // ノードごとに設定されたデフォルトゲートウェイ。削除後、該当ノードだけ
  // `ip route add default via <gateway>`で明示的に設定し直す
  gatewayByNode: Map<string, string>
  // IPv6のデフォルトゲートウェイ（2026-12-10追加。IPv4と同じ扱い）
  gateway6ByNode: Map<string, string>
  // deployより前にensureFrrConfig()を呼ぶ対象の全ルーターのclabName（2026-10-07追加）
  routerClabNames: string[]
  // deployより前にensureSwitchConfig()を呼ぶ対象の全L2スイッチのclabName（2026-10-14追加）
  switchClabNames: string[]
  // deployより前にensureRadiusConfig()を呼ぶ対象のRADIUSサーバーのclabName（2026-11-30追加）
  radiusClabNames: string[]
  // deployより前にensureServerConfig()を呼ぶ対象のサーバーのclabName（2026-12-02追加）
  serverClabNames: string[]
  // deployより前にensurePcConfig()を呼ぶ対象のPCのclabName（2026-12-02追加）
  pcClabNames: string[]
  portAnnotations: Record<string, PortAnnotation>
  switchOriginalIds: Record<string, string>
  // リンクの品質（netem）。ノード（clabName）→ I/F → 入れる値（2026-10-14追加）
  netemByNode: Map<string, Record<string, NetemParams>>
  // ケーブルを抜いたリンクで、downにする端のI/F。ノード（clabName）→ I/Fの一覧
  unpluggedByNode: Map<string, string[]>
  // ノード（clabName）の隣のノード。作り直されたノードの相手側の端もvethが新しくなるので、
  // netemを入れ直す対象を広げるのに使う
  neighbors: Map<string, Set<string>>
} {
  const clabNodeNames = new Map<string, string>()
  const nodeKinds = new Map<string, PaletteNodeKind>()
  const nodesMap: TopologyContent['topology']['nodes'] = {}
  // ovs-bridge時代はスイッチ名をハッシュ化していたため、node.id→実名の対応をannotationsに保存して
  // 再読み込み時に戻していた（restoreSwitchIdentities）。今は実名＝node.idだが、古いラボの
  // 読み込みと形式を揃えるため引き続き保存する（中身は恒等写像）
  const switchOriginalIds: Record<string, string> = {}

  // ラベル（labelNode）はトポロジ上のメモに過ぎずcontainerlabのノードではないため除外する
  const deviceNodes = nodes.filter((n) => n.type === 'topoNode')

  for (const node of deviceNodes) {
    const data = node.data as Partial<TopoNodeData>
    if (!data.kind || !data.clabKind) {
      throw new Error(`ノード「${node.id}」の種別情報が無く、deployできません（パレットから配置し直してください）`)
    }
    const clabName = node.id
    // L2スイッチとルーターは常に現在のパレット定義のイメージで起動する。古いラボのovs-bridgeの
    // スイッチ（2026-10-13〜）や、エージェントの無いFRR公式イメージのルーター（2026-10-14〜）もここで置き換わる
    const kindConfig =
      isSwitchKind(data.kind) || data.kind === 'router' ? PALETTE_NODE_CONFIGS[data.kind] : { clabKind: data.clabKind, image: data.image }
    clabNodeNames.set(node.id, clabName)
    nodeKinds.set(node.id, data.kind)
    const caps = CONTAINER_CAPABILITIES[data.kind]
    // ルーターはCLI（vtysh）での設定を永続化するため、daemons/frr.conf/vtysh.confを
    // bind mountする（2026-10-07追加。「ルーターはCLIで設定しないと意味がない」指摘対応。
    // 相対パスはlabのトポロジYAML自身からの相対位置になる、M1のテストラボと同じ流儀）。
    // このパスにファイルが事前に存在していないとdeploy自体が失敗するため、deployより前に
    // ensureFrrConfig()で用意する必要がある（buildTopologyContentのroutersから収集する）
    const binds =
      data.kind === 'router'
        ? [
            `frr-config/${clabName}/daemons:/etc/frr/daemons`,
            `frr-config/${clabName}/frr.conf:/etc/frr/frr.conf`,
            `frr-config/${clabName}/vtysh.conf:/etc/frr/vtysh.conf`,
          ]
        : isSwitchKind(data.kind)
          ? // スイッチのstartup-config（swcliの`write memory`）をホストに残す（2026-10-14追加。
            // それまではコンテナ内にあり、ラボの作り直し・削除で消えていた）。ルーターと同じく
            // 事前にディレクトリが無いとdeployが失敗するので、ensureSwitchConfig()で用意する
            [`switch-config/${clabName}:/etc/fnl-switch`]
          : data.kind === 'radius'
            ? // RADIUSサーバーのstartup-config・証明書（CA）をホストに残す。ensureRadiusConfig()で事前に用意する
              [`radius-config/${clabName}:/etc/fnl-radius`]
            : data.kind === 'server'
              ? // サーバーのstartup-config・TFTPのファイルをホストに残す。ensureServerConfig()で事前に用意する
                [`server-config/${clabName}:/etc/fnl-server`]
              : data.kind === 'pc'
                ? // PCの設定（802.1Xの設定ファイル・DHCPを止める印）をホストに残す。ensurePcConfig()で事前に用意する
                  [`pc-config/${clabName}:/etc/fnl-pc`]
                : undefined
    nodesMap[clabName] = {
      kind: kindConfig.clabKind,
      ...(kindConfig.image ? { image: kindConfig.image } : {}),
      ...(caps ? { privileged: caps.privileged, 'cap-add': caps.capAdd } : {}),
      ...(CONTAINER_SYSCTLS[data.kind] ? { sysctls: CONTAINER_SYSCTLS[data.kind] } : {}),
      ...(binds ? { binds } : {}),
    }
    if (isSwitchKind(data.kind)) switchOriginalIds[clabName] = node.id
  }

  // deployより前にensureFrrConfig()を呼ぶ対象（router on a stickのVLANサブインターフェースが
  // 無いルーターも含め、全ルーターに対して必要。デフォルトのdaemons/frr.conf/vtysh.confを
  // 用意しないとbind mount先が存在せずdeploy自体が失敗する、2026-10-07実機確認）
  const routerClabNames = deviceNodes
    .filter((n) => (n.data as Partial<TopoNodeData>).kind === 'router')
    .map((n) => clabNodeNames.get(n.id))
    .filter((name): name is string => !!name)

  // PC/ルーター（コンテナを持つノード）の全clabName。deploy後、全ノードで
  // containerlab自動設定のeth0デフォルトルートを削除する対象（2026-10-07追加）
  const linuxNodeNames = deviceNodes
    .filter((n) => !isSwitchKind((n.data as Partial<TopoNodeData>).kind))
    .map((n) => clabNodeNames.get(n.id))
    .filter((name): name is string => !!name)

  const addressTasks: AddressTask[] = []
  const gatewayByNode = new Map<string, string>()
  const gateway6ByNode = new Map<string, string>()
  const portAnnotations: Record<string, PortAnnotation> = {}
  const netemByNode = new Map<string, Record<string, NetemParams>>()
  const unpluggedByNode = new Map<string, string[]>()
  const neighbors = new Map<string, Set<string>>()
  const endKind = (id: string) => {
    const kind = nodeKinds.get(id)
    return isSwitchKind(kind) ? 'switch' : kind === 'pc' || kind === 'radius' || kind === 'server' ? 'pc' : kind === 'router' ? 'router' : undefined
  }

  const links = edges.map((edge) => {
    const sourceName = clabNodeNames.get(edge.source)
    const targetName = clabNodeNames.get(edge.target)
    const iface = edge.data as Partial<EdgeIfaceData> | undefined
    if (!sourceName || !targetName || !iface?.sourceIface || !iface?.targetIface) {
      throw new Error(`リンク「${edge.id}」のインターフェース情報が見つかりません`)
    }

    const sourceIsSwitch = isSwitchKind(nodeKinds.get(edge.source))
    const targetIsSwitch = isSwitchKind(nodeKinds.get(edge.target))
    const sourcePort = iface.sourceIface
    const targetPort = iface.targetIface

    // ルーターの通常のアドレス設定はvtyshのCLIで行う方針（2026-10-07決定）のため、GUIの
    // プレーンなアドレス/ゲートウェイ入力欄はルーターには出していない。ただし古い保存データ
    // （方針変更前にルーター側へ設定されたsourceAddress/sourceGateway）が再読み込み時に
    // 復元されてしまう可能性があり、それを律義に毎回execで再投入すると、学生がvtyshで
    // `write memory`した設定と静かに競合してしまう（2026-10-08レビュー指摘）。
    // ルーター側は常にスキップする（PCのみ対象）
    // RADIUSサーバーも同じ（IPアドレスは、ノードのコンソール（rdcli）で設定して write memory する）
    const sourceIsRouter = nodeKinds.get(edge.source) === 'router' || nodeKinds.get(edge.source) === 'radius' || nodeKinds.get(edge.source) === 'server'
    const targetIsRouter = nodeKinds.get(edge.target) === 'router' || nodeKinds.get(edge.target) === 'radius' || nodeKinds.get(edge.target) === 'server'

    // PC側のIPv4アドレスは、L2スイッチと違ってコンテナを持つのでclab-api-serverの
    // execで直接`ip addr add`できる（ovs-helperを経由しない。2026-10-07追加）
    if (!sourceIsSwitch && !sourceIsRouter && iface.sourceAddress) {
      addressTasks.push({ nodeName: sourceName, iface: iface.sourceIface, address: iface.sourceAddress })
    }
    if (!targetIsSwitch && !targetIsRouter && iface.targetAddress) {
      addressTasks.push({ nodeName: targetName, iface: iface.targetIface, address: iface.targetAddress })
    }
    // デフォルトゲートウェイ（2026-10-07追加）。プレーンなアドレス設定の時だけ意味がある
    if (!sourceIsSwitch && !sourceIsRouter && iface.sourceGateway) gatewayByNode.set(sourceName, iface.sourceGateway)
    if (!targetIsSwitch && !targetIsRouter && iface.targetGateway) gatewayByNode.set(targetName, iface.targetGateway)
    // IPv6 も同じ（PCのみ。2026-12-10追加）
    if (!sourceIsSwitch && !sourceIsRouter && iface.sourceGateway6) gateway6ByNode.set(sourceName, iface.sourceGateway6)
    if (!targetIsSwitch && !targetIsRouter && iface.targetGateway6) gateway6ByNode.set(targetName, iface.targetGateway6)

    const condition = normalizeCondition(iface.condition)
    portAnnotations[`${sourceName}:${sourcePort}`] = {
      iface: iface.sourceIface,
      address: iface.sourceAddress,
      gateway: iface.sourceGateway,
      address6: iface.sourceAddress6,
      gateway6: iface.sourceGateway6,
      ...(condition ? { link: condition } : {}),
    }
    portAnnotations[`${targetName}:${targetPort}`] = {
      iface: iface.targetIface,
      address: iface.targetAddress,
      gateway: iface.targetGateway,
      address6: iface.targetAddress6,
      gateway6: iface.targetGateway6,
    }

    for (const [a, b] of [
      [sourceName, targetName],
      [targetName, sourceName],
    ]) {
      if (!neighbors.has(a)) neighbors.set(a, new Set())
      neighbors.get(a)!.add(b)
    }
    const params = netemParams(condition)
    if (params) {
      for (const [name, port] of [
        [sourceName, sourcePort],
        [targetName, targetPort],
      ]) {
        netemByNode.set(name, { ...netemByNode.get(name), [port]: params })
      }
    }
    if (condition?.down) {
      const [name, port] =
        linkDownEnd(endKind(edge.source), endKind(edge.target)) === 'source' ? [sourceName, sourcePort] : [targetName, targetPort]
      unpluggedByNode.set(name, [...(unpluggedByNode.get(name) ?? []), port])
    }

    return { endpoints: [`${sourceName}:${sourcePort}`, `${targetName}:${targetPort}`] as [string, string] }
  })

  return {
    topologyContent: { name: labName, topology: { nodes: nodesMap, links } },
    addressTasks,
    linuxNodeNames,
    gatewayByNode,
    gateway6ByNode,
    routerClabNames,
    switchClabNames: deviceNodes
      .filter((n) => isSwitchKind((n.data as Partial<TopoNodeData>).kind))
      .map((n) => clabNodeNames.get(n.id))
      .filter((name): name is string => !!name),
    serverClabNames: deviceNodes
      .filter((n) => (n.data as Partial<TopoNodeData>).kind === 'server')
      .map((n) => clabNodeNames.get(n.id))
      .filter((name): name is string => !!name),
    pcClabNames: deviceNodes
      .filter((n) => (n.data as Partial<TopoNodeData>).kind === 'pc')
      .map((n) => clabNodeNames.get(n.id))
      .filter((name): name is string => !!name),
    radiusClabNames: deviceNodes
      .filter((n) => (n.data as Partial<TopoNodeData>).kind === 'radius')
      .map((n) => clabNodeNames.get(n.id))
      .filter((name): name is string => !!name),
    portAnnotations,
    switchOriginalIds,
    netemByNode,
    unpluggedByNode,
    neighbors,
  }
}

// 保存済みのYAMLに、設定の保存先（switch-config）をbind mountしていないスイッチがあるか
// （2026-10-14以前の形式。動いているラボに反映するとスイッチが作り直されて設定が消える）
export function hasSwitchWithoutConfigBind(yamlText: string): boolean {
  try {
    const doc = loadYaml(yamlText) as { topology?: { nodes?: Record<string, { image?: string; binds?: unknown }> } }
    return Object.values(doc?.topology?.nodes ?? {}).some(
      (n) =>
        typeof n?.image === 'string' &&
        (n.image.startsWith('fnl/l2switch') || n.image.startsWith('fnl/l3switch')) &&
        !(Array.isArray(n.binds) && n.binds.some((b) => typeof b === 'string' && b.startsWith('switch-config/'))),
    )
  } catch {
    return false
  }
}

// containerlabのトポロジYAML（PUT /topology/yaml で保存する本文）。
// cap-addの配列を複数ノードで共有しているため、noRefsを付けないとYAMLアンカー（&ref_0）になる
export function topologyToYaml(content: TopologyContent): string {
  return dumpYaml(content, { noRefs: true })
}

// ---------------------------------------------------------------------------
// ノードごとの設定コマンド（2026-10-14、自動保存＋差分反映のため追加）
//
// 以前はdeploy直後にだけ「アドレス追加」「eth0のデフォルトルート削除」等
// を個別にexecしていた。差分反映ではノードを作り直さないため、
// 設定が変わったノードにだけ「あるべき状態」を入れ直す必要がある。そこでノードごとに
// 何度実行しても同じ結果になる1本のコマンドにまとめ、前回投入したコマンドと文字列が
// 違うノード（＋新しく作られた/起動し直したノード）にだけ流す。
// ノードの停止→起動ではリンクは保たれるがコンテナ内の設定（アドレス）は消えるため
// （2026-10-14 CLIで確認）、起動後も同じコマンドを流し直す。
//
// execはシェルを介さず引数分割されるので`sh -c '...'`で包む。中に`'`を入れてはいけない
// I/F名・アドレスは入力時に形式を検証済みで、ここでも形式を確かめてから埋め込む。
// L2スイッチ（2026-10-14〜）とルーターのサブインターフェースは、それぞれのイメージ内のエージェントが
// CLIの設定から作るので、ここでは何もしない（backend/l2switch/、backend/frr-router/）。
// ---------------------------------------------------------------------------

const IFACE_PATTERN = /^eth[0-9]+$/
const CIDR_PATTERN = /^[0-9]{1,3}(\.[0-9]{1,3}){3}\/[0-9]{1,2}$/
const IPV4_PATTERN = /^[0-9]{1,3}(\.[0-9]{1,3}){3}$/
// IPv6（2026-12-10）。シェルに渡すので、16進・コロン・スラッシュ・数字だけを許す（コロンを必ず含む）。
// 厳密なIPv6検証ではないが、安全（メタ文字が入らない）。入力欄側（parseIpv6Cidr）でも同じ形で弾く
const CIDR6_PATTERN = /^[0-9A-Fa-f:]*:[0-9A-Fa-f:]*\/[0-9]{1,3}$/
const IPV6_PATTERN = /^[0-9A-Fa-f:]*:[0-9A-Fa-f:]*$/

// PC：リンクのI/Fのアドレスを入れ直し、デフォルトルートを設定し直す。
// containerlabがeth0に付けるデフォルトルート（mgmt経由で本物の外部に出てしまう、2026-10-07）も
// ここで消える。PCのイメージ（alpine）のipはbusybox版なので`-f inet`で書く
// ケーブルを抜いたリンクのI/F（unplugged）はdownにし、それ以外は上げる（PCにはshutdownの設定が無いので、
// 常に上げてよい）
// IPv6（2026-12-10追加）：IPv4と同じく、アドレスがあるI/Fだけ `ip -6 addr flush ... scope global`（自動の
// リンクローカルは残す）してから `ip -6 addr add` する。IPv6を一切設定していない時は何も触らないので、
// SLAAC（ルーターのRAによる自動設定）はそのまま効く。ゲートウェイを設定した時だけ、IPv6のデフォルト経路を入れ直す
function buildPcSyncCommand(
  ifaces: { iface: string; address?: string; address6?: string }[],
  gateway?: string,
  unplugged: string[] = [],
  gateway6?: string,
): string {
  const lines = ['set -e', 'while ip route del default 2>/dev/null; do :; done']
  if (gateway6 && IPV6_PATTERN.test(gateway6)) lines.push('while ip -6 route del default 2>/dev/null; do :; done')
  for (const { iface, address, address6 } of ifaces) {
    if (!IFACE_PATTERN.test(iface)) continue
    lines.push(`ip link set ${iface} ${unplugged.includes(iface) ? 'down' : 'up'}`)
    lines.push(`ip -f inet addr flush dev ${iface}`)
    if (address && CIDR_PATTERN.test(address)) lines.push(`ip addr add ${address} dev ${iface}`)
    if (address6 && CIDR6_PATTERN.test(address6)) {
      lines.push(`ip -6 addr flush dev ${iface} scope global`)
      lines.push(`ip -6 addr add ${address6} dev ${iface}`)
    }
  }
  if (gateway && IPV4_PATTERN.test(gateway)) lines.push(`ip route add default via ${gateway}`)
  if (gateway6 && IPV6_PATTERN.test(gateway6)) lines.push(`ip -6 route add default via ${gateway6}`)
  return `sh -c '${lines.join('; ')}'`
}

// ルーター：containerlabがeth0に付けるデフォルトルートの削除だけ。アドレス・ルート・
// VLANサブインターフェースはすべて学生がvtyshで設定する（2026-10-14〜。サブインターフェースの
// デバイスはルーターのイメージ内のエージェントが作る、backend/frr-router/）。
// `dev eth0`に限定するのは、vtyshで設定した別のデフォルトルートを消さないため（2026-10-08レビュー指摘）
// ケーブルを抜いたリンクの端（ルーター同士のリンクだけ）はdownにする。差し直した時に上げるのは
// ここではなく、その時に一度だけ行う（labRuntime.applyLinkConditions）。毎回上げるコマンドにすると、
// 学生がvtyshでshutdownしたI/Fまで起動のたびに上げてしまうため
function buildRouterSyncCommand(unplugged: string[] = []): string {
  const lines = ['ip route del default dev eth0 2>/dev/null || true']
  for (const iface of unplugged) {
    if (IFACE_PATTERN.test(iface)) lines.push(`ip link set ${iface} down`)
  }
  return `sh -c '${lines.join('; ')}'`
}

// L2スイッチ：ケーブルを抜いたポートの一覧をエージェントに渡す（エージェントがdownのままにする、
// backend/l2switch/swcli.py）。VLAN・STP等の設定はスイッチのCLIで行うので、ここでは扱わない
export const SWITCH_UNPLUGGED_FILE = '/run/fnl-switch/unplugged'
function buildSwitchSyncCommand(unplugged: string[] = []): string {
  const ports = unplugged.filter((iface) => IFACE_PATTERN.test(iface))
  return `sh -c 'mkdir -p /run/fnl-switch; ${ports.length > 0 ? `echo ${ports.join(' ')}` : ':'} > ${SWITCH_UNPLUGGED_FILE}'`
}

// buildTopologyContent()の結果から、ノード（node.id）ごとの設定コマンドを作る
export function buildNodeSyncCommands(built: ReturnType<typeof buildTopologyContent>): Map<string, string> {
  const commands = new Map<string, string>()
  const routers = new Set(built.routerClabNames)
  for (const name of routers) {
    commands.set(name, buildRouterSyncCommand(built.unpluggedByNode.get(name)))
  }
  for (const name of built.switchClabNames) {
    commands.set(name, buildSwitchSyncCommand(built.unpluggedByNode.get(name)))
  }
  for (const name of built.linuxNodeNames) {
    if (routers.has(name)) continue
    const ifaces = Object.entries(built.portAnnotations)
      .filter(([key]) => key.startsWith(`${name}:`))
      .map(([, port]) => ({ iface: port.iface, address: port.address, address6: port.address6 }))
    commands.set(name, buildPcSyncCommand(ifaces, built.gatewayByNode.get(name), built.unpluggedByNode.get(name), built.gateway6ByNode.get(name)))
  }
  return commands
}

// ノードを初期状態に戻す（wipe）時に、コンテナを作り直す前に流すコマンド。コンテナを作り直しても、
// bind mountした保存先（ルーターのfrr-config/、スイッチのswitch-config/）はホストに残るため、
// write memoryした設定はここで消す。PCは保存する設定が無いので何も要らない（null）。
// ルーターのfrr.confはbackend/ovs-helper/frr-config-init.shが最初に作る内容と同じにする。
// bind mountされたファイルはmv/rmせず、同じファイルの中身を書き換える（コンテナの中からは差し替えられない）
const NODE_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]*$/
export function buildWipeCommand(kind: PaletteNodeKind | undefined, nodeName: string): string | null {
  if (kind === 'router') {
    if (!NODE_NAME_PATTERN.test(nodeName)) throw new Error(`ノード名「${nodeName}」は使えない文字を含んでいます`)
    return `sh -c 'printf "frr version 10.2.1\\nfrr defaults traditional\\nhostname ${nodeName}\\n!\\nline vty\\n!\\n" > /etc/frr/frr.conf'`
  }
  if (isSwitchKind(kind)) return `sh -c 'rm -f /etc/fnl-switch/startup.json /etc/fnl-switch/startup.json.tmp'`
  // RADIUSサーバー：設定（startup）を消す。証明書（CA）は残す（PCに貼ったCAが、wipeで変わらないように）
  if (kind === 'radius') return `sh -c 'rm -f /etc/fnl-radius/startup.json /etc/fnl-radius/startup.json.tmp'`
  // サーバー：設定（startup）を消す。TFTPのファイル（/etc/fnl-server/tftp）は残す（取ったバックアップを、wipeで失わないように）
  if (kind === 'server') return `sh -c 'rm -f /etc/fnl-server/startup.json /etc/fnl-server/startup.json.tmp'`
  // PC：802.1Xの設定（wpa_supplicant*.conf）とDHCPを止める印（no-dhcp-*）を消す。CA証明書（ca.pem）は残す。古いイメージ（fnl/pc:2以前）でも、消すものが無いだけで失敗しない
  if (kind === 'pc') return `sh -c 'rm -f /etc/fnl-pc/wpa_supplicant*.conf /etc/fnl-pc/no-dhcp-*'`
  return null
}
