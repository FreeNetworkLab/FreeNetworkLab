#!/bin/sh
# ovs-helperのserver.js専用の最小権限ラッパー（`POST /frr-config`用）。
#
# なぜ必要か（2026-10-13実機確認）:
#   ovs-helperは`labuser`権限で動くが、ラボのディレクトリは
#   `$CLAB_LABS_ROOT/<ユーザー名>/`に`drwxr-x---`でユーザーごとに分離されている（clab-api-serverの
#   所有権分離）。そのため別ユーザー（例：user2）のラボに`frr-config/<router>/`を作ろうとすると
#   `EACCES: permission denied`でdeployできなかった。ovs-helperを丸ごとrootにするのではなく、
#   「そのユーザーのラボ配下にfrr-configを作って所有者をそのユーザーにする」だけを行う
#   このラッパーをsudoersで許可する（ovs-bridge時代のlink-delete.shと同じ方針。link-delete.shは2026-10-15に削除）。
#
# 呼び出し：sudo -n ovs-helper-frr-config-init <ユーザー名> <ラボ名> <ノード名> [router|switch|radius|server|pc]
#   router（省略時）：frr-config/<ノード名>/にdaemons/frr.conf/vtysh.confを作る。
#     daemonsの内容は標準入力で受け取る（server.jsのFRR_DEFAULT_DAEMONSが唯一の定義元）。
#     既存ファイルは絶対に上書きしない（学生が`write memory`した設定を守るため）。
#   switch（2026-10-14追加）：switch-config/<ノード名>/を空のディレクトリとして作るだけ。
#     L2スイッチ（backend/l2switch/）の/etc/fnl-switchにbind mountし、swcliの`write memory`
#     （startup.json）をコンテナの作り直しを越えて残す。中身はコンテナ内のroot（swcli）が書く。
#
#   server（2026-12-02追加）：server-config/<ノード名>/を空のディレクトリとして作るだけ（サーバーノードの/etc/fnl-serverにbind mount。
#     svcliの`write memory`と、TFTPで受け取ったファイルを、コンテナの作り直しを越えて残す）。
#
#   pc（2026-12-02追加）：pc-config/<ノード名>/を空のディレクトリとして作るだけ（PCノードの/etc/fnl-pcにbind mount。
#     802.1Xの設定ファイル（wpa_supplicant.conf）などを、コンテナの作り直しを越えて残す）。
#
#   radius（2026-11-30追加）：radius-config/<ノード名>/を空のディレクトリとして作るだけ（RADIUSノードの/etc/fnl-radiusにbind mount。
#     rdcliの`write memory`と、証明書（CA）を、コンテナの作り直しを越えて残す）。
#
# セットアップ（初回のみ、sudo必要）:
#   sudo cp backend/ovs-helper/frr-config-init.sh /usr/local/sbin/ovs-helper-frr-config-init
#   sudo chown root:clab_admins /usr/local/sbin/ovs-helper-frr-config-init
#   sudo chmod 750 /usr/local/sbin/ovs-helper-frr-config-init
#   echo 'labuser ALL=(root) NOPASSWD: /usr/local/sbin/ovs-helper-frr-config-init' | sudo tee /etc/sudoers.d/ovs-helper-frr-config-init
#   sudo chmod 440 /etc/sudoers.d/ovs-helper-frr-config-init
#   sudo visudo -c

# コンテナ版（設計メモ（非公開））の環境変数。どちらも無ければ従来どおり（ホストのアカウントを使う）
#   FNL_LABS_ROOT   ラボのルート（既定 /var/lib/containerlab/labs）
#   FNL_PASSWD_FILE アカウントのpasswdの場所。指定するとgetentの代わりにここからuid/gidを引く
#                   （clab-api-serverのコンテナの/etcボリュームを読み取り専用で渡す）

set -eu

ROOT="${FNL_LABS_ROOT:-/var/lib/containerlab/labs}"
user="${1:-}"
lab="${2:-}"
router="${3:-}"
mode="${4:-router}"

fail() { echo "refused: $1" >&2; exit 1; }

# server.jsのSAFE_USERNAME_PATTERN / SAFE_PATH_SEGMENT_PATTERNと同じ形式のみ許可
printf '%s' "$user"   | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_.-]*$' || fail "invalid user"
printf '%s' "$lab"    | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_-]*$'  || fail "invalid lab"
printf '%s' "$router" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_-]*$'  || fail "invalid router"
case "$mode" in router) sub=frr-config ;; switch) sub=switch-config ;; radius) sub=radius-config ;; server) sub=server-config ;; pc) sub=pc-config ;; *) fail "invalid mode" ;; esac

if [ -n "${FNL_PASSWD_FILE:-}" ]; then
  entry="$(awk -F: -v u="$user" '$1 == u { print; exit }' "$FNL_PASSWD_FILE")"
  [ -n "$entry" ] || fail "unknown user"
else
  entry="$(getent passwd "$user")" || fail "unknown user"
fi
uid="$(printf '%s' "$entry" | cut -d: -f3)"
gid="$(printf '%s' "$entry" | cut -d: -f4)"

# そのユーザーのラボルートが実在し、シンボリックリンクでなく、本人所有であること。
# 新しい利用者が最初にラボを保存した時、clab-api-serverは`$ROOT/<ユーザー名>/`を root 所有で作る
# （2026-10-29実機確認。保存直後に「起動」すると`user dir owner mismatch`で止まっていた）。
# root 所有のものだけ、ここで本人所有にする。他のユーザー所有のものは今までどおり拒否する
udir="$ROOT/$user"
[ -d "$udir" ] && [ ! -L "$udir" ] || fail "user dir not found"
if [ "$(stat -c %u "$udir")" = 0 ] && [ "$uid" != 0 ]; then
  chown -h "$uid:$gid" "$udir"
fi
[ "$(stat -c %u "$udir")" = "$uid" ] || fail "user dir owner mismatch"

# ラボ以下は存在しなければ本人所有で作る（deploy前に呼ばれるため）。
# 既存のものがシンボリックリンクなら拒否する
for d in "$udir/$lab" "$udir/$lab/$sub" "$udir/$lab/$sub/$router"; do
  [ -L "$d" ] && fail "symlink in path"
  [ -e "$d" ] || install -d -m 0750 -o "$uid" -g "$gid" "$d"
done
dir="$udir/$lab/$sub/$router"
[ "$mode" = switch ] && exit 0
[ "$mode" = radius ] && exit 0
[ "$mode" = server ] && exit 0

write_if_missing() {  # $1=ファイル名、内容は標準入力
  f="$dir/$1"
  [ -L "$f" ] && fail "symlink in path"
  if [ ! -e "$f" ]; then
    cat > "$f"
    chown "$uid:$gid" "$f"
    chmod 0644 "$f"
  fi
}

head -c 8192 | write_if_missing daemons
printf 'frr version 10.2.1\nfrr defaults traditional\nhostname %s\n!\nline vty\n!\n' "$router" | write_if_missing frr.conf
printf 'service integrated-vtysh-config\n' | write_if_missing vtysh.conf
