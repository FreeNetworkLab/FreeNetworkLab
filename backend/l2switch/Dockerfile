# L2スイッチ用イメージ。VLAN対応Linuxブリッジ（br0）＋Cisco風CLI（swcli）＋mstpd（STP/RSTP/MSTP）。詳細はREADME.md
#   fnl/l2switch:1（2026-10-13）：ブリッジのみ。VLANはGUIからexecでbridge vlanを投入
#   fnl/l2switch:2（2026-10-14）：swcliのrunning-configをエージェントがbr0に反映。GUIからのVLAN設定は廃止
#   fnl/l2switch:3（2026-10-14）：mstpdでSTP/RSTP/MSTP。カーネルのMST（mst_enabled）のためAlpine 3.22（iproute2 6.15）に
#   fnl/l2switch:4（2026-10-14）：GUIの「ケーブルを抜く」、非特権コンテナでのmstpdの修正
#   fnl/l2switch:5（2026-10-14）：ログ、show interfaces、MACテーブル、SVI・ping・パスワード、LLDP/CDP（lldpd）、EtherChannel、ポートセキュリティ
#   fnl/l2switch:6（2026-10-15）：コードレビュー（PR #22）の指摘を修正（Ctrl+Cで落ちない、STP設定の入れ直し、static MACの再試行ほか）

#   fnl/l2switch:7（2026-10-21）：swcliにプラグイン（l3.py）の拡張点を追加（L2スイッチの動きは変わらない）
#   fnl/l2switch:8（2026-10-21）：プラグインの拡張点を追加（routerモード、interface配下のFRR設定。L2スイッチの動きは変わらない）
#   fnl/l2switch:9（2026-10-21）：プラグインの拡張点を追加（route-mapモード。L2スイッチの動きは変わらない）
#   fnl/l2switch:10（2026-10-21）：プラグインの拡張点を追加（ACLモード。L2スイッチの動きは変わらない）
#   fnl/l2switch:11（2026-10-26）：起動時の表示を「FreeNetworkLab L2(L3) switch」に
#   fnl/l2switch:12（2026-10-26）：LLDPのシステム説明も同じ名前に
#   fnl/l2switch:13（2026-11-18）：/licenses（ライセンスの明記）を追加。ビルドの文脈をリポジトリのルートに変更
#   fnl/l2switch:14（2026-11-26〜）：Q-in-Q（switchport mode dot1q-tunnel）、802.1X（hostapd・openssl。台帳方式と、RADIUS〔aaa・radius server。2026-11-30〜〕）
#   fnl/l2switch:15（2026-12-02〜）：syslogサーバーへの送信（logging host・trap・facility）
#
#   fnl/l2switch:16（2026-12-08〜）：プラグインの拡張点を追加（DHCPプールのモード dhcp-config、キーワードのヘルプ。L2スイッチの動きは変わらない）
#   fnl/l2switch:17（2026-12-10〜）：ping に IPv6（ping ipv6 X、ping X）。L3 スイッチの IPv6 の土台（l3switch:14）
#   fnl/l2switch:18（2026-12-11〜）：interface vlan の ip address の表記をプレフィックス長（10.0.0.1/24）に統一（ルーター・L3 と揃える）。
#                                   入力はマスク形式（255.255.255.0）でもプレフィックス長でも受ける（swcli は L2/L3 共通）
#
#   docker build -f backend/l2switch/Dockerfile -t fnl/l2switch:18 .      ← リポジトリのルートで

# mstpdはAlpineのパッケージに無いのでソースから作る。コンテナの中で動かすための改修はmstpd/fnl.patch
FROM alpine:3.22 AS mstpd
ARG MSTPD_COMMIT=2e747d80ad48ffd32ec2f918b48a7c7a3916253b
RUN apk add --no-cache build-base autoconf automake libtool linux-headers bsd-compat-headers pkgconf bash libmnl-dev git
RUN git clone https://github.com/mstpd/mstpd.git /src && git -C /src checkout "$MSTPD_COMMIT"
COPY backend/l2switch/mstpd/fnl.patch /src/fnl.patch
WORKDIR /src
RUN git apply fnl.patch \
 && ./autogen.sh && ./configure --prefix=/usr --sysconfdir=/etc --sbindir=/usr/sbin \
 && make -j"$(nproc)" && make install DESTDIR=/out

FROM alpine:3.22
RUN apk add --no-cache iproute2 iproute2-tc python3 libmnl lldpd hostapd openssl
COPY --from=mstpd /out/usr/sbin/mstpd /out/usr/sbin/mstpctl /usr/sbin/
COPY backend/l2switch/swcli.py /usr/local/bin/swcli
COPY backend/l2switch/fnl-switch-start /usr/local/bin/fnl-switch-start
COPY backend/l2switch/fnl-dot1x-hook /usr/local/bin/fnl-dot1x-hook
RUN chmod 755 /usr/local/bin/swcli /usr/local/bin/fnl-switch-start /usr/local/bin/fnl-dot1x-hook
# ライセンスの明記（2026-11-18〜）：このリポジトリの LICENSE、外部ソフトの一覧、GPL-2.0、入っている Alpine のパッケージの一覧
COPY LICENSE THIRD-PARTY-LICENSES.md licenses/GPL-2.0.txt /licenses/
COPY backend/docker/collect-licenses.sh /tmp/collect-licenses.sh
RUN sh /tmp/collect-licenses.sh /licenses && rm /tmp/collect-licenses.sh
# mstpd（GPL-2.0）のライセンスファイル（ソースから作ったため、ここで取り出す）
COPY --from=mstpd /src/LICENSE /licenses/mstpd-LICENSE
CMD ["/usr/local/bin/fnl-switch-start"]
