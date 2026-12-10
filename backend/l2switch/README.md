# l2switch（L2スイッチ用コンテナイメージ）

L2スイッチを、ホストのOVS（`ovs-bridge` kind）ではなく**普通のコンテナ**として動かすためのイメージ
（2026-10-13決定、経緯は `設計メモ（非公開）`）。スイッチ機能はコンテナ内のVLAN対応Linuxブリッジ
（`br0`、`vlan_filtering 1`）で実現する。

| タグ | 中身 |
| --- | --- |
| `fnl/l2switch:1`（2026-10-13） | alpine + iproute2。VLANはGUIの設定をexecで`bridge vlan`投入 |
| `fnl/l2switch:2`（2026-10-14） | alpine + iproute2 + python3。**Cisco風CLI（`swcli`）で設定**し、エージェントがbr0に反映 |
| `fnl/l2switch:3`（2026-10-14） | alpine 3.22（iproute2 6.15、MST対応）＋ mstpd。STP/RSTP/MSTP |
| `fnl/l2switch:4`（2026-10-14） | GUIの「ケーブルを抜く」に対応（`/run/fnl-switch/unplugged`に書かれたポートをdownのままにし、notconnectと表示）。非特権コンテナでmstpdが応答できずSTPが動いていなかった不具合を修正 |
| `fnl/l2switch:6`（2026-10-14〜） | ログ（コンソールに流れる）、`show interfaces`の詳細・カウンタ、MACテーブルの操作、管理用SVI・`ping`・パスワード、LLDP/CDP（lldpd）、EtherChannel（bond）、ポートセキュリティ、`| include`等の絞り込み |

## Cisco風CLI（swcli）

コンソールを開くと`swcli`だけが動く（ルーターのvtyshと同じく、終了しても再起動されシェルには落ちない）。
表示は英語（2026-10-14：日本語は端末で文字化けしたため）。Ciscoと同じ操作感を目指している：

- 省略形：各キーワードは一意に決まる範囲で省略できる（`conf t`、`int e1`、`int eth 1`、`sw mo acc`、`sh vl br`）。
  完全一致のキーワードは前方一致より優先し、複数に一致すれば`% Ambiguous command`
- `?`：打った瞬間に次の候補と説明を出す（`sw ?`）。語の途中なら一致するキーワード名だけ（`conf?`）
- Tab：一意なら補完して空白を足す。複数なら候補を一覧する。インターフェース名（eth1…）も補完する
- 間違えた位置を`^`で示す（`% Invalid input detected at '^' marker.`）。途中までなら`% Incomplete command.`
- Ctrl+Z：入力中の行を実行して特権モードに戻る。Ctrl+C：入力を捨てて特権モードに戻る
- interface/vlanモードのままで別の`interface`等、設定モードのコマンドを打てる。`do show ...`も可

```
sw#conf t
sw(config)#vlan 10
sw(config-vlan)# name Sales
sw(config-vlan)#int eth1
sw(config-if)# sw mo acc
sw(config-if)# sw acc vl 10
sw(config-if)#int eth3
sw(config-if)# sw mo tr
sw(config-if)# sw tr al vl 10,20
sw(config-if)#end
sw#sh vlan br / sh int status / sh int trunk / sh mac add / sh run
sw#wr
```

| モード | コマンド |
| --- | --- |
| 特権 | `show running-config / startup-config / vlan [brief] / interfaces status / interfaces trunk / mac address-table`、`configure terminal`、`write [memory]`、`copy running-config startup-config`、`exit` |
| 設定 | `interface ethN`、`interface range eth1-3,eth5`（`eth1 - 3 , eth5`も可）、`vlan <list>`、`no vlan <list>`、`hostname`、`do ...`、`end`、`exit` |
| VLAN | `name WORD`、`no name` |
| インターフェース | `switchport mode access/trunk`、`switchport access vlan N`、`switchport trunk allowed vlan <list>/add/remove/all/none`、`switchport trunk native vlan N`、`shutdown`、`description`、各`no`形 |

### 運用・管理の機能（2026-10-14〜、`fnl/l2switch:6`）

CCNA系の演習でよく使う機能。すべて非特権のコンテナ（GUIと同じ`privileged: false`＋`NET_ADMIN`）で動作確認済み。

| 機能 | コマンド | 実装 |
| --- | --- | --- |
| ログ | `show logging`、`clear logging`、`[no] logging console`、`[no] logging host A.B.C.D`・`logging trap <レベル>`・`logging facility <名前>`（syslogサーバーへUDP 514で送る。既定はinformational・local7。2026-12-02〜、`fnl/l2switch:15`）。`%LINK-3-UPDOWN`、`%LINEPROTO-5-UPDOWN`、`%LINK-5-CHANGED`、`%SYS-5-CONFIG_I`、`%SPANTREE-2-BLOCK_BPDUGUARD`、`%PM-4-ERR_DISABLE`、`%EC-5-BUNDLE`、`%PORT_SECURITY-2-PSECURE_VIOLATION` | エージェントとCLIが`/run/fnl-switch/log`に追記し、CLIが入力中の行を壊さずにコンソールへ流す（readlineの`rl_forced_update_display`） |
| インターフェース | `show interfaces [ethN / port-channel N / vlan N]`（状態・MAC・BW・5秒間の送受信レート・カウンタ）、`show interfaces counters`、`clear counters [ethN]`、`show ip interface brief` | `/sys/class/net/*/statistics`。BWはGUIのリンクの品質（netem）の帯域（既定100Mbps）で、STPのコストにも使う（100Mbps→19） |
| MACテーブル | `show mac address-table [dynamic/static] [address M / interface X / vlan N] / count / aging-time`、`clear mac address-table dynamic [...]`、`mac address-table aging-time N`、`mac address-table static M vlan N interface X` | `bridge fdb`、ブリッジの`ageing_time` |
| 管理用SVI | `interface vlan N`（→ `ip address A M`、`[no] shutdown`）、`ip default-gateway A`、`ping A [repeat N / size N]` | ブリッジ上のVLANデバイス（vlanN）。作った直後はshutdown（Ciscoと同じ）。管理ネットワーク（eth0）のデフォルトルートは消す |
| パスワード | `enable secret`（type 9＝scrypt）、`enable password`、`service password-encryption`（type 7）、`line con 0`（→ `password`、`login`、`logging synchronous`）、`disable` | enable secret/passwordがあるとユーザーモード（`>`）から始まる。無ければ従来どおり特権モードから |
| LLDP/CDP | `[no] lldp run`（既定は無効）、`[no] cdp run`（既定は有効）、インターフェースの`[no] lldp transmit/receive`・`[no] cdp enable`、`show lldp [neighbors [detail]]`、`show cdp [neighbors [detail]]` | lldpd（`-ccc -l -H 0`）。止める時は出口のtcでフレームを捨て、受信は表示しない。CDPはブリッジが転送しないよう入口で捨てる（lldpdはその手前で受け取る）。ルーター（`fnl/frr:3`）もLLDP/CDPを送る。lldpdが送らなくなったら（75秒）エージェントが起動し直す |
| EtherChannel | `channel-group N mode active/passive/on`（desirable/autoはPAgPなので非対応）、`interface port-channel N`、`show etherchannel summary`、`show lacp neighbor` | Linuxのbond（802.3ad／balance-xor）。VLAN・STPはport-channelの設定が効く。BPDUはbondに届けてから捨てる |
| ポートセキュリティ | `switchport port-security [maximum N / violation protect/restrict/shutdown / mac-address [sticky] [M]]`、`show port-security [interface X / address]`、`clear port-security dynamic/sticky/all` | ブリッジポートの`locked`＋`mab`。知らない送信元MACはエージェントが上限以内なら固定のエントリにして通し、超えたら違反として扱う |
| 出力の絞り込み | `show ... \| include/exclude/begin/section 正規表現` | |

注意：`shutdown`→`no shutdown`を続けて打ってもerr-disabledから戻るよう、`shutdown`の時点でCLIが解除する。
PVST・PAgP・DHCPスヌーピング・SPANは無い。ポートセキュリティはaccessポートだけ（Ciscoと同じ）。

### スパニングツリー（2026-10-14〜、`fnl/l2switch:3`）

[mstpd](https://github.com/mstpd/mstpd)（RSTP/MSTPのデーモン）をソースからビルドして入れ、
**STP（802.1D）/ RSTP（802.1w）/ MSTP（802.1s）**を動かす。既定は `rapid-stp` で有効（2026-10-14にstpから変更。最近の機種はRSTP系が既定のため。
STPなしでループを組むと1ポートあたり毎秒約29万パケットのストームになり、共有サーバーのload averageが
0.5→3に上がるのを実測したため）。モード名はCiscoのpvst/rapid-pvstではなく `stp / rapid-stp / mstp`
（PVSTはCisco独自でLinuxでは動かず、名前が混ざると紛らわしいため）。

| モード | コマンド |
| --- | --- |
| 特権 | `show spanning-tree`、`show spanning-tree mst [N]`、`show spanning-tree mst configuration` |
| 設定 | `spanning-tree mode stp/rapid-stp/mstp`、`[no] spanning-tree vlan <list> [priority N / root primary / root secondary / hello-time / forward-time / max-age]`、`spanning-tree mst <0-4093> priority N / root primary/secondary`、`spanning-tree mst hello-time/forward-time/max-age`、`spanning-tree portfast default`、`spanning-tree portfast bpduguard default`、`spanning-tree mst configuration`（→ `name`、`revision`、`instance N vlan <list>`、`no instance N`、`show`） |
| インターフェース | `spanning-tree portfast [disable]`、`spanning-tree bpduguard enable/disable`、`spanning-tree bpdufilter enable`、`spanning-tree guard root/none`、`spanning-tree cost N`、`spanning-tree port-priority N`（各`no`形） |

コンテナで動かすための仕組み（`mstpd/fnl.patch`、mstpdのコミット`2e747d8`に当てる）：
- カーネルがmstpdにポートを任せる「ユーザーSTPモード」はホストの名前空間でしか使えない。そこでカーネルのSTPは
  切り（`stp_state 0`）、ブリッジを`mst_enabled 1`にして、mstpdの決めた状態を**カーネルのMSTのポート状態**
  （`bridge mst set dev ethN msti M state S`）として入れる（パッチの`driver_set_new_state`）。カーネルのMSTI 0は
  設定できないので、CISTはカーネルのMSTI 4094に対応させる（利用者のMSTIは1〜4093）
- STP無効のブリッジはBPDUを普通に転送してしまうので、各ポートの入口（`tc ... flower dst_mac 01:80:c2:00:00:00
  action drop`）で捨てる。mstpdはパケットソケットを`ETH_P_ALL`にしてその手前で受け取る（パッチ）
- mstpd本体の不具合（`brmon.c`がnetlinkの通知を1バイトしか読まず、ポートの追加に気づくのが遅れる）も直している
- エージェント（`swcli --agent`）は、VLANをカーネルのMSTIに割り当て（MSTI 0のままだと常に転送でループする）、
  設定をmstpctlで入れ、5秒ごとにmstpdの状態とカーネルの状態を突き合わせる
- BPDU Guardで止まったポートはmstpdがdownにする。エージェントは`err-disabled`として落としたままにし、
  `shutdown` → `no shutdown` で戻す（Ciscoと同じ）
- パスコストは stp/rapid-stp ではCiscoの既定（short：10G=2）、mstp では長いコスト（10G=2000）

制約：PVST/Rapid-PVST（VLANごとに独立したSTP）は無い。portfastでないポートはCiscoと同じく自動でエッジにしない
（rapid-stpでもPCのポートはportfastを入れないと約30秒待つ）。

実測（スイッチ3台のループ＋PC2台）：stp はルート側のリンク断から約49秒で迂回、rapid-stp は0.2秒間隔のpingが
1つも欠けずに迂回。MSTPでインスタンスごとにルートとブロックされるポートが分かれることを確認。
エージェントのCPUはスイッチ1台あたり約0.6%（全VLAN許可のトランクの確認を間引いた後）。

VLANの意味はCiscoに合わせている：
- 何も設定していないポートは access VLAN 1
- trunk は allowed vlan（既定は全VLAN）をタグ付きで通し、**native vlan（既定1）だけタグなし**で通す。
  そのためルーターでVLAN1をサブインターフェース（eth1.1）にしたい場合は、native vlanを別の番号にする
  （Ciscoで`encapsulation dot1Q 1 native`が要るのと同じ）
- `interface`/`vlan`モードのままでも、設定モードのコマンド（別の`interface`等）を打てる

設定の保存：
- running-config：`/run/fnl-switch/running.json`。起動のたびにstartup-configから作り直す
- startup-config：`/etc/fnl-switch/startup.json`（`write memory`で保存）。2026-10-14夕方から、GUIはこの
  ディレクトリをホストのラボ配下`switch-config/<スイッチ名>/`にbind mountする（ルーターのfrr-configと同じ。
  ディレクトリはovs-helperの`POST /switch-config`がdeploy前に用意する）。そのためラボの「作り直す」でも残る。
  bind mountしていない場合（CLIで直接deployしたラボ等）はコンテナ内に置かれ、コンテナを作り直すと消える

エージェント（`swcli --agent`、コンテナのメインプロセス）は1秒ごとにrunning-configと`bridge vlan show`を
比べ、違うポートだけ設定し直す。後から追加されたポート（ethN）もbr0に参加させる。

### Q-in-Q（IEEE 802.1ad、2026-11-26〜。次のタグ（`fnl/l2switch:14`）で出る）

顧客のVLANタグ（802.1Q）を、さらにプロバイダのタグ（S-VLAN）で包んで運ぶ。顧客側のポートを `dot1q-tunnel` にする。

```
interface eth1                          ← 顧客側のポート
 switchport mode dot1q-tunnel
 switchport access vlan 100             ← S-VLAN（プロバイダのVLAN）
interface eth2                          ← プロバイダ側のトランク（もう1台のスイッチへ）
 switchport mode trunk
show dot1q-tunnel                       ← トンネルのポートとS-VLANの一覧
```

- 顧客がつけた VLAN（802.1Q。何番でもよい）は、S-VLAN の中を、そのまま運ばれる。トランクの上では、外側が `0x88a8`（S-VLAN）、内側が `0x8100`（顧客のVLAN）の2重タグになる。
- **制約（Linux のブリッジの仕様）**：VLAN のプロトコルは、ブリッジ全体で1つ。`dot1q-tunnel` のポートが**1つでもあれば**、このスイッチのブリッジ全体が 802.1ad になり、**トランクの外側のタグも `0x88a8`** になる。つまり、この機能を使うスイッチと、普通の 802.1Q のトランクでつなぐ相手（ルーターのサブインターフェースなど）とは、タグの種類が合わない。トンネルを全部やめると、802.1Q に戻る。
- SVI（`interface vlan N`）は、ブリッジに合わせて、自動で作り直される（IP アドレスは残る）。
- `dot1q-tunnel` のポートでは、ポートセキュリティ（`switchport port-security`）は使えない。
- 動作確認（2026-11-26、実際のスイッチ2台と顧客のホスト2台）：顧客の VLAN 10・20 が、S-VLAN 100 の上を通る（ping 0% loss）。トランク上のフレームで、外側 `0x88a8`・VLAN 100、内側 `0x8100`・VLAN 10／20 を確認。トンネルのポートを消す／足すと、ブリッジとSVIが 802.1Q／802.1ad に切り替わる。
- 検証の経緯：`docs/feasibility-8021x-qinq.md`

### 802.1X（ポート認証。設計：`docs/dot1x-design.md`。`fnl/l2switch:14`・`fnl/l3switch:11`〜）

ポートで認証を求め、認証に成功した端末のポートだけを通す。書式は Cisco に揃えている（実機で使う名前と同じ）。
認証される側は、PC のイメージ `fnl/pc`（`wpa_supplicant`）。**RADIUS サーバーは使わない**（スイッチの中の hostapd と、ユーザーの台帳で認証する）。

```
dot1x system-auth-control                  ← 全体のスイッチ（これが無いと、ポートの設定は効かない。忘れたら警告が出る）
dot1x user alice password secret123        ← FNL 独自：スイッチの中のユーザー台帳（PEAP 用。実機は RADIUS に問い合わせる）
interface eth1
 switchport access vlan 10                 ← 認証に成功したら入る VLAN
 spanning-tree portfast                    ← 802.1X のポートには付ける（付けないと、リンクが上がってから、STP の待ち時間のあいだ通信できない）
 dot1x port-control auto                   ← 認証を求める（force-authorized＝認証なし〔既定〕／force-unauthorized＝常に遮断）
 dot1x guest-vlan 999                      ← 認証前に入る VLAN（任意。無ければ、認証前は何も通らない）
 dot1x reauthentication                    ← 定期的に再認証する（端末が黙って止まったときの検知にも使う）
 dot1x timeout reauth-period 3600          ← 再認証の間隔（秒、1〜65535。既定 3600）
show dot1x all                             ← 全体の状態とポートごとの状態（AUTHORIZED／UNAUTHORIZED、端末の MAC）
show dot1x interface eth1
show dot1x ca                              ← このスイッチの認証局（CA）の証明書（PEM）。PC に貼って、サーバー証明書の検証に使う
dot1x client-cert alice                    ← EAP-TLS 用のクライアント証明書と鍵を作って表示する（特権モードで実行）
```

**PC 側（`fnl/pc`）**：`show dot1x ca` の PEM を `/etc/ca.pem` に貼り、設定ファイルを書いて、`wpa_supplicant` を動かす。

```
# PEAP（ユーザー名とパスワード）                          # EAP-TLS（クライアント証明書。client.pem・client.key は dot1x client-cert の出力）
ctrl_interface=/var/run/wpa_supplicant                    ctrl_interface=/var/run/wpa_supplicant
ap_scan=0                                                  ap_scan=0
network={                                                  network={
 key_mgmt=IEEE8021X                                         key_mgmt=IEEE8021X
 eap=PEAP                                                   eap=TLS
 identity="alice"                                           identity="alice"
 password="secret123"                                       ca_cert="/etc/ca.pem"
 phase1="peapver=0"                                         client_cert="/etc/client.pem"
 phase2="auth=MSCHAPV2"                                     private_key="/etc/client.key"
 ca_cert="/etc/ca.pem"                                      eapol_flags=0
 eapol_flags=0                                             }
}
wpa_supplicant -B -i eth1 -D wired -c /etc/wpa.conf        ← 認証が始まる。wpa_cli -i eth1 logoff でログオフ（logon で再認証。`ctrl_interface` の行が無いと wpa_cli がつながらない）
```

- **ポートの扱い**：認証前は guest VLAN（無ければ何も通らない）、認証後は `switchport access vlan` の VLAN。切断（ログオフ、ケーブルを抜く、端末が黙って止まる〔`dot1x reauthentication` の周期のあと、約90秒で検知〕）で、認証前に戻る。
- `dot1x port-control auto` にできるのは、**access のポート**だけ（trunk・dot1q-tunnel・port-channel のメンバーは不可）。このポートの `switchport mode` は変えられず、**ポートセキュリティとは併用できない**。
- 認証方式は PEAP（MSCHAPv2）と EAP-TLS。EAP-TLS は、このスイッチの CA が署名した証明書なら、誰でも通る（失効の仕組みは無い）。
- `service password-encryption` のとき、`dot1x user` は type 7 で表示される。
- 証明書（CA・サーバー証明書）は、最初に `dot1x system-auth-control` を入れたとき（または `show dot1x ca` を打ったとき）、スイッチの中で作る（数秒かかる）。`/etc/fnl-switch/dot1x/` に置かれ、ラボの設定の保存先に残るので、ラボを作り直しても同じ CA。
- ログ：`%DOT1X-5-SUCCESS`・`%DOT1X-5-FAIL`・`%DOT1X-5-LOGOFF`（`show logging`）。
- **制約**：1つのポートに認証できる端末は1台（`HostMode = SINGLE_HOST`）。`show dot1x` に、認証したユーザー名は出ない（端末の MAC は出る）。MAB（MAC での認証）、動的 VLAN、外部の RADIUS は、対象外。
- 動作確認：swcli の単体テスト（`Dot1xCliTest`・`Dot1xAgentTest`）と、実際のスイッチ・PC・サーバーのコンテナでの通し確認（`bash tools/experiments/dot1x-e2e.sh`、17項目：認証前の guest VLAN、PEAP の成功と失敗、リンクダウン・ログオフ・応答なしの切断、EAP-TLS、全体の無効化）。

#### RADIUS で認証する（`fnl/radius` ノード。2026-11-30〜）

台帳（`dot1x user`）の代わりに、RADIUS サーバーのノード（`backend/radius/`）に問い合わせる。書式は Cisco に揃えている。

```
interface vlan 10                          ← RADIUS ノードと同じネットワークに、スイッチの IP（SVI）を置く（問い合わせの送信元になる）
 ip address 10.0.0.1 255.255.255.0
radius server RAD1
 address ipv4 10.0.0.10 auth-port 1812 acct-port 1813    ← RADIUS ノードの IP（auth-port・acct-port は省略可）
 key testing123                            ← 共有鍵。RADIUS ノードの `client 10.0.0.1 key testing123` と同じにする
 exit
aaa authentication dot1x default group radius           ← 802.1X の認証を RADIUS に任せる（消すと台帳に戻る）
dot1x system-auth-control
show dot1x all                             ← 「Authentication method  RADIUS (RAD1 10.0.0.10:1812)」と表示される
```

- ポートの設定（`dot1x port-control auto`・`guest-vlan` など）と、PC 側の設定（`wpa_supplicant`）は、台帳方式と同じ。違いは、PC の `ca_cert` に貼る CA が、**RADIUS ノードの CA**（RADIUS ノードで `show radius ca`）になること。ユーザーの追加は、RADIUS ノードで行う（スイッチは変えない）。
- `show dot1x interface eth1` に、認証したユーザー名（`User = alice`）が出る（台帳方式では出ない）。失敗は `%DOT1X-5-FAIL`。
- `radius server` に複数のサーバーを書くと、名前順に使い、応答がなければ次を試す。`aaa new-model` は**不要**（Cisco の実機では要るが、FNL では要らない）。実機の設定をそのまま貼れるように、打っても通るが、何もしない（running-config にも出ない）。`no aaa authentication dot1x default` で台帳に戻る。
- RADIUS に問い合わせられない（ノードが止まっている、鍵やアドレスの違い）と、認証できず、ポートは未認証のまま（guest VLAN があればそこ）。スイッチから `ping 10.0.0.10` で、まず届くかを確かめる。
- 制約：RADIUS は認証（auth）だけ。アカウンティング（acct-port）は、設定の書式だけで、使わない。動的 VLAN・MAB は、対象外。EAP-TLS は、RADIUS ノードが対応していない（PEAP のみ）。
- 動作確認（2026-11-30）：実際のスイッチ・RADIUS ノード・PC・サーバーのコンテナで、18項目（`bash tools/experiments/dot1x-radius-e2e.sh`）：SVI 経由で届く、認証前の遮断、PEAP の成功とユーザー名の表示、ログオフ、パスワードの誤り（RADIUS 側のログも）、後から足したユーザー、RADIUS が止まったとき、台帳への切り替え。

## ビルド

```sh
docker build -t fnl/l2switch:6 backend/l2switch   # mstpdをGitHubから取ってビルドするのでネットワークが要る
```

## テスト

```sh
cd backend/l2switch && python3 -m unittest -v test_swcli
```

CLIの解釈（略語・`interface range`・エラーの`^`・`| include`等）、パスワード（type 7/9）、
running-configを流し込み直すと同じ設定になるか、`write memory`を確かめる。設定の置き場所を一時ディレクトリに、
ポートの一覧を固定の値に差し替えるので、コンテナの外（ホストのPython 3）でも動く。ブリッジ・mstpd・lldpdを
実際に動かす部分は対象外（実機確認）。

## 実機確認

- 2026-10-13（:1）：動いているラボにスイッチ＋リンクを`apply`で追加でき、既存ノードは作り直されない。
  アクセスポートでVLAN分離、トランク＋ルーターのサブインターフェースでVLAN間ルーティング
- 2026-10-14（:2）：CLIでaccess/trunkを設定し、`fnl/frr:1`のルーターのサブインターフェース経由で
  VLAN10↔20の疎通を確認。`wr`→ノード停止/起動で保存した設定だけが戻る（保存していない変更は消える）。
  `?`ヘルプ・Tab補完・省略形（`sw mo acc`、`sh vl br`）を端末で確認

## L3スイッチ（fnl/l3switch、2026-10-21〜、段階1）

L2スイッチのイメージ（`fnl/l2switch:10`〜）に、FRR（zebra・staticd）とnftablesと`l3.py`（swcliのプラグイン）を足したもの
（`Dockerfile.l3`）。`swcli`は起動時に同じディレクトリの`l3.py`を読み込むので、L2スイッチのイメージ（`l3.py`なし）の動きは変わらない。
設計は`設計メモ（非公開）`。

```
docker build -f backend/l2switch/Dockerfile -t fnl/l2switch:13 .        # リポジトリのルートで
docker build -f backend/l2switch/Dockerfile.l3 -t fnl/l3switch:10 .
```

| コマンド | 内容 |
| --- | --- |
| `ip routing` / `no ip routing` | 経路制御を動かす／止める。既定は`no ip routing`（実機のCatalystと同じく、入れるまでL3として動かない） |
| `interface vlan N` ＋ `ip address` | SVI。`ip routing`の間、SVI同士のあいだでルーティングされる |
| `ip route <宛先> <マスク> <次のホップ>` / `no ip route …` | 静的経路（FRRのstaticdに入れる） |
| `interface ethN` → `no switchport` ＋ `ip address` | ルーテッドポート（ブリッジから外れる）。`switchport`で戻すとアドレスは消える |
| `show ip route` | FRRの経路表（`vtysh`の出力のまま。管理用のeth0の経路も出る＝ルーターと同じ） |

実装の注意（実機で確かめた）：
- **`SYS_ADMIN`が要る**：zebraが`CAP_SYS_ADMIN`を要求する（無いと`privs_init: initial cap_set_proc failed`で起動しない）。ルーターと同じ`NET_ADMIN`・`NET_RAW`・`SYS_ADMIN`。
- **`no ip routing`の止め方**：コンテナの`net.ipv4.ip_forward`は非特権では書き換えられず、既定で1。そこでnftables（`inet fnl_l3`）で、SVI（`vlan*`）とルーテッドポートから入るパケットの転送だけを落とす。ブリッジの中のL2転送には触れない。
- **FRRの起動はパイプで待たない**：`frrinit.sh start`が起動したデーモンが出力の口を握り続け、パイプで受けると30秒固まる（エージェント全体が止まる）。出力はファイル（`/run/fnl-switch/frr-init.log`）に逃がす。
- **静的経路の入れ方**：経路は設定（running-config）に持ち、エージェントが5秒ごとにFRRと突き合わせる（FRRが再起動して経路を失っても戻る）。FRRの設定ファイルは起動のたびに作り直す。
- **ラボを起動した直後**は、STP（rapid-stp）がポートを転送状態にするまで数秒かかる。ping等はその後に確かめる。

### 段階2：OSPF（BGP・RIPも同じ仕組み、`fnl/l3switch:2`）

`router ospf` / `router bgp <AS>` / `router rip` に入ると、中のコマンドをFRRの`vtysh`に渡す（`?`ヘルプとTab補完はFRRのコマンドには効かない）。
Ciscoの書き方は翻訳して渡す。FRRの設定は`write memory`で`startup.json`の`frr`キーに入り、FRRの起動のたびに`frr.conf`へ書き戻される。

| コマンド | 内容 |
| --- | --- |
| `router ospf [1]` | OSPFのモードに入る（インスタンス番号は無視） |
| `router-id 1.1.1.1` | → FRRの`ospf router-id` |
| `network 10.0.0.0 0.0.0.255 area 0` | → `network 10.0.0.0/24 area 0`（ワイルドカードマスクをプレフィックスに。連続しないマスクは断る） |
| `passive-interface vlan 10` / `default` | `vlan 10`は`vlan10`に直して渡す |
| `redistribute connected subnets` | `subnets`は取って渡す |
| `default-information originate [always]` ほか | そのまま渡す |
| `interface vlan N`／ルーテッドポート → `ip ospf cost N` ほか | FRRの`interface`に渡す。`ip ospf 1 area 0`は`ip ospf area 0`に |
| `show ip ospf neighbor` / `interface` / `database` / `show ip protocols` | vtyshの出力のまま |

- `no ip routing`の間は`router …`・`show ip ospf …`を断る（`% IP routing not enabled`）。FRRの設定は残り、`ip routing`で戻る。
- routerモードの中でも、`interface …`・別の`router …`・`ip route …`などの設定モードのコマンドは、そのまま通る（Ciscoと同じ）。
- `show running-config`では、FRRの`interface`の設定をswcliの`interface`の下に混ぜて出し、`network`はワイルドカード形式、`router ospf 1`で出す。FRRの`ip ospf passive`は、Ciscoの`passive-interface`ではなくFRRの書き方のまま出る。
- 起動後、OSPFの隣接（Full）まで約40秒（hello 10秒・dead 40秒）。

### IPv6（`fnl/l3switch:14`、`fnl/l2switch:17`、`fnl/pc:4`、2026-12-10〜）

IPv4 の `ip routing` とは別に、`ipv6 unicast-routing` で IPv6 の転送を入れる（既定はオフ。オフの間は、SVI・ルーテッドポートから入る IPv6 の転送を nftables で止める）。
コンテナの IPv6 の転送自体は、トポロジの `sysctls`（`net.ipv6.conf.all.forwarding=1`、画面が付ける）で起動時に有効にする。

| コマンド | 内容 |
| --- | --- |
| `ipv6 unicast-routing` / `no …` | IPv6 の転送と FRR の IPv6 の機能を入れる／止める |
| `ipv6 address X:X::X/長さ` | SVI（`interface vlan N`）・ルーテッドポート・`interface tunnel N` に付ける。複数付けられる |
| `ipv6 address X:X::/長さ eui-64` | MAC から作った下位 64 ビットを付ける（長さは 64 以下。トンネルは MAC が無いので付かない） |
| `ipv6 address fe80::1 link-local` | リンクローカルを付ける（1 つだけ。自動のリンクローカルも残る） |
| `ipv6 enable` | 設定には残るが、動きは自動のリンクローカルと同じ |
| `ipv6 route X:X::/長さ [IF] 次のホップ [IF] [距離]` | 静的経路。次のホップがリンクローカルなら、インターフェースが要る（`Vlan10` でも `vlan 10` でも） |
| `ipv6 router ospf [1]` | OSPFv3（FRR の `router ospf6`）。`router-id` ほか |
| `ipv6 router rip 名前` | RIPng（FRR の `router ripng`）。インターフェースの `ipv6 rip 名前 enable` が、FRR の `network <デバイス>` になる |
| `interface …` → `ipv6 ospf 1 area 0` / `ipv6 ospf cost N` ほか | FRR の `ipv6 ospf6 …` に渡す |
| `interface …` → `ipv6 nd …` | FRR の `ipv6 nd …` に渡す（`prefix`・`managed-config-flag`・`other-config-flag` など） |
| `ipv6 nd ra suppress` / `no …` | RA（ルーター広告）を止める／戻す |
| `ipv6 access-list 名前`、`ipv6 traffic-filter 名前 in｜out` | IPv6 の ACL（`acl.py` の `*6`。nftables の `table ip6 fnl_acl6`）。`permit｜deny ipv6｜icmp｜tcp｜udp 送信元 [ポート] 宛先 [ポート] [established｜ICMP の種類] [sequence N]`。アドレスは `any`・`host X`・`X:X::/長さ`。Cisco と同じく、暗黙の拒否の前に ND（nd-ns・nd-na）を通す |
| `ipv6 dhcp pool 名前`、`ipv6 dhcp server 名前` | DHCPv6（Kea の `kea-dhcp6`）。プールの中で `address prefix X/長さ [lifetime …]`・`prefix-delegation pool 名前 [lifetime …]`・`dns-server`・`domain-name`。`address prefix` が無いプールは、DNS などの情報だけを渡す（ステートレス。サブネットはインターフェースのアドレスから）。RA の M・O フラグは自動では付けない |
| `ipv6 local pool 名前 X:X::/長さ 割り当ての長さ` | プレフィックス委任（IA_PD）で配るプレフィックスの元。プールの `prefix-delegation pool` から使う。`show ipv6 local pool` |
| `ipv6 dhcp relay destination X:X::X [インターフェース]` | DHCPv6 リレー（`fnl-dhcp6-relay`。RFC 8415 の Relay-Forward・Relay-Reply）。リンクローカル・マルチキャストの宛先は、インターフェースが要る |
| `show ipv6 route [...]`、`show ipv6 ospf [neighbor｜interface｜database]`、`show ipv6 rip`、`show ipv6 interface [brief｜名前]`、`show ipv6 neighbors`、`show ipv6 access-list`、`show ipv6 dhcp binding｜pool`、`show ipv6 local pool` | 経路・OSPFv3・RIPng は vtysh の出力。それ以外は Cisco の見た目。経路表は、管理用の `eth0` の行を隠す |
| `ping ipv6 X`、`ping X`、`traceroute ipv6 X`、`traceroute X`（IPv6 のアドレス） | ping・traceroute（IPv4 の `traceroute` も、ここで足した） |

- Cisco と同じく、`ipv6 unicast-routing` の間、グローバルアドレスのあるインターフェースは RA を出す（PC は SLAAC でアドレスと既定経路をもらえる）。FRR の既定は出さないので、こちらが `no ipv6 nd suppress-ra` を自動で付ける。この行は設定（running-config）には出さない。
- アドレスは swcli の設定に持ち、エージェントが 1 秒ごとにカーネルへそろえる。自動のリンクローカルは消さない（ブリッジの MAC が変わっても、カーネルは作り直さないため）。こちらが付けたリンクローカルだけを消す。
- `show running-config` では、`router ospf6` を `ipv6 router ospf 1`、`ipv6 ospf6 area 0.0.0.0` を `ipv6 ospf 1 area 0`、`router ripng` を `ipv6 router rip 名前` で出す。
- PC（`fnl/pc:4`）は、`dhcp6 [-s] [-p] ポート` で DHCPv6 のアドレス（`-s` は DNS などの情報だけ、`-p` はプレフィックスの委任も要求。もらった値は画面に出す）をもらえる。BusyBox の `udhcpc6` を使う。
- トンネル：`tunnel source｜destination` に IPv6 を書き、`tunnel mode gre ipv6` で、GRE を IPv6 で運ぶ（`ip6gre`）。IPsec の保護・VTI は IPv4 のトンネルだけ。ホストのカーネルに `ip6_gre` が要る。
- 未対応：DHCPv6 の prefix delegation のクライアント側（ルーターが上流から委任をもらう `ipv6 dhcp client pd`）、`ipv6 dhcp relay` の `source-interface`、IPv6 の ACL の `log`・時間指定。
- 確認：`tools/experiments/l3-ipv6-test.sh`（63 項目。アドレス・RA・静的経路〔リンクローカル含む〕・転送の停止・OSPFv3・RIPng・DHCPv6〔アドレス・委任・リレー〕・ACL・トンネル〔IPv4 の上・IPv6 の上〕・再起動）。

### 段階3：BGP・RIP（`fnl/l3switch:3`）

段階2と同じパススルー。Ciscoの書き方の翻訳を足した。

| コマンド | 内容 |
| --- | --- |
| `router bgp <AS>` | BGPのモード |
| `bgp router-id`, `neighbor A remote-as N`, `neighbor A activate` ほか | そのままFRRへ |
| `network 10.10.1.0 mask 255.255.255.0` | → `network 10.10.1.0/24`（`mask`なしのクラスフルは断る） |
| `aggregate-address A M [summary-only]` | → `aggregate-address A/L …` |
| `address-family ipv4` … `exit-address-family` | → `address-family ipv4 unicast`。入れ子の中にいることはswcliが覚える（vtyshは1コマンドずつ起動し直すため）。`exit`でrouterに戻る |
| `router rip` / `version 2` / `network 10.0.0.0` | クラスフルの`network`はクラスに合う長さのプレフィックスにして渡す（10.0.0.0→/8）。表示は元のクラスフルの形 |
| `no auto-summary` | FRRのRIPには無いので、何もしない（エラーにしない） |
| `show ip bgp summary` / `show ip bgp` / `show ip rip` / `show ip route bgp|rip|ospf` | vtyshの出力のまま |

- **`ebgp-requires-policy`はFRRの既定のまま**（ルーターのノードと同じ。`設計メモ（非公開）` 2026-10-09の「FRRの仕様として周知する」）。eBGPで経路を交換するには、`router bgp` の中で `no bgp ebgp-requires-policy` を入れる（またはroute-mapを使う。route-mapの設定コマンドは未対応）。
- `neighbor` の `activate` は、`address-family` の中でも外でも通る（FRRの既定でIPv4 unicastは有効）。

### ポリシー（route-map・prefix-list ほか、`fnl/l3switch:4`）

設定モードのトップレベルから、FRRに渡す。書き方はCiscoとほぼ同じなので翻訳はしない。`ip routing`の間だけ使える（FRRの設定）。

| コマンド | 内容 |
| --- | --- |
| `ip prefix-list NAME [seq N] permit|deny A.B.C.D/L [ge N] [le N]` | プレフィックスリスト（`no ip prefix-list …`で削除） |
| `route-map NAME permit|deny [SEQ]` | route-mapのモード（`config-route-map`）。中の `match …`・`set …`（`match ip address prefix-list X`、`set local-preference N` 等）をFRRに渡す。SEQ省略は10。`no route-map …`で削除 |
| `ip as-path access-list …`、`ip community-list …` | そのままFRRへ |
| `neighbor A route-map NAME in|out`、`neighbor A prefix-list NAME in|out`、`redistribute … route-map NAME` | router の中でそのままFRRへ（段階2・3の仕組み） |
| `show ip prefix-list [NAME]`、`show route-map [NAME]` | vtyshの出力のまま |

- `show running-config`では、`ip prefix-list`等の1行の設定は続けて、`route-map`はFRRの書き方のまま出る。
- **`access-list`（番号付き）は未対応**：Ciscoでは経路用とパケット用で同じ名前を使うが、FRRの`access-list`は経路用。パケット用のACLは段階4（nftables）で、同じ入力を両方に反映する形を設計する。

### VRRP・DHCPリレー（`fnl/l3switch:5`、段階4の一部）

| コマンド | 内容 |
| --- | --- |
| `vrrp 1 ip 10.10.0.1` / `vrrp 1 priority 120` / `vrrp 1 preempt` ほか | `interface vlan N`・ルーテッドポートの中。FRRのvrrpdに渡す（`no vrrp …`で削除） |
| `vrrp 1 timers advertise 3` | → `vrrp 1 advertisement-interval 3000`（Ciscoは秒、FRRはミリ秒） |
| `show vrrp` / `show vrrp brief` | vtyshの出力のまま（`brief`も同じ詳細表示）。track中は最後に`Tracking: …`の行（今の優先度・落ちている対象）を足す |
| `track N interface <ethN\|poN\|vlan N> line-protocol` / `track N ip route <網> <マスク> reachability` / `no track N` | trackの対象（グローバル）。設定の`tracks`に持つ。`show track [N]`で状態 |
| `vrrp 1 track N [decrement D]` / `no vrrp 1 track N` | 対象Nが落ちたら優先度をD（既定10）下げる。複数は合計、下限1。設定の`vrrp_tracks`に持つ |
| `ip helper-address A.B.C.D` / `no ip helper-address [A.B.C.D]` | DHCPリレー。`interface vlan N`・ルーテッドポートの中。何個でも。`show running-config`では`ip address`の次に出る |

- **VRRPの仕組み**：FRRのvrrpdは、仮想ルーター用のmacvlan（`vrrp4-<ifindex>-<VRID>`、MAC `00:00:5e:00:01:<VRID>`）を**作らない**。設定（`frr`キー）に合わせてエージェントが作り、
  仮想アドレス（`vrrp N ip`のアドレス、プレフィックス長はSVIと同じ）を付ける。Backupの間はvrrpdがmacvlanをprotodownにして無効にする。`no ip routing`の間はmacvlanを消す。
- **trackの仕組み（`fnl/l3switch:7`）**：FRRのvrrpdにtrackは無いので、エージェントが1秒ごとに対象を見て、`vtysh`で`vrrp N priority`を付け替える。
  対象の状態は、インターフェースが`/sys/class/net/<dev>/operstate`の`up`か、経路が`ip route show exact <網>`にあるか。**設定した優先度**は`vrrp_tracks[dev][VRID].base`に持ち、
  `store_frr`が保存用の`frr`の行をその値に戻す（下げている最中の値を`write memory`や再起動で持ち越さない）。track中に`vrrp N priority`を変えると、`base`が変わる。
  trackをすべて外す（`no vrrp N track`・`no track N`）と、設定した優先度に戻す。存在しない対象を指す`vrrp N track`は断る（`no track`で対象を消すと参照も消える）。
- **VRRPの制約（2026-10-21、コンテナ2台で実測）**
  - **版**：既定は版3（FRR）。インスタンスごとに`vrrp N version 2`で版2にできる（グローバルの`vrrp version`というコマンドは無い）。**版が食い違うと広告を読み合えず、両方がMasterになる**（実測：片方を版2にすると、数秒で両方`Master`）。両端で版をそろえる。Ciscoの旧VRRP（版2）と組むなら両端を版2にする（実機との相互接続は未確認）。
  - **切り替え**：Masterを止めてからBackupがMasterになるまで**約3.8秒**（広告間隔1秒×3＋α。`vrrp N timers advertise`で短縮できる）。優先度の高い側は、戻るとプリエンプトしてMasterを取り戻す（実測）。
  - **SVIを`shutdown`した側の表示**：そのスイッチの`show vrrp`は`Master`のままになる（実測。SVIは`DOWN`、macvlanは`LOWERLAYERDOWN`なのにvrrpdが`Initialize`に移らない。macvlanを管理上落としても変わらない＝FRRのvrrpdの動作）。もう一方は引き継ぐので通信には影響せず、`no shutdown`で正しい状態に戻る。表示だけの問題。
  - **IPv4だけ**：エージェントが作るのは`vrrp4-…`のmacvlanだけ。IPv6のVRRPは使えない。
  - **ルーティングが前提**：`no ip routing`の間はmacvlanを消す（VRRPは止まる）。設定は残り、`ip routing`で戻る。再起動後は`startup-config`だけから復元される（実測：sw1を再起動し、約9秒でMasterに戻った）。
  - **足りない機能**：認証、`show vrrp brief`の1行表示（`brief`も詳細表示になる）、プリエンプトの遅延（FRRの対応は未確認）。`running-config`には、FRRの書き方で`vrrp 1`の行が単独で出る（Ciscoには無い行）。
  - **Backupを再起動した後に、両方Masterのままになることがある（未解決、2026-10-22に発見）**：間にdockerのブリッジを挟んだテスト構成（コンテナ2台を同じdockerネットワークにつないだ）で、Backup側を`docker restart`すると、約4分の1の起動で相手の広告を受け取れず（`Advertisements Rx`が0のまま）両方がMasterになった（優先度90・trackなしの対照でも8回中2回）。
    Master側を再起動した場合（対照6回）は起きていない。原因は特定できていない（vrrpdのグループ参加は正常な起動と同じ。両側とも、相手の広告がL2で届いていない）。containerlabの直結リンクで起きるかは未確認。
  - **入力のタイミング**：`vrrp N ip`はSVIにアドレスが付いてから（エージェントが1秒ごとに反映）でないと受け付けられない。続けて貼り付けると失敗することがある。
- **DHCPリレーの仕組み**：`ip helper-address`はswcliの設定（SVIは`svi`、ルーテッドポートは`interfaces`の`helpers`）に持つ。エージェントが`dhcp-helper -s <サーバー> -i <インターフェース>`を動かす
  （サーバーは全インターフェースの分をまとめる。インターフェースごとに別のサーバーに振り分けることはしない）。設定が変われば作り直し、無くなれば止める。
- **`ip routing`直後のコマンド**：FRRの起動を最大10秒待ってから渡す（打ってすぐ「起動中」で失敗しない）。ただし`vrrp 1 ip`はSVIにアドレスが付いてからでないと受け付けられない
  （アドレスはエージェントが1秒ごとに反映するので、続けて貼り付けると失敗することがある）。

### ACL（`fnl/l3switch:6`、段階4の残り）

パケットフィルタ。入力の解釈とnftablesへの変換は`acl.py`（コンテナの外でもテストできる純粋な関数）、コマンドと適用は`l3.py`。

| コマンド | 内容 |
| --- | --- |
| `ip access-list standard|extended NAME` | 名前付きACLのモード（`config-std-nacl`／`config-ext-nacl`）。`no ip access-list standard|extended NAME`で削除 |
| `[SEQ] permit|deny …` | エントリ。SEQ省略は10刻みで末尾に。`no SEQ`または`no permit …`で削除。`remark`は無視 |
| `access-list N permit|deny …` | 番号付き（標準1-99・1300-1999、拡張100-199・2000-2699）。`no access-list N`で削除 |
| `ip access-group NAME in|out` | `interface vlan N`・ルーテッドポートの中。`no ip access-group [NAME] in|out`で外す |
| `show access-lists [NAME]`、`show ip access-lists [NAME]` | エントリと一致回数（`(N matches)`） |

- **標準**：`permit|deny any|host A|A WILDCARD`（単独のアドレスはhost）。**拡張**：`permit|deny ip|icmp|tcp|udp 送信元 [ポート] 宛先 [ポート] [icmpの種類|established]`。
  アドレスは`any`・`host A`・`A WILDCARD`（連続しないワイルドカードも可）。ポートは`eq|neq|gt|lt|range`（`www`・`domain`・`ssh`等の名前も可）。icmpの種類は`echo`・`echo-reply`・`unreachable`・`ttl-exceeded`。
- **nftablesへの変換**：ACLごとにチェーン（`acl_<名前>`）を作り、`permit`は`return`、`deny`は`drop`、最後に暗黙の拒否（`drop`）。適用は`forward`（`in`＝入るインターフェース、`out`＝出るインターフェース）と、`in`だけ`input`（スイッチ宛、SVIへのping等）。
  IPv4だけ（`table ip fnl_acl`）。ブリッジの中のL2転送には効かない（`iifname`がSVI・ルーテッドポートなので）。設定が変わった時だけ表を作り直す。存在しないACLを指す`ip access-group`は無視（Ciscoと同じく全部通す）。
- **経路用との両立**：標準ACLは、FRRの`access-list`（`seq N permit|deny 10.0.0.0/24`）にも写す（`route-map`の`match ip address N`や`distribute-list`で使うため）。FRRの設定（`frr`キー）には保存せず、ACL側が持ち主。
  連続しないワイルドカードはFRRに写せないので飛ばす。
- **`show running-config`**：名前付きは`ip access-list …`の下に番号付きで、番号付きは`access-list N …`で出る。`ip access-group`はインターフェースの下に出る。
- **ルーティングを使っていなくても効く**（`no ip routing`の間はVLAN間の転送自体が止まっているので、効果が見えるのは`ip routing`の間）。
- **未対応**：`log`（無視する）、`ip access-class`（VTY）、時間指定、`object-group`、IPv6のACL、`fragments`・`dscp`等のオプション。


### NAT（`fnl/l3switch:13`、2026-12-07〜）

| コマンド | 内容 |
|---|---|
| `ip nat inside` / `ip nat outside`（SVI・ルーテッドポート） | 変換の内側・外側 |
| `ip nat inside source static LOCAL GLOBAL` / `… static tcp|udp LOCAL LPORT GLOBAL GPORT` | 静的 NAT・ポートの静的割り当て |
| `ip nat pool NAME START END netmask M|prefix-length N` | プール |
| `ip nat inside source list ACL pool NAME|interface IF [overload]` | ACL が permit する送信元を変換（deny は変換しない） |
| `show ip nat translations` / `show ip nat statistics` / `clear ip nat translation *` | 変換表（conntrack から読む） |

- 解釈と nftables への変換は `nat.py`（ルーターと共通。表は `table ip fnl_nat`）。外側に見せるアドレス（静的の GLOBAL、プールの範囲）は、ARP に答えるよう `lo` に /32 で持たせる。
- **動的 NAT（overload なし）は近似**：Linux には 1対1 で割り当てるプールが無いので、overload と同じ動き（ポートが衝突した時だけ変える）。
- 確認：`tools/experiments/nat-test.sh`（16項目）、単体テスト `test_nat.py`。
- FRR が起動できない環境（`SYS_ADMIN` が無いコンテナ）では、エージェントの周期が約 38 秒に延びる（FRR の起動を毎回やり直すため）。ラボでは `SYS_ADMIN` を付けているので起きない。

### IPsec・GRE・VTI（`fnl/l3switch:13`、2026-12-08〜。strongSwan、`ipsec.py`）

ルーターと同じ書き方（`backend/frr-router/README.md` の「IPsec」）。ここでは swcli の書式：

```
crypto isakmp policy 10            ! (config-isakmp)#。encryption・hash・authentication・group・lifetime
crypto isakmp key SECRET address 198.18.1.2
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac     ! (cfg-crypto-trans)#（mode tunnel|transport）
crypto ipsec profile PROF          ! (ipsec-profile)#
crypto map CM 10 ipsec-isakmp      ! (config-crypto-map)#：set peer・set transform-set・set pfs・match address ACL
interface eth2                     ! SVI（interface vlan N）・ルーテッドポートに、crypto map CM
 crypto map CM
interface tunnel 0                 ! GRE（素の GRE も）・GRE over IPsec・VTI。(config-if)# 。ip address は A.B.C.D M.M.M.M
 ip address 172.16.0.1 255.255.255.252
 tunnel source vlan10              ! アドレスでもよい
 tunnel destination 198.18.1.2
 tunnel mode ipsec ipv4            ! VTI にする時だけ
 tunnel protection ipsec profile PROF
 ip ospf network point-to-point    ! OSPF・BGP は、いつもの swcli のコマンドで載せられる
```
- ACL は、swcli の `access-list N permit ip …`（nftables のパケットフィルタと同じ ACL）を読む。`permit ip` の行だけを守る範囲にする（deny・ポート指定は無視）。
- `show crypto isakmp sa|policy`・`show crypto ipsec sa|transform-set|profile`・`show crypto map`・`clear crypto sa`。running-config には、interface Tunnel の塊が出る。
- strongSwan（charon）は、設定がある時だけ起動する。開始は通信が来たら。IKEv1。`bypass-lan` は外してある。
- IKEv2（`crypto ikev2 proposal/policy/keyring/profile`・`set ikev2-profile`）と、IKEv1 の攻撃モード（`crypto isakmp peer address A`・`set aggressive-mode …`）も、ルーターと同じ書き方（`backend/frr-router/README.md`）。`show crypto ikev2 sa`。
- 確認：`tools/experiments/l3-ipsec-test.sh`（21項目）・`l3-ipsec-ikev2-test.sh`（9項目）、単体テスト `test_l3.py`（`IpsecCommandTest`・`Ikev2CommandTest`）・`test_ipsec.py`。
- 同じ時に、`router bgp N` を作る時に `no bgp ebgp-requires-policy` を自動で入れるようにした（FRR 10 の既定では、eBGP が route-map 無しだと経路を交換せず `(Policy)` になる。Cisco とは違う）。running-config には出さない。

### 証明書認証（`fnl/l3switch:13`、2026-12-09〜）
ルーターと同じ書き方・同じ中身（`backend/frr-router/README.md` の「証明書認証」）。swcli では `crypto key generate rsa label K`・`crypto pki trustpoint TP`（モード `ca-trustpoint`）・`crypto pki server CA1`（モード `cs-server`）・`crypto pki authenticate|enroll TP`、`authentication rsa-sig`（isakmp policy）、`authentication local|remote rsa-sig` と `pki trustpoint`（ikev2 profile）。`show crypto pki trustpoints|certificates|server`、`show crypto key mypubkey rsa`。
確認：`tools/experiments/l3-ipsec-pki-test.sh`（23項目）。NAT の背後（NAT-T）の通し確認は、ルーターだけで行った（`ipsec.py` は共通）。

### DHCP サーバー（`fnl/l3switch:13`、2026-12-08〜）

`ip dhcp excluded-address A [B]`、`ip dhcp pool NAME`（`(dhcp-config)#` のモード：`network`・`default-router`・`dns-server`・`domain-name`・`lease`）、`show ip dhcp binding`・`show ip dhcp pool [NAME]`・`clear ip dhcp binding *`。
解釈と dnsmasq の設定は `dhcp.py`（ルーターと共通）。プールのネットワークに入るインターフェース（SVI・ルーテッドポート）だけで配る。設定が変わった時だけ dnsmasq を起動し直す。
確認：`tools/experiments/l3-dhcp-test.sh`（8項目）。`ip helper-address`（リレー）とは別の機能（同じ機器に両方あってもよいが、同じインターフェースには付けない）。
