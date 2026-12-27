"""
Arabic Messaging Ultra-Compact Binary Codec & Frequency-Prioritized Index.

Encoding format (self-delimiting, lossless):
  - 0x00 .. 0x7C (125 slots) : Tier 1 ultra-common words (1 byte)
  - 0x7D                      : Newline token '\\n' (1 byte)
  - 0x7E                      : No-space joiner (next token attaches without space) (1 byte)
  - 0x7F + len(1B) + utf8     : Raw UTF-8 fallback for OOV words/emojis/numbers
  - 0x8000 .. 0xBFFF (16,384) : Tier 2 common words (2 bytes: 10xxxxxx xxxxxxxx)
  - 0xC00000 .. 0xFFFFFF      : Tier 3 remaining dictionary words (3 bytes: 11xxxxxx...)
"""

from __future__ import annotations

import array
import mmap
import os
import re
import struct
import time
import zlib
from typing import Dict, List

# Curated top-125+ ultra-common Arabic chat & MSA words (Tier 1 = 1 byte each)
COMMON_WORDS_TIER1: List[str] = [
    # Pronouns & prepositions & particles
    "في", "من", "على", "إلى", "الى", "عن", "مع", "و", "أو", "او",
    "أن", "ان", "إن", "لا", "نعم", "ما", "هل", "كيف", "أين", "اين",
    "متى", "لماذا", "ليش", "شو", "إيه", "ايه", "هذا", "هذه", "ذلك", "تلك",
    "أنا", "انا", "أنت", "انت", "أنتي", "انتي", "هو", "هي", "نحن", "هم",
    "كل", "بعض", "غير", "عند", "بين", "بعد", "قبل", "تحت", "فوق", "حول",
    "حتى", "إذا", "اذا", "لو", "لكن", "لأن", "لان", "بس", "يعني", "جدا",
    "فقط", "أيضا", "ايضا", "هنا", "هناك", "الآن", "الان", "اليوم", "غدا", "أمس",
    # Greetings & chat staples
    "السلام", "عليكم", "سلام", "مرحبا", "أهلا", "اهلا", "صباح", "مساء", "الخير", "النور",
    "شكرا", "عفوا", "جزاك", "الله", "خيرا", "خير", "الحمد", "لله", "ماشاء", "تبارك",
    "تمام", "طيب", "حسنا", "ممتاز", "ممكن", "أكيد", "اكيد", "طبعا", "إن", "شاء",
    "يارب", "آمين", "امين", "مبروك", "تسلم", "ربي", "يحفظك", "اخبارك", "أخبارك", "الحال",
    # Common verbs & nouns
    "كان", "يكون", "أريد", "اريد", "عايز", "أحتاج", "احتاج", "أعرف", "اعرف", "أفهم",
    "رسالة", "رقم", "وقت", "يوم", "ساعة",
]

# Additional common words placed right at the start of Tier 2 (2 bytes)
COMMON_WORDS_TIER2_PRIORITY: List[str] = [
    "ورحمة", "وبركاته", "وعليكم", "وصبحكم", "ومساكم", "الرحمن", "الرحيم",
    "بخير", "الحمدلله", "انشاءالله", "مش", "مفيش", "فين", "إزاي", "ازاي",
    "كده", "ليه", "عشان", "علشان", "دلوقتي", "بكرة", "امبارح", "لسه",
    "أرسل", "ارسل", "وصل", "وصلت", "شوف", "شفته", "قريت", "فهمت",
    "عمل", "شغل", "بيت", "مكان", "طريق", "سيارة", "فلوس", "حساب",
    "صورة", "فيديو", "ملف", "رابط", "تطبيق", "برنامج", "نت", "انترنت",
    "سؤال", "جواب", "مشكلة", "حل", "فكرة", "موضوع", "كلام", "حاجة",
    "واحد", "اثنين", "ثلاثة", "أربعة", "خمسة", "عشرة", "مية", "ألف",
    "جديد", "قديم", "كبير", "صغير", "كثير", "قليل", "سريع", "بطيء",
    "أول", "ثاني", "آخر", "دائما", "أبدا", "أحيانا", "غالبا", "تقريبا",
    "معليش", "آسف", "اسف", "معلش", "عادي", "لازم", "ضروري", "مهم",
    "أحب", "احب", "أعمل", "اعمل", "أروح", "اروح", "أجي", "اجي",
    "أشوف", "اشوف", "أسمع", "اسمع", "أقول", "اقول", "أكتب", "اكتب",
]

CTRL_NEWLINE = 0x7D
CTRL_NOSPACE = 0x7E
CTRL_RAW = 0x7F
TIER1_LIMIT = 125                 # 0x00 .. 0x7C
TIER2_LIMIT = TIER1_LIMIT + 16384 # 16,509
TIER3_LIMIT = TIER2_LIMIT + 4194304

_TRIPLE_RE = re.compile(r"(.)\1\1")
_TOKEN_RE = re.compile(r"\n| +|[،؟.!?:؛()\[\]«»\"']|[^\s،؟.!?:؛()\[\]«»\"']+")


def build_ordered_dictionary(
    source_path: str,
    output_path: str,
    drop_triple_repeats: bool = True,
) -> int:
    """
    Reads raw arabic-words.txt, prioritizes common words + shorter clean words,
    and writes the ordered dictionary to output_path.
    """
    seen = set()
    tier1_and_priority: List[str] = []

    for w in COMMON_WORDS_TIER1 + COMMON_WORDS_TIER2_PRIORITY:
        if w and w not in seen:
            seen.add(w)
            tier1_and_priority.append(w)

    # Bucket remaining words by (is_triple_repeat, length) for fast O(N) ordering
    buckets: Dict[tuple, List[str]] = {}
    with open(source_path, "r", encoding="utf-8") as f:
        for line in f:
            w = line.strip()
            if not w or w in seen:
                continue
            has_triple = bool(_TRIPLE_RE.search(w))
            if drop_triple_repeats and has_triple:
                continue
            seen.add(w)
            key = (1 if has_triple else 0, len(w))
            buckets.setdefault(key, []).append(w)

    total = len(tier1_and_priority)
    with open(output_path, "w", encoding="utf-8") as out:
        for w in tier1_and_priority:
            out.write(w + "\n")
        for key in sorted(buckets.keys()):
            words = buckets[key]
            words.sort()
            total += len(words)
            for w in words:
                out.write(w + "\n")

    return total


class ArabicCodec:
    """Encodes and decodes Arabic chat messages using a frequency-ordered word index."""

    def __init__(self, dict_path: str, max_words: int | None = None) -> None:
        self.words: List[str] = []
        self.word_to_id: Dict[str, int] = {}
        with open(dict_path, "r", encoding="utf-8") as f:
            for idx, line in enumerate(f):
                if max_words is not None and idx >= max_words:
                    break
                w = line.rstrip("\r\n")
                if w:
                    self.words.append(w)
                    self.word_to_id[w] = len(self.words) - 1

    def _encode_id(self, idx: int, out: bytearray) -> None:
        if idx < TIER1_LIMIT:
            out.append(idx)
        elif idx < TIER2_LIMIT:
            val = idx - TIER1_LIMIT
            out.append(0x80 | (val >> 8))
            out.append(val & 0xFF)
        elif idx < TIER3_LIMIT:
            val = idx - TIER2_LIMIT
            out.append(0xC0 | (val >> 16))
            out.append((val >> 8) & 0xFF)
            out.append(val & 0xFF)
        else:
            raise ValueError(f"Word index {idx} exceeds 3-byte capacity")

    @staticmethod
    def _encode_raw(text: str, out: bytearray) -> None:
        raw = text.encode("utf-8")
        # Split into chunks of max 255 bytes if extremely long
        pos = 0
        while pos < len(raw):
            chunk = raw[pos : pos + 255]
            out.append(CTRL_RAW)
            out.append(len(chunk))
            out.extend(chunk)
            if pos + 255 < len(raw):
                out.append(CTRL_NOSPACE)
            pos += 255

    def encode(self, text: str) -> bytes:
        if not text:
            return b""

        out = bytearray()
        tokens = _TOKEN_RE.findall(text)
        expect_space = False

        for tok in tokens:
            if tok == "\n":
                out.append(CTRL_NEWLINE)
                expect_space = False
                continue

            if tok[0] == " ":
                if expect_space and len(tok) == 1:
                    # Consumed implicitly by the next token
                    expect_space = False
                    continue
                # Leading/trailing/multiple spaces: emit raw spaces without extra space
                if expect_space:
                    out.append(CTRL_NOSPACE)
                self._encode_raw(tok, out)
                expect_space = False
                continue

            # Non-space token
            if expect_space:
                # Previous token was non-space and no space appeared before this token
                out.append(CTRL_NOSPACE)

            idx = self.word_to_id.get(tok)
            if idx is not None:
                self._encode_id(idx, out)
            else:
                self._encode_raw(tok, out)

            expect_space = True

        # If trailing single space was consumed as implicit, restore it
        if tokens and tokens[-1] == " ":
            out.append(CTRL_NOSPACE)
            self._encode_raw(" ", out)

        return bytes(out)

    def decode(self, data: bytes) -> str:
        parts: List[str] = []
        i = 0
        n = len(data)
        need_space = False
        suppress_next_space = False

        while i < n:
            b = data[i]
            if b == CTRL_NEWLINE:
                parts.append("\n")
                need_space = False
                suppress_next_space = False
                i += 1
                continue

            if b == CTRL_NOSPACE:
                suppress_next_space = True
                i += 1
                continue

            if b == CTRL_RAW:
                length = data[i + 1]
                chunk = data[i + 2 : i + 2 + length].decode("utf-8")
                i += 2 + length
                if need_space and not suppress_next_space:
                    parts.append(" ")
                parts.append(chunk)
                need_space = not chunk.endswith(" ")
                suppress_next_space = False
                continue

            if b < 0x80:
                idx = b
                i += 1
            elif (b & 0xC0) == 0x80:
                val = ((b & 0x3F) << 8) | data[i + 1]
                idx = TIER1_LIMIT + val
                i += 2
            else:
                val = ((b & 0x3F) << 16) | (data[i + 1] << 8) | data[i + 2]
                idx = TIER2_LIMIT + val
                i += 3

            if need_space and not suppress_next_space:
                parts.append(" ")
            parts.append(self.words[idx])
            need_space = True
            suppress_next_space = False

        return "".join(parts)


_INDEX_MAGIC = b"ARIX"
_INDEX_VERSION = 1
_HEADER_FMT = "<4sIII"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)


def build_binary_index(ordered_dict_path: str, index_bin_path: str) -> int:
    """
    Compiles ordered_dict_path into a memory-mappable binary index (ARIX format)
    with an open-addressed hash table for O(1) word->id and offset table for O(1) id->word.
    """
    offsets = array.array("I", [0])
    blob = bytearray()

    with open(ordered_dict_path, "r", encoding="utf-8") as f:
        for line in f:
            w = line.rstrip("\r\n")
            if not w:
                continue
            b = w.encode("utf-8")
            blob.extend(b)
            offsets.append(len(blob))

    count = len(offsets) - 1
    # Next power of 2 >= count * 2 for <= 50% load factor
    ht_slots = 1
    while ht_slots < count * 2:
        ht_slots <<= 1
    ht_mask = ht_slots - 1

    ht = array.array("I", [0]) * ht_slots
    crc32 = zlib.crc32
    for idx in range(count):
        s = offsets[idx]
        e = offsets[idx + 1]
        slot = crc32(blob[s:e]) & ht_mask
        while ht[slot] != 0:
            slot = (slot + 1) & ht_mask
        ht[slot] = idx + 1

    with open(index_bin_path, "wb") as out:
        out.write(struct.pack(_HEADER_FMT, _INDEX_MAGIC, _INDEX_VERSION, count, ht_slots))
        ht.tofile(out)
        offsets.tofile(out)
        out.write(blob)

    return count


class MmapArabicCodec:
    """
    Zero-RAM-overhead Arabic codec using OS memory-mapped binary index (arabic-index.bin).
    Supports all 3.48M+ words with ~0 MB Python heap usage and instant startup.
    """

    def __init__(self, index_bin_path: str) -> None:
        self._file = open(index_bin_path, "rb")
        self._mm = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)

        magic, version, count, ht_slots = struct.unpack_from(_HEADER_FMT, self._mm, 0)
        if magic != _INDEX_MAGIC or version != _INDEX_VERSION:
            self.close()
            raise ValueError("Invalid or unsupported ARIX index file")

        self.count = count
        self._ht_mask = ht_slots - 1
        self._ht_offset = _HEADER_SIZE
        self._offsets_offset = _HEADER_SIZE + ht_slots * 4
        self._blob_offset = self._offsets_offset + (count + 1) * 4

    def close(self) -> None:
        if getattr(self, "_mm", None) is not None:
            self._mm.close()
            self._mm = None
        if getattr(self, "_file", None) is not None:
            self._file.close()
            self._file = None

    def __enter__(self) -> "MmapArabicCodec":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def _get_word_bytes(self, idx: int) -> bytes:
        s, e = struct.unpack_from("<II", self._mm, self._offsets_offset + idx * 4)
        return self._mm[self._blob_offset + s : self._blob_offset + e]

    def _lookup_id(self, word_bytes: bytes) -> int | None:
        slot = zlib.crc32(word_bytes) & self._ht_mask
        mm = self._mm
        ht_off = self._ht_offset
        off_off = self._offsets_offset
        blob_off = self._blob_offset
        mask = self._ht_mask
        unpack_u32 = struct.unpack_from

        while True:
            entry = unpack_u32("<I", mm, ht_off + slot * 4)[0]
            if entry == 0:
                return None
            idx = entry - 1
            s, e = unpack_u32("<II", mm, off_off + idx * 4)
            if mm[blob_off + s : blob_off + e] == word_bytes:
                return idx
            slot = (slot + 1) & mask

    def _encode_id(self, idx: int, out: bytearray) -> None:
        if idx < TIER1_LIMIT:
            out.append(idx)
        elif idx < TIER2_LIMIT:
            val = idx - TIER1_LIMIT
            out.append(0x80 | (val >> 8))
            out.append(val & 0xFF)
        elif idx < TIER3_LIMIT:
            val = idx - TIER2_LIMIT
            out.append(0xC0 | (val >> 16))
            out.append((val >> 8) & 0xFF)
            out.append(val & 0xFF)
        else:
            raise ValueError(f"Word index {idx} exceeds 3-byte capacity")

    @staticmethod
    def _encode_raw(text: str, out: bytearray) -> None:
        raw = text.encode("utf-8")
        pos = 0
        while pos < len(raw):
            chunk = raw[pos : pos + 255]
            out.append(CTRL_RAW)
            out.append(len(chunk))
            out.extend(chunk)
            if pos + 255 < len(raw):
                out.append(CTRL_NOSPACE)
            pos += 255

    def encode(self, text: str) -> bytes:
        if not text:
            return b""

        out = bytearray()
        tokens = _TOKEN_RE.findall(text)
        expect_space = False

        for tok in tokens:
            if tok == "\n":
                out.append(CTRL_NEWLINE)
                expect_space = False
                continue

            if tok[0] == " ":
                if expect_space and len(tok) == 1:
                    expect_space = False
                    continue
                if expect_space:
                    out.append(CTRL_NOSPACE)
                self._encode_raw(tok, out)
                expect_space = False
                continue

            if expect_space:
                out.append(CTRL_NOSPACE)

            idx = self._lookup_id(tok.encode("utf-8"))
            if idx is not None:
                self._encode_id(idx, out)
            else:
                self._encode_raw(tok, out)

            expect_space = True

        if tokens and tokens[-1] == " ":
            out.append(CTRL_NOSPACE)
            self._encode_raw(" ", out)

        return bytes(out)

    def decode(self, data: bytes) -> str:
        parts: List[str] = []
        i = 0
        n = len(data)
        need_space = False
        suppress_next_space = False

        while i < n:
            b = data[i]
            if b == CTRL_NEWLINE:
                parts.append("\n")
                need_space = False
                suppress_next_space = False
                i += 1
                continue

            if b == CTRL_NOSPACE:
                suppress_next_space = True
                i += 1
                continue

            if b == CTRL_RAW:
                length = data[i + 1]
                chunk = data[i + 2 : i + 2 + length].decode("utf-8")
                i += 2 + length
                if need_space and not suppress_next_space:
                    parts.append(" ")
                parts.append(chunk)
                need_space = not chunk.endswith(" ")
                suppress_next_space = False
                continue

            if b < 0x80:
                idx = b
                i += 1
            elif (b & 0xC0) == 0x80:
                val = ((b & 0x3F) << 8) | data[i + 1]
                idx = TIER1_LIMIT + val
                i += 2
            else:
                val = ((b & 0x3F) << 16) | (data[i + 1] << 8) | data[i + 2]
                idx = TIER2_LIMIT + val
                i += 3

            if need_space and not suppress_next_space:
                parts.append(" ")
            parts.append(self._get_word_bytes(idx).decode("utf-8"))
            need_space = True
            suppress_next_space = False

        return "".join(parts)


if __name__ == "__main__":
    import tracemalloc

    base_dir = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(base_dir, "arabic-words.txt")
    ordered = os.path.join(base_dir, "arabic-words-ordered.txt")
    index_bin = os.path.join(base_dir, "arabic-index.bin")

    if not os.path.exists(ordered):
        t0 = time.perf_counter()
        count = build_ordered_dictionary(src, ordered, drop_triple_repeats=True)
        print(f"Built ordered dictionary: {count:,} words in {time.perf_counter() - t0:.2f}s")

    if not os.path.exists(index_bin):
        t0 = time.perf_counter()
        count = build_binary_index(ordered, index_bin)
        size_mb = os.path.getsize(index_bin) / (1024 * 1024)
        print(f"Built binary mmap index: {count:,} words ({size_mb:.1f} MB) in {time.perf_counter() - t0:.2f}s")

    tracemalloc.start()
    t2 = time.perf_counter()
    codec = MmapArabicCodec(index_bin)
    t3 = time.perf_counter()
    cur_mem, peak_mem = tracemalloc.get_traced_memory()
    print(f"Loaded MmapArabicCodec ({codec.count:,} words) in {(t3 - t2)*1000:.2f} ms | Python heap: {cur_mem / 1024:.1f} KB")

    samples = [
        "السلام عليكم ورحمة الله وبركاته",
        "كيف حالك اليوم؟ أنا بخير والحمد لله",
        "ممكن ترسل لي الملف الآن على الواتساب؟",
        "شكرا جزيلا لك، جزاك الله خيرا",
        "صباح الخير، هل الاجتماع الساعة 10 صباحا؟",
        "مرحبا يا أحمد، أين أنت الآن؟",
    ]

    print("\n--- Compression Benchmark (MmapArabicCodec) ---")
    total_raw = 0
    total_enc = 0
    for s in samples:
        raw_bytes = len(s.encode("utf-8"))
        enc = codec.encode(s)
        dec = codec.decode(enc)
        assert dec == s, f"Mismatch: {dec!r} != {s!r}"
        total_raw += raw_bytes
        total_enc += len(enc)
        saving = (1 - len(enc) / raw_bytes) * 100
        print(f"UTF-8: {raw_bytes:3d} B -> Codec: {len(enc):3d} B (saved {saving:5.1f}%) | {s}")

    cur_mem, peak_mem = tracemalloc.get_traced_memory()
    overall = (1 - total_enc / total_raw) * 100
    print(f"\nTotal: {total_raw} B -> {total_enc} B (Overall saving: {overall:.1f}%)")
    print(f"Python heap after encode/decode: current={cur_mem / 1024:.1f} KB, peak={peak_mem / 1024:.1f} KB")
    codec.close()
