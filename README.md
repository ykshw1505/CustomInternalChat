# 社内AIチャット自動操作ツール

Playwright で Windows の既存 Chrome プロファイル（ログイン済みセッション）を引き継ぎ、
社内 AI チャット Web アプリにプロンプトを自動送信してレスポンスを保存するツールです。

## 動作環境

- Windows 10/11
- Python 3.10 以上
- Google Chrome（インストール済み・対象チャットにログイン済み）

## セットアップ

```powershell
# 1. 仮想環境の作成（推奨）
python -m venv .venv
.venv\Scripts\activate

# 2. 依存ライブラリのインストール
pip install -r requirements.txt

# 3. Playwright ブラウザのインストール
#    （BROWSER_CHANNEL=chrome の場合はインストール済みChromeを使うため省略可）
playwright install chromium

# 4. 環境変数ファイルの作成
copy .env.example .env
#    .env を開いて CHAT_URL などを設定
```

## 環境変数（.env）

| 変数名 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- |
| `CHAT_URL` | ✅ | - | 社内AIチャットのURL |
| `CHROME_PROFILE_PATH` | - | `C:\Users\<USERNAME>\AppData\Local\Google\Chrome\User Data` | 複製元のChromeユーザーデータディレクトリ |
| `CHROME_PROFILE_DIRECTORY` | - | `Default` | User Data 内のプロファイル名（`Profile 1` など） |
| `AUTOMATION_PROFILE_PATH` | - | `C:\Users\<USERNAME>\AppData\Local\ChatAutomationProfile` | 自動化専用プロファイルの複製先 |
| `ALLOW_DEFAULT_PROFILE` | - | `0` | `1` でデフォルトプロファイルを直接使用（Chrome 135以前のみ） |
| `RESPONSE_TIMEOUT` | - | `60` | レスポンス完了待ちタイムアウト（秒） |
| `BROWSER_CHANNEL` | - | `chrome` | `chrome`（推奨）または `chromium` |
| `PROMPTS_FILE` | - | `prompts.txt` | プロンプト一覧ファイル |
| `OUTPUT_DIR` | - | `outputs` | レスポンス保存先ディレクトリ |

## ⚠️ Chrome 136以降の重要な注意（about:blank のまま固まる問題）

Chrome 136（2025年4月）以降、セキュリティ強化により **通常使用中のデフォルト
User Data ディレクトリへの自動化接続がブロック**されました。デフォルトプロファイルを
直接指定すると、ブラウザは起動するものの `about:blank` のまま何も表示されず固まります。

そのため本ツールは「既存プロファイルのログイン情報を**自動化専用ディレクトリに複製**して使う」
方式を採用しています。初回のみ以下のどちらかを実行してください:

```powershell
# 方法A（推奨）: 既存Chromeのログイン情報（Cookie等）を複製する
#   ※ 実行前に起動中のChromeをすべて終了すること（タスクトレイ常駐も含む）
python main.py --clone-profile

# 方法B: 空の自動化専用プロファイルでブラウザを開き、手動で一度ログインする
python main.py --login
```

複製先（既定: `C:\Users\<USERNAME>\AppData\Local\ChatAutomationProfile`）は
以後の実行で自動的に使われ、普段の Chrome とは独立しているため**併用も可能**です。
Cache などの巨大データはコピーされません（Cookie・ログイン情報・ストレージのみ）。

> Chrome 135以前を使っている場合のみ、`.env` に `ALLOW_DEFAULT_PROFILE=1` を
> 設定すればデフォルトプロファイルを従来どおり直接使えます。

## 使い方

### 0. 自動化用プロファイルの準備（初回のみ）

上記の「Chrome 136以降の重要な注意」を参照し、`--clone-profile` または
`--login` を一度実行してください。

### 1. セレクタの検出（初回のみ）

チャットUIの入力欄・送信ボタンなどのセレクタは `config.json` で定義します。
まず `--detect` モードで候補を調べます:

```powershell
python main.py --detect
```

ブラウザが開いてチャット画面が表示されたら、ターミナルで Enter を押すと
以下のカテゴリごとにセレクタ候補が列挙されます:

- テキスト入力欄 → `selectors.input`
- 送信ボタン → `selectors.send_button`
- ローディングインジケータ → `selectors.loading_indicator`
- メッセージ表示エリア → `selectors.response_messages`

候補の中から適切なものを選び、`config.json` を書き換えてください。
各項目は**配列**で、先頭から順に試行されます（属性つきセレクタが安定します）。

### 2. 一括実行

`prompts.txt` に 1 行 1 プロンプトで記載し（`#` 始まりはコメント）:

```powershell
python main.py
```

- 各レスポンスはコンソールに表示され、`outputs/001.txt`, `outputs/002.txt`, ... に連番保存されます
- エラーが発生したプロンプトはログ（コンソール + `run.log`）に記録し、
  該当の出力ファイルにエラー内容を書いた上で**次のプロンプトに進みます**

### 3. 単発実行

```powershell
python main.py -p "こんにちは、自己紹介してください"
```

## ストリーミング完了の検出方式

`config.json` の `completion.strategies` で指定した方式を併用し、
いずれかが成立した時点で完了とみなします:

| 方式 | 内容 |
| --- | --- |
| `send_button_enabled` | 送信ボタンが再度クリッカブルになった |
| `loading_hidden` | ローディングインジケータが消えた |
| `text_stable` | レスポンステキストが `text_stable_seconds` 秒間変化しない（フォールバック） |

タイムアウト（既定 60 秒）は `.env` の `RESPONSE_TIMEOUT` で変更できます。

## 送信方法の切り替え

`config.json` の `send_method` で切り替えます:

- `"click"` … 送信ボタンをクリック（既定。ボタンが見つからない場合は Enter にフォールバック）
- `"enter"` … 入力欄で Enter キーを押して送信

## ファイル構成

```
project/
├── main.py          # メインスクリプト
├── config.json      # セレクタ設定
├── .env.example     # 環境変数サンプル（.env にコピーして使用）
├── prompts.txt      # プロンプト一覧サンプル
├── requirements.txt # 依存ライブラリ
├── README.md
├── outputs/         # レスポンス保存先（自動生成）
└── run.log          # 実行ログ（自動生成）
```

## トラブルシューティング

| 症状 | 対処 |
| --- | --- |
| ブラウザが `about:blank` のまま固まる | Chrome 136以降の制限。`python main.py --clone-profile`（または `--login`）を実行して自動化専用プロファイルを作成する |
| `--clone-profile` でコピー失敗が出る | 起動中の Chrome をすべて終了（タスクトレイ常駐も含む）してから再実行 |
| 複製したのにログイン画面が出る | アプリがセッションをCookie以外に保存している可能性。開いたブラウザ上で一度手動ログインすれば以後は保持される |
| `Chromeプロファイルが使用中です` | 同じ自動化プロファイルを使う別プロセスが動いていないか確認して再実行 |
| `テキスト入力欄が見つかりません` | `--detect` で候補を確認し `config.json` の `selectors.input` を修正 |
| レスポンス完了がタイムアウトする | `RESPONSE_TIMEOUT` を延長、または `selectors.loading_indicator` / `selectors.send_button` を見直す |
| ログイン画面が表示される | 開いたブラウザ上で一度手動ログインすればプロファイルに保存され、次回以降は不要 |
| 取得テキストが途中で切れる/別要素になる | `selectors.response_messages` をアシスタント発言のみにマッチするセレクタへ絞り込む |
