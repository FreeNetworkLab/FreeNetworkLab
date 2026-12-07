# RADIUS サーバーのノード（`fnl/radius`）

スイッチの 802.1X の認証先になる RADIUS サーバー。FreeRADIUS（PEAP・MSCHAPv2）を、Cisco 風の CLI（`rdcli`）で設定する。
設定ファイルは書かせない（`username`・`client` のコマンドで設定する）。設計：`docs/dot1x-design.md`（RADIUS 対応のスパイク）。

## 使い方（ノードのコンソール）

```
enable
configure terminal
 interface eth1
  ip address 10.0.0.10/24                  ← このノードの IP（スイッチの SVI と同じネットワーク）
  exit
 username alice password secret123         ← 認証されるユーザー（PEAP）
 client 10.0.0.1 key testing123            ← 問い合わせてよいスイッチ（IP または 10.0.0.0/24）と、共有鍵
 end
write memory                               ← startup-config に保存（ラボを作り直しても残る）
show radius clients / users / log [N]      ← クライアント・ユーザー・認証の結果（Login OK / Login incorrect）
show radius ca                             ← CA の証明書（PEM）。PC の wpa_supplicant の ca_cert に貼る
show running-config / startup-config
```

### 設定メニュー（`menu`）

**コンソールを開くと、まず初期設定を順に尋ねる**（必須の設定が足りないときだけ。IP アドレス → スイッチ＋共有鍵 → ユーザー。空では進めず、Ctrl-C で飛ばせる。終わったら保存するか尋ねる）。**そのあと、このメニューが出る**（文字化けを避けるため、表示は英語）。番号を選んで質問に答えるだけで設定できる。やったことと同じ意味のコマンドを毎回表示するので、慣れたらコマンドで打てる。`0` でコマンド入力（Cisco 風）に移る。あとから開き直すには、`enable` のあと `menu`。`rdcli --cli` ならメニューなしで始まる。パイプ入力（スクリプト）のときも、メニューは出ない。

```
==== FreeNetworkLab RADIUS menu ====
  1) Set the IP address
  2) Register a switch (RADIUS client + shared key)
  3) Remove a switch
  4) Add a user / change a password
  5) Remove a user
  6) Show the current settings
  7) Show authentication results (log)
  8) Save the settings (write memory; ...)
  0) Go to the command line
```

空の入力、または Ctrl-C で、ひとつ戻る。入力が正しくないときは聞き直す。

- ユーザー名とパスワードは、空白・`"`・`\` を使えない。ユーザーの追加・削除は、すぐ反映される（FreeRADIUS を再読み込み）。クライアントの追加・削除は、FreeRADIUS を再起動する（数秒、認証が止まる）。
- 証明書（CA・サーバー証明書）は、**初回の起動で作る**（有効 10 年。鍵はイメージに入れない）。`/etc/fnl-radius/certs` に置かれ、そこがホストにマウントされていれば、ラボを作り直しても同じ CA。
- 認証の結果は、`/var/log/radius/radius.log`（`show radius log`）。スイッチの `show dot1x` には、認証したユーザー名が出る（スイッチ側の対応は、次の段階）。
- 制約：ユーザーは PEAP（パスワード）のみ。EAP-TLS のクライアント証明書の発行、MAB、動的 VLAN は、対象外。

## ビルドとテスト

```sh
docker build -f backend/radius/Dockerfile -t fnl/radius:2 .      # リポジトリのルートで
cd backend/radius && python3 -m unittest -v test_rdcli            # 単体テスト
bash tools/experiments/radius-node-test.sh                        # 通し確認（11項目。スイッチ役の hostapd と PC 役の wpa_supplicant）
```
