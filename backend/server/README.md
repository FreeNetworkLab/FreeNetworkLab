# server（サーバーのノード、`fnl/server`）

ラボに置く「周りのサーバー」を、1つのノードにまとめたもの（2026-12-02〜、v0.5.0）。**DHCP・DNS・Web・syslog の受信・NTP・TFTP**。
スイッチ・ルーター・PC は、授業で「相手のサーバー」を要するものが多い（DHCP リレー、システムログ、NTP、設定の TFTP バックアップ）。それを置くためのノード。

コンソールを開くと、RADIUS ノードと同じ操作になる：**初期設定（IP アドレス）→ 番号のメニュー → `0` で Cisco 風のコマンド**。表示は英語（文字化け対策）。
メニューで設定すると、同じ意味のコマンドが毎回表示される（コマンドを覚えるため）。コマンドの解釈は `backend/cli-common/clikit.py`（RADIUS ノードと共通）。

| タグ | 中身 |
| --- | --- |
| `fnl/server:1`（2026-12-02） | Alpine 3.22 ＋ dnsmasq・python3・iproute2・busybox-extras。77MB、待機時のメモリは数MB |
| `fnl/server:2`（2026-12-07） | DNS：`ip host` の名前の AAAA（IPv6）問い合わせを、REFUSED にしない（`wget` などが名前で引けるように） |

## サービスと、設定のしかた

| サービス | 動かし方 | コマンド（Cisco に揃えたもの） |
| --- | --- | --- |
| **DHCP**（dnsmasq） | `ip dhcp pool` を作ると効く。**スイッチの DHCP リレー（`ip helper-address`）越しでも配れる**（リレー先のネットワークの pool を作るだけ） | `ip dhcp pool NAME`（→ `network A.B.C.D MASK`・`default-router`・`dns-server`・`domain-name`・`lease DAYS [HOURS]`）、`ip dhcp excluded-address A [B]`、`show ip dhcp pool`・`show ip dhcp binding` |
| **DNS**（dnsmasq） | `ip host` か `ip name-server` を入れると効く | `ip host NAME A.B.C.D`、`ip name-server A [B]`（それ以外の名前の転送先）、`show hosts` |
| **Web**（busybox httpd、80） | `ip http server` | `ip http page 好きな文字列`（ページの文字） |
| **syslog の受信**（Python、UDP 514） | `service syslog` | `show logging [N]`、`show logging \| include local7`、`clear logging` |
| **NTP サーバー**（busybox ntpd、UDP 123） | `ntp master`（自分の時計を stratum 1 で配る） | `show ntp status` |
| **TFTP サーバー**（Python、UDP 69） | `service tftp`（読み・書き。**置き場は `/etc/fnl-server/tftp`＝ホストの `server-config/` の中なので、ラボを作り直しても残る**） | `show tftp` |
| 全体 | | `show services`・`show running-config`・`write memory`・`menu` |

- **IP アドレス**：`interface eth1` → `ip address A.B.C.D/M`、`ip default-gateway A`。IP が決まるまで、サービスは動かさない。
- **DHCP が配らないアドレス**：`excluded-address` のほか、**このサーバー自身のアドレスと、`default-router` のアドレスも、自動で除く**（Cisco は除かない。重なる事故を防ぐため）。
- **設定していない項目は、送らない**（`default-router` が無ければ、ルーターのオプションを付けない。dnsmasq の「自分を送る」既定は止めてある）。
- **ベンダーごとの違いがあるもの**：syslog の facility（Cisco は `local7`、Linux は `daemon`・`kern`・`auth` など）は、**選別せずに全部ためる**。先頭の `<PRI>`（facility×8＋severity）を分解して、`local7.notice` の形で出す。RFC 3164・RFC 5424 のどちらも読み、`<PRI>` が無い・壊れている行も捨てない（`user.notice` にして、そのまま残す）。
- **Cisco にない書式**：`service syslog`・`service tftp` は、IOS に対応するコマンドが無いので、この形にした（`ip http server`・`ntp master`・`ip dhcp pool`・`ip host`・`ip name-server` は IOS と同じ）。

## 構成

- `svcli.py`：CLI（clikit）と、エージェント（`--agent`）。running-config（`/run/fnl-server/running.json`）を、dnsmasq の設定・Web のページ・IP アドレス・各プロセスに反映し続ける。落ちたプロセスは起こし直す。
  - **アドレスは5秒ごとに付け直す**：配線（インターフェース）がコンテナの起動より後でも、IP が付く。
- `svsvc.py`：syslog の受信と TFTP サーバー（標準ライブラリだけ）。busybox の `syslogd` は送信専用、`tftpd` は inetd が要る（Alpine に `udpsvd` が無い）ので、Python で書いた。
- `fnl-server-start`：起動のたびに startup-config から running-config を作り直す（スイッチ・RADIUS ノードと同じ）。`/etc/fnl-server` が 750 でも読めるよう、`chmod o+x`。

## ビルド・テスト

```sh
docker build -f backend/server/Dockerfile -t fnl/server:2 .      # リポジトリのルートで
cd backend/server && python3 -m unittest -v test_svcli           # 単体テスト（43件）
bash tools/experiments/server-node-test.sh                       # 実イメージの通し確認（29項目）
```

通し確認は、PC ─ L3 スイッチ（`ip helper-address`）─ サーバー を作り、**リレー越しの DHCP、DNS、Web、syslog、NTP、TFTP、保存と作り直し**を確かめる。
置き場は、画面から作ったラボと同じ権限（750）で作る。

## 限界

- DHCP は IPv4 のみ。固定割り当て（`host`・`client-identifier`）、オプション 43・66・150 は未対応。
- DNS は A レコードのみ（`ip host`）。逆引き・ゾーン転送・DNSSEC は無い。
- Web は静的な1ページ。HTTPS・複数ページは無い。
- syslog の受信は UDP のみ（TCP・TLS なし）。ためる量は約 2MB まで（古い行から捨てる）。
- SNMP は未対応（候補）。
- 設定直後は、最初の DHCP が取れないことがある（スイッチ側のリレーが立ち上がるまで数秒）。PC の DHCP クライアントを繰り返せば取れる。
