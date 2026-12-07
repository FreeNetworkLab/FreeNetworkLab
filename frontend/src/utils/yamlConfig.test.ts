import { describe, expect, it } from 'vitest'
import { load as loadYaml } from 'js-yaml'
import { YAML_CONFIG_KEY, embedConfigs, extractConfigs } from './yamlConfig'

const YAML = 'name: lab1\ntopology:\n  nodes:\n    R1:\n      kind: linux\n    SW1:\n      kind: linux\n  links: []\n'
const CONFIGS = {
  R1: { kind: 'router' as const, text: 'hostname R1\n! 説明\ninterface eth1\n ip address 10.0.0.1/24\n' },
  SW1: { kind: 'l2-switch' as const, text: '{"hostname":"SW1","vlans":{"10":"Sales"}}\n' },
}

describe('設定つきYAML', () => {
  it('書き出して取り出すと、設定がそのまま戻り、トポロジは変わらない', () => {
    const withConfigs = embedConfigs(YAML, CONFIGS)
    expect(withConfigs).toContain(YAML_CONFIG_KEY)
    const out = extractConfigs(withConfigs)
    expect(out?.configs).toEqual(CONFIGS)
    expect(out?.dropped).toEqual([])
    expect(loadYaml(out?.yaml ?? '')).toEqual(loadYaml(YAML))
  })
  it('設定の無いYAMLは null（普通のインポートと同じ）', () => {
    expect(extractConfigs(YAML)).toBeNull()
  })
  it('使えないノード名・種類、トポロジに無いノード、大きすぎる設定は読み捨てる', () => {
    const text = YAML + `x-fnl:\n  version: 1\n  configs:\n    R1: { kind: router, text: ok }\n    "../x": { kind: router, text: a }\n    SW1: { kind: bogus, text: b }\n    GHOST: { kind: router, text: c }\n    R2: { kind: router, text: ${'x'.repeat(200_001)} }\n`
    const out = extractConfigs(text)
    expect(Object.keys(out?.configs ?? {})).toEqual(['R1'])
    expect(out?.dropped.sort()).toEqual(['../x', 'GHOST', 'R2', 'SW1'].sort())
  })
  it('版や形が違えば断る', () => {
    expect(() => extractConfigs(YAML + 'x-fnl:\n  version: 2\n  configs: {}\n')).toThrow('形式')
    expect(() => extractConfigs(YAML + 'x-fnl: 1\n')).toThrow('形式')
  })
  it('大きすぎる設定は書き出さない', () => {
    expect(() => embedConfigs(YAML, { R1: { kind: 'router', text: 'x'.repeat(200_001) } })).toThrow('大きすぎ')
  })
  it('壊れたYAMLは断る', () => {
    expect(() => embedConfigs('- a\n- b', CONFIGS)).toThrow()
  })
})

describe('座標・注釈も YAML に入る', () => {
  it('annotations を入れて、取り出せる（snapshot は除く）', () => {
    const yaml = 'name: l\ntopology:\n  nodes:\n    R1:\n      kind: linux\n'
    const text = embedConfigs(yaml, { R1: { kind: 'router', text: 'x' } }, '{"version":2,"positions":{"R1":{"x":1,"y":2}},"snapshot":{"a":1}}')
    const out = extractConfigs(text)
    expect(JSON.parse(out?.annotations ?? 'null')).toEqual({ version: 2, positions: { R1: { x: 1, y: 2 } } })
  })
})
