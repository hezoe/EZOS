# EZOS ダッシュボード

運用しているサービスの健全性を、EZOS の画面で絵と一覧にしてリアルタイムに見せる仕組み(2026-12-04)。
**AI は使わない**。値は root で常駐する小さなプログラムが数秒ごとに集め、EZOS はそれを読んで表示するだけ。

```
ezos-dashboard-collector.py (root・常駐)
   │  5 秒ごとに書き直す
   ▼
/run/ezos-dashboard/status.json   (root:debian 0640・集計した値だけ)
   │  読むだけ
   ▼
EZOS server.js  GET /dashboard(ページ) /api/dashboard(JSON) /api/dashboard/stream(SSE)
   │  ログイン中のみ・見るだけ(操作はしない)
   ▼
app/public/dashboard.js + dashboard.css(ブラウザ)
```

## 開き方

- EZOS の上の帯の **📊** ボタン(別タブで開く)
- または `https://<EZOS のホスト>/dashboard` を直接開く(ブックマーク・壁掛け表示向け)

ログインしていないと EZOS のログイン画面に戻る。

## 画面の作り

| まとまり | 中身 |
|---|---|
| 上の帯 | 全体の状態(正常/注意/異常の件数)・つながりの印・「◯秒前に更新」・問題のみ・全画面 |
| 要対応 | 異常と注意を重い順に。戻し方のコマンドを「コピー」で写せる。お知らせ(未コミット・OS の更新など)は折りたたみ |
| 全体の様子 | インターネット → 入口(Caddy)→ まとまり別のサービスの札。線の流れの速さはアクセス量。下に VPS・セキュリティ・別ホスト・受信機の札 |
| サーバーの資源 | CPU・メモリ・スワップ・ディスクの計器と 1 時間の推移・通信量・起動時間・再起動の要否 |
| サービス | 応答(直近 30 分)・プロセス・メモリ・再起動回数・24 時間のアクセス・5xx。行を押すと横から詳細 |
| セキュリティ | 隔離中・遮断中の IP の数・24 時間の出来事・脆弱性(secwatch)・証明書の残り日数・OS の更新・見張り役の動作 |
| コミット | 未コミット・未 push のリポジトリ(全部表示に切替可) |
| アクセス | サイトごとの 24 時間の件数・訪問者の推計・5xx・1 時間ごと/1 分ごとのグラフ |
| その他 | バックアップの新しさ・別ホストの見張り・受信機・コンテナ |

- サービスの札・行を押すと、そのサービスの詳細(問題・応答の推移・ユニット・コンテナ・アクセス・リポジトリ)が横から出る。スマホでは下から出る。Esc か外側で閉じる
- タブを裏にしている間は描き直さない(戻ったときに最新を描く)
- 値が 45 秒以上更新されないと「値が古い」と出す(集める係が止まった印)
- 「問題のみ」「お知らせを開く」は端末ごとに覚える(localStorage)

## 集めるもの・間隔

| 間隔 | 中身 | 出どころ |
|---|---|---|
| 5 秒 | CPU・メモリ・スワップ・ロード・通信量・ディスク | /proc・statvfs |
| 15 秒 | systemd のユニット(状態・メモリ・CPU・再起動回数)・docker のコンテナ | systemctl show・docker ps |
| 30 秒 | サービスの応答(HTTP・転送は追わない) | service-watchdog の SERVICES または設定の probe |
| 60 秒 | アクセス(Caddy の JSON 記録を続きから読む)・secguard(隔離・遮断・出来事)・secwatch・見張りの失敗回数・別ホスト・受信機・バックアップ・失敗したユニット | |
| 5 分 | リポジトリ(未コミット・未 push・最後のコミット) | git(持ち主の debian として・書き込みなし) |
| 1 時間 | OS の更新の有無 | apt list --upgradable |
| 6 時間 | 証明書の残り日数 | CERT_HOSTS へ TLS で接続 |

重いもの(git・apt・証明書)は別の糸で回すので、5 秒ごとの書き出しは止まらない。
アクセスの 1 分ごとの件数・応答の履歴・資源の 1 時間の推移は `/var/lib/ezos-dashboard/state.json` に 5 分ごとに残し、再起動しても続きから描ける。

## 判定(要対応に出るもの)

| 段階 | 例 |
|---|---|
| 異常 | サービスが応答しない・ユニット/コンテナが止まった・secguard の隔離・見張り役(secguard)が止まった・別ホストの見張りの失敗・ディスクがほぼ満杯・証明書の残り 7 日未満 |
| 注意 | 応答が 3 秒超・見張りの連続失敗・5xx の急増(10 分で 20 件)・CPU が高い状態が続く・メモリ/スワップ・ディスクのしきい値・証明書の残りが少ない・バックアップが古い・受信機の切断・新しい重大な脆弱性・失敗したユニット・定期実行の停止 |
| お知らせ | 未コミット/未 push・OS の更新・再起動が必要 |

しきい値は `/etc/service-watchdog.conf` の値(DISK_WARN_PCT・MEM_AVAIL_WARN_MB・CERT_WARN_DAYS など)を使う。

## セキュリティ

- EZOS 側は **読むだけ**(ボタンで再起動などはしない)。ページと API はログイン中だけ。SSE は同時 8 本まで・1 時間で切ってつなぎ直す(そのときに認証を確かめ直す)
- 出力には **集計した値だけ** を書く。IP アドレス・通知のトピック・鍵・パスワードは入れない(secguard の出来事の要約からも IP を伏せる)。訪問者の数は IP を一時的な塩付きハッシュにして数えるだけで、IP もハッシュも保存しない
- 画面の文字はすべて `textContent` で入れる(コミットの題名・サービス名などを HTML として解釈しない)。CSP `script-src 'self'` のまま(インラインのスクリプトなし)
- collector は root で動くが、systemd で書ける場所(`/run/ezos-dashboard`・`/var/lib/ezos-dashboard`)と権限(CAP_DAC_OVERRIDE・DAC_READ_SEARCH・SETUID・SETGID・CHOWN)を絞る
- git は root では動かさない(リポジトリの設定に仕込んだコマンドが root で走るのを防ぐ)。持ち主が `gitUsers`(既定 debian)のリポジトリだけを、その利用者に切り替えて動かす。公開サービスの利用者で実行すると secguard が隔離するため、その利用者では動かさない。`core.fsmonitor` も切る
- サービスの応答の確認は転送を追わず、User-Agent `ezos-dashboard-probe/1` で送る(アクセスの集計からは除く)

## 設定 `/etc/ezos-dashboard.json`(無くても動く)

無いときは `/etc/service-watchdog.conf` の SERVICES をそのまま並べる。書くとサービスの名前・絵文字・まとまり・公開 URL・リポジトリ・アクセス記録の名前などを付けられる。例は `ezos-dashboard.json.example`。

| キー | 意味 |
|---|---|
| `title` | 上の帯に出す名前 |
| `gateway` | 入口の札(`name`・`icon`・`container`=その状態を見るコンテナ) |
| `groups` | まとまりの並び(`id`・`label`) |
| `services[]` | `id`・`name`・`icon`・`group`・`url`・`desc`・`watchdog`(service-watchdog の名前・既定は id)・`probe`(`url`・`min`・`max`・`substr`。無ければ watchdog の http を使う)・`units`・`containers`・`logs`(Caddy の `<名前>.access.log` の名前)・`repo`(/home/debian からの相対) |
| `watchers` | 見張り役として状態を出すユニット |
| `repos` / `repoScan` | 見るリポジトリ(無ければ repoScan の下を 3 階層まで探す) |
| `gitUsers` | git を動かしてよい利用者(root は不可) |
| `secwatch` | 名前 → secwatch の latest.json |
| `ognReceiversUrl` | OGN 受信局の一覧 API(127.0.0.1 のみ) |
| `accessLogDir` | Caddy のアクセス記録の置き場 |

設定は 5 分ごとに読み直す(collector の再起動は要らない)。

## 入れ方

```bash
sudo bash /home/debian/EZOS/ops/dashboard/install.sh
systemctl status ezos-dashboard
sudo python3 -I /usr/local/sbin/ezos-dashboard-collector.py --once | head   # 1 回だけ集めて表示(試験用)
```

EZOS 側(server.js・dashboard.js・dashboard.css・i18n.js)は EZOS の再起動で反映される。
EZOS の `config.json` に `dashboardStatus` を書くと、読むファイルの場所を変えられる(既定 `/run/ezos-dashboard/status.json`)。
