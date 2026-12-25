# レコード再生カウンター（Raspberry Pi）

## 1. PC から Pi へファイルを送る（PC の PowerShell）
表示: `PS C:\...>`
```
cd C:\開発
scp -r record-counter-pi kouseeei@raspberrypi.local:~/record-counter
```

## 2. Pi に入って準備（PowerShell から ssh）
```
ssh kouseeei@raspberrypi.local
```
表示が `kouseeei@raspberrypi:~ $` に変わったら Pi の中です。
```
sudo apt update && sudo apt install -y python3-numpy alsa-utils
cd ~/record-counter
```

## 3. しきい値を決める
```
python3 counter.py level
```
レコードを止めたときと鳴らしたときの dB を見る。Ctrl+C で終了。
例: 無音 -70、音楽 -30 なら中間の -50 にする:
```
sed -i 's/^threshold_db = .*/threshold_db = -50/' config.ini
```

## 4. 試しに動かす
```
python3 counter.py run
```
レコードをかける。1回目は「未登録レコード」として覚え、2回目から Pi 内の指紋で一致します。Ctrl+C で終了。
```
python3 counter.py status
```

## 5. 電源を入れたら自動で動くようにする
```
sudo cp record-counter.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now record-counter
```
動作ログを見る: `journalctl -u record-counter -f`（Ctrl+C で抜ける）
※ `level` や `run` を手で使うときは先に `sudo systemctl stop record-counter`

## AudD（曲名を自動で調べる）
https://dashboard.audd.io/signup で登録 → ダッシュボードの API トークンをコピー。Pi で（`ここにトークン` を書きかえて）:
```
cd ~/record-counter
sed -i 's|^token =.*|token = ここにトークン|' config.ini
sudo systemctl stop record-counter
python3 counter.py test-audd
sudo systemctl start record-counter
```
未登録の盤も、次にかけたときに AudD で調べて名前を付けます（同じアルバムの別の面ならまとめます）。

## Supabase（スマホで見る）
supabase.sql を SQL Editor で実行し、Pi で（URL は自分のもの）:
```
cd ~/record-counter
python3 counter.py cloud https://xxxx.supabase.co
```
secret キーを聞かれるので貼って Enter（画面には出ません）。Pi の config.ini にだけ保存します。
終わったら `sudo systemctl restart record-counter`。

### SDカードを書き直したとき
上と同じコマンドで、クラウドにある盤・面・回数が Pi に戻ります。つなぐ前に Pi で数えていた分も、同じ盤にまとめます。
指紋（音の記憶）はクラウドにないので、次にかけたとき AudD で曲を調べ、前の盤に数え足しながら覚え直します。
「未登録」になった盤や、別の名前で新しくできてしまった盤は、アプリで前と同じ名前・アーティストにすると、前の盤にまとまります（面は「面の名前」で合わせる）。

### いらない盤を消す
- アプリの「この盤を消す」: 先に `delete.sql` を SQL Editor で1回実行しておく。Pi が次の同期（1分ごと）で、Pi とクラウドの両方から消す。
- Pi で消す: `python3 counter.py delete`（番号で選んで、確認のあと消す）

Supabase の画面で直接消さないこと（Pi に残っていて、同期が止まる原因になる）。

## 欲しいレコードの最安値（prices.py）
1. Supabase の SQL Editor に `wishlist.sql` を貼って Run。
2. キーを取る（どちらか片方でも動く・無料）
   - Yahoo!ショッピング: https://e.developer.yahoo.co.jp/register で「Client ID」を発行
   - Discogs: https://www.discogs.com/settings/developers で「Generate new token」
3. Pi でファイルを取ってきて設定に追記し、15分ごとのタイマーを入れる。
   キーは Pi の config.ini にだけ書く（GitHub には載せない）。
画面 `wish.html` で登録 → 15分以内に Pi が調べ、その後は6時間ごとに調べ直します。
手で試す: `python3 prices.py test "Oasis" "Morning Glory"`、ログ: `journalctl -u record-prices -n 50`

## 液晶にジャケットを回して映す（ペッパーズゴースト）
1.54型 240x240（ST7789）の液晶を上向きに寝かせ、45度の透明板（アクリル・PETなど）に映すと、ジャケットが宙に浮いてくるくる回ります。
かけている盤が分かるとそのジャケットが回り、下に「面と何回目か」、面が終わると「+1」を出します。
ジャケット画像は MusicBrainz / Cover Art Archive から自動で取ってきます（無料・登録不要）。
自分の画像を使うときは `covers/manual/` に `アルバム名.jpg`（または `アーティスト - アルバム名.jpg`）を置きます。

1. SPI を有効にする（1回だけ）: `sudo raspi-config nonint do_spi 0`
2. 部品を入れる: `sudo apt install -y python3-pil python3-spidev python3-gpiozero python3-lgpio fonts-dejavu-core`
3. 試す（カウンターを止めてから）:
```
sudo systemctl stop record-counter
cd ~/record-counter
python3 display.py test
```
赤→緑→青と全面が光り、そのあと見本のジャケットが回れば OK（Ctrl+C で終了）。
4. `config.ini` の `[display]` を `enabled = yes` にして `sudo systemctl start record-counter`

見え方の調整は `config.ini` の `[display]`:
- 透明板に映った字が逆 → `mirror`（lr / ud / both / none）
- 向きが90度ずれる → `rotate`（0〜3）
- 色がネガのよう → `invert = no`
- 回り方 → `style = float`（ジャケットが回る）/ `picture`（ジャケット柄のレコード盤）/ `label`

液晶なしで見た目を確かめる: `python3 display.py preview 画像.jpg out.gif`
