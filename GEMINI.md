# GEMINI.md (Repository Local Instructions: flac_analyzer_forwin)

## 1. グローバル設定の参照
作業開始時は、まずユーザーグローバルの `C:\Users\letwir\.gemini\GEMINI.md`（存在する場合）のルールおよび指示を参照・遵守すること。

## 2. 現在のアクティブ引継書・実装計画
本リポジトリ（特に `v2.1` ブランチ）での作業時は、以下の引継書と Issue 計画を必ず最初に確認して現在地と方針を把握すること。

- **引継書（最優先参照）:** `docs/HANDOVER_v2.1_harmonics.md`
- **実装計画（大・中・小目標）:** `issues.md`（`## v2.1 和声情報量・楽曲構造・ソロ検出ロードマップ`）

## 3. 作業・チェックポイント運用ルール
- 作業ブランチは **`v2.1`** を使用する。
- **中目標（H1〜H5）の完了ごと**に、以下を実施していつでも再開できる状態を維持する：
  1. テスト通過確認
  2. `issues.md` と `docs/HANDOVER_v2.1_harmonics.md` の進捗更新
  3. `llm-memory` への進捗・決定事項インジェスト
  4. `v2.1` ブランチへのコミット & `git push`
