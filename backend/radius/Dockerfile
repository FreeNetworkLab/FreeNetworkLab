# RADIUS サーバー用イメージ（2026-11-30〜）。FreeRADIUS（PEAP・EAP-TLS）＋Cisco 風 CLI（rdcli）。スイッチの 802.1X の認証先になる。
#   fnl/radius:1（2026-11-30）：FreeRADIUS 3 ＋ rdcli（username・client・interface の IP・show radius …）
#   fnl/radius:2（2026-12-02）：`test aaa`（その場でユーザーとパスワードを試す）。内部用の client（127.0.0.1）を足した
#
#   docker build -f backend/radius/Dockerfile -t fnl/radius:2 .      ← リポジトリのルートで
FROM alpine:3.22
RUN apk add --no-cache freeradius freeradius-eap make openssl python3 iproute2
# 証明書の元（cnf）を整える：有効期間を10年に、名前を FNL のものに。実際の証明書は、初回の起動で作る（鍵をイメージに入れない）
RUN cp -a /etc/raddb/certs /etc/raddb/certs.dist \
 && sed -i -e 's/^default_days.*/default_days = 3650/' -e 's/^default_crl_days.*/default_crl_days = 3650/' \
        -e 's/^organizationName.*= Example Inc\./organizationName = FreeNetworkLab/' \
        -e 's/"Example Certificate Authority"/"FNL RADIUS CA"/' -e 's/"Example Server Certificate"/"FNL RADIUS Server"/' \
        /etc/raddb/certs.dist/*.cnf \
 && sed -i 's/^\tauth = no/\tauth = yes/' /etc/raddb/radiusd.conf
COPY backend/radius/rdcli.py /usr/local/bin/rdcli
COPY backend/cli-common/clikit.py /usr/local/bin/clikit.py
COPY backend/radius/fnl-radius-start /usr/local/bin/fnl-radius-start
RUN chmod 755 /usr/local/bin/rdcli /usr/local/bin/fnl-radius-start
# ライセンスの明記：このリポジトリの LICENSE、外部ソフトの一覧、GPL-2.0、入っている Alpine のパッケージの一覧
COPY LICENSE THIRD-PARTY-LICENSES.md licenses/GPL-2.0.txt /licenses/
COPY backend/docker/collect-licenses.sh /tmp/collect-licenses.sh
RUN sh /tmp/collect-licenses.sh /licenses && rm /tmp/collect-licenses.sh
CMD ["/usr/local/bin/fnl-radius-start"]
