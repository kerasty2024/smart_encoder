# Smart Encoder

[English](#smart-encoder-english) | [日本語](#smart-encoder-日本語版) | [简体中文](#smart-encoder-简体中文版)

---

## Smart Encoder (English)

Smart Encoder v2.0 automates AV1 (SVT-AV1) and Opus encoding using unified YAML profiles shared identically between `ab-av1` (v0.12+) and `ffmpeg`, with output integrity verification and atomic finalization.

### Key Features

- **Unified Profiles (`profiles.yaml` + `config.user.yaml`)**: Passes the same `preset`, `pix_fmt` (`yuv420p10le`), and `svtav1-params` (`tune=0`, `enable-overlays=1`, `scd=1`, `film-grain`, `lp`) to both `ab-av1 crf-search` and `ffmpeg`.
- **`ab-av1` v0.12 Integration**: Dynamically probes `ab-av1 crf-search --help`, supports `--stdout-format json` (NDJSON) with float CRF fallback parsing, and supports optional `--xpsnr` (`--min-xpsnr`).
- **Safe Output Pipeline**: Preserves VFR (`-fps_mode passthrough`), routes bitmap subtitles directly to `.mkv`, encodes to a sibling `.part.*` staging file, verifies stream/duration integrity via `ffprobe`, and atomically promotes with `Path.replace()` before archiving originals.
- **qBittorrent `.!qb` Cleanup**: Automatically strips lingering `.!qb` markers from completed filenames (including embedded `.!qb` and even with `--not-rename`), avoiding collisions and skipping locked downloads.
- **Fast Language Detection**: Reuses a cached `faster-whisper` model (`large-v3-turbo` on high-VRAM CUDA) with `model.detect_language()` on 16 kHz mono WAV segments, serialized across worker processes.
- **Resilient State & Logging**: Single-pass MD5/SHA256 hashing, atomic `.progress.yaml` / `combined_log.yaml` writes, cross-process locked appends for `cmd.txt` and `error.txt`, and dynamic `--target-dir` path resolution.

### Requirements

- Python **3.12+** managed with [`uv`](https://docs.astral.sh/uv/)
- [FFmpeg & ffprobe](https://ffmpeg.org/download.html) (in `PATH` or `paths.ffmpeg_dir` in `config.user.yaml`)
- [ab-av1](https://github.com/alexheretic/ab-av1/releases/) v0.12.0+ (for automatic CRF search)
- CUDA/cuDNN (optional, for GPU-accelerated `faster-whisper` language detection)

### Setup (`uv`)

```bash
git clone https://github.com/kerasty2024/smart_encoder.git
cd smart_encoder
uv sync
```

Copy `config.user.example.yaml` to `config.user.yaml` if you need custom `paths.ffmpeg_dir`, `paths.module_update_dir`, or local profile overrides.

### Usage

```bash
# Standard AV1 encode using the `anime` profile
uv run python -O main.py --profile anime --processes 2 --move-raw-file --not-rename

# Live-action profile targeting a specific directory with SVT-AV1 lp limit
uv run python -O main.py --profile live --target-dir "D:\Videos\Incoming" --processes 2 --lp 2 --move-raw-file

# Use ab-av1 XPSNR search instead of VMAF
uv run python -O main.py --profile anime --xpsnr --target-dir "D:\Videos\Anime"

# Manual CRF mode (skips ab-av1)
uv run python -O main.py --profile default --manual-mode --processes 1 --move-raw-file

# iPhone video / audio-only profiles (30 kbps video / 50 kbps Opus)
uv run python -O main.py --iphone-specific-task --processes 1
uv run python -O main.py --iphone-specific-task --audio-only --processes 5 --move-raw-file
```

#### Main CLI Flags

- `--profile <NAME>`: Profile from `profiles.yaml` / `config.user.yaml` (`default`, `anime`, `live`, `iphone_video`, `iphone_audio`).
- `--preset <INT>` / `--lp <0-6>` / `--vmaf <INT>`: Override profile values for both `ab-av1` and `ffmpeg`.
- `--xpsnr`: Use `ab-av1 --min-xpsnr` (with `--xpsnr-pix-format yuv420p` when available) instead of VMAF.
- `--processes <N>`: Worker process count (default: `4`).
- `--target-dir <PATH>`: Process a directory other than the current working directory.
- `--temp-work-dir <PATH>`: Scratch directory for `ab-av1` and temporary audio clips (e.g., RAM disk).
- `--move-raw-file`: Archive original files to `*_raw` after verified output promotion.
- `--not-rename`: Disable Hangul/whitespace filename cleanup (`.!qb` stripping still runs).
- `--allow-no-audio`: Allow encoding video files without matching audio streams.
- `--keep-mtime`: Copy source modification time to encoded outputs.
- `--manual-mode`: Skip `ab-av1` and use profile `manual_crf`.
- `--log-level <LEVEL>`: `TRACE`, `DEBUG`, `INFO`, `WARNING`, or `ERROR` (default: `INFO`).

### Development & Tests

```bash
uv run ruff check .
uv run pytest
```

### Configuration Files

- `profiles.yaml`: Built-in `default`, `anime`, `live`, `iphone_video`, and `iphone_audio` profiles.
- `config.user.yaml` (gitignored): Machine-local `paths` and profile overrides.
- `src/config/`: Common constants, `JobStatus` enum, and profile loader.

### Support via Sponsorship Platforms
- **GitHub Sponsors**: [https://github.com/sponsors/kerasty2024](https://github.com/sponsors/kerasty2024)
- **Buy Me a Coffee**: [https://buymeacoffee.com/kerasty](https://buymeacoffee.com/kerasty)

### Support with Cryptocurrency

| Cryptocurrency | Address                                                   | QR Code                                          |
|----------------|-----------------------------------------------------------|--------------------------------------------------|
| Bitcoin (BTC)  | bc1qn72yvftnuh7jgjnn9x848pzhhywasxmqt5c7wp                  | ![BTC QR Code](contents/crypto/BTC_QR.jpg)       |
| Ethereum (ETH) | 0x2175Ed9c75C14F113ab9cEaDc1890b2f87f40e78                  | ![ETH QR Code](contents/crypto/ETH_QR.jpg)       |
| Solana (SOL)   | 6Hc7erZqgreTVwCsTtNvsyzigN2oHJ4EgNGaLWtRWJ69                  | ![Solana QR Code](contents/crypto/Solana_QR.jpg) |

### License
MIT License. See [LICENSE](LICENSE) for details.

---

## Smart Encoder (日本語版)

Smart Encoder v2.0 は、`ab-av1`（v0.12+）と `ffmpeg` で同一の YAML プロファイル設定を共有し、出力検証とアトミック確定を備えた SVT-AV1 / Opus 自動エンコードツールです。

### 主な特徴

- **プロファイル一元化（`profiles.yaml` + `config.user.yaml`）**: `preset`・`pix_fmt`（`yuv420p10le`）・`svtav1-params`（`tune=0`・`enable-overlays=1`・`scd=1`・`film-grain`・`lp`）を `ab-av1` と `ffmpeg` の双方に同一指定します。
- **`ab-av1` v0.12 対応**: `--help` から利用可能なフラグを自動検出し、`--stdout-format json`（NDJSON）および小数 CRF テキスト出力の両方を解析します（任意で `--xpsnr` も利用可能）。
- **安全な出力確定**: `-fps_mode passthrough` で VFR を保持し、ビットマップ字幕は最初から `.mkv` を選択。同ボリュームの `.part.*` に出力し、`ffprobe` 検証後に `Path.replace()` で確定してから元ファイルを退避します。
- **qBittorrent `.!qb` 自動除去**: 完了後も `.!qb` が残ったファイル名（末尾・埋め込み両方、`--not-rename` 指定時でも実行）から `.!qb` を除去して処理します。衝突時は上書きせず警告し、ロック中ファイルは安全にスキップします。
- **高速な音声言語判定**: `faster-whisper` のモデル再利用（高 VRAM 環境は `large-v3-turbo`）と `model.detect_language()`、16 kHz モノラル WAV 抽出、プロセス間ロックにより高速・安定動作します。
- **堅牢な状態管理・ログ**: 1 パス MD5/SHA256 計算、`.progress.yaml` / `combined_log.yaml` のアトミック更新、`cmd.txt` / `error.txt` のロック付き追記、`--target-dir` の動的パス解決に対応。

### 要件

- Python **3.12+** および [`uv`](https://docs.astral.sh/uv/)
- [FFmpeg / ffprobe](https://ffmpeg.org/download.html)（PATH または `config.user.yaml` の `paths.ffmpeg_dir`）
- [ab-av1](https://github.com/alexheretic/ab-av1/releases/) v0.12.0+（自動 CRF 探索用）

### セットアップ（`uv`）

```bash
git clone https://github.com/kerasty2024/smart_encoder.git
cd smart_encoder
uv sync
```

必要に応じて `config.user.example.yaml` を `config.user.yaml` にコピーし、`paths.ffmpeg_dir` やプロファイル上書き値を設定します。

### 使用例

```bash
# アニメ向けプロファイルで自動 CRF エンコード
uv run python -O main.py --profile anime --processes 1 --allow-no-audio --move-raw-file --not-rename

# 実写向けプロファイル（ターゲットディレクトリ・lp 制限指定）
uv run python -O main.py --profile live --target-dir "D:\Videos\Incoming" --processes 2 --lp 2 --move-raw-file

# iPhone 動画 / 音声のみエンコード
uv run python -O main.py --iphone-specific-task --processes 1
uv run python -O main.py --iphone-specific-task --audio-only --processes 5 --move-raw-file
```

### テスト・静的解析

```bash
uv run ruff check .
uv run pytest
```

### スポンサーシップ / 暗号通貨サポート
- **GitHub Sponsors**: [https://github.com/sponsors/kerasty2024](https://github.com/sponsors/kerasty2024)
- **Buy Me a Coffee**: [https://buymeacoffee.com/kerasty](https://buymeacoffee.com/kerasty)

| 暗号通貨 | アドレス | QRコード |
|---|---|---|
| ビットコイン (BTC) | bc1qn72yvftnuh7jgjnn9x848pzhhywasxmqt5c7wp | ![BTC QRコード](contents/crypto/BTC_QR.jpg) |
| イーサリアム (ETH) | 0x2175Ed9c75C14F113ab9cEaDc1890b2f87f40e78 | ![ETH QRコード](contents/crypto/ETH_QR.jpg) |
| Solana (SOL) | 6Hc7erZqgreTVwCsTtNvsyzigN2oHJ4EgNGaLWtRWJ69 | ![Solana QRコード](contents/crypto/Solana_QR.jpg) |

### ライセンス
MIT License（詳細は [LICENSE](LICENSE) を参照）

---

## Smart Encoder (简体中文版)

Smart Encoder v2.0 是一款基于 `uv`、Python 3.12+、`ab-av1`（v0.12+）与 `ffmpeg` 的自动化 SVT-AV1 / Opus 编码工具。

### 核心特性

- **统一配置文件（`profiles.yaml` + `config.user.yaml`）**: `ab-av1` 与 `ffmpeg` 共享完全一致的 `preset`、`pix_fmt`（`yuv420p10le`）及 `svtav1-params`。
- **`ab-av1` v0.12 适配**: 动态检测 CLI 标志，支持 `--stdout-format json`（NDJSON）与小数 CRF 文本解析，可选 `--xpsnr`。
- **安全输出流程**: 使用 `-fps_mode passthrough` 保留 VFR；位图字幕直接输出 `.mkv`；先写入同盘 `.part.*` 临时文件，经 `ffprobe` 校验后原子重命名再归档源文件。
- **qBittorrent `.!qb` 清理**: 自动去除文件名中残留的 `.!qb`（含内嵌位置，且在 `--not-rename` 下仍生效），避免覆盖冲突并跳过锁定文件。
- **高速语言检测**: 缓存复用 `faster-whisper` 模型（高显存使用 `large-v3-turbo`）并调用 `model.detect_language()`，配合跨进程锁防止显存冲突。

### 环境与运行

```bash
uv sync
uv run python -O main.py --profile anime --processes 2 --move-raw-file --not-rename
uv run ruff check .
uv run pytest
```

### 赞助与许可证
- **GitHub Sponsors**: [https://github.com/sponsors/kerasty2024](https://github.com/sponsors/kerasty2024)
- **Buy Me a Coffee**: [https://buymeacoffee.com/kerasty](https://buymeacoffee.com/kerasty)
- MIT License — 详见 [LICENSE](LICENSE)。
