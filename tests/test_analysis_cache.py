import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from f1_telemetry import analysis_cache
from f1_telemetry.analysis_cache import (
    AnalysisCache,
    CacheEncodeError,
    CacheEntryError,
    _Decoder,
    _Encoder,
    _content_digest,
    _encode_chunk,
    _entry_name,
    _frame_chunk,
    _new_sample,
    _Request,
)
from f1_telemetry.analysis_output import write_analysis_bundle
from f1_telemetry.capture_format import (
    FILE_HEADER,
    CaptureDigest,
    TruncatedCaptureError,
    digest_capture,
    iter_capture,
    iter_capture_digest,
)
from f1_telemetry.lap_analysis import DEFAULT_ANALYSIS_CONFIG, analyze_capture, build_parser, main
from f1_telemetry.motion_analysis import retain_motion_inputs
from tests.test_analysis_output import make_sample
from tests.test_experimental_policy import write_experimental
from tests.test_race_policy import write_race

TIME_TRIAL = 18


def bundle_bytes(result, root: Path, name: str) -> dict[str, bytes]:
    path = root / name
    write_analysis_bundle(result, path)
    return {item.name: item.read_bytes() for item in sorted(path.iterdir())}


class CacheTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="f1-cache-test-")))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.capture = self.root / "capture.f1cap"
        self.cache_dir = self.root / "cache"
        self.outputs = 0

    def write_time_trial(self, *, motion: bool = True) -> None:
        write_experimental(self.capture, TIME_TRIAL, motion=motion)

    def bundle(self, result) -> dict[str, bytes]:
        self.outputs += 1
        return bundle_bytes(result, self.root, f"bundle-{self.outputs}")

    def entries(self) -> list[Path]:
        if not self.cache_dir.exists():
            return []
        return sorted(self.cache_dir.iterdir())

    def assert_identical_three_ways(self, **options) -> AnalysisCache:
        cache = AnalysisCache(self.cache_dir)
        uncached = self.bundle(analyze_capture(self.capture, **options))
        cold = self.bundle(analyze_capture(self.capture, cache=cache, **options))
        self.assertEqual(cache.stats.last_outcome, "miss")
        self.assertEqual(cache.stats.stores, 1, cache.stats.last_reason)
        warm = self.bundle(analyze_capture(self.capture, cache=cache, **options))
        self.assertEqual(cache.stats.last_outcome, "hit", cache.stats.last_reason)
        self.assertEqual(uncached, cold)
        self.assertEqual(uncached, warm)
        return cache

    def entry_path(self, *, composite=True, policy="auto", allow=False) -> Path:
        return self.cache_dir / _entry_name(_Request(self.capture, composite, policy, allow))


class ByteIdentityTests(CacheTestCase):
    def test_time_trial_motion_bundles_are_identical_uncached_cold_and_warm(self) -> None:
        self.write_time_trial()
        self.assert_identical_three_ways(motion="auto")

    def test_motion_required_and_core_only_modes_have_separate_identical_entries(self) -> None:
        self.write_time_trial()
        self.assert_identical_three_ways(motion="required")
        self.assert_identical_three_ways(motion="off")
        self.assertEqual(len(self.entries()), 2)

    def test_experimental_and_race_policies_are_identical(self) -> None:
        write_experimental(self.capture, 5, motion=True)
        self.assert_identical_three_ways(allow_experimental_session_mode=True, motion="auto")
        shutil.rmtree(self.cache_dir)
        self.capture.unlink()
        write_race(self.capture)
        self.assert_identical_three_ways(allow_experimental_session_mode=True)

    def test_reference_comparison_config_and_catalog_recompute_from_a_warm_entry(self) -> None:
        self.write_time_trial()
        cache = AnalysisCache(self.cache_dir)
        analyze_capture(self.capture, cache=cache, motion="auto")
        for options in (
            {"reference_lap": 1},
            {"reference_lap": 2, "comparison_laps": (3,)},
            {"config": replace(DEFAULT_ANALYSIS_CONFIG, distance_step_m=2.0)},
            {"corner_catalog": None},
        ):
            with self.subTest(options=options):
                expected = self.bundle(analyze_capture(self.capture, motion="auto", **options))
                actual = self.bundle(analyze_capture(self.capture, motion="auto", cache=cache, **options))
                self.assertEqual(cache.stats.last_outcome, "hit")
                self.assertEqual(expected, actual)

    def test_hit_preserves_sample_identity_and_prior_motion_frames(self) -> None:
        self.write_time_trial()
        cache = AnalysisCache(self.cache_dir)
        computed = cache.prepare(self.capture, composite=True)
        loaded = cache.prepare(self.capture, composite=True)
        self.assertEqual(cache.stats.hits, 1)
        rows = {id(row.core) for row in loaded.composite.samples}
        for trace in loaded.session.laps:
            self.assertTrue(all(id(sample) in rows for sample in trace.samples))
        # All normalized frames are kept, including those before a retained start.
        self.assertEqual(loaded.composite.samples, computed.composite.samples)
        self.assertEqual(loaded.composite.core, computed.composite.core)
        for lap in loaded.session.laps:
            cached = retain_motion_inputs(loaded.session, loaded.composite, lap.lap_number)
            fresh = retain_motion_inputs(computed.session, computed.composite, lap.lap_number)
            self.assertEqual(cached.coverage, fresh.coverage)
            self.assertEqual(cached.timing_line, fresh.timing_line)
            self.assertEqual(sorted(map(repr, cached.retained_groups.values())),
                             sorted(map(repr, fresh.retained_groups.values())))
            self.assertEqual(len(cached.retained_groups), len(fresh.retained_groups))
        self.assertEqual(loaded.session, computed.session)
        self.assertEqual(loaded.capture, computed.capture)

    def test_fast_sample_construction_matches_the_dataclass(self) -> None:
        sample = make_sample(1, 2, 3.5, 4, 5)
        values = analysis_cache._SAMPLE_GETTER(sample)
        rebuilt = _new_sample(values)
        self.assertEqual(rebuilt, sample)
        self.assertEqual(vars(rebuilt), vars(sample))
        self.assertEqual(list(vars(rebuilt)), list(vars(sample)))
        self.assertEqual(hash(rebuilt), hash(sample))


class ApiContractTests(CacheTestCase):
    def test_default_analysis_writes_nothing(self) -> None:
        self.write_time_trial()
        before = sorted(os.listdir(self.root))
        analyze_capture(self.capture, motion="auto")
        self.assertEqual(sorted(os.listdir(self.root)), before)

    def test_cache_object_creates_nothing_until_it_stores(self) -> None:
        cache = AnalysisCache(self.cache_dir)
        self.assertFalse(self.cache_dir.exists())
        self.write_time_trial()
        with patch("f1_telemetry.analysis_cache.prepare_session", side_effect=ValueError("no laps")):
            with self.assertRaisesRegex(ValueError, "no laps"):
                analyze_capture(self.capture, cache=cache)
        self.assertFalse(self.cache_dir.exists())

    def test_cache_must_be_an_explicit_cache_object(self) -> None:
        self.write_time_trial()
        with self.assertRaises(TypeError):
            analyze_capture(self.capture, cache=str(self.cache_dir))

    def test_analysis_errors_match_uncached(self) -> None:
        cache = AnalysisCache(self.cache_dir)
        with self.assertRaises(FileNotFoundError):
            analyze_capture(self.root / "missing.f1cap", cache=cache)
        self.capture.write_bytes(b"not a capture at all")
        with self.assertRaises(ValueError) as uncached:
            analyze_capture(self.capture)
        with self.assertRaises(ValueError) as cached:
            analyze_capture(self.capture, cache=cache)
        self.assertEqual(str(uncached.exception), str(cached.exception))
        self.assertEqual(self.entries(), [])

    def test_counters_are_only_on_the_cache_object(self) -> None:
        self.write_time_trial()
        cache = AnalysisCache(self.cache_dir)
        result = analyze_capture(self.capture, cache=cache)
        analyze_capture(self.capture, cache=cache)
        self.assertEqual((cache.stats.hits, cache.stats.misses, cache.stats.stores), (1, 1, 1))
        files = self.bundle(result)
        self.assertFalse(any(b"cache" in data.lower() for data in files.values()))


class ExperimentalAuthorityTests(CacheTestCase):
    def test_hit_cannot_grant_experimental_permission(self) -> None:
        write_race(self.capture)
        cache = AnalysisCache(self.cache_dir)
        analyze_capture(self.capture, cache=cache, allow_experimental_session_mode=True, motion="off")
        permitted = self.entry_path(composite=False, allow=True)
        self.assertTrue(permitted.exists())
        # Plant the permitted entry where an unpermitted request looks.
        shutil.copyfile(permitted, self.entry_path(composite=False, allow=False))
        with self.assertRaises(ValueError) as uncached:
            analyze_capture(self.capture, motion="off")
        with self.assertRaises(ValueError) as cached:
            analyze_capture(self.capture, cache=cache, motion="off")
        self.assertEqual(str(uncached.exception), str(cached.exception))
        self.assertEqual(cache.stats.last_outcome, "miss")

    def test_policy_recheck_rejects_a_mismatched_stored_policy(self) -> None:
        write_race(self.capture)
        cache = AnalysisCache(self.cache_dir)
        prepared = cache.prepare(self.capture, composite=False, allow_experimental_session_mode=True)
        with self.assertRaises(ValueError):
            analysis_cache._recheck_policy(prepared.session, _Request(self.capture, False, "auto", False))
        with self.assertRaises(ValueError):
            analysis_cache._recheck_policy(
                prepared.session, _Request(self.capture, False, "qualifying", True),
            )
        analysis_cache._recheck_policy(prepared.session, _Request(self.capture, False, "race", True))


class FailureTests(CacheTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_time_trial()
        self.expected = self.bundle(analyze_capture(self.capture, motion="auto"))
        self.cache = AnalysisCache(self.cache_dir)
        analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.entry = self.entry_path()
        self.assertTrue(self.entry.exists())

    def assert_regenerates(self, reason_fragment: str | None = None) -> None:
        stores = self.cache.stats.stores
        result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.last_outcome, "miss")
        if reason_fragment is not None:
            self.assertIn(reason_fragment, self.cache.stats.last_reason or "")
        self.assertEqual(self.bundle(result), self.expected)
        self.assertEqual(self.cache.stats.stores, stores + 1)
        again = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.last_outcome, "hit", self.cache.stats.last_reason)
        self.assertEqual(self.bundle(again), self.expected)

    def rewrite(self, statement: str, parameters=()) -> None:
        with closing(sqlite3.connect(self.entry)) as connection:
            connection.execute(statement, parameters)
            connection.commit()

    def reseal(self, meta: bytes | None = None) -> None:
        """Recompute the content hash so only the targeted check can reject."""
        with closing(sqlite3.connect(self.entry)) as connection:
            if meta is None:
                (meta,) = connection.execute("SELECT meta FROM entry").fetchone()
            digest = _content_digest(meta)
            for index, blob in connection.execute("SELECT idx, data FROM chunk ORDER BY idx").fetchall():
                _frame_chunk(digest, index, blob)
            connection.execute("UPDATE entry SET meta = ?, content_sha256 = ?", (meta, digest.hexdigest()))
            connection.commit()

    def edit_meta(self, edit) -> None:
        with closing(sqlite3.connect(self.entry)) as connection:
            (meta,) = connection.execute("SELECT meta FROM entry").fetchone()
        document = json.loads(meta)
        edit(document)
        self.reseal(json.dumps(document).encode())

    def test_corrupt_bytes_regenerate(self) -> None:
        data = bytearray(self.entry.read_bytes())
        for offset in range(200, len(data), 997):
            data[offset] ^= 0xFF
        self.entry.write_bytes(bytes(data))
        self.assert_regenerates()

    def test_truncated_and_empty_entries_regenerate(self) -> None:
        data = self.entry.read_bytes()
        self.entry.write_bytes(data[: len(data) // 2])
        self.assert_regenerates()
        self.entry.write_bytes(b"")
        self.assert_regenerates()
        self.entry.write_bytes(b"SQLite format 3\0" + b"\xff" * 100)
        self.assert_regenerates()

    def test_changed_chunk_payload_fails_the_content_hash(self) -> None:
        self.rewrite("UPDATE chunk SET data = ? WHERE idx = 0", (b"\x78\x01" + b"\0" * 8,))
        self.assert_regenerates("content hash")

    def test_missing_and_duplicated_chunks_regenerate(self) -> None:
        self.rewrite("DELETE FROM chunk WHERE idx = 0")
        self.reseal()
        self.assert_regenerates("chunk")
        self.rewrite("UPDATE entry SET row_count = row_count + 4096, chunk_count = chunk_count + 1")
        self.edit_meta(lambda document: document.update(rows=document["rows"] + 4096))
        self.assert_regenerates()

    def test_extra_schema_objects_are_rejected(self) -> None:
        self.rewrite("CREATE TABLE extra(x)")
        self.assert_regenerates("schema")

    def test_unknown_stored_type_is_rejected(self) -> None:
        def plant(document):
            document["session"]["o"] = "os.system"
        self.edit_meta(plant)
        self.assert_regenerates("not allowed")

    def test_stale_version_or_other_request_is_a_miss(self) -> None:
        self.edit_meta(lambda document: document["key"].update(implementation="0" * 64))
        self.assert_regenerates("another version")
        with patch("f1_telemetry.analysis_cache.implementation_fingerprint", return_value="1" * 64):
            result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.last_outcome, "miss")
        self.assertEqual(self.bundle(result), self.expected)

    def test_wrong_source_hash_is_a_miss(self) -> None:
        self.edit_meta(lambda document: document["key"].update(source_sha256="0" * 64))
        self.assert_regenerates("hash differs")

    def test_changed_source_with_same_size_is_never_served(self) -> None:
        data = bytearray(self.capture.read_bytes())
        data[FILE_HEADER.size - 8:FILE_HEADER.size] = (99).to_bytes(8, "little")
        self.capture.write_bytes(bytes(data))
        expected = self.bundle(analyze_capture(self.capture, motion="auto"))
        self.assertNotEqual(expected, self.expected)
        result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.last_outcome, "miss")
        self.assertIn("hash differs", self.cache.stats.last_reason)
        self.assertEqual(self.bundle(result), expected)
        self.assertEqual(result.capture.created_unix_ns, 99)

    def test_source_mutation_during_hit_verification_is_not_served(self) -> None:
        real = digest_capture

        def mutating(path):
            digest = real(path)
            digest.stat_after = digest.stat_after[:3] + (digest.stat_after[3] + 1,) + digest.stat_after[4:]
            return digest

        with patch("f1_telemetry.analysis_cache.digest_capture", side_effect=mutating):
            result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.last_outcome, "miss")
        self.assertEqual(self.cache.stats.unstable_sources, 1)
        self.assertEqual(self.bundle(result), self.expected)

    def test_source_mutation_during_a_miss_is_not_stored(self) -> None:
        self.entry.unlink()
        real = analysis_cache.prepare_session

        def touch_then_prepare(*args, **kwargs):
            stat = os.stat(self.capture)
            os.utime(self.capture, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            return real(*args, **kwargs)

        with patch("f1_telemetry.analysis_cache.prepare_session", side_effect=touch_then_prepare):
            result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.unstable_sources, 1)
        self.assertFalse(self.entry.exists())
        self.assertEqual(self.bundle(result), self.expected)

    def test_failed_and_interrupted_writes_keep_the_analysis_and_leave_no_temporaries(self) -> None:
        self.entry.unlink()
        for failure in (OSError("disk full"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                with patch("f1_telemetry.analysis_cache.os.replace", side_effect=failure):
                    if isinstance(failure, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            analyze_capture(self.capture, motion="auto", cache=self.cache)
                    else:
                        result = analyze_capture(self.capture, motion="auto", cache=self.cache)
                        self.assertEqual(self.bundle(result), self.expected)
                        self.assertEqual(self.cache.stats.write_failures, 1)
                self.assertEqual(self.entries(), [])
        self.assert_regenerates()

    def test_unwritable_or_unavailable_directory_degrades_to_uncached(self) -> None:
        blocked = self.root / "blocked"
        blocked.write_bytes(b"a file where the directory should be")
        cache = AnalysisCache(blocked)
        result = analyze_capture(self.capture, motion="auto", cache=cache)
        self.assertEqual(self.bundle(result), self.expected)
        self.assertEqual(cache.stats.write_failures, 1)
        self.assertEqual(blocked.read_bytes(), b"a file where the directory should be")

    def test_injected_read_and_encode_failures_never_change_output(self) -> None:
        for target in ("AnalysisCache._read_entry", "_decode_chunk", "_Decoder.value", "digest_capture"):
            with self.subTest(target=target):
                with patch(f"f1_telemetry.analysis_cache.{target}", side_effect=RuntimeError("injected")):
                    result = analyze_capture(self.capture, motion="auto", cache=self.cache)
                self.assertEqual(self.cache.stats.last_outcome, "miss")
                self.assertEqual(self.bundle(result), self.expected)
        with patch("f1_telemetry.analysis_cache._encode_chunk", side_effect=CacheEncodeError("injected")):
            self.entry.unlink()
            result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.bundle(result), self.expected)
        self.assertEqual(self.entries(), [])

    def test_symlinked_cache_directory_is_never_used(self) -> None:
        link = self.root / "linked-cache"
        link.symlink_to(self.cache_dir, target_is_directory=True)
        before = sorted(path.name for path in self.entries())
        cache = AnalysisCache(link)
        result = analyze_capture(self.capture, motion="auto", cache=cache)
        self.assertEqual(cache.stats.last_outcome, "miss")
        self.assertEqual(cache.stats.write_failures, 1)
        self.assertEqual(self.bundle(result), self.expected)
        self.assertEqual(sorted(path.name for path in self.entries()), before)
        nested = AnalysisCache(link / "nested")
        analyze_capture(self.capture, motion="auto", cache=nested)
        self.assertFalse((self.cache_dir / "nested").exists())

    def test_symlinked_entry_is_never_followed(self) -> None:
        elsewhere = self.root / "elsewhere.sqlite3"
        self.entry.rename(elsewhere)
        self.entry.symlink_to(elsewhere)
        result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertEqual(self.cache.stats.rejected_entries, 1)
        self.assertEqual(self.bundle(result), self.expected)
        self.assertFalse(self.entry.is_symlink())

    def test_oversized_entry_is_rejected_before_reading(self) -> None:
        with patch("f1_telemetry.analysis_cache.MAX_ENTRY_BYTES", 1024):
            result = analyze_capture(self.capture, motion="auto", cache=self.cache)
        self.assertIn("size bound", self.cache.stats.last_reason)
        self.assertEqual(self.bundle(result), self.expected)


class EncodingTests(unittest.TestCase):
    def test_unsupported_types_and_inexact_sample_values_are_not_stored(self) -> None:
        encoder = _Encoder([], {})
        for value in ({1, 2}, frozenset(), object(), 1j):
            with self.subTest(value=value), self.assertRaises(CacheEncodeError):
                encoder.value(value)
        sample = make_sample(1, 2, 3.0, 4, 5)
        with self.assertRaises(CacheEncodeError):
            _encode_chunk([replace(sample, drs=1)], [(None, None)])
        with self.assertRaises(CacheEncodeError):
            _encode_chunk([replace(sample, speed_kph=100.0)], [(None, None)])
        with self.assertRaises(CacheEncodeError):
            _encode_chunk([replace(sample, gear=2**63)], [(None, None)])

    def test_round_trip_keeps_shared_sample_references(self) -> None:
        first = make_sample(1, 2, 3.0, 4, 5)
        second = make_sample(2, 2, 4.0, 5, 6)
        rows = []
        encoder = _Encoder(rows, {})
        document = json.loads(json.dumps(encoder.value({"a": (first, second), "b": [first, -0.0, float("inf"), b"x"]})))
        decoded = _Decoder(tuple(rows)).value(document)
        self.assertIs(decoded["a"][0], decoded["b"][0])
        self.assertEqual(decoded["b"][1:], [-0.0, float("inf"), b"x"])
        self.assertEqual(str(decoded["b"][1]), "-0.0")
        with self.assertRaises(CacheEntryError):
            _Decoder(tuple(rows)).value({"s": 5})
        with self.assertRaises(CacheEntryError):
            _Decoder(()).value({"x": 1})


class DigestingReaderTests(unittest.TestCase):
    def test_single_pass_digest_matches_records_hash_and_errors(self) -> None:
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="f1-digest-test-")))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        capture = root / "capture.f1cap"
        write_experimental(capture, TIME_TRIAL, motion=True)
        digest = CaptureDigest()
        self.assertEqual(list(iter_capture_digest(capture, digest)), list(iter_capture(capture)))
        self.assertTrue(digest.stable)
        self.assertEqual(digest.hexdigest(), hashlib.sha256(capture.read_bytes()).hexdigest())
        self.assertEqual(digest_capture(capture).hexdigest(), digest.hexdigest())
        abandoned = CaptureDigest()
        next(iter_capture_digest(capture, abandoned))
        self.assertFalse(abandoned.stable)
        truncated = root / "truncated.f1cap"
        truncated.write_bytes(capture.read_bytes()[:-3])
        with self.assertRaises(TruncatedCaptureError) as plain:
            list(iter_capture(truncated))
        with self.assertRaises(TruncatedCaptureError) as hashed:
            list(iter_capture_digest(truncated, CaptureDigest()))
        self.assertEqual(str(plain.exception), str(hashed.exception))


class CommandLineTests(unittest.TestCase):
    def run_main(self, *arguments: str):
        with (
            patch("f1_telemetry.lap_analysis.analyze_capture", side_effect=ValueError("stop")) as analyze,
            self.assertRaises(SystemExit),
        ):
            main(["capture.f1cap", *arguments])
        return analyze.call_args.kwargs["cache"]

    def test_cli_defaults_to_data_cache_without_creating_it(self) -> None:
        root = os.path.realpath(tempfile.mkdtemp(prefix="f1-cli-test-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        with contextlib.chdir(root):
            cache = self.run_main()
            self.assertIsInstance(cache, AnalysisCache)
            self.assertEqual(cache.directory, Path(root) / "data" / "cache")
            self.assertFalse((Path(root) / "data").exists())
            self.assertIsNone(self.run_main("--no-cache"))
            self.assertEqual(self.run_main("--cache-dir", "elsewhere").directory, Path(root) / "elsewhere")

    def test_cache_flags_are_mutually_exclusive(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(["capture.f1cap", "--no-cache", "--cache-dir", "x"])


if __name__ == "__main__":
    unittest.main()
