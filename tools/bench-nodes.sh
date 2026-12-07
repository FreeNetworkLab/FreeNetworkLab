#!/usr/bin/env bash
# 起動ノード数とメモリの関係を測る（卒論の材料。「ノード数の上限なし」の根拠）。
# 使い方: sudo bash tools/bench-nodes.sh [出力フォルダ]     例: sudo bash tools/bench-nodes.sh ./bench-results
#
# やること：ノードの種類（ルーター・L2スイッチ・L3スイッチ・PC）ごとに、1・5・10・20・40…台を、リンクなし・設定なしで
#   containerlab で起動 → 落ち着くまで待つ → メモリを記録 → 破棄、を繰り返す。結果は CSV。
# 測るのは、「起動しただけ（アイドル）」の値。経路制御（OSPF など）を動かしたとき、パケットを流したときの値は含まない。
#
# 安全：
#  - 別のラボ（clab-*）が動いていたら、測らずに止まる（勝手に止めない。先に自分で止める）。
#  - メモリの空きが、残す量（MIN_FREE_MB、既定 2500）を切りそうなら、その手前で打ち切る。
#  - 作るラボの名前は fnlbench（途中で止まっても、`containerlab destroy --name fnlbench --cleanup` で消せる）。
set -u

OUT="${1:-./bench-results}"
MIN_FREE_MB="${MIN_FREE_MB:-2500}"      # これより空きが減る見込みなら、その台数は試さない
SETTLE="${SETTLE:-25}"                  # 起動後、落ち着くまで待つ秒数
STEPS="${STEPS:-1 5 10 20 40 80 120}"   # 試す台数
TYPES="${TYPES:-pc router l2 l3}"

[ "$(id -u)" = 0 ] || { echo "root で実行してください（sudo bash $0）" >&2; exit 2; }
command -v containerlab >/dev/null || { echo "containerlab がありません" >&2; exit 2; }

declare -A IMG=( [pc]=alpine:3.20 [router]=fnl/frr:4 [l2]=fnl/l2switch:13 [l3]=fnl/l3switch:10 )
declare -A CAPS=( [pc]="NET_ADMIN" [router]="NET_ADMIN NET_RAW SYS_ADMIN" [l2]="NET_ADMIN" [l3]="NET_ADMIN NET_RAW SYS_ADMIN" )
for t in $TYPES; do docker image inspect "${IMG[$t]}" >/dev/null 2>&1 || { echo "イメージがありません: ${IMG[$t]}" >&2; exit 2; }; done

# 別のラボが動いていたら止まる（edgeshark は、測定に影響しないので許す）
others=$(docker ps --format '{{.Names}}' | grep -v '^clab-fnlbench-' | grep -v '^edgeshark-' | grep '^clab-' || true)
if [ -n "$others" ]; then
  echo "別のラボが動いています。先に止めてください（測定が、ほかのラボのメモリに混ざります）：" >&2
  echo "$others" | sed 's/^/  /' >&2
  exit 3
fi

mkdir -p "$OUT"; W="$(mktemp -d)"; trap 'containerlab destroy --name fnlbench --cleanup >/dev/null 2>&1; rm -rf "$W"' EXIT
CSV="$OUT/nodes-$(date +%Y%m%d-%H%M%S).csv"
echo "type,nodes,deploy_sec,used_delta_mb,docker_rss_mb,avail_after_mb,mb_per_node" > "$CSV"

avail() { awk '/MemAvailable/{printf "%d", $2/1024}' /proc/meminfo; }
used()  { free -m | awk '/Mem:/{print $3}'; }
docker_mb() {  # 起動したノードのメモリ合計（docker stats。キャッシュを除く）
  docker stats --no-stream --format '{{.MemUsage}}' $(docker ps -q --filter name=clab-fnlbench-) 2>/dev/null \
    | awk '{v=$1; if (v ~ /GiB/) {sub(/GiB/,"",v); s+=v*1024} else if (v ~ /MiB/) {sub(/MiB/,"",v); s+=v} else if (v ~ /KiB/) {sub(/KiB/,"",v); s+=v/1024}} END{printf "%d", s}'
}

echo "== 記録先: $CSV   空き: $(avail) MB   残す量: ${MIN_FREE_MB} MB"
for t in $TYPES; do
  per=0   # 前の台数での、1台あたりのメモリ（打ち切りの見積もりに使う）
  for n in $STEPS; do
    have=$(avail)
    if [ "$per" -gt 0 ] && [ $(( have - per * n )) -lt "$MIN_FREE_MB" ]; then
      echo "[$t x $n] 見込み ${per} MB/台 × ${n} で、空き ${have} MB から ${MIN_FREE_MB} MB を切るので、打ち切り"; break
    fi
    if [ "$have" -lt "$MIN_FREE_MB" ]; then echo "[$t x $n] 空き ${have} MB が少ないので、打ち切り"; break; fi

    # トポロジを作る（リンクなし。スイッチは設定の保存先だけ用意）
    f="$W/fnlbench.clab.yml"
    { echo "name: fnlbench"; echo "topology:"; echo "  nodes:"
      for i in $(seq 1 "$n"); do
        echo "    n$i:"; echo "      kind: linux"; echo "      image: ${IMG[$t]}"; echo "      privileged: false"
        echo "      cap-add:"; for c in ${CAPS[$t]}; do echo "        - $c"; done
        if [ "$t" = l2 ] || [ "$t" = l3 ]; then mkdir -p "$W/sw/n$i"; echo "      binds:"; echo "        - $W/sw/n$i:/etc/fnl-switch"; fi
      done; } > "$f"

    base_used=$(used); t0=$(date +%s)
    if ! containerlab deploy -t "$f" --reconfigure >"$W/deploy.log" 2>&1; then
      echo "[$t x $n] deploy 失敗："; tail -5 "$W/deploy.log"; containerlab destroy --name fnlbench --cleanup >/dev/null 2>&1; break
    fi
    secs=$(( $(date +%s) - t0 ))
    sleep "$SETTLE"
    up=$(( $(used) - base_used )); rss=$(docker_mb); av=$(avail)
    pn=$(( up / n ))
    printf '[%s x %3d] deploy %3ds  増加 %5d MB  docker合計 %5d MB  空き %5d MB  (%d MB/台)\n' "$t" "$n" "$secs" "$up" "$rss" "$av" "$pn"
    echo "$t,$n,$secs,$up,$rss,$av,$pn" >> "$CSV"
    per=$pn
    containerlab destroy --name fnlbench --cleanup >/dev/null 2>&1
    sleep 5
  done
done
echo "== 終わりました: $CSV"
