#!/usr/bin/env python3
"""Unit tests untuk parser e-Statement Kartu Kredit BRI Nex Card (`sync_nex_card_billing.py`)."""

import base64
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sync_nex_card_billing import (  # noqa: E402
    DEFAULT_BILL_NAME,
    decode_pdf_to_bytesio,
    extract_diagnostic_snippet,
    extract_nex_card_billing,
    parse_date_to_iso,
    parse_nominal_idr,
    redact_sensitive_diagnostic,
)


class TestNominalParser(unittest.TestCase):
    """Uji konversi berbagai format nominal Rupiah & US."""

    def test_indonesian_currency_with_cents(self) -> None:
        self.assertEqual(parse_nominal_idr("Rp 1.450.250,00"), 1450250)

    def test_us_format_with_cents(self) -> None:
        self.assertEqual(parse_nominal_idr("IDR 1,450,250.00"), 1450250)

    def test_compact_no_space_no_cents(self) -> None:
        self.assertEqual(parse_nominal_idr("Rp1.250.000"), 1250000)

    def test_plain_digits_and_comma_thousands(self) -> None:
        self.assertEqual(parse_nominal_idr("1,250,000"), 1250000)
        self.assertEqual(parse_nominal_idr("875000"), 875000)

    def test_invalid_nominal_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_nominal_idr("NIHIL")


class TestDateParser(unittest.TestCase):
    """Uji konversi tanggal format Indonesia, Inggris, singkat, slash, dash, dan ISO."""

    def test_indonesian_short_and_full_months(self) -> None:
        self.assertEqual(parse_date_to_iso("15 Des 2026"), "2026-12-15")
        self.assertEqual(parse_date_to_iso("10 Agustus 2026"), "2026-08-10")
        self.assertEqual(parse_date_to_iso("5 Mei 2026"), "2026-05-05")
        self.assertEqual(parse_date_to_iso("14 Ags 2026"), "2026-08-14")

    def test_english_months(self) -> None:
        self.assertEqual(parse_date_to_iso("10 December 2026"), "2026-12-10")
        self.assertEqual(parse_date_to_iso("Dec 15, 2026"), "2026-12-15")
        self.assertEqual(parse_date_to_iso("10 DEC 2026"), "2026-12-10")

    def test_short_dash_and_slash_formats(self) -> None:
        self.assertEqual(parse_date_to_iso("09-DES-26"), "2026-12-09")
        self.assertEqual(parse_date_to_iso("09/12/26"), "2026-12-09")
        self.assertEqual(parse_date_to_iso("09-12-26"), "2026-12-09")
        self.assertEqual(parse_date_to_iso("15/12/2026"), "2026-12-15")
        self.assertEqual(parse_date_to_iso("2026-12-15"), "2026-12-15")


class TestBriNexCardExtraction(unittest.TestCase):
    """Uji variasi tata letak teks & tabel e-Statement Kartu Kredit BRI Nex Card."""

    def test_variation_1_standard_indonesian_layout(self) -> None:
        sample = """
        PT BANK RAKYAT INDONESIA (PERSERO) TBK
        KARTU KREDIT BRI NEX CARD
        Tanggal Cetak Tagihan : 25 Nov 2026
        Tanggal Jatuh Tempo Pembayaran : 15 Des 2026
        Total Tagihan Baru : Rp 1.450.250,00
        Pembayaran Minimum : Rp 145.025,00
        """
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["namaTagihan"], DEFAULT_BILL_NAME)
        self.assertEqual(result["tagihanBaru"], 1450250)
        self.assertEqual(result["jatuhTempo"], "2026-12-15")

    def test_variation_2_newline_separated_values(self) -> None:
        sample = """
        LEMBAR PENAGIHAN KARTU KREDIT BRI
        Tagihan Baru
        Rp 2.890.000,00
        Jatuh Tempo Pembayaran
        10/12/2026
        """
        result = extract_nex_card_billing(sample, email_date="2026-11-26")
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 2890000)
        self.assertEqual(result["jatuhTempo"], "2026-12-10")

    def test_variation_3_english_bilingual_us_decimals(self) -> None:
        sample = """
        BRI CREDIT CARD STATEMENT
        Statement Date: 24 Nov 2026
        Payment Due Date: 12 Dec 2026
        New Balance     : IDR 1,450,250.00
        Minimum Payment : IDR 145,025.00
        """
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 1450250)
        self.assertEqual(result["jatuhTempo"], "2026-12-12")

    def test_variation_4_multi_space_tabular_columns(self) -> None:
        sample = """
        RINGKASAN TAGIHAN / STATEMENT SUMMARY
        Nomor Kartu       : 5123-XXXX-XXXX-8899
        Tanggal Tagihan   : 25/10/2026      Tanggal Jatuh Tempo   : 14/11/2026
        Tagihan Sebelumnya: Rp 500.000      Total Tagihan Baru    : Rp 985.750,00
        """
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-10")
        self.assertEqual(result["tagihanBaru"], 985750)
        self.assertEqual(result["jatuhTempo"], "2026-11-14")

    def test_variation_5_zero_bill_and_derived_periode_without_statement_date(self) -> None:
        sample = """
        BRI NEX CARD E-STATEMENT
        Jatuh Tempo : 09 Januari 2027
        Tagihan Baru: Rp 0,00
        """
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-12")
        self.assertEqual(result["tagihanBaru"], 0)
        self.assertEqual(result["jatuhTempo"], "2027-01-09")

    def test_variation_6_compact_format_missing_spaces(self) -> None:
        sample = """
        Statement Date: 25 Dec 2026
        Payment Due Date: 15 January 2027
        Total New Balance:Rp3.120.400
        """
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-12")
        self.assertEqual(result["tagihanBaru"], 3120400)
        self.assertEqual(result["jatuhTempo"], "2027-01-15")

    def test_variation_7_horizontal_table_with_english_subheader(self) -> None:
        sample = (
            "Nomor Kartu            Tanggal Tagihan    Jatuh Tempo      Tagihan Baru         Pembayaran Minimum\n"
            "Card Number            Statement Date     Payment Due Date New Balance          Minimum Payment\n"
            "5123-1234-5678-9012    25-NOV-26          09-DES-26        Rp 1.785.400,00      Rp 178.540,00\n"
        )
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 1785400)
        self.assertEqual(result["jatuhTempo"], "2026-12-09")

    def test_variation_8_pdfplumber_table_with_bilingual_subheader_row(self) -> None:
        tables = [
            [
                ["Tanggal Tagihan", "Jatuh Tempo", "Tagihan Sebelumnya", "Tagihan Baru", "Pembayaran Minimum"],
                ["Statement Date", "Payment Due Date", "Previous Balance", "New Balance", "Minimum Payment"],
                ["24/11/26", "09/12/26", "Rp 600.000,00", "Rp 2.340.500,00", "Rp 234.050,00"],
            ]
        ]
        result = extract_nex_card_billing("RINGKASAN KARTU KREDIT BRI", tables=tables)
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 2340500)
        self.assertEqual(result["jatuhTempo"], "2026-12-09")

    def test_variation_9_collapsed_single_space_horizontal_table(self) -> None:
        sample = (
            "Nomor Kartu Tanggal Tagihan Jatuh Tempo Tagihan Baru Pembayaran Minimum\n"
            "Card Number Statement Date Payment Due Date New Balance Minimum Payment\n"
            "5123-1234-5678-9012 25-NOV-26 10 DEC 2026 Rp 1.125.000,00 Rp 112.500,00\n"
        )
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 1125000)
        self.assertEqual(result["jatuhTempo"], "2026-12-10")

    def test_variation_10_real_log_tagihan_bulan_ini_and_alternative_due_labels(self) -> None:
        sample = (
            "RINGKASAN KARTU KREDIT BRI NEX CARD\n"
            "Tanggal Cetak                  : 20-NOV-26\n"
            "Tagihan Bulan Lalu               2.663.599\n"
            "Pembayaran                       2.663.599 CR\n"
            "Tagihan Bulan ini                2.306.400\n"
            "Batas Akhir Pembayaran         : 12-DES-26\n"
        )
        result = extract_nex_card_billing(sample)
        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 2306400)
        self.assertEqual(result["jatuhTempo"], "2026-12-12")

    def test_variation_11_alternative_labels_tanggal_pembayaran_and_tgl_bayar(self) -> None:
        sample_a = (
            "Tanggal Tagihan : 25/11/2026\n"
            "Tagihan Bulan ini                2.306.400\n"
            "Tanggal Pembayaran               15 Des 2026\n"
        )
        res_a = extract_nex_card_billing(sample_a)
        self.assertEqual(res_a["tagihanBaru"], 2306400)
        self.assertEqual(res_a["jatuhTempo"], "2026-12-15")

        sample_b = (
            "Tgl. Bayar : 09/12/26\n"
            "Tagihan Bulan ini 950.000\n"
        )
        res_b = extract_nex_card_billing(sample_b, email_date="2026-11-27")
        self.assertEqual(res_b["periode"], "2026-11")
        self.assertEqual(res_b["tagihanBaru"], 950000)
        self.assertEqual(res_b["jatuhTempo"], "2026-12-09")

    def test_variation_12_cycle_plus_21_days_fallback_and_warn_log(self) -> None:
        sample = (
            "KARTU KREDIT BRI NEX CARD\n"
            "Tanggal Cetak : 20 Nov 2026\n"
            "Tagihan Bulan Lalu               2.663.599\n"
            "Tagihan Bulan ini                2.306.400\n"
        )
        with self.assertLogs("flowsync.billing", level="WARNING") as cm:
            result = extract_nex_card_billing(sample, email_date="2026-11-27")

        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 2306400)
        # 2026-11-20 + 21 hari = 2026-12-11
        self.assertEqual(result["jatuhTempo"], "2026-12-11")
        self.assertTrue(
            any("estimasi siklus +21 hari dari tanggal statement (2026-11-20)" in msg for msg in cm.output)
        )

    def test_variation_13_plus_21_days_fallback_from_email_date_when_no_statement_date(self) -> None:
        sample = (
            "BRI NEX CARD\n"
            "Tagihan Bulan ini                2.306.400\n"
        )
        with self.assertLogs("flowsync.billing", level="WARNING") as cm:
            result = extract_nex_card_billing(sample, email_date="2026-11-27")

        self.assertEqual(result["periode"], "2026-11")
        self.assertEqual(result["tagihanBaru"], 2306400)
        # 2026-11-27 + 21 hari = 2026-12-18
        self.assertEqual(result["jatuhTempo"], "2026-12-18")
        self.assertTrue(
            any("estimasi siklus +21 hari dari tanggal statement (2026-11-27)" in msg for msg in cm.output)
        )


class TestDiagnosticRedaction(unittest.TestCase):
    """Uji redaksi nomor kartu 16 digit pada log diagnostik gagal parse."""

    def test_redact_card_number_variants_preserves_dates(self) -> None:
        raw = (
            "Nomor Kartu 5123 4567 8901 2345 dan 5123-4567-8901-2345 "
            "serta 5123456789012345 pada Tanggal Tagihan 2026-11-25"
        )
        redacted = redact_sensitive_diagnostic(raw)
        self.assertNotIn("5123", redacted)
        self.assertNotIn("2345", redacted)
        self.assertEqual(redacted.count("[CARD_REDACTED]"), 3)
        self.assertIn("2026-11-25", redacted)

    def test_extract_diagnostic_snippet_only_captures_relevant_and_redacted_lines(self) -> None:
        raw_pdf_text = (
            "SECRET TOKEN SHOULD NOT APPEAR: xyz\n"
            "Nomor Kartu: 5123-9876-5432-1098\n"
            "Jatuh Tempo Pembayaran\n"
            "5123 9876 5432 1098\n"
            "Halaman 2 transaksi acak tidak relevan\n"
        )
        snippet = extract_diagnostic_snippet(raw_pdf_text)
        joined = "\n".join(snippet)
        self.assertIn("Jatuh Tempo Pembayaran", joined)
        self.assertIn("[CARD_REDACTED]", joined)
        self.assertNotIn("5123-9876-5432-1098", joined)
        self.assertNotIn("5123 9876 5432 1098", joined)
        self.assertNotIn("SECRET TOKEN", joined)


class TestBase64BufferDecode(unittest.TestCase):
    """Uji decode Base64 PDF ke memory buffer BytesIO."""

    def test_decode_valid_pdf_header(self) -> None:
        sample_pdf = b"%PDF-1.4\n%MockStream\n"
        encoded = base64.b64encode(sample_pdf).decode("ascii")
        buf = decode_pdf_to_bytesio(encoded)
        self.assertIsInstance(buf, io.BytesIO)
        self.assertTrue(buf.getvalue().startswith(b"%PDF-1.4"))

    def test_reject_non_pdf_payload(self) -> None:
        encoded = base64.b64encode(b"NOT_A_PDF").decode("ascii")
        with self.assertRaises(ValueError):
            decode_pdf_to_bytesio(encoded)


if __name__ == "__main__":
    unittest.main()
