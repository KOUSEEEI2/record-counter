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
supabase.sql を SQL Editor で実行し、config.ini の `[supabase]` に URL と secret キー。
