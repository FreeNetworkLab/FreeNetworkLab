# インストール

README から移した、サーバーへの入れ方の詳細です。手順の全体は[管理者編マニュアル](manual/操作マニュアル_管理者編.pdf)の 3 章にあります。

## 動作環境

- Ubuntu Server 24.04 LTS（カーネル 6.7 以上。STP が MST のブリッジ機能を使うため）
- Docker 29.x（containerlab・clab-api-server・nginx・プロキシは、コンテナで動きます。`install.sh` が Docker ごと入れます）
- 目安：4 コア・メモリ 12 GB ほどで、40 人規模の授業を想定（実測は管理者編の 2 章）

## セットアップ（共有サーバー）

Ubuntu 24.04 のサーバーで、管理者のアカウント（`sudo` が使える人）が実行します。

**compose だけで入れる（おすすめ）**：必要なのは Docker だけです。画面もプロキシも、公開したイメージ（`ghcr.io/freenetworklab/`）に入っています。
[Releases](https://github.com/FreeNetworkLab/FreeNetworkLab/releases) の `compose.yaml` と `edgeshark.yaml` を使います。

```sh
curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker "$USER"   # Docker が無い場合だけ（入れたあと、入り直す）
mkdir fnl && cd fnl
curl -fsSLO https://github.com/FreeNetworkLab/FreeNetworkLab/releases/latest/download/compose.yaml
curl -fsSLO https://github.com/FreeNetworkLab/FreeNetworkLab/releases/latest/download/edgeshark.yaml
docker compose -f edgeshark.yaml up -d    # キャプチャの裏方
docker compose up -d                      # 本体（初回は、イメージの取得で数分かかります）
docker compose logs init-accounts         # 最初の管理者（fnladmin）のパスワード。1回だけ表示されます
```

- パスワードを控えたら、ログを消してください（`docker compose rm -sf init-accounts`）。
- ノードのイメージ（FRR・スイッチ）は、`init-images` が取得します（`docker compose logs -f init-images`）。
- ブラウザで `https://<サーバーのアドレス>/` を開きます（証明書は自己署名なので、警告が出ます）。利用者のアカウントは、管理画面（人のアイコン）で作ります。
- 手元の準備：80 と 443 のポートが空いていること。ホストの nginx などは止めておきます。

**配布用の tar.gz（非推奨）**：`ghcr.io` につながらない環境や、コードを直しながら試す場合のために残しています。
[Releases](https://github.com/FreeNetworkLab/FreeNetworkLab/releases) の `fnl-<バージョン>.tar.gz` を使います。画面はビルド済みです。

```sh
tar xzf fnl-<バージョン>.tar.gz && cd fnl-<バージョン>
sha256sum -c ../fnl-<バージョン>.tar.gz.sha256   # 任意：壊れていないかの確認（.sha256 を同じ場所に置く）
bash tools/install.sh --mode server --dry-run    # やることを表示だけして確認
bash tools/install.sh --mode server              # 入れる（最後に、最初の管理者のパスワードが1回だけ表示されます）
bash tools/add-user.sh <ユーザー名>               # 利用者のアカウントを作る
```

**ソースから入れる場合**（開発者向け。ノードのイメージのビルドを含むため 1〜2 時間かかります）：

```sh
git clone https://github.com/FreeNetworkLab/FreeNetworkLab.git && cd FreeNetworkLab
bash tools/check-env.sh                          # 環境の確認（何も変更しない）。カーネルの機能も確かめる
bash tools/install.sh --mode server --dry-run    # やることを表示だけして確認
bash tools/install.sh --mode server              # 入れる（1〜2時間。イメージのビルドを含む）
bash tools/add-user.sh <ユーザー名>               # 利用者のアカウントを作る（ログインはFNLの画面だけ）
```

- 導入はコンテナ方式です（新規のサーバー向け）。従来のようにホストへ直接入れる方式は `--legacy` で残してあります（すでにその方式で入れたサーバーの更新用）。
- 利用者のアカウントは、コンテナの中の Docker ボリューム `fnl-etc` にあります。**バックアップの対象に入れてください**（失うと、全員のログインとラボの所有が壊れます）。
- 手順の中身と、手動で行う場合は、[管理者編マニュアル](manual/操作マニュアル_管理者編.pdf)の 3 章にあります。
- ファイアウォール（ufw）やSSHの設定は、インストールでは変更しません。
- 利用者のアカウントは、`clab_api` グループだけに入れ、`docker`・`sudo`・`clab_admins` には入れません。`add-user.sh` は、この形で作ります。
  なお、サーバーの `docker` グループは、サーバーの root と同じ権限です。管理者以外は入れないでください。
- 個人の PC の WSL 上で動かすことは、今後対応する予定です。先に `tools/check-env.sh` で、WSL のカーネルが必要な機能
  （STP の MST、netem、bonding、nftables、macvlan など）を満たすか確かめられます。

## 制約と注意

- 外部ネットワークへの接続（CML の External Connector 相当）と、商用ベンダーのイメージは対象外です。
- HTTPS の証明書は自己署名です（初回にブラウザの警告が出ます）。学内などの閉じたネットワークで使う前提です。
- ルーターとスイッチの設定は、実機と同じく `write memory` で保存します。
