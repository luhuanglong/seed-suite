# SEED Suite

模組化 AI 連續性與確定性計算套件。核心主張：換工具、換模型、換時間，上下文、偏好、專案狀態與已驗證知識不該遺失；它們應該能被打包成可攜帶、可重播、可逐位元組驗證的種子。

## 哲學

> **生成是生產，驗證是選擇，記憶是遺傳，改善是演化。**

- 生成可以失敗，驗證不可跳過。
- 致命錯誤一票否決，不以平均分數抵銷。
- 推測不當事實；未經作者／使用者確認的內容只標 `candidate`，不寫入正史（canon）。
- 零外部依賴、離線可用、確定性且可驗證，優先於功能堆疊。

## 模組

| 模組 | 說明 | 狀態 |
|---|---|---|
| [`wave-lc/`](wave-lc/) | SEED-WAVE-LC：波動式無損壓縮與種子儲存容器（`.swlc`）。零依賴、隨處可跑、自帶驗證（全檔＋單塊 SHA-256、fail-closed 損毀攔截）、局部區段讀取、原子寫入；`pack --sfx` 產出自我解壓縮種子，單一 `.py` 合一解壓程式碼與容器資料，`python3 檔案.py` 直接還原。 | v0.1 P0-RC2，selftest（含 SFX）與真實檔案基準通過 |
| [`novel-writing/`](novel-writing/) | SEED 小說協作與一致性驗證技能。七種任務模式、檢查點 0–5、draft／canon／branch 分離、伏筆與時間線檢查、跨作品互連分級。 | v2.2.0，15 項測試通過 |

規劃中（尚未開源）：跨 AI 連續性遷移（種子包＋衝突表＋驗證報告）、SEED-EDU 自我演化知識教育系統，以及其餘 S.E.E.D. 模組（Seed-84、SEED-N1、SEED-QSTRING、SEED-CART、SEED-BANK、SEED-AR Legacy Bridge）。

## 快速開始

```sh
# WAVE-LC：打包、驗證、還原、局部讀取、自測
python3 wave-lc/seed_wave_lc.py selftest
python3 wave-lc/seed_wave_lc.py pack <input> <output.swlc>
python3 wave-lc/seed_wave_lc.py verify <output.swlc>
python3 wave-lc/seed_wave_lc.py unpack <output.swlc> <restored>
# 自我解壓縮種子：單一 .py 帶著走，對方 python3 檔案.py 直接還原
python3 wave-lc/seed_wave_lc.py pack --sfx <input> <output.py>
python3 <output.py>          # 還原；另支援 verify / inspect / read
```

小說協作技能見 [`novel-writing/SKILL.md`](novel-writing/SKILL.md)；驗證腳本零依賴：

```sh
python3 novel-writing/scripts/validate_state.py <state.json>
python3 novel-writing/scripts/check_chapter.py <chapter.md>
```

## 誠實定位

- WAVE-LC 的壓縮率約為 gzip（DEFLATE）水準，不宣稱勝過通用壓縮工具；價值在容器完整性、損毀攔截與局部讀取。數據見 [`wave-lc/BENCHMARK.md`](wave-lc/BENCHMARK.md)。
- novel-writing 是協作與驗證流程，不是全自動代筆器：**作者決定故事的命運，AI 負責維護故事的完整性。**

## 授權

MIT，見 [LICENSE](LICENSE)。作者：楊無邪（呂凰龍）。
