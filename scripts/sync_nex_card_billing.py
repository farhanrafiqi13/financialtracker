#!/usr/bin/env python3
"""Pipeline ekstraksi & sinkronisasi tagihan e-Statement Kartu Kredit BRI Nex Card.

Alur kerja:
1. Mengambil PDF e-Statement terbaru (Base64) dari GAS Bridge (`getLatestBillingPdf`),
   atau membaca file PDF lokal via `--local-pdf` untuk pengujian offline.
2. Mendekripsi PDF sepenuhnya di memori (`io.BytesIO`) tanpa pernah menulis PDF
   hasil dekripsi ke disk.
3. Mengekstrak nominal `Tagihan Baru` dan tanggal `Jatuh Tempo Pembayaran`.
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
from typing import Any, Dict, Optional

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

logging.basicConfig(
    level=logging.INFO,
    format=f"{LOG_PREFIX} %(levelname)s %(message)s",
)
logger = logging.getLogger("flowsync.billing")

MONTH_MAP: Dict[str, int] = {
    # Indonesia
    "januari": 1,
    "jan": 1,
    "februari": 2,
    "feb": 2,
    "pebruari": 2,
    "maret": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "mei": 5,
    "juni": 6,
    "jun": 6,
    "juli": 7,
    "jul": 7,
    "agustus": 8,
    "agu": 8,
    "agt": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "oktober": 10,
    "okt": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "nopember": 11,
    "nop": 11,
    "desember": 12,
    "des": 12,
    "dec": 12,
    # Inggris lengkap
    "january": 1,
    "february": 2,
    "march": 3,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "october": 10,
    "december": 12,
}


def parse_nominal_idr(raw: str) -> int:
    """Konversi string nominal Rupiah (format ID/US/spasi) menjadi integer IDR.

    Mendukung variasi seperti:
    - `Rp 1.450.250,00` -> 1450250
    - `IDR 1,450,250.00` -> 1450250
    - `Rp1.250.000` -> 1250000
    - `1250000` -> 1250000
    """
    if raw is None:
        raise ValueError("Nominal kosong.")

    cleaned = str(raw).strip()
    cleaned = re.sub(r"(?i)\b(?:RP|IDR)\b\.?", "", cleaned).strip()
    # Ambil hanya karakter angka dan pemisah ribuan/desimal
    match = re.search(r"[\d][0-9.,\s]*[\d]|[\d]", cleaned)
    if not match:
        raise ValueError(f"Format nominal tidak valid: {raw!r}")

    num_str = re.sub(r"\s+", "", match.group(0))
    has_dot = "." in num_str
    has_comma = "," in num_str

    if has_dot and has_comma:
        # Pemisah yang muncul paling kanan adalah pemisah desimal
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
    """Konversi string tanggal (ID/EN/slash/ISO) menjadi format ISO `YYYY-MM-DD`."""
    if not raw or not str(raw).strip():
        raise ValueError("Tanggal kosong.")

    text = re.sub(r"\s+", " ", str(raw).strip())
    # Hilangkan koma atau nama hari di depan jika ada
    text = re.sub(r"^[A-Za-z]+,\s*", "", text).replace(",", " ").strip()

    # 1. Format ISO YYYY-MM-DD atau YYYY/MM/DD
    m_iso = re.search(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", text)
    if m_iso:
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        return dt.date(year, month, day).isoformat()

    # 2. Format DD MMM YYYY atau DD MMMM YYYY (mis. "15 Des 2026", "10 December 2026")
    m_named = re.search(
        r"\b(\d{1,2})\s+([A-Za-z]{3,12})\s+(\d{2,4})\b",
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

    # 3. Format MMM DD YYYY (mis. "Dec 15 2026")
    m_us_named = re.search(
        r"\b([A-Za-z]{3,12})\s+(\d{1,2})\s+(\d{4})\b",
        text,
    )
    if m_us_named:
        month_token = m_us_named.group(1).lower()
        day = int(m_us_named.group(2))
        year = int(m_us_named.group(3))
        month = MONTH_MAP.get(month_token)
        if month:
            return dt.date(year, month, day).isoformat()

    # 4. Format DD/MM/YYYY atau DD-MM-YYYY
    m_dmy = re.search(r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b", text)
    if m_dmy:
        day = int(m_dmy.group(1))
        month = int(m_dmy.group(2))
        year = int(m_dmy.group(3))
        if year < 100:
            year += 2000
        return dt.date(year, month, day).isoformat()

    raise ValueError(f"Format tanggal tidak dikenali: {raw!r}")


def _extract_tagged_value(text: str, label_pattern: str, value_pattern: str) -> str:
    """Cari nilai yang berada di baris sama atau baris berikutnya setelah label."""
    combined_pattern = (
        rf"(?is){label_pattern}"
        rf"(?:[^\n\r\dA-Za-z]*|[\s:=-]+|(?:\s*\r?\n\s*))"
        rf"({value_pattern})"
    )
    match = re.search(combined_pattern, text)
    if match:
        return match.group(1).strip()

    # Fallback tabel multi-kolom (header di satu baris, nilai sejajar/terpisah spasi banyak di baris bawah)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    label_re = re.compile(label_pattern, re.IGNORECASE)
    value_re = re.compile(value_pattern, re.IGNORECASE)
    for idx, line in enumerate(lines):
        if label_re.search(line):
            tail = label_re.split(line, maxsplit=1)[-1]
            same_line_match = value_re.search(tail)
            if same_line_match:
                return same_line_match.group(0).strip()
            for lookahead in range(1, 3):
                if idx + lookahead < len(lines):
                    next_match = value_re.search(lines[idx + lookahead])
                    if next_match:
                        return next_match.group(0).strip()

    raise ValueError(f"Field dengan pola {label_pattern!r} tidak ditemukan di e-Statement.")


def extract_nex_card_billing(
    text: str,
    email_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Ekstrak Tagihan Baru, Jatuh Tempo, dan Periode dari teks e-Statement BRI Nex Card."""
    if not text or not text.strip():
        raise ValueError("Teks PDF kosong; tidak dapat mengekstrak tagihan.")

    nominal_token_pattern = r"(?:(?:RP|IDR)\.?\s*)?\d[\d.,\s]{0,20}\d|(?:(?:RP|IDR)\.?\s*)?\d+"
    tagihan_label = (
        r"(?:TOTAL\s+TAGIHAN\s+BARU|TAGIHAN\s+BARU|NEW\s+BALANCE|"
        r"TOTAL\s+NEW\s+BALANCE|TAGIHAN\s+BULAN\s+INI)"
    )
    raw_nominal = _extract_tagged_value(text, tagihan_label, nominal_token_pattern)
    tagihan_baru = parse_nominal_idr(raw_nominal)

    date_token_pattern = (
        r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
        r"|\d{1,2}\s+[A-Za-z]{3,12}\s+\d{2,4}"
        r"|[A-Za-z]{3,12}\s+\d{1,2},?\s+\d{4}"
        r"|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    )
    due_label = (
        r"(?:TANGGAL\s+JATUH\s+TEMPO\s+PEMBAYARAN|JATUH\s+TEMPO\s+PEMBAYARAN|"
        r"TANGGAL\s+JATUH\s+TEMPO|PAYMENT\s+DUE\s+DATE|JATUH\s+TEMPO)"
    )
    raw_due_date = _extract_tagged_value(text, due_label, date_token_pattern)
    jatuh_tempo_iso = parse_date_to_iso(raw_due_date)

    # Cari periode cetak / statement date agar akurat YYYY-MM
    periode: Optional[str] = None
    stmt_label = (
        r"(?:TANGGAL\s+CETAK\s+TAGIHAN|TANGGAL\s+TAGIHAN|TANGGAL\s+CETAK|"
        r"STATEMENT\s+DATE|PERIODE\s+TAGIHAN)"
    )
    try:
        raw_stmt_date = _extract_tagged_value(text, stmt_label, date_token_pattern)
        periode = parse_date_to_iso(raw_stmt_date)[:7]
    except ValueError:
        if email_date and re.match(r"^\d{4}-\d{2}", str(email_date).strip()):
            periode = str(email_date).strip()[:7]
        else:
            # Jika hanya ada jatuh tempo di awal/tengah bulan berikutnya, gunakan bulan berjalan/jatuh tempo
            due_dt = dt.date.fromisoformat(jatuh_tempo_iso)
            if due_dt.day <= 20:
                prev_month_last_day = due_dt.replace(day=1) - dt.timedelta(days=1)
                periode = prev_month_last_day.strftime("%Y-%m")
            else:
                periode = jatuh_tempo_iso[:7]

    return {
        "periode": periode,
        "namaTagihan": DEFAULT_BILL_NAME,
        "tagihanBaru": tagihan_baru,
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


def decrypt_and_extract_pdf_text(pdf_stream: io.BytesIO, password: str) -> str:
    """Dekripsi PDF sepenuhnya di memori lalu ekstrak teks seluruh halaman."""
    if pdfplumber is None and PdfReader is None:
        raise RuntimeError("Dependency pdfplumber atau pypdf belum terpasang.")

    pdf_stream.seek(0)
    pdfplumber_err: Optional[Exception] = None

    # Jalur utama: pdfplumber langsung di memori
    if pdfplumber is not None:
        try:
            with pdfplumber.open(pdf_stream, password=password or None) as pdf:
                pages_text = [(page.extract_text() or "") for page in pdf.pages]
                joined = "\n".join(part for part in pages_text if part.strip())
                if joined.strip():
                    return joined
        except Exception as exc:  # pragma: no cover - fallback ke pypdf
            pdfplumber_err = exc

    # Jalur fallback: pypdf dekripsi di memori -> re-open ke pdfplumber in-memory atau langsung text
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
                    pages_text = [(page.extract_text() or "") for page in pdf.pages]
                    joined = "\n".join(part for part in pages_text if part.strip())
                    if joined.strip():
                        return joined
            except Exception:
                pass

        pypdf_pages = [(page.extract_text() or "") for page in reader.pages]
        joined_pypdf = "\n".join(part for part in pypdf_pages if part.strip())
        if joined_pypdf.strip():
            return joined_pypdf

    if pdfplumber_err is not None:
        raise RuntimeError(f"Gagal membaca atau mendekripsi PDF: {pdfplumber_err}") from pdfplumber_err

    raise RuntimeError("PDF tidak menghasilkan teks yang dapat diekstrak.")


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

        extracted_text = decrypt_and_extract_pdf_text(pdf_stream, env["NEX_CARD_PDF_PASSWORD"])
        parsed = extract_nex_card_billing(extracted_text)
        parsed["sourceFile"] = os.path.basename(args.local_pdf)
        logger.info("Ekstraksi mode lokal selesai.")
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return 0

    latest = fetch_latest_billing_pdf(env["GAS_WEBAPP_URL"], env["FLOWSYNC_API_TOKEN"])
    if latest is None:
        return 0

    pdf_stream = decode_pdf_to_bytesio(latest["pdfBase64"])
    extracted_text = decrypt_and_extract_pdf_text(pdf_stream, env["NEX_CARD_PDF_PASSWORD"])
    parsed = extract_nex_card_billing(extracted_text, email_date=latest.get("emailDate"))
    parsed["messageId"] = str(latest.get("messageId", ""))
    parsed["sourceFile"] = str(latest.get("filename", ""))

    push_agenda_tagihan(env["GAS_WEBAPP_URL"], env["FLOWSYNC_API_TOKEN"], parsed)
    logger.info("Sinkronisasi agenda tagihan selesai dengan sukses.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
