# SEED-WAVE-LC

波動式無損資料壓縮與種子儲存技術 — v0.1（P0-RC2）單檔參考實作，零外部依賴（僅 Python 標準庫）。

## 它做什麼

把檔案打包成 `.swlc` 種子容器：

- **容器格式**：檔頭 24B、JSON Manifest、區塊標頭 48B、索引 16B/項、尾端 40B。
- **編碼器競選**：RAW、DEFLATE（zlib level 9）、REPEAT 週期模板（1–256B），寫入時實際解碼並逐位元組比對候選結果，選最小且正確者。
- **完整性**：全檔 SHA-256＋單塊原始 SHA-256；讀取時強制校驗魔數、保留欄位、邊界溢位與資源上限。
- **Fail-closed**：損毀或異常一律拒絕，不猜測、不部分還原。
- **原子寫入**：暫存檔＋fsync＋`os.replace`，寫入中斷不殘留未提交檔案。
- **串流打包**：兩階段磁碟暫存 spool，記憶體使用量不隨檔案總大小成長。
- **局部讀取**：只解碼需要的區段，不必還原全檔。

## 用法

```sh
python3 seed_wave_lc.py pack <input> <output.swlc>
python3 seed_wave_lc.py verify <output.swlc>
python3 seed_wave_lc.py unpack <output.swlc> <restored>
python3 seed_wave_lc.py read <output.swlc> <offset> <length>
python3 seed_wave_lc.py inspect <output.swlc>
python3 seed_wave_lc.py selftest   # 含破壞性 fuzzing 測試
```

## 誠實定位

壓縮率約為 gzip（DEFLATE）水準，純文字不及 xz。價值不在壓得更小，在容器層：完整性驗證、損毀攔截、局部讀取、零依賴單檔可攜。實測數據見 [BENCHMARK.md](BENCHMARK.md)：3 份真實檔案 pack→verify→unpack 全過，還原檔 SHA-256 與原檔逐一相同。

待測：大於 1 MB 的多區塊檔案、局部讀取實際效益、二進位檔（PDF／圖片）。

## 授權

MIT，見倉庫根目錄 [LICENSE](../LICENSE)。
