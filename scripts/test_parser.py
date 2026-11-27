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
    extract_nex_card_billing,
    parse_date_to_iso,
    parse_nominal_idr,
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
    """Uji konversi tanggal format Indonesia, Inggris, slash, dan ISO."""

    def test_indonesian_short_and_full_months(self) -> None:
        self.assertEqual(parse_date_to_iso("15 Des 2026"), "2026-12-15")
        self.assertEqual(parse_date_to_iso("10 Agustus 2026"), "2026-08-10")
        self.assertEqual(parse_date_to_iso("5 Mei 2026"), "2026-05-05")

    def test_english_months(self) -> None:
        self.assertEqual(parse_date_to_iso("10 December 2026"), "2026-12-10")
        self.assertEqual(parse_date_to_iso("Dec 15, 2026"), "2026-12-15")

    def test_numeric_formats(self) -> None:
        self.assertEqual(parse_date_to_iso("15/12/2026"), "2026-12-15")
        self.assertEqual(parse_date_to_iso("2026-12-15"), "2026-12-15")


class TestBriNexCardExtraction(unittest.TestCase):
    """Uji >= 5 variasi tata letak teks e-Statement Kartu Kredit BRI Nex Card."""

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
