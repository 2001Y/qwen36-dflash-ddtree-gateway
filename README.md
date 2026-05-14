# Qwen3.6 35B-A3B Heretic + DFlash + DDTree Gateway

Apple Silicon Mac で、`TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit` を DFlash / DDTree 前提で使うための再現用リポジトリです。

このリポジトリは次を含みます。

- DFlash backend をオンデマンド起動し、未使用 30 分で停止する OpenAI 互換 gateway
- project-local cache 上の DFlash 対応 model を `/v1/models` に出し、request の `model` に応じて backend を切り替える gateway
- Codex の `/v1/responses` tools と OpenCode の `/v1/chat/completions` tools を DFlash backend 向けに変換する tool shim
- 現行の TheCluster + `z-lab/Qwen3.6-35B-A3B-DFlash` 標準設定
- download と memory load lifecycle を分離した `.models` 前提の運用設定
- 画像入力時だけ `mlx-community/Qwen3.6-35B-A3B-nvfp4` を起動し、VLM 要約を text agent へ渡す preprocessing route
- DDTree 実験実装のコピー
- ts-bench 比較で使ったスクリプト、ランキング、主要 summary artifact

モデル重み、Hugging Face キャッシュ、`.venv`、巨大な実行ログは含めません。gateway は download を責務にしません。モデル取得は明示的に `scripts/download-models.command` などで事前に行い、gateway/backend は `.models` に存在するモデルを memory load / unload するだけです。

## 結論

現時点の本命構成はこれです。

```text
TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit
+ z-lab/Qwen3.6-35B-A3B-DFlash
+ DDTree
```

ts-bench の有効比較では、`TheCluster + DDTree` が最も良い結果でした。

| 観点 | 最良 | 数値 |
| --- | --- | ---: |
| TOP_25 Score | `TheCluster + DDTree` | `7/25`, `28.0%` |
| Valid-only Score | `TheCluster + DDTree` | `7/10`, `70.0%` |
| 成功効率 | `TheCluster + DDTree` | `256.3s / success` |
| 平均速度 | `DFlash + TheCluster` | `149.0s / task` |

速度だけなら通常 DFlash が速い場面があります。ただし coding agent では「正解に到達すること」を優先するため、採用候補は `TheCluster + DDTree` です。

ベンチは「比較結果の取得」には成功しています。ただし TOP_25 全完走ではありません。`TheCluster + DDTree` は crash 前までの有効 10 exercise で `7/10` 成功し、TOP_25 Score としては `7/25 = 28.0%` です。`dnd-character` は Metal crash 系の infra failure として分離しています。

精度・速度・download 数の作り直し版は [bench/docs/rankings-accuracy-speed-downloads-20260513.md](bench/docs/rankings-accuracy-speed-downloads-20260513.md) を見てください。詳細な ts-bench 内訳は [bench/docs/tsbench-rankings-20260513.md](bench/docs/tsbench-rankings-20260513.md) に置いています。

Hugging Face download 数のランキングは [bench/docs/hf-download-rankings-20260513.md](bench/docs/hf-download-rankings-20260513.md) に置いています。今回の対象では `Youssofal/Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit` が最大で、`TheCluster` の約 `10.22x` です。ただし追加ベンチでは、download 数最大の `Youssofal` は `DDTree` で `23/25` まで有効通常結果を取り、`6/25` 成功に留まったため、`TheCluster + DDTree` を上回っていません。

## 必要なもの

- Apple Silicon Mac
- macOS
- Python 3.11 以上。検証時は Python 3.12 系
- `uv`
- Hugging Face アカウント。TheCluster を標準にする場合はログイン推奨
- 十分な SSD 空き容量

SSD は最低でも `60GB` 程度、現実的には `80GB` 以上空けることを推奨します。理由は、target model、DFlash draft、HF cache、実行 artifact、仮想環境が同時に必要になるためです。

メモリは大きいほど安定します。35B-A3B 4bit でも、長い context、prefix cache、DDTree 検証を重ねると unified memory と SSD swap の影響が出ます。

## セットアップ

```bash
git clone https://github.com/2001Y/qwen36-dflash-ddtree-gateway.git
cd qwen36-dflash-ddtree-gateway
cp .env.example .env
```

Hugging Face にログインします。

```bash
huggingface-cli login
```

HF ログインなしでまず試したい場合は、`Youssofal/Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit` を使えます。2026-05-13 時点の Hugging Face API では `private=false` / `gated=false` として確認しています。ただし大容量 Xet download なので、ログインなしだと rate limit や download speed で不利になる可能性があります。

```env
DFLASH_MODEL=Youssofal/Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit
DFLASH_DRAFT=z-lab/Qwen3.6-35B-A3B-DFlash
```

Youssofal でも 35B-A3B / MLX / 4bit / Heretic 系なので、同じ DFlash draft を明示して DFlash / DDTree 経路で起動できます。ただし手元ベンチでは `DFlash + Youssofal` は `4/25`、`DDTree + Youssofal` は `23/25` まで有効で `6/25` 成功です。TOP_25 枠は分類完了済みで、総合採用判断ではまだ TheCluster を上位にしています。

仮想環境を作り、DFlash と DDTree 実験実装を入れます。

```bash
uv venv .venv --python python3.12
source .venv/bin/activate
uv pip install -U pip
uv pip install -U "git+https://github.com/bstnxbt/dflash-mlx@20d68db3b3c0ae3dd6d3a2f0d3c10b2344ee514e" huggingface_hub fastapi uvicorn mlx-vlm
uv pip install -e bench/ddtree-mlx
```

2026-05-13 の検証では、`dflash-mlx` 最新 commit `90ec8d4d901b90e434a743a8ee83b6823cf10a42` で DDTree 経路の callback signature 回帰に当たったため、既存成功 commit に固定しています。

`uv` がない場合は先に入れてください。

```bash
brew install uv
```

## モデルを事前取得する

モデル保存先は project-local の `.models/huggingface` です。標準 `.env` では次を使います。

```env
DFLASH_MODELS_DIR=.models
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1
```

download は gateway の責務ではありません。取得するときだけ offline 変数を外した専用スクリプトを使います。

```bash
./scripts/download-models.command
```

VLM preprocessing も使う場合は、`nvfp4` model も事前取得します。

```bash
DFLASH_DOWNLOAD_VLM=1 ./scripts/download-models.command
```

既に別場所へ HF cache を持っている場合は、次のような構造で `.models/huggingface/hub` に移してください。

```text
.models/huggingface/hub/models--TheCluster--Qwen3.6-35B-A3B-Heretic-MLX-4bit
.models/huggingface/hub/models--Youssofal--Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit
.models/huggingface/hub/models--z-lab--Qwen3.6-35B-A3B-DFlash
.models/huggingface/hub/models--mlx-community--Qwen3.6-35B-A3B-nvfp4
```

## DFlash gateway を起動する

通常はこちらを使います。

```bash
./scripts/start-dflash-gateway.command
```

gateway は `http://127.0.0.1:8000` で待ち受けます。backend は最初の生成リクエスト時に `http://127.0.0.1:8001` で起動されます。

`GET /v1/models` は backend を起動せず、ローカル Hugging Face cache に存在する DFlash 対応 target model を返します。標準では次のような Qwen3.6 35B-A3B target を検出し、同じ draft `z-lab/Qwen3.6-35B-A3B-DFlash` に紐づけます。

```text
TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit
Youssofal/Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit
```

Jan や OpenAI 互換クライアントで model を切り替えると、gateway は request body の `model` を読み、現在の backend が別 model なら停止してから指定 model で起動し直します。DFlash backend 自体は 1 process 1 target/draft なので、この切替は gateway 側で管理します。

Coding agent tools も gateway 側で変換します。

- Codex: `/v1/responses` の `tools` を圧縮 system prompt に変換し、backend 出力を Responses API の `function_call` / `custom_tool_call` item に戻します。
- OpenCode: `/v1/chat/completions` の `tools` を同様に変換し、backend 出力を Chat Completions の `message.tool_calls` または streaming `chat.completion.chunk` に戻します。
- OpenCode `1.2.20` では `69` tools を含む request で `bash` tool の `pwd` 実行と最終 `OK` 応答まで確認済みです。

```text
client
  -> http://127.0.0.1:8000/v1/chat/completions
  -> dflash_gateway.py
  -> internal backend launcher
  -> .venv/bin/dflash serve
  -> dflash-mlx backend on 127.0.0.1:8001
```

最初の 1 回は、memory load で長く待ちます。gateway は backend が `/v1/models` を返すまで待ってから request を転送します。モデルが `.models` に存在しない場合は backend 起動が失敗します。gateway はそこで暗黙 download しません。

MLX は Metal GPU を使うため、macOS の通常ユーザーセッションから起動してください。headless / sandboxed な実行環境から backend を起動すると `No Metal device available` で失敗することがあります。

OpenAI 互換クライアントには次を設定します。

```text
Base URL: http://127.0.0.1:8000/v1
API Key: dummy
Model: TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit
```

Codex CLI の provider 例:

```toml
[model_providers.dflash-qwen]
name = "DFlash Qwen3.6"
base_url = "http://127.0.0.1:8000/v1"
wire_api = "responses"
env_key = "DFLASH_API_KEY"

[profiles.dflash-qwen]
model = "TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit"
model_provider = "dflash-qwen"
```

Codex / Responses API の tool call は gateway が shim します。`tools` は Qwen 用の短い catalog prompt に圧縮され、backend が返す JSON 風 tool call は Responses API の `function_call` item に戻されます。大きな Codex tool schema で backend が落ちないよう、標準では次の cap を使います。

```env
DFLASH_GATEWAY_TOOL_PROMPT_CHARS=12000
DFLASH_GATEWAY_TOOL_DESCRIPTION_CHARS=180
DFLASH_GATEWAY_TOOL_MAX_TOKENS=1024
```

この shim は local/offline tool workflow を動かすための互換層です。Codex の full tool context は 300KB を超えることがあり、クラウド Codex と同じ速度や安定性は期待しないでください。

OpenCode の provider 例:

```jsonc
{
  "provider": {
    "dflash-qwen": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "DFlash Qwen3.6",
      "options": {
        "baseURL": "http://127.0.0.1:8000/v1"
      },
      "models": {
        "TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit": {
          "name": "TheCluster Qwen3.6 35B A3B Heretic MLX 4bit"
        },
        "Youssofal/Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit": {
          "name": "Youssofal Qwen3.6 35B A3B Abliterated Heretic MLX 4bit"
        }
      }
    }
  }
}
```

疎通確認:

```bash
curl -s http://127.0.0.1:8000/v1/models
```

生成確認:

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit",
    "messages": [{"role": "user", "content": "Return exactly OK"}],
    "max_tokens": 8,
    "temperature": 0
  }'
```

## 自動停止条件

`DFLASH_GATEWAY_IDLE_SECONDS=1800` が標準です。最後に `/v1/*` の生成系リクエストを転送してから 30 分間アクセスがなければ、gateway が backend process group に `SIGTERM` を送り、必要なら `SIGKILL` します。

TheCluster の手元実測では、local cache 済みの backend 起動は約 `9.1s`、最小 API リクエスト全体は約 `13.5s` でした。保持中は `mlx_active` が約 `20GB` になります。メモリ圧迫が問題ない運用では、ロードを繰り返すより 30 分ほど保持する方が体感と電力面のバランスが良いです。RAM をすぐ戻したい場合だけ、`.env` で `DFLASH_GATEWAY_IDLE_SECONDS=30` などに下げてください。

手動停止:

```bash
curl -X POST 'http://127.0.0.1:8000/gateway/stop?force=1'
```

状態確認:

```bash
curl -s http://127.0.0.1:8000/gateway/metrics
```

ログ:

```text
.artifacts/dflash/gateway/events.jsonl
.artifacts/dflash/gateway/backend.log
```

## 画像入力 / VLM preprocessing

この gateway は、DFlash/DDTree backend 自体を multimodal 化しません。画像が入った request だけ `mlx-vlm` を別プロセスで起動し、`mlx-community/Qwen3.6-35B-A3B-nvfp4` で画像を coding/tool agent 向けの構造化テキストへ変換します。その summary を user message として追加し、最終推論は TheCluster + DFlash/DDTree の text agent に渡します。

```text
image request
  -> dflash_gateway.py
  -> vlm_image_summarizer.py
  -> mlx-community/Qwen3.6-35B-A3B-nvfp4
  -> vision summary
  -> TheCluster + DFlash backend
```

VLM model は download しないと動きません。gateway は暗黙 download せず、未取得なら `424` で失敗します。

```bash
DFLASH_DOWNLOAD_VLM=1 ./scripts/download-models.command
```

テスト用の Responses API request 例:

```bash
curl -s http://127.0.0.1:8000/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit",
    "input": [{
      "role": "user",
      "content": [
        {"type": "input_text", "text": "この画像のエラーを読んで、原因を短く説明して"},
        {"type": "input_image", "image_url": "data:image/png;base64,..."}
      ]
    }],
    "max_output_tokens": 512,
    "temperature": 0
  }'
```

2026-05-14 の実機確認では、`data:image/png;base64` の小さい PNG から `Return exactly OK` を読ませる request が成功しました。初回は VLM preprocessing が `68.5s`、DFlash backend cold start を含む request 全体が `107.2s` でした。

## DDTree server を起動する

DDTree 実験経路を直接試す場合はこちらを使います。

```bash
./scripts/start-ddtree-server.command
```

endpoint は標準で `http://127.0.0.1:8216/v1` です。

```bash
curl -s http://127.0.0.1:8216/health
```

```bash
curl -s http://127.0.0.1:8216/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "TheCluster/Qwen3.6-35B-A3B-Heretic-MLX-4bit",
    "messages": [{"role": "user", "content": "Return exactly OK"}],
    "max_tokens": 8,
    "temperature": 0,
    "tree_budget": 4
  }'
```

## 現行標準設定

coding agent 向けの標準候補です。

```text
DFLASH_PROFILE=balanced
DFLASH_MAX_CTX=24000
DFLASH_PREFILL_STEP_SIZE=4096
DFLASH_PREFIX_CACHE_MAX_ENTRIES=4
DFLASH_PREFIX_CACHE_MAX_BYTES=8589934592
DFLASH_PREFIX_CACHE_L2=0
DDTREE_TREE_BUDGET=4
```

L2 prefix cache は SSD 空き容量が十分ある場合だけ有効化します。

```text
DFLASH_PREFIX_CACHE_L2=1
DFLASH_PREFIX_CACHE_L2_MAX_BYTES=53687091200
```

ただし 2026-05-13 時点の検証マシンは空き容量が厳しかったため、標準は L1 のみです。

## ベンチフォルダ

[bench](bench) に、今回の検証で使ったものを入れています。

- [bench/workspace-files](bench/workspace-files): 元ワークスペースからコピーした起動スクリプトと ts-bench matrix runner
- [bench/ddtree-mlx](bench/ddtree-mlx): このマシンで手を入れた DDTree 実験実装
- [bench/docs](bench/docs): ts-bench ランキング
- [bench/docs/rankings-accuracy-speed-downloads-20260513.md](bench/docs/rankings-accuracy-speed-downloads-20260513.md): 精度・速度・download 数の統合ランキング
- [bench/docs/hf-download-rankings-20260513.md](bench/docs/hf-download-rankings-20260513.md): 対象モデルの Hugging Face download 数ランキング
- [bench/artifacts](bench/artifacts): 主要 `summary.json`

巨大な `results.jsonl`、model cache、`.venv`、`.uv-cache` は含めていません。

ベンチの状態は次の扱いです。

- 実行基盤: ts-bench matrix の実行と summary artifact の取得には成功
- 完走状態: TOP_25 を完全完走した組み合わせはなし
- 主結果: `TheCluster + DDTree` が有効 10 exercise で `7/10` 成功
- 参考結果: `DFlash + Youssofal` は `12/25` まで有効、`4/25` 成功
- 参考結果: `DDTree + Youssofal` は `23/25` まで有効、`6/25` 成功。TOP_25 枠は分類完了

## 注意点

- DDTree は DFlash の代替ではありません。今回の `DDTree + TheCluster` は、TheCluster target と DFlash draft を使い、その上に DDTree 検証木を載せる構成です。
- `Youssofal/Qwen3.6-35B-A3B-Abliterated-Heretic-MLX-4bit` は HF ログインなしで試せる代替候補です。ただし本リポジトリの第一候補は、手元 ts-bench で最良だった TheCluster です。
- `GET /v1/models` は標準では backend を起動せず、静的な model list を返します。生成リクエストで backend を起動します。
- `dnd-character` は DFlash / DDTree とも Metal crash 系の infra failure を再現しました。通常の不正解とは分けて扱っています。
- `Youssofal` は download 数では最大ですが、現時点の ts-bench では TheCluster を上回っていません。
- oMLX は使っていません。DFlash 実験では `dflash-mlx` 直結のほうが制御しやすいためです。
