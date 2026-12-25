# HOA-minutes

**AI-assisted minutes and organizational knowledge for homeowner associations (HOAs).**

マンション・団地管理組合の会議を、録音から議事録の作成・修正・正式版保管まで一元管理するセルフホスト型システムです。組合ごとに独立したデータを保持し、規約・細則・過去の議事録・用語辞書を参照して会議を記録します。

**Status: v0.1.0 MVP / 実証実験版。** 本番運用前に実際の音声、AI API、OMVの稼働・セキュリティ・バックアップを検証してください。公開リポジトリはアプリのコードのみです。会議音声、組合の文書、APIキー、実データは決してコミットしないでください。

## 特徴 / Features

- 会議予定の事前登録、委員会・名簿、出席者・オブザーバー、自由メモ
- 1会議1音声ファイル（対応形式 MP3/M4A/WAV/FLAC等、デフォルト300 MB・240分まで）
- Webからの規約・細則・資料（PDF、DOCX、TXT、MD）と用語辞書登録
- SQLiteによる永続キューと独立した非同期ワーカー。音声は5分ずつ内部変換・分割、文字起こし済み区間は保存して再利用
- **Grill-me**: AIから重要度順の確認質問。まず最大10問を表示し、残りも展開可。回答、自由指示、人間による編集をAI再生成に利用
- 人間の手動編集、全版の保持、正式版の確定・提出、訂正版の起票、Markdown・Wordダウンロード
- 正式版議事録は他の会議の参照候補となり、組合の知識を蓄積
- ログイン、管理者・編集者権限、簡易監査履歴、処理時間・トークン・推定API料金の記録
- 音声を登録せず既存の文字起こしを入力することも可能

AIによる推測を正式な決定事項として記録しないことを重視します。AI出力は必ず人間が検証してから確定してください。

## Architecture

```text
Browser (private) --> FastAPI web --> SQLite + local file storage
                                     |
                               persistent job queue
                                     |
                             separate Python worker
                            /                     \
                 speech-to-text                 minutes + Grill-me
           OpenAI or custom command        OpenAI Responses API
                                    |
                      immutable official versions
                                    |
                   future: resident Q&A / MCP / publishing
```

1組合につき1インスタンス。現時点では組合横断のマルチテナントSaaSではありません。

## OMVへのインストール（Docker Compose推奨）

OMVにログインしたターミナルで実行します。Docker Engine/Compose v2、外向きインターネット接続、Gitが必要です。実データはDockerの永続ボリューム、または指定したOMV上の専用ディレクトリに置きます。

```bash
mkdir -p ~/apps
cd ~/apps
git clone https://github.com/konnai36/HOA-minutes.git
cd HOA-minutes
cp .env.example .env
chmod 600 .env
vi .env
```

必須設定:

- `HOA_ADMIN_USER` と `HOA_ADMIN_PASSWORD`（12文字以上、固有のもの。初回DB作成時にユーザー登録）
- `HOA_ORGANIZATION`（組合名）
- 実AI処理を行う場合は `OPENAI_API_KEY`（OpenAI APIの別課金。会議情報を送信してよいことを事前に確認）
- OMVの共有ディスクにデータを置きたい場合は `HOA_STORAGE_PATH` に専用の絶対パスを設定。先に管理者がディレクトリを作成し、UID/GID 10001のコンテナユーザーが読み書きできるようにする。既存の共有フォルダ全体をマウントしない。

```bash
bash deploy.sh
docker compose logs --tail=50 web worker
curl -f http://127.0.0.1:8787/healthz
```

既定はOMVの localhost:8787 のみで待受。検証時は手元PCのSSHトンネルからブラウザで利用できます。

```bash
ssh -L 8787:127.0.0.1:8787 root@omv
# 手元PCのブラウザで http://127.0.0.1:8787
```

実運用時はTLS付きリバースプロキシまたは認証付きCloudflare Tunnelを別途構成し、`HOA_COOKIE_SECURE=1` を設定してください。外部へ直接ポート公開することは推奨しません。長時間アップロードに合わせてプロキシのアップロード容量・タイムアウトも設定します。プレビューサイトは不要です。

### 更新

```bash
cd ~/apps/HOA-minutes
git pull --ff-only
bash deploy.sh
```

更新前に録音処理が完了していることを確認し、DBとファイルのバックアップを取ってください。Composeプロジェクト名・保存先は変更しないでください。`docker compose down -v` はデータを消す可能性があるため使用しないでください。

### 開発時のネイティブ起動（Python 3.12 / ffmpeg）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export HOA_DATA_DIR="$PWD/data"
export HOA_ADMIN_PASSWORD='replace-with-a-long-unique-password'
# APIキーは安全なシェル環境から設定し、コマンド履歴やGitに保存しない
uvicorn app:app --host 127.0.0.1 --port 8787
# 別端末（同じ環境変数・仮想環境）で python worker.py
```

## AI・処理費用

既定: `gpt-transcribe` ($0.0045/分)、`gpt-6.1-terra` (入力$1/百万token、出力$5/百万token)。2026-12-25の公開価格を初期値とする推定であり、選択モデルと契約条件に合わせて .env 内で設定し直すこと。モデルの利用可否も自身のAPIプロジェクトで確認してください。

- 2時間の音声: 文字起こし推定 $0.54。議事録生成費用は入力・出力tokenに依存。
- `HOA_JOB_BUDGET_USD` で新規API処理の見積額を毎回確認します（MVPのソフトガード）。API側の予算制限も併用してください。失敗時に未記録の課金やサービス料金の変更、外部処理費用を把握できない場合があり、厳密な上限保証ではありません。
- ワーカーは自動リトライしません。途中の文字起こしは保存し、手動で再実行。実時間は録音長、通信、モデル、サーバー性能次第であり、1時間以内を保証するものではありません。
- 文字起こしの固有語ヒントは会議名と登録用語の一部。議事録生成では辞書の読み・備考、資料の関連候補を渡します。資料検索はMVPの簡易キーワード検索で、全文の精密検索やOCRとは異なります。
- OpenAI API /responses は store=false で呼び出し、個別の保存条件についてはサービス契約を確認してください。
- 音声範囲は5分単位で表示。正確な話者識別・単語時刻・複数同時録音の統合は将来実装です。

公式資料:
- https://developers.openai.com/api/docs/guides/speech-to-text
- https://developers.openai.com/api/docs/models/gpt-transcribe
- https://developers.openai.com/api/docs/models/gpt-6.1-terra
- https://developers.openai.com/api/docs/guides/your-data

### GPU / 外部リソース

`HOA_TRANSCRIBE_COMMAND` に信頼済みアダプタのJSON引数配列を設定すると、5分の音声ファイルのパスを末尾引数として実行し、標準出力のUTF-8テキストを原文として取り込みます。例:

```text
HOA_TRANSCRIBE_COMMAND=["python","/opt/whisper_adapter.py"]
```

アダプタは利用者がインストール・設定する必要があります。GPU本艦のWhisperサービス、SSHによる処理依頼、ローカルWhisperなどに接続できます。アプリ自体はOMVに残し、外部リソースへデータを送る際はアクセス認証、暗号化、削除・保管方針を定めます。GPUアダプタや外部サービスはこの版に同梱・構築していません。別ホストからSQLiteを直接NFS/SMB経由で共有する運用は避けます。

## 検証

```bash
python -m unittest discover -s tests -v
```

ネットワーク不要のテストでは、合成の会議テキストと模擬API応答を用いるため、実データや実API課金は発生しません。ログイン、CSRF、会議・資料・辞書登録、AIキュー、Grill-me回答・再生成、版確定・訂正・Word出力、権限を検証します。実音声/API、OMV上での実測、1時間SLO、話者特定精度は別途評価してください。

## データ保護・制約

- このMVPでは全編集者が同一組合内の全会議・資料を閲覧できます。委員会別権限、強制パスワード変更、削除・保存期間、ユーザー停止UI・SSOは今後整備。
- 正式版はアプリから上書き不可。訂正は新しい版として保持。DB管理者による直接書換えを防ぐ改ざん耐性は未提供。
- 提出はアプリ内の正式版登録です。外部への通知・ホームページ公開は未実装。
- 録音ファイル、DB（WAL含む）、登録文書をセットでバックアップ。ワーカーとWebを停止し、整合した状態のスナップショットを安全な保存先に取得してください。復元試験も必要。
- 公開リポジトリには個人情報、住民名簿、組合文書、秘密鍵、APIキーや `.env` を置かないこと。
- 本番前にアップロード制限、セキュリティレビュー、ログ監視、脆弱性対応、TLSと利用権限を整備してください。ライセンスは所有者と相談して決定予定です。

## Roadmap

1. MVP 実音声検証と費用/速度/精度ベンチマーク
2. 話者特定、辞書への学習フィードバック、議事録テンプレート、精密な文書検索
3. 承認・差し戻しの多段ワークフロー、決定事項・タスク追跡
4. 複数録音機の音声同期・統合、GPUバックエンド
5. 住民向け質問箱（公開承認済み資料のみを独立索引、根拠提示）、MCP連携、ホームページ公開

公開用の資料と内部用資料を分離して、住民向け機能から未承認の議事録や元録音が漏れない設計を採用する予定です。
