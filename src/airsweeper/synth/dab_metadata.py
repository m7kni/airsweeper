"""Invented Mode I FIGs (ETSI EN 300 401, clause 8), before FIB padding and CRC."""

# Fixed wire examples independent of the reader. One trio per CIF, with
# FIG 0/0 and 1/0 together, then one programme and one data service label.
INFO = b"\x05\x00\xf0\xf1\x00\x00"
ENSEMBLE = b"\x35\x00\xf0\xf1" + b"TEST ENSEMBLE   " + b"\xf0\x00"
PROGRAMME = b"\x35\x01\x12\x34" + b"TEST ONE        " + b"\xff\x00"
DATA = b"\x37\x05\x10\x20\x30\x40" + b"TEST TWO        " + b"\xff\x00"
FIGS = (INFO + ENSEMBLE, PROGRAMME, DATA)
# ETSI TS 101 756 V2.4.1 table 1: UTF-8 has charset bits 1111.
UTF8 = b"\x35\xf1\x12\x34" + b"TEST \xc3\x89         " + b"\xf0\x00"
UCS2 = b"\x35\x61\x12\x35" + "TEST Ω  ".encode("utf-16-be") + b"\xf0\x00"
