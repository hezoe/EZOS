# ezos-registry — EZOS が管理する対象の台帳

同じサービスを「ダッシュボードの `services`」「service-watchdog の `SERVICES`」「secguard の `TARGETS`・auditd の uid・drop-in」の
3 か所に手で書いていて漏れた(R-164 など)ので、**台帳をひとつ**にして、3 つはそこから作る。root で動く標準ライブラリだけの
Python(`ezos-registry.py`)。値は検査して拒否する(エスケープで救わない)。

```
自動発見(systemd・ss・docker inspect・Caddy)  +  手書き /etc/ezos-registry.d/<id>.json
                      │ scan(5 分ごと)
                      ▼
 /var/lib/ezos-registry/registry.json   ← collector(ダッシュボード)・secguard が読むだけ
 /var/lib/ezos-registry/state.json      ← 初めて見た時刻(学習の期限・「新しく見つけた」表示)
                      │ apply(scan が変えたとき・単独でも可)
                      ▼
 watchdog.sh(SERVICES / CERT_HOSTS)・auditd の sg_exec 規則・90-secguard.conf の drop-in・secguard へ SIGHUP
```

出力は中身が変わったときだけ書く(2 回目の scan は何も書かない)。`docker exec` はしない(secguard が乗っ取りと見る)。
docker・ss・systemctl が失敗したら**書かずに止まる**(前の台帳を残す。一時の失敗で見張りが消えないように)。

## コマンド

| コマンド | 内容 |
|---|---|
| `scan [--dry-run] [--no-apply]` | 発見+手書き → registry.json・state.json。変わったら apply |
| `apply [--dry-run]` | watchdog.sh・auditd 規則・drop-in・SIGHUP。変わる分だけ。`--dry-run` は書かず予定だけ出す |
| `add <id> [--name --icon --group --url --probe-url --probe-min --probe-max --probe-substr --remote --remote-units a,b --repo --desc --units --containers --certs --hidden]` | 手書きファイルを作る/更新(同じなら何もしない) |
| `remove <id>` / `list` | 手書きファイルを消す/一覧 |
| `migrate --out <dir>` | 今の dashboard の services・watchdog の SERVICES と CERT_HOSTS・secguard の TARGETS 既定を、同じ挙動になる手書きファイルとして <dir> へ |

Claude が別ホスト・外部にデプロイしたときは `sudo ezos-registry add <id> --remote jp1 --url https://… --probe-url https://…/healthz` のように呼ぶ。

## 手書きファイル(1 サービス 1 ファイル・root:debian 0640)

グループ/その他が書ける権限のファイル、不明なキーのファイルは**読み込みを拒否して scan を止める**(古い台帳を残す)。
キー: `name icon group desc url repo feed remote remoteUnits logs units containers certs probe restart watchdog secguard hidden firstSeen host`。

- `units` / `containers` を書くと、そのユニット/コンテナは**その項目のもの**になる(書かないで id と同名のものがあれば自動で持つ)。
  持ち主のいないユニット/コンテナは id=名前で新しい項目になる。
- `hidden: true` … 画面・watchdog に出さない(発見しても無視)。secguard の利用者ごとの組には、`secguard: false` を付けない限り残る。
- `probe` … `{url, min, max, substr, every, bust}`。無ければ自動(下記)。
- `restart` … `systemctl restart <unit>` / `docker restart <name>` / 空 のどれかだけ。
- `watchdog` … `false`(見張らない)か `{kind, target, min, max, substr, restart}`(画面の probe と watchdog の確認先が違うとき)。
- `secguard` … `false`(対象外)か `{group, exe[], docker[], watchdog[], uid, learn}`。`group` で組の名前を固定、`exe`/`docker`/`watchdog` は足す、`learn:false` なら学習なしで最初から有効。
- `/etc/ezos-registry.d/_settings.json` … `{"ignore":[パターン], "extraCertHosts":[ホスト名]}`(この VPS の外のサイトの証明書の確認先など)。

## 自動のきまり

- **発見**: `/etc/systemd/system` の .service(drop-in の User=・ExecStart= を反映)で、oneshot でなく enabled か active のもの。
  見張り役(ezos-dashboard・secguard・service-watchdog など)と `_settings.json` の ignore は除く。docker は `docker ps -a`+`inspect`。
- **Caddy**: `sites/*.caddy` のホスト名 → `reverse_proxy host.docker.internal:P`(この VPS のポート P)/ `<コンテナ>:P` / 静的(`root`+`file_server`)。
  ログ名は `import access-log <名前>` と `output file …/<名前>.access.log` から。redir だけのサイトは同じファイルの持ち主へ。
- **L7**: ポートがあるサービス → `http://127.0.0.1:P/`(無ければ 172.17.0.1)・**200〜399**(4xx まで許すと 404 の壊れ方を見逃すため。
  `/` が 401/403 を返す常駐は手書きの `probe` で範囲か確認先を上書きする)。コンテナ・静的 → `https://<ホスト名>/`・200〜399。ポートの無い常駐 → kind=systemd(l7=`no-listener`)。
  手書きの probe が優先。`remote` のものは再起動せず watchdog にも入れない(`watchdog` を書けば別)。
- **secguard の組**: ユニットの User(root・debian・空・systemd-* 以外)ごとに 1 組(oneshot も含む)。名前は利用者名(上書き `secguard.group`)。
  コンテナは main pid の uid と `/proc/<pid>/exe`。**DynamicUser は uid が固定できない**ので対象外(reason=`dynamic-user`)。
- **学習**: 組を初めて見た時刻+7 日が `learnUntil`。それまでは secguard が止めずに記録・通知する。`learn:false`(移行した組)は 0=最初から有効。

## 導入の順序(本番・調整役が行う)

1. `sudo ./install.sh`(設置のみ)
2. `sudo ezos-registry migrate --out /etc/ezos-registry.d` → ファイルを root:debian 0640 に → `sudo ezos-registry scan --dry-run`
3. `python3 compare_current.py --registry /var/lib/ezos-registry/registry.json` が「OK」(増えた分だけ)になることを確認
4. collector・secguard・service-watchdog.sh が台帳を読む版になってから `sudo ./install.sh --enable`。
   `/etc/service-watchdog.conf` の `SERVICES` と `CERT_HOSTS`、`/etc/ezos-dashboard.json` の `services` は移行で消す。

## 試験

`python3 test_registry.py`(fixture は example.com のみ)。実機との突き合わせは `compare_current.py`(出力に実ドメインが入るのでリポジトリに置かない)。
環境変数で全部の場所を差し替えられる: `EZREG_MANUAL_DIR EZREG_OUT_DIR EZREG_CADDY_SITES EZREG_AUDIT_RULES EZREG_SYSTEMD_DIR(発見)
EZREG_DROPIN_DIR(drop-in の書き先) EZREG_DASH_CONF EZREG_WATCHDOG_CONF`。`EZREG_NO_EXEC=1` で augenrules・daemon-reload・SIGHUP を実行しない。
