# サーバー用イメージ（2026-12-02〜）。DHCP・DNS（dnsmasq）、Web（busybox httpd）、syslog の受信・TFTP（Python）、NTP（busybox ntpd）＋ Cisco 風 CLI（svcli）。
#   fnl/server:1（2026-12-02）：svcli（ip dhcp pool・ip host・ip http server・service syslog・ntp master・service tftp・show …）
#   fnl/server:2（2026-12-07）：DNS の名前に local=/名前/ を足す（AAAA が REFUSED になり、wget が名前で引けなかった）
#
#   docker build -f backend/server/Dockerfile -t fnl/server:2 .      ← リポジトリのルートで
FROM alpine:3.22
RUN apk add --no-cache dnsmasq python3 iproute2 busybox-extras
COPY backend/server/svcli.py /usr/local/bin/svcli
COPY backend/server/svsvc.py /usr/local/bin/svsvc.py
COPY backend/cli-common/clikit.py /usr/local/bin/clikit.py
COPY backend/server/fnl-server-start /usr/local/bin/fnl-server-start
RUN chmod 755 /usr/local/bin/svcli /usr/local/bin/fnl-server-start
# ライセンスの明記：このリポジトリの LICENSE、外部ソフトの一覧、GPL-2.0、入っている Alpine のパッケージの一覧
COPY LICENSE THIRD-PARTY-LICENSES.md licenses/GPL-2.0.txt /licenses/
COPY backend/docker/collect-licenses.sh /tmp/collect-licenses.sh
RUN sh /tmp/collect-licenses.sh /licenses && rm /tmp/collect-licenses.sh
CMD ["/usr/local/bin/fnl-server-start"]
