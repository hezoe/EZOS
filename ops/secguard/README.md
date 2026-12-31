# secguard — 外部に面した部分の記録と見張り(2026-11-14)

VPS の外から届く口(Caddy の全サイト・CATVPN/EZOS-Admin の WireGuard・操作者 VPN からの SSH)と、公開サービスの中身を
記録して見張る。攻撃らしい動きは ntfy(service-watchdog と同じトピック)で知らせ、段階を踏んで対処する。
**サービスの停止を最終の対策とし、システム全体が乗っ取られないようにする**(権限分離 R-016 の上に重ねる)。

## 記録(合計 2GB・90 日)

| 記録 | 場所 | 上限 |
|---|---|---|
| Web のアクセス(全サイト+IP 直打ち) | `saas/caddy/data/logs/<名前>.access.log`(共通設定 `saas/caddy/sites/00-access-log.caddy`) | 20MB ごとに gzip・90 日・合計 1.4GB(`secguard-logbudget` が古い順に消す) |
| 防火壁で拒否した通信 `SECGUARD-*`・sshd・sudo・各サービス | journald | 400MB・90 日(`zz-secguard-journald.conf`) |
| 公開サービスの実行・管理者の設定の書き換え | auditd `/var/log/audit/` | 20MB×5 |
| secguard の判定(遮断・隔離・学習) | `/var/lib/secguard/events.jsonl` | 5MB×5 |

Web の記録は、調査に要らない欄(応答ヘッダの大半・ブラウザの細かいヘッダ・TLS)を落として約 1/3 にしている。
Cookie/Authorization は残さない。応答の Content-Type と Location は残す(攻撃への 200 が「ページ」か「中身の漏れ」かの判定)。

防火壁の記録(正本 `catvpn-hub/hub/catvpn-hub-firewall.sh`、毎分の上限付き):
- `SECGUARD-EGRESS`(UID 付き): 公開サービスの専用ユーザーが内部(EZOS・SSH・登録 API・VPN・docker 網)へ出ようとした。平常時 0 件
- `SECGUARD-CTR`: コンテナがホストの禁止ポートや VPN へ出ようとした
- `SECGUARD-IN`: インターネット側から捨てた通信(走査が常にあるので記録だけ)

secguard は `SECGUARD-EGRESS`・`SECGUARD-CTR` を**カーネルの記録(journald の `_TRANSPORT=kernel`)だけ**で判定する(2026-12-21〜)。
sudo の記録に含まれるコマンドの文字(例 `iptables -S SECGUARD-EGRESS`)を遮断と取り違えないため。`_TRANSPORT` は送り手が偽れない欄なので、
`logger` でこの文字を書いて偽の遮断(専用ユーザーの隔離)を起こすこともできない。

## 検知と対処

| 兆候 | 対処 |
|---|---|
| Web: 弱点探し(`.env`・`wp-`・`.git` など 1 点)・危険な要求(`${jndi:`・`../`・`$(…)`・`${IFS}`・SQL/コマンド注入など 5 点。URL は 16KB まで調べる)・認証の失敗(1 点。同じ IP が 120 秒以内に同じ URL を 2xx で取れていた後の 401/403 は数えない)が 10 分で 10 点 / 404 が 10 分で 80 件 / 5 分で 3000 件 | その IP を 24 時間遮断(ipset `secguard-ban`・raw PREROUTING)。30 分ごとのまとめ通知 |
| Web: 探りに HTML 以外の中身を 2xx で返した | 漏れの疑いとして通知(多くのサイトは知らない URL にも `index.html`(text/html)を返すので、それは除く) |
| 公開サービスのユーザーが内部へ出ようとした(`SECGUARD-EGRESS`) | **そのサービスを隔離(停止)**・至急の通知 |
| 公開サービスのユーザー(ogn/navlog/notam/takikawa/skyjoy/ogncomp)・docker の flightlog(uid 1001)/postgres(70)がシェル・ネット道具・sudo などを実行した(auditd `sg_exec`)。正常な実行は `secguard.py` の `TARGETS` の `exe`(skyjoy は rsync・ssh、ogn-comp は env も) | **隔離**・至急 |
| 上のうち、docker のコンテナの起動から 120 秒以内の実行(Alpine の起動手順は env・id・sh などを busybox で動かす) | 起動の手順として記録だけ(`exec_container_start`・まとめ通知)。秒数は `CONTAINER_START_GRACE` |
| 公開サービスのユーザーが sudo を試みた | **隔離**・至急 |
| 見覚えのない実行・公開サービスの新しい待ち受けポート | 学習期間(設置から 48 時間。台帳から新しく加わったグループは**そのグループだけ 7 日**)は覚えるだけ。その後は**隔離** |
| 学習期間中のグループが、危険なコマンド(シェル・curl など)を systemd 以外の親で実行・新しい待ち受け | **止めない**。記録と「学習中のため止めていません」の通知(同じグループ・種類は 1 時間に 1 回)。内部へ出る・sudo・おとりへの接触は学習中でも隔離 |
| コンテナが禁止先へ出ようとした(`SECGUARD-CTR`) | 通知(Caddy を止めると EZOS を含む全サイトが止まるので、自動では止めない) |
| おとりファイル(下記)への書き込み・改名・削除(拒否された試みも数える)・中身の不一致(5 分ごとに照合) | **ランサム攻撃の疑い**として至急の通知(10 分に 1 回まで、残りはまとめへ)。公開サービスのユーザーなら**隔離** |
| アカウント・sudoers・SSH の鍵・secguard 自身の書き換え | 至急ではない高優先の通知 |
| systemd・/usr/local・WireGuard・cron の書き換え | まとめ通知(apt/dpkg による変更は除く) |
| SSH のログイン | 通知(SSH は操作者の VPN からだけ届く) |
| カーネルの監査が止まっている(5 分ごとに `auditctl -s` で確認・2026-12-22 R-166) | 有効に戻して高優先の通知(止まっていた間は実行・おとりの記録が抜けている) |

遮断しないもの: VPN の中(10.0.0.0/8)・docker 網・VPS 自身・`/etc/secguard.conf` の `ALLOW_IPS`。
常習の発信元の区画は `/etc/secguard.conf` の `BLOCK_NETS`(空白区切りの CIDR)に書くと、期限なしに遮断する(ipset `secguard-block`・raw PREROUTING。
書き換えたら `sudo systemctl restart secguard` で入れ直す)。書き間違いの保険として、/16 より広い区画・VPN/内部・`ALLOW_IPS` と重なる区画は受け付けない。
1 時間に 300 件を超える遮断は止めて知らせる(誤判定の暴走防止)。通知は 1 時間 30 件まで(至急は数えない)。

おとりファイル(2026-11-16): `/home/debian`・`/home/debian/saas`・`/home/debian/workspace`・`/var/lib`・`/var/backups`・`/opt`・`/srv`・`/root`
の下の `000-confidential/`(`passwords.xlsx` など 3 つ。root の持ち物・読み取り専用)。誰も触らないはずの場所なので、触られたら暗号化が始まった疑いとみる。
置き場は `secguard.py` の `CANARY_DIRS` と `50-secguard.rules` の `sg_canary` を揃える。作るのは `install.sh`(`secguard.py --make-canaries`。常駐は書き込めない囲いの中)。
消えたり書き換えられたりしたものは証拠として残し、確かめてから `--make-canaries` で置き直す(中身の違う既存ファイルは上書きしないので、先に消す)。

systemd が起動したもの(親が PID 1)は、サービスの起動として扱う。管理者の `docker exec`(親が containerd-shim/runc)は
記録だけにする(ホストの root でしかできないため)。

## 隔離(停止)と戻し方

隔離すると `/var/lib/secguard/quarantine/<名前>` に印を置き、そのサービスのユニット(タイマーも)・コンテナを止める。
印があるあいだは `90-secguard.conf`(`ConditionPathExists=!…`)で systemd が起動せず、service-watchdog も起こし直さない
(再起動後も止まったまま)。

| 名前 | 止まるもの |
|---|---|
| ogn | ogn-web・ogn-collect・ogn の取り込みタイマー 5 つ |
| navlog / notam / takikawa | navlog / notam / takikawa-web |
| skyjoy / ogn-comp | skyjoy / ogn-comp(2026-12-22 R-164 で追加。それまで見張りから漏れていた) |
| flightlog | flightlog-app コンテナ |
| postgres | saas-postgres・flightlog-app コンテナ |

確かめてから戻す:

```
sudo secguard-release            # 隔離中の一覧(理由つき)
sudo secguard-release notam      # 印を消して起動し直す
```

調べるところ: `/var/lib/secguard/events.jsonl`、`sudo ausearch -k sg_exec -i`、`journalctl -k | grep SECGUARD`、
`journalctl -u secguard`。遮断の一覧は `sudo ipset list secguard-ban`。1 件外すなら `sudo ipset del secguard-ban <IP>`
(`/var/lib/secguard/bans.json` からも消す)。

## 設置

```
sudo ./install.sh     # ipset/auditd・本体・auditd 規則・journald の上限・隔離の条件・timer を設置
```

設定は `/etc/secguard.conf`(root 0600・repo には入れない。例は `secguard.conf.example`)。`ACTION=observe` にすると
遮断も停止もせず知らせるだけになる(`sudo systemctl restart secguard`)。

ファイル: `secguard.py`(常駐)・`secguard.service`・`secguard-release`・`secguard-logbudget.{sh,service,timer}`(毎日 04:40)・
`50-secguard.rules` / `99-secguard-enable.rules`(auditd。Debian の既定では監査が無効のままなので `-e 1` で有効にする)・
`auditd-secguard.sh`・`zz-secguard-journald.conf`・`90-secguard.conf`。

## 守る対象は台帳から(2026-12-28)

守る対象(`TARGETS`)は台帳 `/var/lib/ezos-registry/registry.json` の `guards`(`SECGUARD_REGISTRY` で場所を変えられる)が正本。
公開サービスを足すときは `ezos-registry` に登録するだけで、auditd の `sg_exec` の uid の行・隔離中は起動しない drop-in・
service-watchdog の `SERVICES`/`CERT_HOSTS` も `ezos-registry apply` が作る。`secguard.py` の `DEFAULT_TARGETS`・`install.sh` の固定の一覧
(台帳が入っていないホスト用)は安全網として残す。防火壁の正本 `catvpn-hub/hub/catvpn-hub-firewall.sh` の SVC-EGRESS の対象は別なので、忘れずに足す
(R-164・2026-12-22 の教訓。skyjoy・ogn-comp・pvcount が 1 か月近く漏れていた)。

- **読み直し**: `SIGHUP`、または台帳の更新(60 秒ごとに確認)。台帳が無い・壊れている・1 件でも不正(uid が整数でない・名前や exe が不正・exe が絶対パスでない)ときは、直前の正しい対象のまま。
  最初から台帳が無ければ `DEFAULT_TARGETS`(JP1 などは `site.json` の `targets`)で始める。
- **隔離は読み直しでも保たれる**。台帳から消えたグループも、隔離中なら対象に残し、自動では戻さない(戻すのは `secguard-release <名前>`。台帳のグループも受け付ける)。
- **学習(グループごと)**: 台帳の `learnUntil`(epoch。0=すぐ有効)の間は、見覚えのない実行を覚え、危険なコマンド・新しい待ち受けは記録と通知だけで止めない。過ぎれば自動で今までどおり(隔離する)。`LEARN_UNTIL`(全体)はそのまま。
- **状態ファイル** `/var/lib/secguard/guards.json`(0644・秘密なし。ダッシュボードが読む): `{"グループ": {"state": "enforce|learning|quarantined", "learnUntil": epoch, "learnedExe": 件数}}`。
- テスト: `python3 -m unittest ops/secguard/test_secguard_registry.py`(一時ディレクトリだけを使う)。

**journald と監査(R-166・2026-12-22)**: この Debian の systemd(252.39-1~deb12u2)は journald の `Audit=` の既定が no で、
journald が起動・再起動するたびにカーネルの監査を止める(install.sh も journald を再起動する)。`zz-secguard-journald.conf` の
`Audit=yes` で防ぎ、secguard も 5 分ごとに確かめて戻す。

試し: `sudo python3 -I secguard.py --test-web`(今の Web の記録を最初から読み、遮断の候補を表示するだけ)。

## 別のホストで動かす(2026-11-20・JP1)

VPS 向けの既定(Caddy の記録の場所・守る対象・おとりの置き場・自分の IP)は `/etc/secguard.site.json` で置き換えられる(無ければ VPS の既定のまま)。

```json
{"caddy_log_dir": "/var/log/caddy", "caddy_log_globs": ["site.log"], "self_ips": ["203.0.113.1/32"],
 "canary_dirs": ["/home/ubuntu/000-confidential"],
 "targets": {"app": {"user": "appuser", "units": ["app"], "exe": ["/usr/bin/node"]}}}
```

- 通知先: `/etc/secguard.conf` に `NTFY_URL`/`NTFY_TOPIC` があればそれを使う(無ければ `service-watchdog.conf`)。至急(urgent/high=隔離・新しい待ち受け・ランサムの疑いなど)は `NTFY_TOPIC_URGENT` へ(2026-12-03・無ければ同じトピック)。
- まとめ通知(2026-12-03 から): 30 分ごとのまとめは**設定の書き換えがあったときだけ**送る。自動の遮断と記録は**毎朝 7 時台(`DAILY_HOUR`)の最初の 1 回**に過去 24 時間分をまとめて送り、何も無ければ「毎朝のまとめ(異常なし)」。以前は「遮断1・変更0」が 1 日 7 通ほど出て至急の通知を埋もれさせていた。再起動するとその日に貯めた分は消える。
- `SSH_QUIET_FROM`(空白区切りの IP): そこからの SSH のログインは記録だけ(監視・バックアップで機械的に入るホスト向け)。
- `secguard-release <名前>` は site.json の targets の名前も受け付ける。
- 防火壁(遮断リストを raw PREROUTING で落とす・専用ユーザーの外向きを `SECGUARD-EGRESS` で記録)は、そのホストの側で用意する。
  JP1 の実例(設置台本・規則・防火壁の準備)は EZOS VPS の `~/jp1-remote/ops/secguard`(非公開)。

