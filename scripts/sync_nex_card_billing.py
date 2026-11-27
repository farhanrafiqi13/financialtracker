#!/usr/bin/env python3
"""Pipeline ekstraksi & sinkronisasi tagihan e-Statement Kartu Kredit BRI Nex Card.

Alur kerja:
1. Mengambil PDF e-Statement terbaru (Base64) dari GAS Bridge (`getLatestBillingPdf`),
   atau membaca file PDF lokal via `--local-pdf` untuk pengujian offline.
2. Mendekripsi PDF sepenuhnya di memori (`io.BytesIO`) tanpa pernah menulis PDF
   hasil dekripsi ke disk.
3. Mengekstrak `tagihanBaru`, `jatuhTempo`, dan `periode` dengan strategi 3 lapis:
   tabel pdfplumber, baris berkolom multi-line, dan regex label+nilai.
4. Mengirim payload terstruktur ke GAS Bridge (`upsertAgendaTagihan`) memakai
   `Content-Type: text/plain;charset=utf-8`.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import datetime as dt
import io
import json
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import pdfplumber  # type: ignore
except ImportError:  # pragma: no cover - ditangani saat runtime
    pdfplumber = None  # type: ignore

try:
    from pypdf import PdfReader, PdfWriter  # type: ignore
except ImportError:  # pragma: no cover - ditangani saat runtime
    PdfReader = None  # type: ignore
    PdfWriter = None  # type: ignore

try:
    import requests  # type: ignore
except ImportError:  # pragma: no cover - ditangani saat runtime
    requests = None  # type: ignore


LOG_PREFIX = "[FLOWSYNC:BILLING]"
DEFAULT_BILL_NAME = "Kartu Kredit BRI Nex Card"
HTTP_TIMEOUT_SECONDS = 60

logging.addLevelName(logging.WARNING, "WARN")
logging.basicConfig(
    level=logging.INFO,
    format=f"{LOG_PREFIX} %(levelname)s %(message)s",
)
logger = logging.getLogger("flowsync.billing")

MONTH_MAP: Dict[str, int] = {
    # Indonesia & variasi ejaan lama
    "jan": 1,
    "januari": 1,
    "feb": 2,
    "peb": 2,
    "februari": 2,
    "pebruari": 2,
    "mar": 3,
    "maret": 3,
    "apr": 4,
    "april": 4,
    "mei": 5,
    "jun": 6,
    "juni": 6,
    "jul": 7,
    "juli": 7,
    "agu": 8,
    "ags": 8,
    "agt": 8,
    "agustus": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "okt": 10,
    "oktober": 10,
    "nov": 11,
    "nop": 11,
    "november": 11,
    "nopember": 11,
    "des": 12,
    "desember": 12,
    # Inggris
    "january": 1,
    "february": 2,
    "march": 3,
    "may": 5,
    "june": 6,
    "july": 7,
    "aug": 8,
    "august": 8,
    "oct": 10,
    "october": 10,
    "dec": 12,
    "december": 12,
}

DATE_TOKEN_PATTERN = (
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\d{1,2}[\s/-]+[A-Za-z]{3,12}[\s/-]+\d{2,4}"
    r"|[A-Za-z]{3,12}\s+\d{1,2},?\s+\d{2,4}"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
)

NOMINAL_TOKEN_PATTERN = (
    r"(?:(?:RP|IDR)\.?\s*)?\d[\d.,\s]{0,20}\d"
    r"|(?:(?:RP|IDR)\.?\s*)?\d+"
)

CARD_PAN_RE = re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")
DIAGNOSTIC_KW_RE = re.compile(
    r"(?i)\b(?:TAGIHAN|TEMPO|DUE|BALANCE|DATE|TANGGAL|PEMBAYARAN|BAYAR|BATAS|PAYMENT)\b"
)

DUE_DATE_LABEL_PATTERN = (
    r"(?:TANGGAL\s+JATUH\s+TEMPO\s+PEMBAYARAN|JATUH\s+TEMPO\s+PEMBAYARAN|"
    r"TANGGAL\s+JATUH\s+TEMPO|TANGGAL\s+PEMBAYARAN|"
    r"TGL\.?\s*(?:JATUH\s+TEMPO|BAYAR|PEMBAYARAN)|"
    r"BATAS\s+(?:AKHIR\s+)?PEMBAYARAN|"
    r"PAYMENT\s+DUE\s+DATE|DUE\s+DATE|PAYMENT\s+DATE|JATUH\s+TEMPO)"
)
DUE_HEADER_RE = re.compile(rf"(?i){DUE_DATE_LABEL_PATTERN}")
STMT_HEADER_RE = re.compile(
    r"(?i)(?:TANGGAL\s+CETAK(?:\s+TAGIHAN)?|TANGGAL\s+TAGIHAN|TANGGAL\s+PENAGIHAN|STATEMENT\s+DATE|PERIODE\s+TAGIHAN)"
)
TAGIHAN_BARU_PATTERN = (
    r"(?:TOTAL\s+TAGIHAN\s+BARU|TAGIHAN\s+BARU|TAGIHAN\s+BULAN\s+INI|"
    r"TOTAL\s+NEW\s+BALANCE|NEW\s+BALANCE)"
)
TAGIHAN_BARU_HEADER_RE = re.compile(rf"(?i){TAGIHAN_BARU_PATTERN}")
PREV_BALANCE_RE = re.compile(r"(?i)(?:TAGIHAN\s+SEBELUMNYA|TAGIHAN\s+BULAN\s+LALU|PREVIOUS\s+BALANCE)")
HEADER_LINE_HINT_RE = re.compile(
    r"(?i)\b(?:TAGIHAN|TEMPO|DUE|BALANCE|DATE|TANGGAL|KARTU|CARD|MINIMUM|PAYMENT|PEMBAYARAN|BAYAR|BATAS)\b"
)


def redact_sensitive_diagnostic(text: str) -> str:
    """Samarkan nomor kartu kredit 16 digit pada potongan log diagnostik."""
    return CARD_PAN_RE.sub("[CARD_REDACTED]", str(text or ""))


def extract_diagnostic_snippet(text: str, max_lines: int = 24) -> List[str]:
    """Ambil baris kunci + 1 baris sesudahnya secara terbatas dan ter-redaksi."""
    if not text:
        return []
    raw_lines = text.splitlines()
    selected_indices: List[int] = []
    seen = set()

    for idx, line in enumerate(raw_lines):
        if DIAGNOSTIC_KW_RE.search(line):
            for candidate_idx in (idx, idx + 1):
                if 0 <= candidate_idx < len(raw_lines) and candidate_idx not in seen:
                    seen.add(candidate_idx)
                    selected_indices.append(candidate_idx)
                    if len(selected_indices) >= max_lines:
                        break
        if len(selected_indices) >= max_lines:
            break

    return [redact_sensitive_diagnostic(raw_lines[i].rstrip()) for i in selected_indices]


def parse_nominal_idr(raw: str) -> int:
    """Konversi string nominal Rupiah (format ID/US/spasi) menjadi integer IDR."""
    if raw is None:
        raise ValueError("Nominal kosong.")

    cleaned = str(raw).strip()
    cleaned = re.sub(r"(?i)\b(?:RP|IDR)\b\.?", "", cleaned).strip()
    match = re.search(r"[\d][0-9.,\s]*[\d]|[\d]", cleaned)
    if not match:
        raise ValueError(f"Format nominal tidak valid: {raw!r}")

    num_str = re.sub(r"\s+", "", match.group(0))
    has_dot = "." in num_str
    has_comma = "," in num_str

    if has_dot and has_comma:
        # Pemisah paling kanan adalah pemisah desimal
        if num_str.rfind(",") > num_str.rfind("."):
            integer_part = num_str.rsplit(",", 1)[0].replace(".", "").replace(",", "")
        else:
            integer_part = num_str.rsplit(".", 1)[0].replace(",", "").replace(".", "")
    elif has_comma:
        if re.fullmatch(r"\d+,\d{1,2}", num_str):
            integer_part = num_str.split(",", 1)[0]
        else:
            integer_part = num_str.replace(",", "")
    elif has_dot:
        if re.fullmatch(r"\d+\.\d{1,2}", num_str):
            integer_part = num_str.split(".", 1)[0]
        else:
            integer_part = num_str.replace(".", "")
    else:
        integer_part = num_str

    if not integer_part.isdigit():
        raise ValueError(f"Gagal mengurai angka nominal dari: {raw!r}")

    return int(integer_part)


def parse_date_to_iso(raw: str) -> str:
    """Konversi string tanggal (ID/EN/singkat/slash/dash/ISO) ke ISO `YYYY-MM-DD`."""
    if not raw or not str(raw).strip():
        raise ValueError("Tanggal kosong.")

    text = re.sub(r"\s+", " ", str(raw).strip())
    text = re.sub(r"^[A-Za-z]+,\s*", "", text).replace(",", " ").strip()

    # 1. Format ISO YYYY-MM-DD atau YYYY/MM/DD
    m_iso = re.search(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", text)
    if m_iso:
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        return dt.date(year, month, day).isoformat()

    # 2. Format DD MMM YYYY, DD-MMM-YYYY, DD MMM YY, atau DD-MMM-YY
    m_named = re.search(
        r"\b(\d{1,2})[\s/-]+([A-Za-z]{3,12})[\s/-]+(\d{2,4})\b",
        text,
    )
    if m_named:
        day = int(m_named.group(1))
        month_token = m_named.group(2).lower()
        year = int(m_named.group(3))
        if year < 100:
            year += 2000
        month = MONTH_MAP.get(month_token)
        if month:
            return dt.date(year, month, day).isoformat()

    # 3. Format MMM DD YYYY atau MMM DD YY (mis. "Dec 15, 2026")
    m_us_named = re.search(
        r"\b([A-Za-z]{3,12})\s+(\d{1,2})\s+(\d{2,4})\b",
        text,
    )
    if m_us_named:
        month_token = m_us_named.group(1).lower()
        day = int(m_us_named.group(2))
        year = int(m_us_named.group(3))
        if year < 100:
            year += 2000
        month = MONTH_MAP.get(month_token)
        if month:
            return dt.date(year, month, day).isoformat()

    # 4. Format DD/MM/YYYY, DD-MM-YYYY, DD/MM/YY, atau DD-MM-YY
    m_dmy = re.search(r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b", text)
    if m_dmy:
        day = int(m_dmy.group(1))
        month = int(m_dmy.group(2))
        year = int(m_dmy.group(3))
        if year < 100:
            year += 2000
        return dt.date(year, month, day).isoformat()

    raise ValueError(f"Format tanggal tidak dikenali: {raw!r}")


def _try_parse_date(raw: str) -> Optional[str]:
    try:
        return parse_date_to_iso(raw)
    except ValueError:
        return None


def _try_parse_table_nominal(raw: str) -> Optional[int]:
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not cleaned or CARD_PAN_RE.search(cleaned):
        return None
    # Hindari salah baca token tanggal atau kode kartu pendek tanpa konteks nominal/pemisah ribuan
    if _try_parse_date(cleaned) and not re.search(r"(?i)\b(?:RP|IDR)\b", cleaned):
        return None
    if not re.search(r"(?i)(?:\b(?:RP|IDR)\b|[.,]\d{2,3}|\b0\b)", cleaned):
        return None
    try:
        return parse_nominal_idr(cleaned)
    except ValueError:
        return None


def _extract_from_tables(tables: Optional[Sequence[Any]]) -> Dict[str, Any]:
    """Lapis 1: ekstrak nilai dari sel tabel pdfplumber berdasarkan indeks kolom header."""
    found: Dict[str, Any] = {}
    if not tables:
        return found

    for table in tables:
        if not isinstance(table, (list, tuple)):
            continue
        norm_rows: List[List[str]] = []
        for row in table:
            if isinstance(row, (list, tuple)):
                norm_rows.append([re.sub(r"\s+", " ", str(cell or "")).strip() for cell in row])

        for r_idx, row in enumerate(norm_rows):
            for c_idx, cell_text in enumerate(row):
                if not cell_text:
                    continue

                is_stmt_cell = bool(STMT_HEADER_RE.search(cell_text))
                is_due_cell = bool(DUE_HEADER_RE.search(cell_text))
                is_bal_cell = bool(TAGIHAN_BARU_HEADER_RE.search(cell_text)) and not PREV_BALANCE_RE.search(cell_text)

                if not (is_stmt_cell or is_due_cell or is_bal_cell):
                    continue

                # Cek nilai di dalam sel header multiline sendiri atau 1-3 baris di bawah pada indeks kolom sama
                candidate_cells: List[str] = [cell_text]
                for offset in range(1, 4):
                    if r_idx + offset < len(norm_rows) and c_idx < len(norm_rows[r_idx + offset]):
                        val_cell = norm_rows[r_idx + offset][c_idx]
                        if val_cell:
                            candidate_cells.append(val_cell)

                for cand in candidate_cells:
                    if is_stmt_cell and "statementDate" not in found:
                        for dt_match in re.finditer(DATE_TOKEN_PATTERN, cand):
                            parsed = _try_parse_date(dt_match.group(0))
                            if parsed:
                                found["statementDate"] = parsed
                                break
                    if is_due_cell and "jatuhTempo" not in found:
                        for dt_match in re.finditer(DATE_TOKEN_PATTERN, cand):
                            parsed = _try_parse_date(dt_match.group(0))
                            if parsed:
                                found["jatuhTempo"] = parsed
                                break
                    if is_bal_cell and "tagihanBaru" not in found:
                        # Ambil token nominal dari sel (jika header+nilai satu sel, hapus teks label dahulu)
                        stripped_cand = TAGIHAN_BARU_HEADER_RE.sub(" ", cand).strip()
                        for nom_match in re.finditer(NOMINAL_TOKEN_PATTERN, stripped_cand):
                            parsed_nom = _try_parse_table_nominal(nom_match.group(0))
                            if parsed_nom is not None:
                                found["tagihanBaru"] = parsed_nom
                                break

    return found


def _is_header_only_line(line: str) -> bool:
    """Deteksi apakah baris teks berisi header kolom tanpa token tanggal/nominal."""
    stripped = line.strip()
    if not stripped or not HEADER_LINE_HINT_RE.search(stripped):
        return False
    has_date = any(_try_parse_date(m.group(0)) for m in re.finditer(DATE_TOKEN_PATTERN, stripped))
    has_curr = bool(re.search(r"(?i)\b(?:RP|IDR)\b|\d{1,3}(?:[.,]\d{3})+", stripped))
    return not has_date and not has_curr


def _extract_monetary_tokens_with_span(line: str) -> List[Tuple[int, int, int]]:
    """Cari semua token nominal pada satu baris tabel horizontal beserta koordinat kolom."""
    clean_line = re.sub(DATE_TOKEN_PATTERN, lambda m: " " * len(m.group(0)), line)
    clean_line = CARD_PAN_RE.sub(lambda m: " " * len(m.group(0)), clean_line)
    tokens: List[Tuple[int, int, int]] = []
    token_re = re.compile(r"(?i)(?:RP|IDR)\.?\s*\d[\d.,]*|\b\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{2})?\b|\b0[.,]00\b")
    for match in token_re.finditer(clean_line):
        try:
            val = parse_nominal_idr(match.group(0))
            tokens.append((match.start(), match.end(), val))
        except ValueError:
            continue
    return tokens


def _extract_from_multicolumn_text(text: str) -> Dict[str, Any]:
    """Lapis 2: parser baris berkolom (mendukung sub-header bahasa Inggris di baris ke-2)."""
    found: Dict[str, Any] = {}
    lines = [line for line in text.splitlines() if line.strip()]

    for idx, line in enumerate(lines):
        if not _is_header_only_line(line):
            continue

        # Gabungkan baris header + baris sub-header tepat di bawahnya jika juga berupa header
        header_rows = [line]
        scan_start = idx + 1
        if idx + 1 < len(lines) and _is_header_only_line(lines[idx + 1]):
            header_rows.append(lines[idx + 1])
            scan_start = idx + 2

        stmt_match = STMT_HEADER_RE.search(line) or STMT_HEADER_RE.search(header_rows[-1])
        due_match = DUE_HEADER_RE.search(line) or DUE_HEADER_RE.search(header_rows[-1])
        bal_match = TAGIHAN_BARU_HEADER_RE.search(line) or TAGIHAN_BARU_HEADER_RE.search(header_rows[-1])

        # Tangkap pasangan tanggal Statement Date & Jatuh Tempo pada 1-4 baris setelah header
        if (stmt_match and due_match) and ("jatuhTempo" not in found or "statementDate" not in found):
            collected_dates: List[str] = []
            for offset in range(0, 4):
                row_pos = scan_start + offset
                if row_pos >= len(lines):
                    break
                row_text = lines[row_pos]
                row_dates: List[str] = []
                for dt_m in re.finditer(DATE_TOKEN_PATTERN, row_text):
                    iso = _try_parse_date(dt_m.group(0))
                    if iso:
                        row_dates.append(iso)
                if len(row_dates) >= 2:
                    collected_dates = row_dates
                    break
                collected_dates.extend(row_dates)
                if len(collected_dates) >= 2:
                    break

            if len(collected_dates) >= 2:
                stmt_pos = stmt_match.start()
                due_pos = due_match.start()
                if stmt_pos <= due_pos:
                    first_iso, second_iso = collected_dates[0], collected_dates[1]
                else:
                    first_iso, second_iso = collected_dates[1], collected_dates[0]
                if "statementDate" not in found:
                    found["statementDate"] = first_iso
                if "jatuhTempo" not in found:
                    found["jatuhTempo"] = second_iso

        # Tangkap nominal Tagihan Baru / New Balance pada kolom sejajar di bawah header
        if bal_match and "tagihanBaru" not in found and not PREV_BALANCE_RE.fullmatch(line.strip()):
            # Hitung posisi X target & urutan kolom nominal dari header
            primary_bal_line = line if TAGIHAN_BARU_HEADER_RE.search(line) else header_rows[-1]
            bal_in_row = TAGIHAN_BARU_HEADER_RE.search(primary_bal_line)
            if bal_in_row:
                target_center = (bal_in_row.start() + bal_in_row.end()) / 2.0
                monetary_col_pattern = re.compile(
                    r"(?i)(?:TAGIHAN\s+SEBELUMNYA|TAGIHAN\s+BULAN\s+LALU|PREVIOUS\s+BALANCE|"
                    r"PEMBAYARAN\s+MINIMUM|MINIMUM\s+PAYMENT|"
                    r"TOTAL\s+TAGIHAN\s+BARU|TAGIHAN\s+BARU|TAGIHAN\s+BULAN\s+INI|TOTAL\s+NEW\s+BALANCE|NEW\s+BALANCE|"
                    r"PEMBELIAN|PURCHASES|PEMBAYARAN|PAYMENTS?|KREDIT|CREDITS?|BIAYA|FEES?)"
                )
                header_cols = [m.group(0) for m in monetary_col_pattern.finditer(primary_bal_line)]
                target_col_idx: Optional[int] = None
                for c_i, col_label in enumerate(header_cols):
                    if TAGIHAN_BARU_HEADER_RE.search(col_label) and not PREV_BALANCE_RE.search(col_label):
                        target_col_idx = c_i
                        break

                for offset in range(0, 4):
                    row_pos = scan_start + offset
                    if row_pos >= len(lines):
                        break
                    val_line = lines[row_pos]
                    if _is_header_only_line(val_line):
                        continue
                    tokens = _extract_monetary_tokens_with_span(val_line)
                    if not tokens:
                        continue

                    if len(tokens) == 1:
                        found["tagihanBaru"] = tokens[0][2]
                        break

                    # Prioritaskan posisi horizontal paling dekat jika kolom header lebih dari satu
                    best_by_pos = min(
                        tokens,
                        key=lambda t: abs(((t[0] + t[1]) / 2.0) - target_center),
                    )
                    best_distance = abs(((best_by_pos[0] + best_by_pos[1]) / 2.0) - target_center)

                    if best_distance <= 24:
                        found["tagihanBaru"] = best_by_pos[2]
                        break
                    if target_col_idx is not None and target_col_idx < len(tokens):
                        found["tagihanBaru"] = tokens[target_col_idx][2]
                        break
                    found["tagihanBaru"] = best_by_pos[2]
                    break

        if "statementDate" in found and "jatuhTempo" in found and "tagihanBaru" in found:
            break

    return found


def _extract_tagged_value(text: str, label_pattern: str, value_pattern: str) -> str:
    """Lapis 3: cari nilai yang berada di baris sama atau baris berikutnya setelah label."""
    combined_pattern = (
        rf"(?is){label_pattern}"
        rf"(?:[^\n\r\dA-Za-z]*|[\s:=-]+|(?:\s*\r?\n\s*))"
        rf"({value_pattern})"
    )
    match = re.search(combined_pattern, text)
    if match:
        return match.group(1).strip()

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    label_re = re.compile(label_pattern, re.IGNORECASE)
    value_re = re.compile(value_pattern, re.IGNORECASE)
    for idx, line in enumerate(lines):
        if label_re.search(line):
            tail = label_re.split(line, maxsplit=1)[-1]
            same_line_match = value_re.search(tail)
            if same_line_match:
                return same_line_match.group(0).strip()
            for lookahead in range(1, 4):
                if idx + lookahead < len(lines):
                    next_match = value_re.search(lines[idx + lookahead])
                    if next_match:
                        return next_match.group(0).strip()

    raise ValueError(f"Field dengan pola {label_pattern!r} tidak ditemukan di e-Statement.")


def extract_nex_card_billing(
    text: str,
    email_date: Optional[str] = None,
    tables: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """Ekstrak Tagihan Baru, Jatuh Tempo, dan Periode memakai strategi 3 lapis."""
    if not text or not text.strip():
        raise ValueError("Teks PDF kosong; tidak dapat mengekstrak tagihan.")

    # Lapis 1: Tabel pdfplumber
    layer1 = _extract_from_tables(tables)
    # Lapis 2: Baris berkolom multi-line
    layer2 = _extract_from_multicolumn_text(text)

    tagihan_baru: Optional[int] = layer1.get("tagihanBaru")
    if tagihan_baru is None:
        tagihan_baru = layer2.get("tagihanBaru")

    jatuh_tempo_iso: Optional[str] = layer1.get("jatuhTempo") or layer2.get("jatuhTempo")
    stmt_date_iso: Optional[str] = layer1.get("statementDate") or layer2.get("statementDate")

    tagihan_label = TAGIHAN_BARU_PATTERN
    due_label = DUE_DATE_LABEL_PATTERN
    stmt_label = (
        r"(?:TANGGAL\s+CETAK\s+TAGIHAN|TANGGAL\s+TAGIHAN|TANGGAL\s+CETAK|"
        r"STATEMENT\s+DATE|PERIODE\s+TAGIHAN)"
    )

    try:
        # Lapis 3: Fallback regex label + nilai
        if tagihan_baru is None:
            raw_nominal = _extract_tagged_value(text, tagihan_label, NOMINAL_TOKEN_PATTERN)
            tagihan_baru = parse_nominal_idr(raw_nominal)
    except ValueError:
        snippet = extract_diagnostic_snippet(text)
        if snippet:
            logger.error("DEBUG cuplikan baris tagihan ter-redaksi:")
            for diag_line in snippet:
                logger.error("DEBUG | %s", diag_line)
        raise

    if not stmt_date_iso:
        try:
            raw_stmt_date = _extract_tagged_value(text, stmt_label, DATE_TOKEN_PATTERN)
            stmt_date_iso = parse_date_to_iso(raw_stmt_date)
        except ValueError:
            stmt_date_iso = None

    if not jatuh_tempo_iso:
        try:
            raw_due_date = _extract_tagged_value(text, due_label, DATE_TOKEN_PATTERN)
            jatuh_tempo_iso = parse_date_to_iso(raw_due_date)
        except ValueError:
            jatuh_tempo_iso = None

    base_stmt_iso: Optional[str] = stmt_date_iso
    if not base_stmt_iso and email_date:
        base_stmt_iso = _try_parse_date(str(email_date).strip())

    # Fallback terkontrol untuk jatuhTempo jika label eksplisit tidak ada di e-Statement
    if not jatuh_tempo_iso:
        if base_stmt_iso:
            base_dt = dt.date.fromisoformat(base_stmt_iso)
            # Cari tanggal eksplisit dekat blok ringkasan yang berada di siklus jatuh tempo (+7..+45 hari)
            summary_lines = text.splitlines()[:25]
            summary_blob = "\n".join(summary_lines)
            for dt_match in re.finditer(DATE_TOKEN_PATTERN, summary_blob):
                cand_iso = _try_parse_date(dt_match.group(0))
                if not cand_iso:
                    continue
                cand_dt = dt.date.fromisoformat(cand_iso)
                diff_days = (cand_dt - base_dt).days
                if 7 <= diff_days <= 45:
                    jatuh_tempo_iso = cand_iso
                    break

        if not jatuh_tempo_iso:
            cycle_base_iso = base_stmt_iso or dt.date.today().isoformat()
            cycle_base_dt = dt.date.fromisoformat(cycle_base_iso)
            jatuh_tempo_iso = (cycle_base_dt + dt.timedelta(days=21)).isoformat()
            logger.warning(
                "Jatuh tempo tidak berlabel eksplisit; menggunakan estimasi siklus +21 hari dari tanggal statement (%s).",
                cycle_base_iso,
            )

    if stmt_date_iso:
        periode = stmt_date_iso[:7]
    elif email_date and re.match(r"^\d{4}-\d{2}", str(email_date).strip()):
        periode = str(email_date).strip()[:7]
    else:
        due_dt = dt.date.fromisoformat(jatuh_tempo_iso)
        if due_dt.day <= 20:
            prev_month_last_day = due_dt.replace(day=1) - dt.timedelta(days=1)
            periode = prev_month_last_day.strftime("%Y-%m")
        else:
            periode = jatuh_tempo_iso[:7]

    return {
        "periode": periode,
        "namaTagihan": DEFAULT_BILL_NAME,
        "tagihanBaru": int(tagihan_baru),
        "jatuhTempo": jatuh_tempo_iso,
    }


def decode_pdf_to_bytesio(pdf_base64: str) -> io.BytesIO:
    """Decode string Base64 PDF ke buffer memori BytesIO tanpa menulis file ke disk."""
    if not pdf_base64 or not str(pdf_base64).strip():
        raise ValueError("Payload pdfBase64 kosong.")

    clean_b64 = re.sub(r"^data:application/pdf;base64,", "", str(pdf_base64).strip(), flags=re.I)
    clean_b64 = re.sub(r"\s+", "", clean_b64)
    try:
        raw_bytes = base64.b64decode(clean_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Payload Base64 PDF tidak valid.") from exc

    if not raw_bytes.startswith(b"%PDF"):
        raise ValueError("Buffer hasil decode bukan header PDF yang valid.")

    return io.BytesIO(raw_bytes)


def _extract_pdfplumber_payload(pdf: Any) -> Tuple[str, List[Any]]:
    """Ekstrak teks berlayout serta tabel halaman 1-2 dari objek pdfplumber."""
    pages_text: List[str] = []
    tables: List[Any] = []
    for page_idx, page in enumerate(pdf.pages):
        try:
            page_txt = page.extract_text(layout=True) or ""
        except TypeError:  # pragma: no cover
            page_txt = page.extract_text() or ""
        if not page_txt.strip():
            page_txt = page.extract_text() or ""
        if page_txt.strip():
            pages_text.append(page_txt)

        if page_idx < 2:
            try:
                page_tables = page.extract_tables() or []
                tables.extend(page_tables)
            except Exception:
                pass
    return "\n".join(pages_text), tables


def decrypt_and_extract_pdf_payload(
    pdf_stream: io.BytesIO,
    password: str,
) -> Tuple[str, List[Any]]:
    """Dekripsi PDF sepenuhnya di memori lalu ekstrak teks berlayout dan tabel."""
    if pdfplumber is None and PdfReader is None:
        raise RuntimeError("Dependency pdfplumber atau pypdf belum terpasang.")

    pdf_stream.seek(0)
    pdfplumber_err: Optional[Exception] = None

    if pdfplumber is not None:
        try:
            with pdfplumber.open(pdf_stream, password=password or None) as pdf:
                joined, tables = _extract_pdfplumber_payload(pdf)
                if joined.strip() or tables:
                    return joined, tables
        except Exception as exc:  # pragma: no cover - fallback ke pypdf
            pdfplumber_err = exc

    if PdfReader is not None:
        pdf_stream.seek(0)
        reader = PdfReader(pdf_stream)
        if reader.is_encrypted:
            if not password:
                raise ValueError("PDF terenkripsi tetapi password dekripsi kosong.")
            decrypt_status = reader.decrypt(password)
            if decrypt_status == 0:
                raise ValueError("Password dekripsi PDF tidak cocok.")

        if pdfplumber is not None and PdfWriter is not None:
            try:
                decrypted_mem = io.BytesIO()
                writer = PdfWriter()
                for page in reader.pages:
                    writer.add_page(page)
                writer.write(decrypted_mem)
                decrypted_mem.seek(0)
                with pdfplumber.open(decrypted_mem) as pdf:
                    joined, tables = _extract_pdfplumber_payload(pdf)
                    if joined.strip() or tables:
                        return joined, tables
            except Exception:
                pass

        pypdf_pages = [(page.extract_text() or "") for page in reader.pages]
        joined_pypdf = "\n".join(part for part in pypdf_pages if part.strip())
        if joined_pypdf.strip():
            return joined_pypdf, []

    if pdfplumber_err is not None:
        raise RuntimeError(f"Gagal membaca atau mendekripsi PDF: {pdfplumber_err}") from pdfplumber_err

    raise RuntimeError("PDF tidak menghasilkan teks yang dapat diekstrak.")


def decrypt_and_extract_pdf_text(pdf_stream: io.BytesIO, password: str) -> str:
    """Wrapper kompatibilitas untuk mengembalikan teks PDF hasil dekripsi."""
    text, _ = decrypt_and_extract_pdf_payload(pdf_stream, password)
    return text


def fetch_latest_billing_pdf(gas_url: str, token: str) -> Optional[Dict[str, Any]]:
    """Tarik e-Statement PDF terbaru dari GAS Bridge via GET."""
    if requests is None:
        raise RuntimeError("Dependency requests belum terpasang.")

    logger.info("Memeriksa e-Statement terbaru dari GAS Bridge...")
    response = requests.get(
        gas_url,
        params={"action": "getLatestBillingPdf", "token": token},
        timeout=HTTP_TIMEOUT_SECONDS,
        allow_redirects=True,
    )
    response.raise_for_status()
    payload = response.json()

    status = str(payload.get("status", "")).lower()
    if status == "empty":
        logger.info("Tidak ada email e-Statement baru untuk diproses (status=empty).")
        return None
    if status != "success":
        raise RuntimeError(f"Respon GAS getLatestBillingPdf gagal (status={status!r}).")

    if not payload.get("pdfBase64"):
        raise RuntimeError("Respon GAS sukses namun field pdfBase64 tidak tersedia.")

    return payload


def push_agenda_tagihan(gas_url: str, token: str, billing_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Kirim hasil ekstraksi tagihan ke GAS Bridge via POST text/plain."""
    if requests is None:
        raise RuntimeError("Dependency requests belum terpasang.")

    body = {
        "action": "upsertAgendaTagihan",
        "token": token,
        "periode": billing_payload["periode"],
        "namaTagihan": billing_payload["namaTagihan"],
        "tagihanBaru": int(billing_payload["tagihanBaru"]),
        "jatuhTempo": billing_payload["jatuhTempo"],
        "messageId": str(billing_payload.get("messageId", "")),
        "sourceFile": str(billing_payload.get("sourceFile", "")),
    }

    logger.info(
        "Mengirim upsertAgendaTagihan periode=%s jatuhTempo=%s nominal=%s",
        body["periode"],
        body["jatuhTempo"],
        body["tagihanBaru"],
    )

    response = requests.post(
        gas_url,
        data=json.dumps(body),
        headers={"Content-Type": "text/plain;charset=utf-8"},
        timeout=HTTP_TIMEOUT_SECONDS,
        allow_redirects=True,
    )
    response.raise_for_status()

    try:
        result = response.json()
    except ValueError as exc:
        raise RuntimeError("Respon GAS upsertAgendaTagihan bukan JSON yang valid.") from exc

    if str(result.get("status", "")).lower() == "error":
        raise RuntimeError(f"GAS menolak upsertAgendaTagihan: {result.get('message', 'unknown error')}")

    return result


def validate_required_env(local_pdf: Optional[str]) -> Dict[str, str]:
    """Validasi environment variables wajib tanpa pernah mencetak nilainya."""
    required = ["NEX_CARD_PDF_PASSWORD"] if local_pdf else [
        "GAS_WEBAPP_URL",
        "FLOWSYNC_API_TOKEN",
        "NEX_CARD_PDF_PASSWORD",
    ]
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        raise EnvironmentError(f"Environment variable wajib belum diset: {', '.join(missing)}")

    return {name: os.environ.get(name, "").strip() for name in required}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sinkronisasi billing PDF Kartu Kredit BRI Nex Card ke FlowSync GAS Bridge."
    )
    parser.add_argument(
        "--local-pdf",
        dest="local_pdf",
        help="Path ke file PDF e-Statement lokal untuk uji ekstraksi offline (tanpa GET/POST GAS).",
    )
    args = parser.parse_args(argv)

    try:
        env = validate_required_env(args.local_pdf)
    except EnvironmentError as exc:
        logger.error("%s", exc)
        return 1

    if args.local_pdf:
        if not os.path.isfile(args.local_pdf):
            logger.error("File PDF lokal tidak ditemukan.")
            return 1
        with open(args.local_pdf, "rb") as fh:
            pdf_stream = io.BytesIO(fh.read())

        extracted_text, extracted_tables = decrypt_and_extract_pdf_payload(
            pdf_stream,
            env["NEX_CARD_PDF_PASSWORD"],
        )
        parsed = extract_nex_card_billing(extracted_text, tables=extracted_tables)
        parsed["sourceFile"] = os.path.basename(args.local_pdf)
        logger.info("Ekstraksi mode lokal selesai.")
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return 0

    latest = fetch_latest_billing_pdf(env["GAS_WEBAPP_URL"], env["FLOWSYNC_API_TOKEN"])
    if latest is None:
        return 0

    pdf_stream = decode_pdf_to_bytesio(latest["pdfBase64"])
    extracted_text, extracted_tables = decrypt_and_extract_pdf_payload(
        pdf_stream,
        env["NEX_CARD_PDF_PASSWORD"],
    )
    parsed = extract_nex_card_billing(
        extracted_text,
        email_date=latest.get("emailDate"),
        tables=extracted_tables,
    )
    parsed["messageId"] = str(latest.get("messageId", ""))
    parsed["sourceFile"] = str(latest.get("filename", ""))

    push_agenda_tagihan(env["GAS_WEBAPP_URL"], env["FLOWSYNC_API_TOKEN"], parsed)
    logger.info("Sinkronisasi agenda tagihan selesai dengan sukses.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
