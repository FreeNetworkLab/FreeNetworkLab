# PC用イメージ（2026-11-26〜）。Alpine に、802.1X の認証される側（wpa_supplicant）を足したもの。
# 以前のPCは alpine:3.20 のままだった。ping・ip（BusyBox）などは同じ。古いラボ（alpine:3.20のPC）も、そのまま動く。
#   fnl/pc:1（2026-11-26）：wpa_supplicant（802.1X。PEAP・EAP-TLS）。/licenses（ライセンスの明記）
#
#   fnl/pc:2（2026-12-02）：DHCP クライアント（udhcpc）のスクリプトを差し替え。DHCP で受けた既定経路が、管理用 eth0 の既定経路に負けず、DNS が resolv.conf に入る
#
#   fnl/pc:3（2026-12-02）：すべてのポートが既定で DHCP（線の抜き差しに合わせて取り直す）。802.1X は /etc/fnl-pc/wpa_supplicant.conf（ホスト側に残る）。起動は fnl-pc-start
#
#   fnl/pc:4（2026-12-10）：DHCPv6 クライアント（`dhcp6 [-s] ポート`。BusyBox の udhcpc6）。L3 スイッチの ipv6 dhcp pool に対応
#
#   docker build -f backend/pc/Dockerfile -t fnl/pc:4 .      ← リポジトリのルートで
FROM alpine:3.22
RUN apk add --no-cache wpa_supplicant
COPY backend/pc/udhcpc.script /usr/share/udhcpc/default.script
COPY backend/pc/fnl-pc-start /usr/local/bin/fnl-pc-start
COPY backend/pc/fnl-pc-shrc /etc/fnl-pc-shrc
COPY backend/pc/udhcpc6.script /usr/share/udhcpc/udhcpc6.script
COPY backend/pc/dhcp6 /usr/local/bin/dhcp6
RUN chmod 755 /usr/share/udhcpc/default.script /usr/share/udhcpc/udhcpc6.script /usr/local/bin/fnl-pc-start /usr/local/bin/dhcp6
# コンソール（sh）を開いたとき、案内を出す（BusyBox の ash は、対話のときに $ENV のファイルを読む）
ENV ENV=/etc/fnl-pc-shrc
CMD ["/usr/local/bin/fnl-pc-start"]
# ライセンスの明記：このリポジトリの LICENSE、外部ソフトの一覧、GPL-2.0、入っている Alpine のパッケージの一覧
COPY LICENSE THIRD-PARTY-LICENSES.md licenses/GPL-2.0.txt /licenses/
COPY backend/docker/collect-licenses.sh /tmp/collect-licenses.sh
RUN sh /tmp/collect-licenses.sh /licenses && rm /tmp/collect-licenses.sh
