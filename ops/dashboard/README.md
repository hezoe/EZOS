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
| 全体の様子 | インターネット → 入口(Caddy)→ まとまり別のサービスの札。破線の流れの速さはアクセス量。**サービス間のつながりは点線と矢印**(矢印の先=使われる側・色=使われる側の状態・真ん中に何をやり取りしているか)。下に VPS・セキュリティ・別ホスト・受信機の札 |
| サーバーの資源 | CPU・メモリ・スワップ・ディスクの計器と 1 時間の推移・通信量・起動時間・再起動の要否 |
| サービス | 応答(直近 30 分)・プロセス・メモリ・再起動回数・24 時間のアクセス・5xx。行を押すと横から詳細 |
| セキュリティ | セキュリティの対象(`secTargets`・サーバーとサイトを 1 行ずつ)・セキュリティ台帳の保留(対応待ちと受容を 1 件ずつ・待っていること/受容の理由つき)・隔離中・遮断中の IP の数・24 時間の出来事・脆弱性(secwatch)・証明書の残り日数・OS の更新・見張り役の動作 |
| コミット | 未コミット・未 push のリポジトリ(全部表示に切替可) |
| アクセス | サイトごとの 24 時間の件数・訪問者の推計・5xx・1 時間ごと/1 分ごとのグラフ |
| その他 | バックアップの新しさ・別ホストの見張り・受信機・コンテナ |

- サービスの札・行を押すと、そのサービスの詳細(問題・**つながり**・応答の推移・ユニット・コンテナ・アクセス・リポジトリ)が横から出る。スマホでは下から出る。Esc か外側で閉じる
- 札にポインタを乗せると、その札とつながっているもの(依存先・影響を受ける側を推移的に)だけを強調し、ほかを薄くする
- 依存先が異常/注意のときは札に「⚠ 依存先: 〜」、要対応の行に「影響: 〜」(そのサービスを使っている側)を出す。依存先に向かう点線は動く
- つながりのある札は各まとまりの一番下の段に並べる(段は下から積む)。点線が他の札の裏を通らないようにするため。狭い画面では点線のラベルを隠す
- タブを裏にしている間は描き直さない(戻ったときに最新を描く)
- 値が 45 秒以上更新されないと「値が古い」と出す(集める係が止まった印)
- 「問題のみ」「お知らせを開く」は端末ごとに覚える(localStorage)

## 集めるもの・間隔

| 間隔 | 中身 | 出どころ |
|---|---|---|
| 5 秒 | CPU・メモリ・スワップ・ロード・通信量・ディスク | /proc・statvfs |
| 15 秒 | systemd のユニット(状態・メモリ・CPU・再起動回数)・docker のコンテナ | systemctl show・docker ps |
| 30 秒 | サービスの応答(HTTP・転送は追わない。`probe.every` で延ばせる) | 台帳の probe |
| 60 秒 | アクセス(Caddy の JSON 記録を続きから読む)・secguard(隔離・遮断・出来事)・secwatch・見張りの失敗回数・別ホスト(remote-host-watch が残した相手の入口の出力 `<名前>-status.txt` も)・受信機・バックアップ・失敗したユニット | |
| 5 分 | リポジトリ(未コミット・未 push・最後のコミット) | git(持ち主の debian として・書き込みなし) |
| 5 分 | セキュリティの対象のサイトの応答・台帳の対応待ちと保留分 | `secTargets[].probes` へ HTTP(転送は追わない・`bust` も使える)・`secLedger` の JSON |
| 1 時間 | OS の更新の有無 | apt list --upgradable |
| 6 時間 | 証明書の残り日数 | CERT_HOSTS へ TLS で接続 |

重いもの(git・apt・証明書・セキュリティの対象)は別の糸で回すので、5 秒ごとの書き出しは止まらない。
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

## サービスの一覧(台帳)と「すべて対処」(2026-12-28)

- サービスの一覧は台帳 `/var/lib/ezos-registry/registry.json`(ezos-registry が自動発見+登録コマンドで作る・環境変数 `EZDASH_REGISTRY` で場所を変えられる)の `services` だけを使う(一覧を持つ場所はここひとつ)。台帳が無い・壊れているときは作り直さず、サービスの札を出さずに要対応へ異常 `registry_missing` を 1 件出す。`/etc/ezos-dashboard.json` は配置(groups・links・hostNames・nodeGroups・secTargets・secLedger など)だけを持つ
- 証明書の一覧は台帳の `certHosts`
- 画面に渡す項目: `l7`(`kind`=http/none・none のときは `reason`)・`guard`(`state`=enforce/learning/quarantined/none・`daysLeft`・`reason`・`group`。台帳の guard に secguard の `/var/lib/secguard/guards.json`(`{"groups": {名前: {state, learnUntil, reason}}}`・環境変数 `EZDASH_GUARDS`)の状態を重ねる。隔離は quarantine/ とも突き合わせる)・`certs`・`origin`・`firstSeen`。`security.guards` は「見張っているサービス」の欄
- 発見から 24 時間は info「新しいサービスを見つけた」(`svc_discovered`)。L7 の確認が無いサービスは詳細に理由を出すだけで、警告は増やさない
- 要対応の見出しの **「すべて対処」**(異常・注意があるときだけ表示)→ 確認 → `POST /api/dashboard/fixall`。サーバーが今の status.json の問題から、`app/lib/fixprompt.js` の固定の文例と、絞った対象名・数値だけで命令文を作り(reason・err・URL などの自由な文は入れない・git のお知らせは除く)、EZOS の新しい端末(Claude)に入力待ちになってから送る。許可が要る作業(再起動・OS の再起動・コミット・受信機の更新)は実行せず確認を求める文が入る。30 秒に 1 回まで・監査の記録あり。画面は `BroadcastChannel('ezos')` で EZOS 本体のタブにその端末を選ばせ、700 ms 応答が無ければこのタブで `/?term=<sid>` を開く

## 設定 `/etc/ezos-dashboard.json`(無くても動く)

サービスの名前・絵文字・まとまり・公開 URL・リポジトリ・アクセス記録の名前・probe などは台帳の側に `/etc/ezos-registry.d/<id>.json` で書く(下の `services[]` の項目の意味は台帳の手書きファイルでも同じ)。このファイルの `services` は使わない。例は `ezos-dashboard.json.example`。

| キー | 意味 |
|---|---|
| `title` | 上の帯に出す名前 |
| `gateway` | 入口の札(`name`・`icon`・`container`=その状態を見るコンテナ) |
| `groups` | まとまりの並び(`id`・`label`・`order`=その中の札の並び。サービスの id か土台の札の id) |
| `nodeGroups` | 土台の札をまとまりに入れる(例 `{"@receivers": "receiver"}`)。土台の札の id は `@vps`・`@security`・`@receivers`・`@host:<別ホスト名>`。別ホスト(VPS の土台)はまとまりに入れず土台の段に置き、その上で動くサービスを `links` でつなぐのが推奨 |
| `hostNames` | 土台の札の表示名(例 `{"@vps": "MAIN-VPS", "example": "EXAMPLE-VPS"}`)。キーは `@vps`(この VPS)または別ホスト名。無ければホスト名のまま表示 |
| `groups[].outline` | `true` でその段を破線の枠+斜体ラベルの「別枠」として描く(外部システムなど、うちの構成の外にあるもの) |
| `groups[].beside` | 段 id の一覧(例 `["admin", "vpn"]`)。この段をその段々の**右に縦に**並べて縦を節約する(狭い画面では折り返して縦積み)。相手の段が無ければ普通の段として置く |
| `services[].host` | そのサービスが動く土台。未指定=この VPS(`remote` があればそのホスト)・`""`=どの土台にもつながない(外部クラウド等)。土台へのつながりは自動で持ち、常時は描かず**札にポインタを乗せたときだけ**表示(`links` に同じ組があればそちらの常時表示が優先)。⚠依存先の判定には使わない |
| `links[]` | サービス間のつながり `{from: 使う側, to: 使われる側, label: 何を, chain, rev}`。`chain: false` は管理用の VPN などデータの流れでないもの(影響は直接つながる札だけにとどめ、その先へ広げない・細い点線)。`rev: true` は**矢印だけ**逆向き=データが届く向きを見せる(送り込み(push)型の取り込み元など。依存・影響の扱いは from/to のまま) |
| `services[]` | `id`・`name`・`icon`・`group`・`url`・`desc`・`watchdog`(service-watchdog の名前・既定は id)・`probe`(`url`・`min`・`max`・`substr`・`every`(確かめる間隔の秒・30〜3600・既定 30。相手が共有サーバーの本番などで多すぎるとき)・`bust: true`(前段のキャッシュ(CDN)が答えを溜めるサイトで、毎回違う問い合わせ文字列を付けて本体まで届かせる)。無ければ watchdog の http を使う)・`units`・`containers`・`logs`(Caddy の `<名前>.access.log` の名前)・`repo`(/home/debian からの相対) |
| `services[].remote` | 別ホストのサービス(REMOTE_HOSTS の名前)。ローカルのユニットは見ず、`remoteUnits`(相手の入口の `unit` 行)で状態を出す。応答は `probe` で直接確かめる |
| `services[].feed` | 別ホストが受け取っているデータの新しさ(REMOTE_FEEDS の feed 名)。しきい値は remote-host-watch と同じ。札に最後の受信・端末の数、詳細に受信の状態を出す |
| `services[].logs` に `<ホスト>:<名前>` | 別ホストの入口が集計したアクセス(`site` 行)。ほかのサイトと同じグラフ・アクセスの表に並ぶ |
| (入口の `secg` 行) | 別ホストの Web 攻撃の自動遮断の集計 `secg <遮断中> <24h の遮断> <24h の攻撃イベント>`。遮断中が 1 以上ならお知らせ(remote_web_block)に出す。入口が `backup_age` 行を出さないホストは DB バックアップの判定をしない |
| `watchers` | 見張り役として状態を出すユニット |
| `repos` / `repoScan` | 見るリポジトリ(無ければ repoScan の下を 3 階層まで探す) |
| `gitUsers` | git を動かしてよい利用者(root は不可) |
| `secwatch` | 名前 → secwatch の latest.json |
| `secTargets[]` | セキュリティの対象(セキュリティ対応のときに必ず確かめるサーバーとサイト)。`id`・`label`・`secwatch`(上の名前)・`remote`(REMOTE_HOSTS の名前)・`certs`(CERT_HOSTS のうちこの対象の分。`"rest"`=どの対象にも書いていない残り全部)・`updates: true`(この VPS の apt)・`probes`(`url`・`label`・`min`・`max`・`substr`。5 分ごと)・`ledger`(台帳の対象に含まれる文字。対応待ちを数える)。色は 証明書の失敗・7 日未満・見張りの失敗・サイトの 3 回続けての失敗=異常、重大な脆弱性の新着・証明書 20 日未満・サイトの 1〜2 回の失敗=注意。サイトの失敗は要対応(site_down)にも出す |
| `secLedger` / `secLedgerClosed` / `secLedgerDone` | セキュリティ台帳(JSON の `risks[]`・`no`・`sev`・`target`・`title`・`status`・`hold`・`note`)の場所。`secLedgerClosed`(既定「対応済み」「受容(対応しない)」)は対象ごとの対応待ちに数えない。`secLedgerDone`(既定「対応済み」)以外は全部「保留分」として一覧に出す(closed に入るものは受容として後ろに)。各件の `hold` に「何を待っているか/なぜ受容したか」を一言書いておく(無ければ `note` の最初の 1 文) |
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
