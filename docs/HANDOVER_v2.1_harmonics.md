# 引継書: v2.1 和声情報量・楽曲構造・ソロ検出 (`goal:v2.1-harmonics`)

- **対象ブランチ:** `v2.1`
- **親計画:** [issues.md](../issues.md)（`## v2.1 和声情報量・楽曲構造・ソロ検出ロードマップ`）
- **最終更新:** 2026-12-13
- **現在ステータス:** **v2.1 (H1〜H5) + v2.2 (H6: 拡張和声・ステレオ音場・本番配線・`schema_versions.toml` SSOT化・Preflight/Hash重複/v1移行/`analyzer_queue_length`修正・新規ライブメトリクスダッシュボード＆CLI整合) 完了**

---

## 1. 確定した設計方針

1. **DB 新カラム:** `raw.library_flac.harmonics`（`JSONB`, **デフォルト `NULL`**）
   - `raw.library_flac_history` にも同カラムを追加し、`archive_library_flac_history()` トリガーに差分判定を追加する。
   - `WHERE harmonics IS NULL` で v2.1 以前の未解析レコードを判定し、全機能実装完了後に本番再解析を行う。
2. **Harmonic Surprise モデル:** **IDyOM 型（ハイブリッド）**
   - DB には **Local（曲内 STM）**、**Prior（事前コーパス LTM）**、**IDyOM（統合値）** のすべてを保存する（拍別および曲全体サマリ）。
   - FLAC タグ（`HARMONIC_SURPRISE`）には **IDyOM 統合値** を焼き込む。
3. **Tonnetz 6次元座標の扱い:**
   - 既存 `features` JSON の `TonnetzFeatures` に **`seq_6d`（`6 × 32`）** を追加（LLM・詳細解析用、既存 `seq` 1Dノルムは後方互換維持）。
   - `harmonics` 側には人間・タグ・SQL 向けに距離へ潰した `tonal_tension`（主調からの距離）と `tonal_momentum`（隣接拍の移動距離）を格納する。
4. **楽曲構造・ソロ検出:**
   - 既存 `analyzer/structure_ssm.py` を拡張し、ビート同期 SSM から **メロ・サビの切り替わりタイミング（`sections`）** を抽出。
   - Demucs ステム（`vocals` 無音区間 × 楽器ステム突出度）から **ソロパート区間（`solos`）** を検出。

---

## 2. `raw.library_flac.harmonics` JSONB スキーマ案 (`schema_version: "1.0"`)

```json
{
  "schema_version": "1.0",
  "source": "other+bass",
  "summary": {
    "harmonic_surprise_idyom": 2.41,
    "harmonic_surprise_local": 1.95,
    "harmonic_surprise_prior": 2.88,
    "harmonic_surprise_std": 0.94,
    "harmonic_surprise_max": 5.12,
    "harmonic_surprise_contrast": 1.42,
    "harmonic_uncertainty": 2.10,
    "harmonic_entropy": 2.74,
    "harmonic_rhythm": 0.48,
    "modal_mixture_rate": 0.14,
    "modulation_density": 0.32,
    "loop_coverage": 0.68,
    "chord_vocab_size": 11,
    "chord_ttr": 0.22,
    "tonic_ratio": 0.42,
    "subdominant_ratio": 0.28,
    "dominant_ratio": 0.21,
    "authentic_cadence_rate": 0.15,
    "deceptive_cadence_rate": 0.04,
    "tonal_tension_mean": 0.34,
    "tonal_momentum_mean": 0.18,
    "voice_leading_proxy": 0.72,
    "melodic_ic": 2.15
  },
  "beat_chords": [
    {
      "beat": 0,
      "time_sec": 0.48,
      "chord": "C",
      "roman": "I",
      "local_key": "C:maj",
      "conf": 0.87,
      "surprise_local": 1.20,
      "surprise_prior": 2.10,
      "surprise_idyom": 1.65,
      "uncertainty": 1.90,
      "tonal_tension": 0.12,
      "tonal_momentum": 0.00
    }
  ],
  "sections": [
    {"label": "intro",  "start_beat": 0,  "end_beat": 16, "start_sec": 0.0,  "end_sec": 7.8},
    {"label": "verse",  "start_beat": 16, "end_beat": 48, "start_sec": 7.8,  "end_sec": 23.4},
    {"label": "chorus", "start_beat": 48, "end_beat": 80, "start_sec": 23.4, "end_sec": 39.0}
  ],
  "solos": [
    {"start_beat": 112, "end_beat": 144, "start_sec": 54.6, "end_sec": 70.2, "lead_stem": "other", "prominence": 1.45}
  ]
}
```

---

## 3. FLAC タグ（VorbisComment）焼き込み候補

| タグ名 | 値元 (`harmonics.summary`) | 備考 |
| :--- | :--- | :--- |
| `HARMONIC_SURPRISE` | `harmonic_surprise_idyom` | IDyOM 統合平均 [bits] |
| `HARMONIC_SURPRISE_STD` | `harmonic_surprise_std` | 意外性の緩急・分散 |
| `HARMONIC_ENTROPY` | `harmonic_entropy` | 和音分布エントロピー [bits] |
| `HARMONIC_RHYTHM` | `harmonic_rhythm` | 拍あたりコード変化率 |
| `MODAL_MIXTURE_RATE` | `modal_mixture_rate` | 非ダイアトニック／借用和音率 |
| `MODULATION_DENSITY` | `modulation_density` | 転調頻度 |
| `LOOP_COVERAGE` | `loop_coverage` | コード列反復占有率 |
| `TONAL_TENSION` | `tonal_tension_mean` | 主調からの Tonnetz 緊張度平均 |
| `MELODIC_IC` | `melodic_ic` | 旋律情報量（ボーカル曲のみ） |
| `VOICE_LEADING` | `voice_leading_proxy` | 声部独立性・滑らかさ代理指標 |

---

## 4. 進捗チェックリスト（中目標単位）

- [x] **H1:** ビート同期コード推定基盤 & 6D Tonnetz 時系列 (`seq_6d`)
- [x] **H2:** 和声情報量（IDyOM）& 和声複雑度指標群
- [x] **H3:** 楽曲構造（メロ・サビ境界）& ソロ区間検出
- [x] **H4:** 旋律情報量（Melodic IC）& 声部進行代理指標（Voice Leading）
- [x] **H5:** DB スキーマ（`harmonics`）・`ingester.py`・`flac_tagger.py` 統合
- [x] **H6 (v2.2):** 旧32点補間バグ修正・133状態拡張和声・残差テンション・分数コード・半拍経過和音・短期トニサイゼーション・多オクターブボイシング・セクション要約・ゼロSHMステレオ音場7指標・Go/Python 本番完全配線・`schema_versions.toml` SSOT化・v2.2 Preflight/Hash重複/v1ハッシュ移行/`analyzer_queue_length`修正・CLI/ダッシュボード整備

---

## 5. 中目標ごとのチェックポイント & 再開手順

### 中目標完了時に必ず実施すること
1. 対象モジュールの `pytest` 通過を確認する。
2. `issues.md` と本引継書（`docs/HANDOVER_v2.1_harmonics.md`）のチェックボックスと「現在ステータス」を更新する。
3. **`llm-memory`** に完了した中目標の要約・決定事項・変更ファイルをインジェストする。
4. **`git push origin v2.1`** を実行する（ユーザー承認方針に従い中目標ごとに push）。

### 新規セッションでの再開手順
1. `git checkout v2.1` と `git status` で作業ブランチを確認する。
2. 本引継書と `issues.md` の `goal:v2.1-harmonics` セクションを読み、未完了の最初の中目標（H1〜H5）から再開する。
3. 必要に応じて `llm-memory` から直近の `v2.1-harmonics` 記憶を検索して文脈を復元する。
