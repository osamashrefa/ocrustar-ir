"""Offline tests for ocrustar_ir.protocol (no hardware). Run: python -m unittest discover -s tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocrustar_ir import protocol as P  # noqa: E402

NEC = ([9000, 4500] + [560, 560] * 8 + [560, 1690] * 8 + [560, 560, 560, 1690] + [560, 560] * 6
       + [560, 1690, 560, 560] + [560, 1690] * 6 + [560, 40000])


class Protocol(unittest.TestCase):
    def test_mangle_known_value(self):
        self.assertEqual(P.mangle_byte(0x38), 0xE3)          # documented example

    def test_mangle_is_involution_up_to_inversion(self):
        for v in range(256):
            self.assertEqual(P.mangle_byte(P.mangle_byte(v)), v)

    def test_leb128_table_from_research(self):
        self.assertEqual(P.encode_value(560), [0x23])
        self.assertEqual(P.encode_value(1690), [0x6A])
        self.assertEqual(P.encode_value(4500), [0x99, 0x02])
        self.assertEqual(P.encode_value(9000), [0xB3, 0x04])
        self.assertEqual(P.encode_value(40000), [0xC4, 0x13])

    def test_index_values_pass_through(self):
        self.assertEqual(P.encode_value(0), [0])
        self.assertEqual(P.encode_value(1), [1])

    def test_no_ff_inside_values(self):
        for us in range(2, 60000, 7):
            self.assertNotIn(0xFF, P.encode_value(us))

    def test_raw_mode_differs_only_for_large_values(self):
        self.assertEqual(P.encode_value(1000, P.LARGE_MODE_RAW), P.encode_value(1000))
        self.assertNotEqual(P.encode_value(9000, P.LARGE_MODE_RAW), P.encode_value(9000))

    def test_compress_header_and_dictionary(self):
        out = P.compress_pulses(NEC)
        # header: longer pair (560,1690) first, then shorter pair (560,560)
        self.assertEqual(list(out[:4]), [0x23, 0x6A, 0x23, 0x23])
        self.assertEqual(list(out[4:7]), [0xFF, 0xFF, 0xFF])
        body = out[7:]
        self.assertEqual(list(body[:4]), [0xB3, 0x04, 0x99, 0x02])    # leader pair is inline
        self.assertTrue(set(body[4:36]) <= {0, 1})                    # 32 NEC bits -> dictionary indexes

    def test_odd_length_gets_trailing_gap(self):
        self.assertEqual(P.validate_timings([100, 200, 300])[-1], P.TRAILING_GAP_US)

    def test_rejects_bad_input(self):
        with self.assertRaises(P.ProtocolError):
            P.validate_timings([])
        with self.assertRaises(P.ProtocolError):
            P.validate_timings([1000, -5])
        with self.assertRaises(P.ProtocolError):
            P.validate_timings([600_000, 600_000])

    def test_frame_header_38khz(self):
        fr = P.build_frames(38000, NEC, P.IDENTITY_D552)
        first = fr[0]
        self.assertEqual(first[:4], b"\xFF\xFF\xFF\xFF")
        # 38000 + 0x7FFFF = 0x08946F -> mangle(0x94), mangle(0x08), mangle(0x6F)
        # D6 EF 09 is also the header byte sequence observed on a real PID 0x0132 unit (ariemeir write-up)
        self.assertEqual(list(first[4:7]), [0xD6, 0xEF, 0x09])

    def test_frame_chunking(self):
        fr = P.build_frames(38000, NEC * 3, P.IDENTITY_D552)
        for f in fr[:-1]:
            self.assertEqual(len(f), 63)
        self.assertLessEqual(len(fr[-1]), 62)
        # checksum of a full frame verifies
        self.assertEqual(fr[0][62], P.frame_checksum(fr[0][:62]))

    def test_unsupported_identity_refused(self):
        with self.assertRaises(P.UnsupportedIdentity):
            P.build_frames(38000, NEC, P.IDENTITY_D226)
        with self.assertRaises(P.UnsupportedIdentity):
            P.build_frames(38000, NEC, (0x12, 0x34))

    def test_carrier_range(self):
        with self.assertRaises(P.ProtocolError):
            P.build_frames(5000, NEC, P.IDENTITY_D552)

    def test_decode_learned(self):
        # 9072, 4464, 608, 512 as seen in a real NEC capture (resolution 16 us)
        self.assertEqual(P.decode_learned(bytes([567, 279, 38, 32][i] & 0xFF for i in range(4)))[2:], [38 * 16, 32 * 16])
        # carry: 0xFF adds 4080 to the next value
        self.assertEqual(P.decode_learned(bytes([0xFF, 0x10])), [4080 + 0x10 * 16])

    def test_extract_learn_payload_across_chunks(self):
        data = bytes([10, 20, 30, 40])
        msg = b"\xFF\xFF\xFF\xFF" + b"\xFE\xFE\xFE\xFE" + bytes([0, 4]) + data
        self.assertEqual(P.extract_learn_payload(msg[:9]), (None, None))
        self.assertEqual(P.extract_learn_payload(msg[:11]), (None, 4))
        self.assertEqual(P.extract_learn_payload(msg), (data, 4))

    def test_noise_detection(self):
        # report actually received from the unit with no usable remote signal (first 64 bytes, 1 byte per value)
        raw = bytes.fromhex("8C 00 01 00 03 00 08 00 01 00 03 00 07 00 01 00 03 00 01 00 01 00 01 00 03 00 01 00 03 00 01 00")
        self.assertTrue(P.looks_like_noise(P.decode_learned(raw)))
        self.assertTrue(P.looks_like_noise([100, 200, 300]))
        self.assertFalse(P.looks_like_noise(NEC))

    def test_leading_zero_pair_from_learn_report_is_dropped(self):
        # real learn reports begin with (0, 0); a literal 0 in the TX stream is a dictionary index
        sig = [3328, 1648, 416, 400, 416, 1232, 416, 400, 416, 58992]
        self.assertEqual(P.build_frames(38000, [0, 0] + sig, (0x70, 0x01)),
                         P.build_frames(38000, sig, (0x70, 0x01)))
        with self.assertRaises(P.ProtocolError):
            P.validate_timings(sig[:4] + [0, 400] + sig[4:])

    def test_split_frames(self):
        sig = [9000, 4500, 560, 20000, 3000, 1500, 560, 30000]
        self.assertEqual(P.split_frames(sig), [[9000, 4500, 560, 20000], [3000, 1500, 560, 30000]])


if __name__ == "__main__":
    unittest.main()
