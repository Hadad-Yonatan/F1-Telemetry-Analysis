import hashlib
import io
import os
import tempfile
import threading
import tracemalloc
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from f1.packets import PacketEventData, PacketSessionData

from f1_telemetry.capture_format import (
    FILE_HEADER, RECORD_HEADER, CaptureFormatError, CaptureWriter, TruncatedCaptureError,
    iter_capture, iter_capture_records, read_capture_header,
)
from f1_telemetry.capture_inventory import (
    InventoryPathError, discover_captures, inspect_capture,
)
from tests.test_decode_normalize import populate_header


def session_packet(*, uid=(1 << 64) - 1, track=10, length=7007, mode=18,
                   game=25, version=1, packet_format=2025):
    packet = PacketSessionData()
    populate_header(packet.header, 1, session_uid=uid, packet_format=packet_format)
    packet.header.game_year = game
    packet.header.packet_version = version
    packet.track_id, packet.track_length, packet.session_type = track, length, mode
    return packet.pack()


class _CaptureFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def write(self, packets=(), name="capture.f1cap", timestamps=None):
        path = self.root / name
        with CaptureWriter(path, created_unix_ns=1234567890123456789) as writer:
            for index, packet in enumerate(packets):
                writer.write_datagram(packet, ("127.0.0.1", 20777),
                                      captured_unix_ns=timestamps[index] if timestamps else index * 1000000000)
        return path


class CaptureInventoryTests(_CaptureFixture, unittest.TestCase):
    def test_discovery_is_unverified_sorted_nonrecursive_and_does_not_read_files(self):
        self.write([session_packet()], "b.f1cap")
        self.write([], "a.F1CAP")
        self.write([], "active.f1cap")
        (self.root / "folder.f1cap").mkdir()
        (self.root / "link.f1cap").symlink_to(self.root / "b.f1cap")
        (self.root / "other.txt").write_text("no")
        os.mkfifo(self.root / "pipe.f1cap")
        original_scandir = os.scandir
        class Entry:
            def __init__(self, entry):
                self.entry, self.name = entry, entry.name
            def stat(self, **kwargs):
                if self.name == "active.f1cap":
                    raise AssertionError("Discovery inspected an excluded file")
                return self.entry.stat(**kwargs)
        @contextmanager
        def guarded_scandir(fd):
            with original_scandir(fd) as entries:
                yield (Entry(entry) for entry in entries)
        with patch.object(Path, "open", side_effect=AssertionError("Discovery read a file")), patch("os.scandir", guarded_scandir):
            result = discover_captures(self.root, excluded_basenames=frozenset({"active.f1cap"}))
        self.assertEqual([item.basename for item in result], ["a.F1CAP", "b.f1cap"])
        self.assertTrue(all(item.verification == "unverified" for item in result))

    def test_full_sha_creation_unsigned_uid_and_observed_clock_range(self):
        packets = [b"", session_packet(), b"short"]
        path = self.write(packets, timestamps=[2000000000, 5000000000, 1000000000])
        before = path.read_bytes()
        result = inspect_capture(self.root, path.name)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.source_sha256, hashlib.sha256(before).hexdigest())
        self.assertEqual(result.created_unix_ns, "1234567890123456789")
        self.assertEqual(result.observed_duration_ns, "4000000000")
        self.assertEqual(result.session_uid, str((1 << 64) - 1))
        self.assertEqual((result.track_id, result.track_length_m, result.session_mode), (10, 7007, "time-trial"))
        self.assertEqual(result.support, "time_trial")
        self.assertEqual(result.records_read, 3)
        self.assertEqual(result.malformed_datagrams, 2)
        self.assertEqual(result.payload_bytes, sum(map(len, packets)))
        self.assertEqual(path.read_bytes(), before)

    def test_header_only_and_missing_session_remain_unknown(self):
        for name, packets in (("empty.f1cap", []), ("unknown.f1cap", [b"junk"])):
            with self.subTest(name=name):
                path = self.write(packets, name)
                result = inspect_capture(self.root, path.name)
                self.assertEqual(result.status, "verified")
                self.assertEqual(result.support, "unknown")
                self.assertIsNone(result.track_id)
                self.assertIsNone(result.session_uid)
                self.assertFalse(hasattr(result, "eligible_laps"))
        self.assertIsNone(inspect_capture(self.root, "empty.f1cap").observed_duration_ns)

    def test_multiple_uids_are_bounded_and_never_select_one_session(self):
        path = self.write([session_packet(uid=uid) for uid in range(400)])
        result = inspect_capture(self.root, path.name)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.support, "multiple_sessions")
        self.assertEqual(result.session_count_lower_bound, 2)
        self.assertIsNone(result.session_uid)
        self.assertIsNone(result.track_id)

    def test_zero_uid_button_prelude_does_not_invent_second_analysis_session(self):
        event = PacketEventData()
        populate_header(event.header, 3, session_uid=0)
        event.event_string_code[:] = b"BUTN"
        path = self.write([event.pack()] * 42 + [session_packet(uid=3410183638808808837)])
        result = inspect_capture(self.root, path.name)
        self.assertEqual(result.support, "time_trial")
        self.assertEqual(result.session_uid, "3410183638808808837")
        self.assertEqual(result.session_count_lower_bound, 1)
        self.assertEqual(result.non_session_evidence_packets, 42)

    def test_valid_zero_uid_session_is_not_discarded(self):
        path = self.write([session_packet(uid=0), session_packet(uid=123)])
        result = inspect_capture(self.root, path.name)
        self.assertEqual(result.support, "multiple_sessions")
        self.assertEqual(result.session_count_lower_bound, 2)

    def test_header_only_core_junk_cannot_manufacture_second_session(self):
        header = PacketSessionData().header
        populate_header(header, 2, session_uid=777)
        path = self.write([header.pack(), session_packet(uid=123)])
        result = inspect_capture(self.root, path.name)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.core_decode_errors, 1)
        self.assertEqual(result.session_count_lower_bound, 1)
        self.assertEqual(result.support, "invalid_packet_evidence")

    def test_same_uid_conflicting_track_length_or_mode_is_not_selected(self):
        for changed in (dict(track=11), dict(length=7008), dict(mode=15)):
            with self.subTest(changed=changed):
                path = self.write([session_packet(), session_packet(**changed)], f"conflict{len(list(self.root.iterdir()))}.f1cap")
                result = inspect_capture(self.root, path.name)
                self.assertEqual(result.support, "conflicting_session_metadata")
                self.assertIsNone(result.track_length_m)

    def test_unsupported_packet_contract_is_separate_from_raw_corruption(self):
        for changed in (dict(game=24), dict(version=2), dict(packet_format=2024)):
            with self.subTest(changed=changed):
                path = self.write([session_packet(), session_packet(**changed)], f"unsupported{len(list(self.root.iterdir()))}.f1cap")
                result = inspect_capture(self.root, path.name)
                self.assertEqual(result.status, "verified")
                self.assertEqual(result.support, "unsupported_packet_contract")
                self.assertEqual(result.unsupported_headers, 1)
                self.assertIsNone(result.track_id)

    def test_non_trial_modes_are_described_but_not_supported(self):
        path = self.write([session_packet(mode=15)])
        result = inspect_capture(self.root, path.name)
        self.assertEqual((result.status, result.support, result.session_mode),
                         ("verified", "unsupported_session_mode", "race"))

    def test_invalid_session_metadata_is_explicit(self):
        valid = session_packet()
        for packet in (valid[:-1], session_packet(length=0), session_packet(track=-1)):
            path = self.write([valid, packet], f"invalid{len(list(self.root.iterdir()))}.f1cap")
            result = inspect_capture(self.root, path.name)
            self.assertEqual(result.support, "invalid_session_metadata")
            self.assertEqual(result.session_decode_errors, 1)
            self.assertIsNone(result.session_type)

    def test_truncated_headers_records_crc_and_format_fail_without_repair(self):
        original = self.write([session_packet()]).read_bytes()
        cases = {
            "zero_bytes": (b"", "invalid", "truncated_capture"),
            "short_header": (original[:8], "invalid", "truncated_capture"),
            "short_record": (original[:-1], "invalid", "truncated_capture"),
            "bad_crc": (original[:-1] + bytes([original[-1] ^ 1]), "invalid", "invalid_framing_or_checksum"),
            "bad_magic": (b"X" + original[1:], "invalid", "invalid_framing_or_checksum"),
            "future_version": (original[:8] + b"\x02\x00" + original[10:], "unsupported", "unsupported_capture_version"),
        }
        for name, (raw, status, reason) in cases.items():
            with self.subTest(name=name):
                path = self.root / f"{name}.f1cap"
                path.write_bytes(raw)
                result = inspect_capture(self.root, path.name)
                self.assertEqual((result.status, result.reason), (status, reason))
                self.assertIsNone(result.source_sha256)
                self.assertIsNone(result.created_unix_ns)
                self.assertEqual(result.support, "unverified")
                self.assertEqual(path.read_bytes(), raw)

    def test_cancel_before_header_and_mid_scan_never_returns_verified_metadata(self):
        path = self.write([session_packet()] * 600)
        for mid_scan in (False, True):
            stop = threading.Event()
            if not mid_scan:
                stop.set()
            def progress(value):
                if value.records_read >= 256:
                    stop.set()
            result = inspect_capture(self.root, path.name, stop_event=stop, on_progress=progress)
            self.assertEqual(result.status, "cancelled")
            self.assertEqual(result.records_read, 256 if mid_scan else 0)
            self.assertIsNone(result.track_id)
            self.assertIsNone(result.source_sha256)

    def test_observer_faults_do_not_change_inspection(self):
        path = self.write([session_packet()])
        def broken(progress):
            raise RuntimeError("View failed")
        result = inspect_capture(self.root, path.name, on_progress=broken)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.observer_error_count, 2)

    def test_source_append_replace_and_directory_substitution_are_not_verified(self):
        for action in ("append", "replace", "directory"):
            folder = self.root / action
            folder.mkdir()
            path = folder / "capture.f1cap"
            path.write_bytes(self.write([session_packet()], f"seed{action}.f1cap").read_bytes())
            def mutate(value):
                if value.records_read:
                    if action == "append":
                        with path.open("ab") as output:
                            output.write(b"more")
                    elif action == "replace":
                        replacement = folder / "new"
                        replacement.write_bytes(path.read_bytes())
                        replacement.replace(path)
                    else:
                        folder.rename(self.root / "moved")
                        folder.mkdir()
            result = inspect_capture(folder, path.name, on_progress=mutate)
            self.assertEqual(result.status, "changed")
            self.assertIsNone(result.source_sha256)
            self.assertIsNone(result.track_id)

    def test_same_size_mutation_even_with_preserved_mtime_is_rejected(self):
        path = self.write([session_packet()])
        previous = path.stat()
        def mutate(value):
            if value.records_read:
                raw = bytearray(path.read_bytes())
                raw[-1] ^= 1
                path.write_bytes(raw)
                os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        result = inspect_capture(self.root, path.name, on_progress=mutate)
        self.assertEqual(result.status, "changed")

    def test_growing_source_is_bounded_to_original_size_and_never_verified(self):
        path = self.write([session_packet()] * 600)
        original_size = path.stat().st_size
        record = path.read_bytes()[FILE_HEADER.size:FILE_HEADER.size + RECORD_HEADER.size + len(session_packet())]
        observations = []
        def append(value):
            observations.append(value)
            with path.open("ab") as output:
                output.write(record)
        result = inspect_capture(self.root, path.name, on_progress=append)
        self.assertEqual(result.status, "changed")
        self.assertEqual(result.records_read, 600)
        self.assertEqual(observations[-1].bytes_read, original_size)
        self.assertTrue(all(value.bytes_read <= original_size for value in observations))

    def test_cancellation_requested_by_eof_observer_never_returns_verified(self):
        path = self.write([session_packet()])
        original = path.read_bytes()
        stop = threading.Event()
        def cancel_at_eof(value):
            if value.bytes_read == value.source_size_bytes:
                stop.set()
        result = inspect_capture(self.root, path.name, stop_event=stop, on_progress=cancel_at_eof)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.records_read, 1)
        self.assertIsNone(result.source_sha256)
        self.assertIsNone(result.track_id)
        self.assertEqual(path.read_bytes(), original)

    def test_source_read_error_propagates_without_mutating_original(self):
        path = self.write([session_packet()])
        original = path.read_bytes()
        with patch("f1_telemetry.capture_inventory._HashingReader.read", side_effect=OSError("disk read failed")):
            with self.assertRaises(OSError):
                inspect_capture(self.root, path.name)
        self.assertEqual(path.read_bytes(), original)

    def test_unsafe_paths_symlinks_and_nonregular_sources_are_rejected(self):
        path = self.write([session_packet()])
        (self.root / "alias.f1cap").symlink_to(path)
        (self.root / "directory.f1cap").mkdir()
        os.mkfifo(self.root / "pipe.f1cap")
        for name in ("../capture.f1cap", str(path), "a\\capture.f1cap", "alias.f1cap", "directory.f1cap", "pipe.f1cap"):
            with self.subTest(name=name), self.assertRaises(InventoryPathError):
                inspect_capture(self.root, name)
        root_link = self.root / "linked"
        root_link.symlink_to(self.root, target_is_directory=True)
        for operation in (lambda: discover_captures(root_link), lambda: inspect_capture(root_link, path.name)):
            with self.assertRaises(InventoryPathError):
                operation()
        with self.assertRaises(InventoryPathError):
            inspect_capture(self.root, path.name, excluded_basenames=frozenset({path.name}))

    def test_scan_memory_is_bounded_by_packet_size_not_record_count(self):
        path = self.write([session_packet()] * 3000)
        tracemalloc.start()
        try:
            result = inspect_capture(self.root, path.name)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(result.records_read, 3000)
        self.assertLess(peak, 2 * 1024 * 1024)


class CallerOwnedRecordReaderTests(_CaptureFixture, unittest.TestCase):
    def test_stream_matches_path_and_does_not_close_or_rewind(self):
        path = self.write([session_packet(), b"", b"unknown"])
        with path.open("rb") as stream:
            read_capture_header(stream)
            actual = list(iter_capture_records(stream))
            self.assertFalse(stream.closed)
            self.assertEqual(stream.tell(), path.stat().st_size)
        self.assertEqual(actual, list(iter_capture(path)))

    def test_stream_retains_strict_crc_and_truncated_tail_policy(self):
        original = self.write([b"first", b"last"]).read_bytes()
        for tail_policy in (False, True):
            stream = io.BytesIO(original[:-1])
            read_capture_header(stream)
            if tail_policy:
                self.assertEqual([item.payload for item in iter_capture_records(stream, allow_truncated_tail=True)], [b"first"])
            else:
                with self.assertRaises(TruncatedCaptureError):
                    list(iter_capture_records(stream))
            self.assertFalse(stream.closed)
        stream = io.BytesIO(original[:-1] + bytes([original[-1] ^ 1]))
        read_capture_header(stream)
        with self.assertRaises(CaptureFormatError):
            list(iter_capture_records(stream, allow_truncated_tail=True))


if __name__ == "__main__":
    unittest.main()
