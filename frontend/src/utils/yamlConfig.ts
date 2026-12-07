// 設定つき YAML（2026-12-07〜）。ノードの設定を、トポロジの YAML の最上位のキー `x-fnl` に持たせる。
// 普通のエクスポートの YAML には付けない（containerlab にそのまま渡せるように）。
//
//   x-fnl:
//     version: 1
//     configs:
//       R1: { kind: router, text: "hostname R1\n…" }
//       SW1: { kind: l2-switch, text: "{…startup.json…}" }
//
// 形は、スナップショットの設定（NodeConfig）と同じ。読み込んだ YAML は他の人のものなので、
// ノード名・種類・大きさを確かめ、使えないものは読み捨てる。
import { dump as dumpYaml, load as loadYaml } from 'js-yaml'
import { CONFIG_NODE_KINDS, type NodeConfig, isValidNodeName } from './snapshot'

export const YAML_CONFIG_KEY = 'x-fnl'
const CONFIG_MAX_CHARS = 200_000
const TOTAL_MAX_CHARS = 900_000

// YAML に設定を足す。YAML が読めない・ノードの無いときは断る
export function embedConfigs(yamlText: string, configs: Record<string, NodeConfig>, annotationsText: string | null = null): string {
  const doc = loadYaml(yamlText) as Record<string, unknown> | null
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) throw new Error('トポロジのYAMLを読めませんでした')
  let total = 0
  const out: Record<string, NodeConfig> = {}
  for (const [name, config] of Object.entries(configs)) {
    if (config.text.length > CONFIG_MAX_CHARS) throw new Error(`「${name}」の設定が大きすぎて書き出せません`)
    total += config.text.length
    out[name] = { kind: config.kind, text: config.text }
  }
  if (total > TOTAL_MAX_CHARS) throw new Error('設定が大きすぎて書き出せません')
  // 座標・注釈（annotations.json）も入れ、YAML 1つで図ごと再現できるようにする
  let annotations: unknown
  if (annotationsText && annotationsText.length <= CONFIG_MAX_CHARS) {
    try {
      const parsed = JSON.parse(annotationsText) as Record<string, unknown>
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        delete parsed.snapshot
        annotations = parsed
      }
    } catch {
      // 読めない注釈は入れない
    }
  }
  doc[YAML_CONFIG_KEY] = annotations ? { version: 1, annotations, configs: out } : { version: 1, configs: out }
  // 設定の文字列は複数行になるので、`|` の形（読みやすい形）で出す
  return dumpYaml(doc, { lineWidth: -1, noRefs: true })
}

export interface ExtractedConfigs {
  // `x-fnl` を除いた YAML（これまでのインポートと同じ形）
  yaml: string
  configs: Record<string, NodeConfig>
  // 座標・注釈（annotations.json の中身）。入っていなければ null
  annotations: string | null
  // 読み捨てたノード名（使えない名前・種類、トポロジに無いノード、大きすぎるもの）
  dropped: string[]
}

// 設定つき YAML から、設定を取り出す。`x-fnl` が無ければ null（普通の YAML）
export function extractConfigs(yamlText: string): ExtractedConfigs | null {
  const doc = loadYaml(yamlText) as Record<string, unknown> | null
  if (!doc || typeof doc !== 'object' || Array.isArray(doc) || !(YAML_CONFIG_KEY in doc)) return null
  const raw = doc[YAML_CONFIG_KEY] as { version?: unknown; configs?: unknown; annotations?: unknown } | null
  delete doc[YAML_CONFIG_KEY]
  const yaml = dumpYaml(doc, { lineWidth: -1, noRefs: true })
  if (!raw || typeof raw !== 'object' || raw.version !== 1 || !raw.configs || typeof raw.configs !== 'object') {
    throw new Error('設定つきYAML（x-fnl）の形式が正しくありません')
  }
  const topology = doc.topology as { nodes?: Record<string, unknown> } | undefined
  const nodeNames = new Set(Object.keys(topology?.nodes ?? {}))
  const configs: Record<string, NodeConfig> = {}
  const dropped: string[] = []
  let total = 0
  for (const [name, value] of Object.entries(raw.configs as Record<string, unknown>)) {
    const config = value as { kind?: unknown; text?: unknown } | null
    const ok =
      isValidNodeName(name) &&
      nodeNames.has(name) &&
      !!config &&
      typeof config.text === 'string' &&
      typeof config.kind === 'string' &&
      (CONFIG_NODE_KINDS as string[]).includes(config.kind) &&
      config.text.length <= CONFIG_MAX_CHARS &&
      total + config.text.length <= TOTAL_MAX_CHARS
    if (!ok) {
      dropped.push(name)
      continue
    }
    total += (config as { text: string }).text.length
    configs[name] = { kind: (config as NodeConfig).kind, text: (config as NodeConfig).text }
  }
  const rawAnnotations = raw.annotations
  const annotations =
    rawAnnotations && typeof rawAnnotations === 'object' && !Array.isArray(rawAnnotations) && JSON.stringify(rawAnnotations).length <= CONFIG_MAX_CHARS
      ? JSON.stringify(rawAnnotations)
      : null
  return { yaml, configs, annotations, dropped }
}
