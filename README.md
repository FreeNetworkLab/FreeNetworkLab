# FreeNetworkLab

![FreeNetworkLab の画面](docs/img/screenshot.webp)

ブラウザで使える、ネットワーク演習用のシミュレータです。Cisco Modeling Labs（CML）のように、図を描いて、起動して、コンソールから設定できます。
[containerlab](https://containerlab.dev/) の上で動き、ノードは軽量なコンテナです。

CML Free と違って、複数人が同じサーバーを同時に使えて（Linux アカウントでログイン）、ノード数に上限がありません。

- ノード：ルーター（FRR）、L2・L3 スイッチ（Cisco 風の CLI）、PC、RADIUS サーバー、サーバー（DHCP・DNS・Web・syslog・NTP・TFTP）
- VLAN、STP、EtherChannel、OSPF・BGP、VRRP、ACL、802.1X、Q-in-Q など
- 回線の遅延・ロス・帯域の変更、パケットキャプチャ（Wireshark）、スナップショット、共有リンク

## 入れ方

Docker が入った Ubuntu 24.04 で、次を実行します。

```sh
mkdir fnl && cd fnl
curl -fsSLO https://github.com/FreeNetworkLab/FreeNetworkLab/releases/latest/download/compose.yaml
curl -fsSLO https://github.com/FreeNetworkLab/FreeNetworkLab/releases/latest/download/edgeshark.yaml
docker compose -f edgeshark.yaml up -d
docker compose up -d
docker compose logs init-accounts    # 最初の管理者（fnladmin）のパスワード。1回だけ表示されます
```

`https://<サーバーのアドレス>/` を開きます。詳しい手順と、動作環境は [docs/install.md](docs/install.md) にあります。

## ドキュメント

- [利用者編マニュアル](docs/manual/操作マニュアル_利用者編.pdf)：ラボの作り方、機器の設定、演習の例
- [管理者編マニュアル](docs/manual/操作マニュアル_管理者編.pdf)：構築と運用
- [開発](docs/development.md)

## ライセンス

[MIT License](LICENSE)。外部ソフトのライセンスは [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md) にあります。
