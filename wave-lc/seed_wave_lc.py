#!/usr/bin/env python3
"""
SEED-WAVE-LC v0.1 (P0 Reference Implementation)
波動式無損資料壓縮與種子儲存技術 - P0 階段單檔容器與驗證套件

功能涵蓋：
1. 完整實作 .swlc 二進位容器格式（檔頭 24B、JSON Manifest、區塊標頭 48B、索引 16B/項、尾端 40B）。
2. 支援 P0 編碼器競選：0 (RAW)、1 (DEFLATE / zlib level 9)、4 (REPEAT 週期模板 1-256B)。
3. 嚴格遵守「失敗關閉（Fail-Closed）」與無損契約：
   - 寫入時實際解碼並逐位元組比對候選結果。
   - 透過暫存檔 + fsync + 原子更名（os.replace）確保寫入中斷不殘留未提交檔案。
   - 讀取時強制校驗魔數、保留欄位、邊界溢位、資源上限、尾端全檔 SHA-256 與單塊原始 SHA-256。
4. 支援 CLI 指令：pack, unpack, verify, read (局部讀取), inspect, selftest (含破壞性 Fuzzing 測試)。
5. 支援自我解壓縮種子（pack --sfx）：解壓程式碼與 .swlc 容器資料合一為單一 .py，
   對方只要有 Python 3，執行 `python3 檔案.py` 即可還原，另支援 verify / read / inspect。
"""

import argparse
import base64
import hashlib
import json
import os
import struct
import sys
import tempfile
import zlib
from typing import Dict, List, Optional, Tuple

# =====================================================================
# 01. 規格常數與二進位結構定義 (嚴格對應白皮書第 03 節)
# =====================================================================
MAGIC_HEADER = b"SWLC0001"
MAGIC_FOOTER = b"SWLCEND1"
FORMAT_VERSION = 1
DEFAULT_CHUNK_SIZE = 1048576  # 1 MiB

# 安全與資源上限 (防解壓炸彈與記憶體耗盡)
MAX_MANIFEST_LEN = 1048576      # 1 MiB
MAX_PARAM_LEN = 256             # v1 單塊參數上限 256 B
MAX_PAYLOAD_LEN = 2 * 1048576   # 單塊 payload 上限 2 MiB
DEFAULT_MAX_DECODE_MEM = 64 * 1048576  # 預設解碼記憶體限制 64 MiB

# 編碼器識別碼 (Codec IDs)
CODEC_RAW = 0
CODEC_DEFLATE = 1
CODEC_XZ = 2       # P1 預留
CODEC_ZSTD = 3     # P1 預留
CODEC_REPEAT = 4

CODEC_NAMES = {
    CODEC_RAW: "RAW",
    CODEC_DEFLATE: "DEFLATE",
    CODEC_XZ: "XZ",
    CODEC_ZSTD: "ZSTD",
    CODEC_REPEAT: "REPEAT",
}

# 二進位 Struct 格式 (小端序 Little-Endian '<')
# 檔頭 24 B: magic(8s), manifest_len(u32), block_count(u32), index_offset(u64)
HEADER_STRUCT = struct.Struct("<8sIIQ")
# 區塊標頭 48 B: codec(u8), flags(u8), reserved(u16), raw_len(u32), stored_len(u32), param_len(u32), raw_sha256(32s)
BLOCK_HEADER_STRUCT = struct.Struct("<BBHIII32s")
# 索引項目 16 B: raw_offset(u64), block_offset(u64)
INDEX_ENTRY_STRUCT = struct.Struct("<QQ")
# 尾端 40 B: magic(8s), container_sha256(32s)
FOOTER_STRUCT = struct.Struct("<8s32s")


class SWLCError(Exception):
    """SEED-WAVE-LC 容器格式、校驗或安全契約違反例外。"""
    pass


# =====================================================================
# 02. 核心演算法：週期偵測 (REPEAT) 與單塊編解碼器
# =====================================================================
def find_shortest_period(data: bytes, max_period: int = MAX_PARAM_LEN) -> Optional[bytes]:
    """
    在 O(N) 時間內尋找位元組序列的最小循環節（週期模板）。
    利用字串匹配技巧：若 S 由週期 T 重複構成（含尾端不完整週期），
    則 T 必為 S 的前綴，且在 (S + S) 中從位置 1 開始搜尋 S 出現的位置 p 即為最小週期長度。
    """
    n = len(data)
    if n == 0:
        return None
    # 僅在資料長度大於 1 時尋找週期；若資料長度為 1，週期即為該 1 byte
    if n == 1:
        return data

    # 限制搜尋範圍不超過 max_period，避免不必要的記憶體配置
    limit = min(n - 1, max_period)
    # 檢查候選週期 p (1 .. limit)
    for p in range(1, limit + 1):
        # 快速檢查：首尾與步進比對
        pattern = data[:p]
        # 驗證整個序列是否由 pattern 週期性重複並截斷至 n
        repeats = (n // p) + 1
        if (pattern * repeats)[:n] == data:
            return pattern
    return None


def encode_block_candidates(raw_block: bytes) -> Tuple[int, bytes, bytes]:
    """
    對單一原始資料區塊執行多編碼器競選 (RAW, DEFLATE, REPEAT)。
    規則：
    1. 計算完整成本（區塊標頭 48B + param_len + stored_len）。
    2. 實際解碼候選並逐位元組比對，確保 100% 無損。
    3. 選擇合格且總位元組最小者；若大小相同，選擇較低 codec ID。
    回傳: (selected_codec, param_bytes, payload_bytes)
    """
    raw_len = len(raw_block)
    candidates: List[Tuple[int, int, bytes, bytes]] = []  # (total_cost, codec_id, param, payload)

    # 候選 0: RAW (基準線，必定合格)
    raw_cost = BLOCK_HEADER_STRUCT.size + 0 + raw_len
    candidates.append((raw_cost, CODEC_RAW, b"", raw_block))

    # 候選 1: DEFLATE (RFC 1950 zlib 封裝, level 9)
    if raw_len > 0:
        try:
            deflated = zlib.compress(raw_block, level=9)
            if len(deflated) <= MAX_PAYLOAD_LEN:
                # 實際解碼並逐位元組驗證
                restored = zlib.decompress(deflated)
                if restored == raw_block:
                    deflate_cost = BLOCK_HEADER_STRUCT.size + 0 + len(deflated)
                    candidates.append((deflate_cost, CODEC_DEFLATE, b"", deflated))
        except Exception:
            pass

    # 候選 4: REPEAT (週期模板 1..256 B, payload 為空)
    if raw_len > 0:
        period = find_shortest_period(raw_block, max_period=MAX_PARAM_LEN)
        if period is not None and 1 <= len(period) <= MAX_PARAM_LEN:
            # 實際重建並逐位元組驗證
            repeats = (raw_len // len(period)) + 1
            restored = (period * repeats)[:raw_len]
            if restored == raw_block:
                repeat_cost = BLOCK_HEADER_STRUCT.size + len(period) + 0
                candidates.append((repeat_cost, CODEC_REPEAT, period, b""))

    # 依 (總成本 ASC, codec_id ASC) 排序並選出最優解
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, best_codec, best_param, best_payload = candidates[0]
    return best_codec, best_param, best_payload


def decode_block(
    codec: int,
    param: bytes,
    payload: bytes,
    expected_raw_len: int,
    max_mem: int = DEFAULT_MAX_DECODE_MEM,
) -> bytes:
    """
    根據 codec ID 執行確定性解碼，嚴格限制輸出長度與記憶體使用量。
    """
    if expected_raw_len > max_mem:
        raise SWLCError(f"區塊宣告原始長度 ({expected_raw_len} B) 超過解碼記憶體上限 ({max_mem} B)")

    if codec == CODEC_RAW:
        if len(param) != 0:
            raise SWLCError("RAW 編碼器不允許攜帶參數")
        if len(payload) != expected_raw_len:
            raise SWLCError(f"RAW payload 長度 ({len(payload)}) 與 raw_len ({expected_raw_len}) 不符")
        return payload

    elif codec == CODEC_DEFLATE:
        if len(param) != 0:
            raise SWLCError("DEFLATE 編碼器不允許攜帶參數")
        try:
            # 使用 decompressobj 限制最大輸出大小，防禦解壓炸彈 (Zip Bomb)
            dobj = zlib.decompressobj()
            out = dobj.decompress(payload, max_length=expected_raw_len + 1)
            out += dobj.flush()
            if dobj.unconsumed_tail:
                raise SWLCError("DEFLATE 解壓縮超出宣告之 raw_len 上限（疑似解壓炸彈）")
        except zlib.error as e:
            raise SWLCError(f"DEFLATE 解壓縮失敗: {e}") from e

        if len(out) != expected_raw_len:
            raise SWLCError(f"DEFLATE 解碼長度 ({len(out)}) 與 raw_len ({expected_raw_len}) 不符")
        return out

    elif codec == CODEC_REPEAT:
        if not (1 <= len(param) <= MAX_PARAM_LEN):
            raise SWLCError(f"REPEAT 參數長度 ({len(param)}) 超出 1..{MAX_PARAM_LEN} B 規範")
        if len(payload) != 0:
            raise SWLCError("REPEAT 編碼器 payload 必須為空")
        if expected_raw_len == 0:
            return b""
        repeats = (expected_raw_len // len(param)) + 1
        return (param * repeats)[:expected_raw_len]

    else:
        raise SWLCError(f"拒絕未知或不支援的編碼器 ID: {codec}")


# =====================================================================
# 03. 寫入流程 (原子性提交、雙重校驗與 fsync)
# =====================================================================
def fsync_dir(dir_path: str) -> None:
    """在支援的作業系統上對父目錄執行 fsync，確保目錄項目落盤。"""
    if hasattr(os, "O_RDONLY"):
        try:
            fd = os.open(dir_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            # Windows 或部分虛擬檔案系統不支援對目錄開啟 fd，安全忽略
            pass


def _capture_file_identity(path: str) -> Tuple[int, int, int, int]:
    """擷取來源檔案身分快照 (st_dev, st_ino, st_size, st_mtime_ns)，用於偵測寫入期間外部變動。"""
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def pack_file(input_path: str, output_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Dict:
    """以兩階段、磁碟暫存 spool 模式打包，記憶體使用量不隨檔案總大小成長。

    第一階段：逐塊讀來源、編碼後寫入 TemporaryFile spool，並計算來源全檔
    長度與 SHA-256。記憶體只保留每塊的 spool offset（O(block_count)）。
    第二階段：讀 spool 並串流寫入容器暫存檔，完成尾端雜湊與完整讀回驗證後，
    再以原子替換提交輸出。
    """
    if not os.path.isfile(input_path):
        raise FileNotFoundError(f"找不到輸入檔案: {input_path}")
    if not isinstance(chunk_size, int) or chunk_size <= 0 or chunk_size > 0xFFFFFFFF:
        raise SWLCError("chunk_size 必須介於 1 與 2^32-1")

    abs_in = os.path.abspath(input_path)
    abs_out = os.path.abspath(output_path)
    if abs_in == abs_out:
        raise SWLCError("輸入與輸出不可為同一檔案")
    if os.path.exists(abs_out) and os.path.samefile(abs_in, abs_out):
        raise SWLCError("輸入與輸出不可為同一檔案或硬連結別名")

    out_dir = os.path.dirname(abs_out)
    os.makedirs(out_dir, exist_ok=True)
    initial_identity = _capture_file_identity(input_path)

    orig_hasher = hashlib.sha256()
    orig_size = 0
    spool_offsets: List[int] = []
    # 每筆 spool 記錄：codec(u8), raw_len(u32), payload_len(u32),
    # param_len(u32), raw_sha256(32B)，後接 param 與 payload。
    spool_record = struct.Struct("<BIII32s")

    with open(input_path, "rb") as fin, tempfile.TemporaryFile(mode="w+b") as spool:
        while True:
            chunk = fin.read(chunk_size)
            if not chunk:
                break
            orig_size += len(chunk)
            orig_hasher.update(chunk)
            codec, param, payload = encode_block_candidates(chunk)
            if len(param) > MAX_PARAM_LEN or len(payload) > MAX_PAYLOAD_LEN:
                raise SWLCError("編碼器輸出超過 P0 spool 記錄上限")
            raw_sha = hashlib.sha256(chunk).digest()
            spool_offsets.append(spool.tell())
            spool.write(spool_record.pack(codec, len(chunk), len(payload), len(param), raw_sha))
            if param:
                spool.write(param)
            if payload:
                spool.write(payload)

        after_read_identity = _capture_file_identity(input_path)
        if after_read_identity != initial_identity or orig_size != initial_identity[2]:
            raise SWLCError("寫入中止：來源檔案在讀取期間遭外部修改、截斷或替換")

        manifest_obj = {
            "format": "SEED-WAVE-LC",
            "version": FORMAT_VERSION,
            "chunk_size": chunk_size,
            "original_size": orig_size,
            "original_sha256": orig_hasher.hexdigest(),
            "original_filename": os.path.basename(input_path),
        }
        manifest_bytes = json.dumps(manifest_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(manifest_bytes) > MAX_MANIFEST_LEN:
            raise SWLCError(f"Manifest 長度 ({len(manifest_bytes)} B) 超過上限 {MAX_MANIFEST_LEN} B")

        fd, tmp_path = tempfile.mkstemp(prefix=".swlc_tmp_", dir=out_dir)
        try:
            with os.fdopen(fd, "w+b") as fout:
                fout.write(b"\x00" * HEADER_STRUCT.size)
                fout.write(manifest_bytes)
                index_entries: List[Tuple[int, int]] = []
                current_raw_offset = 0

                for spool_offset in spool_offsets:
                    spool.seek(spool_offset)
                    record = spool.read(spool_record.size)
                    if len(record) != spool_record.size:
                        raise SWLCError("spool 記錄意外截斷")
                    codec, raw_len, payload_len, param_len, raw_sha = spool_record.unpack(record)
                    if param_len > MAX_PARAM_LEN or payload_len > MAX_PAYLOAD_LEN:
                        raise SWLCError("spool 記錄欄位超出上限")
                    param = spool.read(param_len)
                    payload = spool.read(payload_len)
                    if len(param) != param_len or len(payload) != payload_len:
                        raise SWLCError("spool 參數或 payload 意外截斷")

                    block_offset = fout.tell()
                    index_entries.append((current_raw_offset, block_offset))
                    current_raw_offset += raw_len
                    fout.write(BLOCK_HEADER_STRUCT.pack(
                        codec, 0, 0, raw_len, payload_len, param_len, raw_sha
                    ))
                    if param:
                        fout.write(param)
                    if payload:
                        fout.write(payload)

                index_offset = fout.tell()
                for raw_offset, block_offset in index_entries:
                    fout.write(INDEX_ENTRY_STRUCT.pack(raw_offset, block_offset))

                fout.seek(0)
                fout.write(HEADER_STRUCT.pack(
                    MAGIC_HEADER, len(manifest_bytes), len(spool_offsets), index_offset
                ))
                fout.flush()
                os.fsync(fout.fileno())

            # 尾端摘要只涵蓋其前的容器位元組。
            container_hasher = hashlib.sha256()
            with open(tmp_path, "r+b") as fcheck:
                fcheck.seek(0)
                remaining = os.fstat(fcheck.fileno()).st_size
                while remaining:
                    buf = fcheck.read(min(65536, remaining))
                    if not buf:
                        raise SWLCError("組裝容器時發生意外截斷")
                    container_hasher.update(buf)
                    remaining -= len(buf)
                fcheck.seek(0, os.SEEK_END)
                fcheck.write(FOOTER_STRUCT.pack(MAGIC_FOOTER, container_hasher.digest()))
                fcheck.flush()
                os.fsync(fcheck.fileno())

            verify_container(tmp_path, verify_all_blocks=True)
            if _capture_file_identity(input_path) != initial_identity:
                raise SWLCError("寫入中止：提交前偵測到來源檔案狀態已變更")

            os.replace(tmp_path, abs_out)
            fsync_dir(out_dir)
            final_size = os.path.getsize(abs_out)
            ratio = (orig_size / final_size) if orig_size > 0 and final_size > 0 else 0.0
            savings = (1.0 - final_size / orig_size) * 100.0 if orig_size > 0 else 0.0
            return {
                "original_size": orig_size,
                "stored_size": final_size,
                "compression_ratio": round(ratio, 4),
                "space_savings_pct": round(savings, 2),
                "block_count": len(spool_offsets),
                "original_sha256": orig_hasher.hexdigest(),
            }
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise


# =====================================================================
# 04. 讀取、結構驗證與隨機區段存取
# =====================================================================
class SWLCReader:
    """
    .swlc 唯讀解析器。啟動時嚴格驗證檔頭、結構邊界、索引一致性與尾端雜湊。
    """

    def __init__(self, file_path: str, max_decode_mem: int = DEFAULT_MAX_DECODE_MEM):
        self.file_path = file_path
        self.max_decode_mem = max_decode_mem
        self.file_size = os.path.getsize(file_path)
        self.manifest: Dict = {}
        self.block_count: int = 0
        self.index_offset: int = 0
        self.index: List[Tuple[int, int]] = []  # [(raw_offset, block_offset), ...]
        self._parse_and_validate_structure()

    def _parse_and_validate_structure(self) -> None:
        min_size = HEADER_STRUCT.size + FOOTER_STRUCT.size
        if self.file_size < min_size:
            raise SWLCError(f"檔案過小 ({self.file_size} B)，無法構成合法 .swlc 容器")

        with open(self.file_path, "rb") as f:
            # 1. 讀取並驗證檔頭 24 B
            hdr_bytes = f.read(HEADER_STRUCT.size)
            magic, manifest_len, block_count, index_offset = HEADER_STRUCT.unpack(hdr_bytes)
            if magic != MAGIC_HEADER:
                raise SWLCError(f"無效的檔頭魔數: {magic!r}")
            if manifest_len == 0 or manifest_len > MAX_MANIFEST_LEN:
                raise SWLCError(f"Manifest 長度異常: {manifest_len}")

            # 2. 檢查邊界是否重疊或越界
            blocks_start = HEADER_STRUCT.size + manifest_len
            index_size = block_count * INDEX_ENTRY_STRUCT.size
            footer_offset = self.file_size - FOOTER_STRUCT.size

            if blocks_start > index_offset:
                raise SWLCError("結構異常：Manifest 結束位置超過 index_offset")
            if index_offset + index_size != footer_offset:
                raise SWLCError("結構異常：索引區結束位置未緊接尾端 40B 區塊")

            # 3. 驗證尾端 40 B 全檔容器 SHA-256
            f.seek(0)
            hasher = hashlib.sha256()
            remaining = footer_offset
            while remaining > 0:
                to_read = min(65536, remaining)
                chunk = f.read(to_read)
                if not chunk:
                    raise SWLCError("讀取容器資料時發生意外截斷")
                hasher.update(chunk)
                remaining -= len(chunk)

            ftr_bytes = f.read(FOOTER_STRUCT.size)
            f_magic, expected_container_sha = FOOTER_STRUCT.unpack(ftr_bytes)
            if f_magic != MAGIC_FOOTER:
                raise SWLCError(f"無效的尾端魔數: {f_magic!r}")
            if hasher.digest() != expected_container_sha:
                raise SWLCError("容器完整性校驗失敗：尾端全檔 SHA-256 不符（檔案已損毀或遭竄改）")

            # 4. 解析並驗證 JSON Manifest
            f.seek(HEADER_STRUCT.size)
            manifest_raw = f.read(manifest_len)
            try:
                manifest = json.loads(manifest_raw.decode("utf-8"))
            except Exception as e:
                raise SWLCError(f"Manifest JSON 解析失敗: {e}") from e

            if not isinstance(manifest, dict):
                raise SWLCError("Manifest 必須為 JSON 物件")
            if manifest.get("version") != FORMAT_VERSION:
                raise SWLCError(f"不支援的容器版本: {manifest.get('version')}")

            required_keys = {"version", "chunk_size", "original_size", "original_sha256"}
            if not required_keys.issubset(manifest.keys()):
                raise SWLCError(f"Manifest 缺少必要欄位: {required_keys - set(manifest.keys())}")

            orig_size = manifest["original_size"]
            chunk_size = manifest["chunk_size"]
            if not isinstance(orig_size, int) or orig_size < 0:
                raise SWLCError("Manifest original_size 無效")
            if not isinstance(chunk_size, int) or chunk_size <= 0:
                raise SWLCError("Manifest chunk_size 無效")

            expected_blocks = 0 if orig_size == 0 else ((orig_size + chunk_size - 1) // chunk_size)
            if block_count != expected_blocks:
                raise SWLCError(f"區塊數量不符：標頭宣告 {block_count}，依大小推算應為 {expected_blocks}")

            # 5. 解析並驗證索引區 (防重疊與越界)
            f.seek(index_offset)
            index: List[Tuple[int, int]] = []
            prev_raw_off = -1
            prev_blk_off = blocks_start - 1
            for i in range(block_count):
                entry_bytes = f.read(INDEX_ENTRY_STRUCT.size)
                r_off, b_off = INDEX_ENTRY_STRUCT.unpack(entry_bytes)
                if r_off != i * chunk_size:
                    raise SWLCError(f"索引 #{i} raw_offset ({r_off}) 與預期 ({i * chunk_size}) 不符")
                if r_off <= prev_raw_off or b_off <= prev_blk_off:
                    raise SWLCError(f"索引 #{i} 偏移量未嚴格遞增（疑似重疊攻擊）")
                if b_off + BLOCK_HEADER_STRUCT.size > index_offset:
                    raise SWLCError(f"索引 #{i} block_offset ({b_off}) 越界")
                index.append((r_off, b_off))
                prev_raw_off = r_off
                prev_blk_off = b_off

            self.manifest = manifest
            self.block_count = block_count
            self.index_offset = index_offset
            self.index = index

    def scan_all_block_headers(self) -> List[Dict]:
        """
        建議 1：純結構性全域索引與區塊標頭掃描（不解壓 payload，O(block_count) 開銷）。
        驗證所有區塊的標頭欄位、保留位、長度上限與索引邊界連續性，明確區分「結構全有效」與「局部讀取」。
        """
        headers_info: List[Dict] = []
        with open(self.file_path, "rb") as f:
            for idx in range(self.block_count):
                r_off, b_off = self.index[idx]
                next_b_off = self.index[idx + 1][1] if (idx + 1 < self.block_count) else self.index_offset
                f.seek(b_off)
                bhdr_bytes = f.read(BLOCK_HEADER_STRUCT.size)
                if len(bhdr_bytes) != BLOCK_HEADER_STRUCT.size:
                    raise SWLCError(f"結構掃描失敗：區塊 #{idx} 標頭讀取不完整")
                codec, flags, reserved, raw_len, stored_len, param_len, _ = BLOCK_HEADER_STRUCT.unpack(bhdr_bytes)

                if codec not in CODEC_NAMES:
                    raise SWLCError(f"結構掃描失敗：區塊 #{idx} 包含未知 Codec ID ({codec})")
                if flags != 0 or reserved != 0:
                    raise SWLCError(f"結構掃描失敗：區塊 #{idx} flags({flags}) 或 reserved({reserved}) 非零")
                if param_len > MAX_PARAM_LEN or stored_len > MAX_PAYLOAD_LEN:
                    raise SWLCError(f"結構掃描失敗：區塊 #{idx} 參數或負載長度超過安全上限")
                if raw_len > self.max_decode_mem:
                    raise SWLCError(f"結構掃描失敗：區塊 #{idx} 宣告輸出長度超過記憶體上限")

                total_block_bytes = BLOCK_HEADER_STRUCT.size + param_len + stored_len
                if b_off + total_block_bytes > next_b_off:
                    raise SWLCError(f"結構掃描失敗：區塊 #{idx} 總長度 ({total_block_bytes}) 越過下一區塊邊界")

                headers_info.append({
                    "block_index": idx,
                    "raw_offset": r_off,
                    "block_offset": b_off,
                    "codec": CODEC_NAMES[codec],
                    "raw_len": raw_len,
                    "stored_len": stored_len,
                    "param_len": param_len,
                })
        return headers_info

    def read_block(self, block_idx: int) -> Tuple[bytes, int]:
        """
        讀取並解碼單一區塊，強制校驗單塊原始 SHA-256。
        回傳: (原始位元組資料, 使用的 codec_id)
        """
        if not (0 <= block_idx < self.block_count):
            raise SWLCError(f"區塊索引越界: {block_idx}")

        r_off, b_off = self.index[block_idx]
        next_b_off = self.index[block_idx + 1][1] if (block_idx + 1 < self.block_count) else self.index_offset

        with open(self.file_path, "rb") as f:
            f.seek(b_off)
            bhdr_bytes = f.read(BLOCK_HEADER_STRUCT.size)
            codec, flags, reserved, raw_len, stored_len, param_len, expected_sha = BLOCK_HEADER_STRUCT.unpack(bhdr_bytes)

            # 嚴格檢查保留欄位與資源限制
            if flags != 0:
                raise SWLCError(f"區塊 #{block_idx} 攜帶未知 flags: {flags}")
            if reserved != 0:
                raise SWLCError(f"區塊 #{block_idx} reserved 欄位非零: {reserved}")
            if param_len > MAX_PARAM_LEN:
                raise SWLCError(f"區塊 #{block_idx} param_len ({param_len}) 超過上限 {MAX_PARAM_LEN}")
            if stored_len > MAX_PAYLOAD_LEN:
                raise SWLCError(f"區塊 #{block_idx} stored_len ({stored_len}) 超過上限 {MAX_PAYLOAD_LEN}")

            total_block_bytes = BLOCK_HEADER_STRUCT.size + param_len + stored_len
            if b_off + total_block_bytes > next_b_off:
                raise SWLCError(f"區塊 #{block_idx} 資料長度超出下一區塊邊界")

            param = f.read(param_len) if param_len > 0 else b""
            payload = f.read(stored_len) if stored_len > 0 else b""

        raw_data = decode_block(codec, param, payload, raw_len, max_mem=self.max_decode_mem)

        # 校驗單塊原始 SHA-256
        actual_sha = hashlib.sha256(raw_data).digest()
        if actual_sha != expected_sha:
            raise SWLCError(f"區塊 #{block_idx} 原始資料 SHA-256 校驗失敗（資料損毀）")

        return raw_data, codec

    def read_range(self, offset: int, length: int) -> Tuple[bytes, List[int]]:
        """
        支援局部區段隨機讀取 (swlc read)。
        僅解碼涵蓋該範圍的必要區塊，並進行局部區塊雜湊校驗。
        回傳: (請求區段位元組, 經過校驗的區塊索引清單)
        """
        orig_size = self.manifest["original_size"]
        chunk_size = self.manifest["chunk_size"]

        if offset < 0 or length < 0 or offset + length > orig_size:
            raise SWLCError(f"讀取範圍 [{offset}, {offset + length}) 超出原始檔案大小 ({orig_size})")
        if length == 0:
            return b"", []

        start_blk = offset // chunk_size
        end_blk = (offset + length - 1) // chunk_size

        out_chunks: List[bytes] = []
        verified_blocks: List[int] = []

        for b_idx in range(start_blk, end_blk + 1):
            blk_data, _ = self.read_block(b_idx)
            verified_blocks.append(b_idx)
            blk_start_global = b_idx * chunk_size
            slice_start = max(0, offset - blk_start_global)
            slice_end = min(len(blk_data), (offset + length) - blk_start_global)
            out_chunks.append(blk_data[slice_start:slice_end])

        return b"".join(out_chunks), verified_blocks


def verify_container(file_path: str, verify_all_blocks: bool = True) -> Dict:
    """
    驗證 .swlc 容器完整性。
    verify_all_blocks=True 時，逐塊解碼並驗證全檔原始長度與 SHA-256。
    """
    reader = SWLCReader(file_path)
    codec_stats: Dict[str, int] = {}

    if verify_all_blocks:
        full_hasher = hashlib.sha256()
        total_decoded = 0
        for i in range(reader.block_count):
            blk_data, codec = reader.read_block(i)
            full_hasher.update(blk_data)
            total_decoded += len(blk_data)
            c_name = CODEC_NAMES.get(codec, f"UNKNOWN({codec})")
            codec_stats[c_name] = codec_stats.get(c_name, 0) + 1

        if total_decoded != reader.manifest["original_size"]:
            raise SWLCError("全檔解碼總長度與 Manifest 宣告不符")
        if full_hasher.hexdigest() != reader.manifest["original_sha256"]:
            raise SWLCError("全檔原始資料 SHA-256 與 Manifest 宣告不符")

    return {
        "status": "OK",
        "file_size": reader.file_size,
        "manifest": reader.manifest,
        "block_count": reader.block_count,
        "codec_distribution": codec_stats,
    }


def unpack_file(input_swlc: str, output_path: str) -> Dict:
    """
    將 .swlc 還原為原始檔案，採用暫存檔寫入並完成全檔雜湊比對後才原子提交。
    """
    reader = SWLCReader(input_swlc)
    abs_out = os.path.abspath(output_path)
    out_dir = os.path.dirname(abs_out)
    os.makedirs(out_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".swlc_unpack_", dir=out_dir)
    try:
        full_hasher = hashlib.sha256()
        total_written = 0

        with os.fdopen(fd, "wb") as fout:
            for i in range(reader.block_count):
                blk_data, _ = reader.read_block(i)
                fout.write(blk_data)
                full_hasher.update(blk_data)
                total_written += len(blk_data)
            fout.flush()
            os.fsync(fout.fileno())

        if total_written != reader.manifest["original_size"]:
            raise SWLCError("還原檔案長度與 Manifest 宣告不符")
        if full_hasher.hexdigest() != reader.manifest["original_sha256"]:
            raise SWLCError("還原檔案 SHA-256 與 Manifest 宣告不符，拒絕交付")

        os.replace(tmp_path, abs_out)
        fsync_dir(out_dir)

        return {
            "restored_size": total_written,
            "sha256": full_hasher.hexdigest(),
            "output_path": abs_out,
        }
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


# =====================================================================
# 04b. 自我解壓縮種子 (SFX)：程式碼 + 容器資料合一的單一 .py
# =====================================================================
# pack --sfx 會把下方標記之間的 payload 換成 base85 編碼的 .swlc 容器。
# 產出的檔案本身就是完整的 seed_wave_lc.py：零依賴、隨處可跑、自帶驗證。
# __SFX_PAYLOAD_BEGIN__
_SFX_PAYLOAD_B85 = None
# __SFX_PAYLOAD_END__


def pack_sfx(input_path: str, output_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Dict:
    """打包為自我解壓縮 .py：本程式原始碼 + base85 容器資料。

    還原端不需要另外安裝任何工具：`python3 <output.py>` 直接還原原檔，
    `python3 <output.py> verify|read <offset> <length>|inspect` 亦可。
    """
    abs_in = os.path.abspath(input_path)
    abs_out = os.path.abspath(output_path)
    if abs_in == abs_out:
        raise SWLCError("輸入與輸出不可為同一檔案")
    if os.path.exists(abs_out) and os.path.samefile(abs_in, abs_out):
        raise SWLCError("輸入與輸出不可為同一檔案或硬連結別名")

    with open(os.path.abspath(__file__), "r", encoding="utf-8") as fsrc:
        source = fsrc.read()
    begin_marker = "# __SFX_PAYLOAD_BEGIN__"
    end_marker = "# __SFX_PAYLOAD_END__"
    if begin_marker not in source or end_marker not in source:
        raise SWLCError("找不到 SFX payload 標記，無法產生自我解壓縮檔")
    head, rest = source.split(begin_marker, 1)
    _, tail = rest.split(end_marker, 1)

    out_dir = os.path.dirname(abs_out)
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_swlc = tempfile.mkstemp(prefix=".swlc_sfx_", dir=out_dir)
    os.close(fd)
    try:
        pack_res = pack_file(input_path, tmp_swlc, chunk_size=chunk_size)
        with open(tmp_swlc, "rb") as fcont:
            container = fcont.read()
    finally:
        if os.path.exists(tmp_swlc):
            os.remove(tmp_swlc)

    encoded = base64.b85encode(container).decode("ascii")
    chunks = [encoded[i:i + 100] for i in range(0, len(encoded), 100)] or [""]
    payload_block = "_SFX_PAYLOAD_B85 = (\n" + "".join(
        f'    "{chunk}"\n' for chunk in chunks
    ) + ")"
    sfx_source = head + begin_marker + "\n" + payload_block + "\n" + end_marker + tail

    fd, tmp_out = tempfile.mkstemp(prefix=".swlc_sfx_out_", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fout:
            fout.write(sfx_source)
            fout.flush()
            os.fsync(fout.fileno())
        try:
            os.chmod(tmp_out, 0o755)
        except OSError:
            pass
        os.replace(tmp_out, abs_out)
        fsync_dir(out_dir)
    except Exception:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        raise

    return {
        "sfx": True,
        "original_size": pack_res["original_size"],
        "container_size": len(container),
        "stored_size": os.path.getsize(abs_out),
        "block_count": pack_res["block_count"],
        "original_sha256": pack_res["original_sha256"],
        "output_path": abs_out,
        "usage": "python3 <this file> [verify|inspect|read <offset> <length> [-o out]|unpack [output]]",
    }


def _sfx_container_to_tempfile() -> str:
    """把內嵌容器寫到暫存檔，回傳路徑（呼叫端負責刪除）。"""
    if not _SFX_PAYLOAD_B85:
        raise SWLCError("此檔案未內嵌 SFX 容器資料")
    try:
        container = base64.b85decode(_SFX_PAYLOAD_B85.encode("ascii"))
    except Exception as e:
        raise SWLCError(f"SFX 內嵌資料解碼失敗（檔案損毀）: {e}") from e
    fd, tmp_path = tempfile.mkstemp(prefix=".swlc_sfx_run_", suffix=".swlc")
    with os.fdopen(fd, "wb") as fout:
        fout.write(container)
    return tmp_path


def _sfx_main(argv: List[str]) -> None:
    """自我解壓縮檔的入口：無參數還原，支援 verify / inspect / read / unpack。"""
    tmp_path = _sfx_container_to_tempfile()
    try:
        if not argv or argv[0] == "unpack":
            reader = SWLCReader(tmp_path)
            default_name = reader.manifest.get("original_filename") or "restored.bin"
            # 只取檔名本身，避免 manifest 內含路徑穿越
            default_name = os.path.basename(default_name) or "restored.bin"
            output = argv[1] if len(argv) > 1 else default_name
            res = unpack_file(tmp_path, output)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif argv[0] == "verify":
            res = verify_container(tmp_path, verify_all_blocks=True)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif argv[0] == "inspect":
            reader = SWLCReader(tmp_path)
            res = {
                "status": "OK",
                "container_size": reader.file_size,
                "manifest": reader.manifest,
                "block_count": reader.block_count,
            }
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif argv[0] == "read":
            if len(argv) < 3:
                raise SWLCError("用法: python3 <this file> read <offset> <length> [-o output]")
            offset, length = int(argv[1]), int(argv[2])
            output = None
            if "-o" in argv:
                output = argv[argv.index("-o") + 1]
            elif "--output" in argv:
                output = argv[argv.index("--output") + 1]
            reader = SWLCReader(tmp_path)
            data, verified_blocks = reader.read_range(offset, length)
            if output:
                with open(output, "wb") as fout:
                    fout.write(data)
                print(f"[局部校驗完成] 已寫入 {len(data)} B 至 {output} (已驗證區塊: {verified_blocks})")
            else:
                sys.stdout.buffer.write(data)
                sys.stderr.write(f"\n[局部校驗完成] 讀取 {len(data)} B (已驗證區塊: {verified_blocks})\n")
        elif argv[0] in ("-h", "--help", "help"):
            print("SEED-WAVE-LC 自我解壓縮種子（零依賴，Python 3 標準庫）")
            print("  python3 <this file>                      還原原始檔案到目前目錄")
            print("  python3 <this file> unpack [output]      還原到指定路徑")
            print("  python3 <this file> verify               完整驗證容器與全檔 SHA-256")
            print("  python3 <this file> inspect              檢視 manifest")
            print("  python3 <this file> read <off> <len>     局部讀取（可加 -o output）")
        else:
            raise SWLCError(f"未知 SFX 指令: {argv[0]}（可用: unpack, verify, inspect, read, help）")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


# =====================================================================
# 05. P0 驗收測試與破壞性 Fuzzing 套件 (Self-Test)
# =====================================================================
def run_selftest() -> None:
    """
    執行白皮書第 05 節規定的正式驗收測試：
    1. 正確性測試：空檔、奇數長度、中文長句重複、四位元組週期重複、不可壓縮偽隨機數、跨區塊大檔。
    2. 隨機區段讀取測試 (swlc read)。
    3. 損毀與安全測試 (Fail-Closed)：單一位元翻轉、檔案截斷、篡改 reserved 欄位、偽造未知 codec。
    """
    import random

    print("=== 開始執行 SEED-WAVE-LC v0.1 (P0) 自動化驗收與破壞性測試 ===")
    with tempfile.TemporaryDirectory(prefix="swlc_test_") as workdir:
        test_cases = {
            "empty.bin": b"",
            "odd_unicode.txt": "平仄四聲，音步聲韻；SEED-WAVE-LC 無損契約測試！".encode("utf-8")[:-1],  # 故意截斷成奇數長度位元組
            "repeat_4b.bin": b"\x00\x01\x02\x03" * 262144,  # 1,048,576 B (白皮書基準組 1)
            "chinese_repeat.txt": ("春江潮水連海平，海上明月共潮生。".encode("utf-8")) * 10000,
            "random_incompressible.bin": random.Random(42).randbytes(1048576 + 333),  # 跨兩塊的不可壓縮資料
        }

        for name, data in test_cases.items():
            src_path = os.path.join(workdir, name)
            swlc_path = os.path.join(workdir, name + ".swlc")
            dst_path = os.path.join(workdir, name + ".restored")

            with open(src_path, "wb") as f:
                f.write(data)

            pack_res = pack_file(src_path, swlc_path)
            ver_res = verify_container(swlc_path)
            unpack_res = unpack_file(swlc_path, dst_path)

            with open(dst_path, "rb") as f:
                restored_data = f.read()

            assert restored_data == data, f"[失敗] {name} 逐位元組比對不一致！"
            print(
                f"[PASS] {name:<25} | 原始: {pack_res['original_size']:>8} B -> "
                f"容器: {pack_res['stored_size']:>8} B | 分布: {ver_res['codec_distribution']}"
            )

        # 測試 2：跨區塊局部隨機讀取 (swlc read)
        rand_swlc = os.path.join(workdir, "random_incompressible.bin.swlc")
        rand_orig = test_cases["random_incompressible.bin"]
        reader = SWLCReader(rand_swlc)
        # 故意跨越第 0 塊與第 1 塊邊界 (1048576) 讀取 500 bytes
        offset, length = 1048576 - 200, 500
        slice_data, verified_blks = reader.read_range(offset, length)
        assert slice_data == rand_orig[offset : offset + length], "[失敗] 跨區塊隨機讀取不一致！"
        assert verified_blks == [0, 1], "[失敗] 局部讀取未正確校驗涉及的區塊！"
        print(f"[PASS] 跨區塊局部讀取測試       | 範圍 [{offset}, {offset+length}) 驗證區塊: {verified_blks} (局部校驗)")

        # 測試 3：破壞性安全測試 (Fail-Closed)
        rep_swlc = os.path.join(workdir, "repeat_4b.bin.swlc")
        with open(rep_swlc, "rb") as f:
            valid_bytes = bytearray(f.read())

        # 3a. 翻轉中間 1 個 bit
        corrupted_bit = bytearray(valid_bytes)
        corrupted_bit[len(corrupted_bit) // 2] ^= 0x01
        bad_bit_path = os.path.join(workdir, "bad_bit.swlc")
        with open(bad_bit_path, "wb") as f:
            f.write(corrupted_bit)
        try:
            verify_container(bad_bit_path)
            raise AssertionError("[失敗] 系統未攔截單一位元翻轉！")
        except SWLCError:
            print("[PASS] Fail-Closed 測試 1/4   | 成功攔截「單一位元翻轉」損毀")

        # 3b. 檔案截斷 (少 1 byte)
        bad_trunc_path = os.path.join(workdir, "bad_trunc.swlc")
        with open(bad_trunc_path, "wb") as f:
            f.write(valid_bytes[:-1])
        try:
            verify_container(bad_trunc_path)
            raise AssertionError("[失敗] 系統未攔截檔案截斷！")
        except SWLCError:
            print("[PASS] Fail-Closed 測試 2/4   | 成功攔截「尾端截斷」異常")

        # 3c. 篡改區塊標頭 reserved 欄位並重算尾端雜湊（模擬惡意構造容器）
        _, _, _, idx_off = HEADER_STRUCT.unpack(valid_bytes[:HEADER_STRUCT.size])
        _, blk0_off = INDEX_ENTRY_STRUCT.unpack(valid_bytes[idx_off : idx_off + 16])
        tampered_res = bytearray(valid_bytes[:-FOOTER_STRUCT.size])
        # reserved 位於區塊標頭 offset +2..+4
        tampered_res[blk0_off + 2] = 0xFF
        new_sha = hashlib.sha256(tampered_res).digest()
        tampered_res += FOOTER_STRUCT.pack(MAGIC_FOOTER, new_sha)
        bad_res_path = os.path.join(workdir, "bad_reserved.swlc")
        with open(bad_res_path, "wb") as f:
            f.write(tampered_res)
        try:
            verify_container(bad_res_path)
            raise AssertionError("[失敗] 系統未攔截非零 reserved 欄位！")
        except SWLCError:
            print("[PASS] Fail-Closed 測試 3/4   | 成功攔截「非零 reserved 欄位」")

        # 3d. 偽造未知 Codec ID (99) 並重算尾端雜湊
        tampered_codec = bytearray(valid_bytes[:-FOOTER_STRUCT.size])
        tampered_codec[blk0_off] = 99
        new_sha2 = hashlib.sha256(tampered_codec).digest()
        tampered_codec += FOOTER_STRUCT.pack(MAGIC_FOOTER, new_sha2)
        bad_codec_path = os.path.join(workdir, "bad_codec.swlc")
        with open(bad_codec_path, "wb") as f:
            f.write(tampered_codec)
        try:
            verify_container(bad_codec_path)
            raise AssertionError("[失敗] 系統未攔截未知 Codec ID！")
        except SWLCError:
            print("[PASS] Fail-Closed 測試 4/4   | 成功攔截「未知 Codec ID」")

        # 測試 4 (建議 2)：具種子的結構化變異 Fuzzing（全部重算合法尾端雜湊以穿透外層校驗，直擊結構解析器）
        rng = random.Random(20261204)
        multi_blk_swlc = os.path.join(workdir, "random_incompressible.bin.swlc")
        with open(multi_blk_swlc, "rb") as f:
            mb_valid = bytearray(f.read())

        def _repack_with_valid_footer(body_bytes: bytearray) -> bytes:
            return bytes(body_bytes) + FOOTER_STRUCT.pack(MAGIC_FOOTER, hashlib.sha256(body_bytes).digest())

        _, m_len, b_cnt, m_idx_off = HEADER_STRUCT.unpack(mb_valid[:HEADER_STRUCT.size])
        _, mb_blk0_off = INDEX_ENTRY_STRUCT.unpack(mb_valid[m_idx_off : m_idx_off + 16])

        structured_mutations = []
        # 變異 A：惡意超長 raw_len (解壓炸彈宣告 512 MiB)
        mut_bomb = bytearray(mb_valid[:-FOOTER_STRUCT.size])
        struct.pack_into("<I", mut_bomb, mb_blk0_off + 4, 512 * 1048576)
        structured_mutations.append(("惡意超限 raw_len (解壓炸彈)", _repack_with_valid_footer(mut_bomb)))

        # 變異 B：索引重疊攻擊 (讓 block 1 的 block_offset 倒退指向 block 0)
        mut_overlap = bytearray(mb_valid[:-FOOTER_STRUCT.size])
        struct.pack_into("<Q", mut_overlap, m_idx_off + 16 + 8, mb_blk0_off)
        structured_mutations.append(("索引重疊與非遞增偏移攻擊", _repack_with_valid_footer(mut_overlap)))

        # 變異 C：區塊 stored_len 越界侵佔下一區塊空間
        mut_overflow = bytearray(mb_valid[:-FOOTER_STRUCT.size])
        struct.pack_into("<I", mut_overflow, mb_blk0_off + 8, MAX_PAYLOAD_LEN)
        structured_mutations.append(("區塊 stored_len 越界覆蓋", _repack_with_valid_footer(mut_overflow)))

        # 變異 D：隨機構造 15 組結構欄位變異（隨機修改 header/index/block_header 欄位並維持合法尾端雜湊）
        for trial in range(15):
            mut_rand = bytearray(mb_valid[:-FOOTER_STRUCT.size])
            target_zone = rng.choice(["header", "block_hdr", "index"])
            if target_zone == "header":
                pos = rng.randint(8, HEADER_STRUCT.size - 1)
            elif target_zone == "block_hdr":
                pos = mb_blk0_off + rng.randint(0, 15)
            else:
                pos = m_idx_off + rng.randint(0, b_cnt * 16 - 1)
            mut_rand[pos] ^= rng.randint(1, 255)
            structured_mutations.append((f"結構欄位隨機變異 #{trial+1} ({target_zone})", _repack_with_valid_footer(mut_rand)))

        for mut_name, mut_blob in structured_mutations:
            mut_path = os.path.join(workdir, "fuzz_case.swlc")
            out_unpack = os.path.join(workdir, "fuzz_out.bin")
            with open(mut_path, "wb") as f:
                f.write(mut_blob)
            try:
                unpack_file(mut_path, out_unpack)
                raise AssertionError(f"[失敗] 結構變異未被攔截: {mut_name}")
            except SWLCError:
                # 確認失敗後未殘留任何暫存檔或輸出檔
                leftovers = [fn for fn in os.listdir(workdir) if fn.startswith(".swlc_unpack_")]
                assert not leftovers, f"[失敗] {mut_name} 失敗後殘留暫存檔: {leftovers}"
                assert not os.path.exists(out_unpack), f"[失敗] {mut_name} 失敗後竟產生輸出檔"

        print(f"[PASS] 結構化 Fuzzing 測試      | {len(structured_mutations)} 組重算尾端雜湊變異全數拒絕且零暫存殘留")

        # 測試 5 (建議 4)：寫入期間來源檔遭外部修改偵測測試
        race_src = os.path.join(workdir, "race_src.bin")
        with open(race_src, "wb") as f:
            f.write(b"INITIAL_CONTENT" * 1000)
        # 透過 monkeypatch 模擬讀取後、提交前來源檔案被外部竄改
        orig_capture = _capture_file_identity
        call_counter = {"n": 0}

        def _simulated_race_capture(p: str) -> Tuple[int, int, int, int]:
            call_counter["n"] += 1
            res = orig_capture(p)
            if call_counter["n"] >= 2:
                # 模擬檔案大小或修改時間發生變動
                return (res[0], res[1], res[2] + 1, res[3] + 999999)
            return res

        globals()["_capture_file_identity"] = _simulated_race_capture
        try:
            try:
                pack_file(race_src, os.path.join(workdir, "race_out.swlc"))
                raise AssertionError("[失敗] 未偵測到寫入期間來源檔案被修改！")
            except SWLCError:
                leftovers = [fn for fn in os.listdir(workdir) if fn.startswith(".swlc_tmp_")]
                assert not leftovers, f"[失敗] 來源變動中止後殘留暫存檔: {leftovers}"
                print("[PASS] 來源競爭寫入防護測試     | 成功偵測來源檔案狀態變更並安全回滾")
        finally:
            globals()["_capture_file_identity"] = orig_capture

        # 測試 6：自我解壓縮種子 (pack --sfx) — 單一 .py 直接還原 + verify/read
        import subprocess

        sfx_src = os.path.join(workdir, "sfx_seed.txt")
        sfx_data = ("自我解壓縮種子：零依賴、隨處可跑、自帶驗證。\n" * 500).encode("utf-8")
        with open(sfx_src, "wb") as f:
            f.write(sfx_data)
        sfx_path = os.path.join(workdir, "sfx_seed.py")
        pack_sfx(sfx_src, sfx_path)

        restore_dir = os.path.join(workdir, "sfx_restore")
        os.makedirs(restore_dir)
        run = subprocess.run(
            [sys.executable, sfx_path], cwd=restore_dir,
            capture_output=True, text=True, timeout=120,
        )
        assert run.returncode == 0, f"[失敗] SFX 還原執行失敗: {run.stderr}"
        with open(os.path.join(restore_dir, "sfx_seed.txt"), "rb") as f:
            assert f.read() == sfx_data, "[失敗] SFX 還原逐位元組不一致！"

        run_verify = subprocess.run(
            [sys.executable, sfx_path, "verify"], cwd=restore_dir,
            capture_output=True, text=True, timeout=120,
        )
        assert run_verify.returncode == 0 and '"status": "OK"' in run_verify.stdout, \
            f"[失敗] SFX verify 失敗: {run_verify.stderr}"

        run_read = subprocess.run(
            [sys.executable, sfx_path, "read", "0", "30"], cwd=restore_dir,
            capture_output=True, timeout=120,
        )
        assert run_read.returncode == 0 and run_read.stdout == sfx_data[:30], \
            "[失敗] SFX read 局部讀取不一致！"
        print("[PASS] 自我解壓縮種子測試       | 單一 .py 還原/verify/read 全過，逐位元組一致")

    print("=== 所有 P0-RC2 驗收門檻與安全契約測試全數通過！ ===")


# =====================================================================
# 06. 命令列介面 (CLI)
# =====================================================================
def main() -> None:
    # 自我解壓縮檔：內嵌容器時，無參數或 SFX 指令直接走 _sfx_main。
    # pack / selftest 等原有指令仍可用（此檔同時是完整工具）。
    if _SFX_PAYLOAD_B85:
        argv = sys.argv[1:]
        if not argv or argv[0] in ("unpack", "verify", "inspect", "read", "-h", "--help", "help"):
            try:
                _sfx_main(argv)
            except (SWLCError, FileNotFoundError, OSError, ValueError, IndexError) as e:
                print(f"[錯誤 / 拒絕執行] {e}", file=sys.stderr)
                sys.exit(1)
            return

    parser = argparse.ArgumentParser(
        description="SEED-WAVE-LC v0.1 (P0-RC2) 波動式無損資料壓縮與種子儲存工具"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # pack
    p_pack = subparsers.add_parser("pack", help="將檔案無損封裝為 .swlc 容器")
    p_pack.add_argument("input", help="輸入原始檔案路徑")
    p_pack.add_argument("output", help="輸出 .swlc 檔案路徑（--sfx 時為 .py 自我解壓縮檔）")
    p_pack.add_argument(
        "--sfx",
        action="store_true",
        help="產生自我解壓縮種子：單一 .py 合一解壓程式碼與容器資料，python3 檔案.py 直接還原",
    )

    # unpack
    p_unpack = subparsers.add_parser("unpack", help="解碼並還原 .swlc 容器為原始檔案")
    p_unpack.add_argument("file", help="輸入 .swlc 檔案路徑")
    p_unpack.add_argument("output", help="還原輸出檔案路徑")

    # verify
    p_verify = subparsers.add_parser("verify", help="完整驗證 .swlc 容器結構與所有區塊雜湊")
    p_verify.add_argument("file", help="輸入 .swlc 檔案路徑")

    # read
    p_read = subparsers.add_parser("read", help="局部區段隨機讀取 (僅執行局部區塊校驗)")
    p_read.add_argument("file", help="輸入 .swlc 檔案路徑")
    p_read.add_argument("offset", type=int, help="起始位元組偏移量")
    p_read.add_argument("length", type=int, help="讀取長度 (位元組)")
    p_read.add_argument("-o", "--output", help="將讀取區段寫入指定檔案（預設輸出至 stdout）")
    p_read.add_argument(
        "--scan-index",
        action="store_true",
        help="額外執行全域結構性索引與所有區塊標頭掃描（不解壓無關區塊）",
    )

    # inspect
    p_inspect = subparsers.add_parser("inspect", help="檢視 .swlc 容器清單與各區塊編碼器選用統計")
    p_inspect.add_argument("file", help="輸入 .swlc 檔案路徑")
    p_inspect.add_argument(
        "--structure-only",
        action="store_true",
        help="僅驗證容器尾端雜湊與全域區塊標頭結構（不解壓縮 payload，適合超大檔案快速檢查）",
    )

    # selftest
    subparsers.add_parser("selftest", help="執行 P0-RC2 驗收基準與結構化 Fuzzing 安全測試")

    args = parser.parse_args()

    try:
        if args.command == "pack":
            if args.sfx:
                res = pack_sfx(args.input, args.output)
            else:
                res = pack_file(args.input, args.output)
            print(json.dumps(res, ensure_ascii=False, indent=2))

        elif args.command == "unpack":
            res = unpack_file(args.file, args.output)
            print(json.dumps(res, ensure_ascii=False, indent=2))

        elif args.command == "verify":
            res = verify_container(args.file, verify_all_blocks=True)
            print(json.dumps(res, ensure_ascii=False, indent=2))

        elif args.command == "read":
            reader = SWLCReader(args.file)
            if args.scan_index:
                reader.scan_all_block_headers()
            data, verified_blocks = reader.read_range(args.offset, args.length)
            scope_note = (
                "已驗證容器尾端雜湊 + 全域索引與標頭結構 + 目標區塊資料（未解壓其餘區塊）"
                if args.scan_index
                else "已驗證容器尾端雜湊 + 目標區塊資料（未掃描其餘區塊索引與內容）"
            )
            if args.output:
                with open(args.output, "wb") as fout:
                    fout.write(data)
                print(
                    f"[局部校驗完成] 已寫入 {len(data)} B 至 {args.output} "
                    f"(已驗證區塊: {verified_blocks}；範圍說明：{scope_note})"
                )
            else:
                sys.stdout.buffer.write(data)
                sys.stderr.write(
                    f"\n[局部校驗完成] 讀取 {len(data)} B (已驗證區塊: {verified_blocks}；範圍說明：{scope_note})\n"
                )

        elif args.command == "inspect":
            if args.structure_only:
                reader = SWLCReader(args.file)
                headers = reader.scan_all_block_headers()
                res = {
                    "status": "STRUCTURE_OK (未解壓 payload)",
                    "file_size": reader.file_size,
                    "manifest": reader.manifest,
                    "block_count": reader.block_count,
                    "blocks": headers,
                }
            else:
                res = verify_container(args.file, verify_all_blocks=True)
            print(json.dumps(res, ensure_ascii=False, indent=2))

        elif args.command == "selftest":
            run_selftest()

    except (SWLCError, FileNotFoundError, OSError) as e:
        print(f"[錯誤 / 拒絕執行] {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()