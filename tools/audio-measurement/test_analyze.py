import array
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
import wave

import analyze

HEADER = "seq,attempt,t_arrival_ns,data_size,offset,length,valid,array_id,thread,cb_us,playing\n"
PHONE_HEADER = "frame_position,t_boottime_ns,frames_read,device_type\n"


def write_run(folder, chunks, name="run", pcm=None):
    """chunks: (도착 초, 바이트, 재생 여부[, 시도, 상태])"""
    lines = []
    for seq, chunk in enumerate(chunks):
        at, length, playing, attempt, valid = chunk if len(chunk) == 5 else (*chunk, 1, "ok")
        lines.append(f"{seq},{attempt},{round(at * 1e9)},{length},0,{length},{valid},{seq},audio,10,{int(playing)}\n")
    csv_path = Path(folder, f"{name}.csv")
    csv_path.write_text(HEADER + "".join(lines), encoding="utf-8")
    Path(folder, f"{name}.meta.txt").write_text("dropped=0\n", encoding="utf-8")
    if pcm is not None:
        Path(folder, f"{name}.pcm").write_bytes(pcm)
    return csv_path


class Output(io.StringIO):
    def reconfigure(self, **_):
        pass


def run(*argv):
    out = Output()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = analyze.main([str(a) for a in argv])
    return code, out.getvalue()


class TimingTest(unittest.TestCase):
    def load(self, chunks):
        with tempfile.TemporaryDirectory() as folder:
            return analyze.audio_rows(analyze.read_run(write_run(folder, chunks)))

    def test_steady_stream(self):
        result = analyze.timing(self.load([(i * 0.1, 3200, False) for i in range(601)]))
        self.assertAlmostEqual(result["ratio"], 1, places=6)
        self.assertAlmostEqual(result["gap_ms"]["max"], 100, places=3)
        self.assertAlmostEqual(result["lag_range_ms"], 0, places=3)

    def test_double_rate_and_loss(self):
        doubled = self.load([(i * 0.1, 6400, False) for i in range(100)])
        self.assertAlmostEqual(analyze.timing(doubled)["ratio"], 2, places=6)
        lost = [(i * 0.1, 3200, False) for i in range(101) if i not in range(40, 50)]
        result = analyze.timing(self.load(lost))
        self.assertAlmostEqual(result["ratio"], 0.9, places=6)
        self.assertAlmostEqual(result["gap_ms"]["max"], 1100, places=3)
        self.assertAlmostEqual(result["gap_at_s"], 3.9, places=3)

    def test_growing_delay_is_a_trend_but_one_burst_is_not(self):
        growing = analyze.timing(self.load([(i * 0.101, 3200, False) for i in range(1000)]))
        self.assertGreater(growing["lag_trend_ms"], 800)
        burst = [(5.0 if 45 <= i <= 50 else i * 0.1, 3200, False) for i in range(101)]
        result = analyze.timing(self.load(burst))
        self.assertAlmostEqual(result["lag_trend_ms"], 0, places=3)
        self.assertAlmostEqual(result["lag_range_ms"], 500, places=3)

    def test_invalid_callbacks_do_not_shift_pcm_positions(self):
        rows = self.load([(0, 100, False), (0.1, 999, False, 1, "range"), (0.2, 100, False)])
        self.assertEqual([r["byte_start"] for r in rows], [0, 100])

    def test_queue_matches_bounded_queue_rules(self):
        """AudioInputQueue는 8프레임까지 받고 9번째에서 끝난다."""
        self.assertEqual(analyze.simulate_queue(self.load([(0, 9216, False), (1, 1024, False)]), [1]), 9)
        self.assertEqual(analyze.simulate_queue(self.load([(0, 9215, False), (1, 1024, False)]), [1]), 8)
        steady = [(i * 0.032, 1024, False) for i in range(100)]
        self.assertGreater(analyze.simulate_queue(self.load(steady), [40]), 15)  # 32ms를 못 따라가면 쌓인다
        self.assertEqual(analyze.simulate_queue(self.load(steady), [5]), 1)


class CommandTest(unittest.TestCase):
    def test_stats_splits_playback_and_reports_level(self):
        with tempfile.TemporaryDirectory() as folder:
            chunks = [(i * 0.1, 3200, 100 <= i < 200) for i in range(300)]
            pcm = array.array("h", [10] * 160_000 + [1000] * 160_000 + [10] * 160_000).tobytes()
            code, text = run("stats", write_run(folder, chunks, pcm=pcm), "--infer-ms", "5")
            self.assertEqual(code, 0, text)
            self.assertEqual(text.count("수음만"), 2)
            self.assertIn("재생 중 9.9초", text)
            self.assertIn("-30.3dBFS", text)
            self.assertIn("큐 최댓값: 4프레임", text)

    def test_multiple_attempts_must_be_chosen(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_run(folder, [(0, 2, False, 1, "ok"), (1, 2, False, 2, "ok"), (2, 2, False, 2, "ok")])
            self.assertEqual(run("stats", path)[0], 1)
            self.assertEqual(run("stats", path, "--attempt", 2)[0], 0)

    def test_dropped_record_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_run(folder, [(0, 3200, False), (0.1, 3200, False)])
            Path(folder, "run.meta.txt").write_text("dropped=3\n", encoding="utf-8")
            self.assertIn("기록 누락 3건", run("stats", path)[1])

    def test_events_show_first_pcm(self):
        with tempfile.TemporaryDirectory() as folder:
            write_run(folder, [(11.5, 3200, False), (11.6, 3200, False)])
            events = Path(folder, "run.events.csv")
            events.write_text("t_ns,event,detail\n10000000000,start_called,\n10250000000,state,true\n", encoding="utf-8")
            code, text = run("events", events)
            self.assertEqual(code, 0, text)
            self.assertIn("250ms) state true", text)
            self.assertIn("1.500초 첫 유효 PCM", text)

    def test_wav_uses_only_the_selected_attempt_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_run(folder, [(0, 4, False, 1, "ok"), (1, 6, False, 2, "ok")], pcm=bytes(range(10)))
            output = Path(folder, "out.wav")
            self.assertEqual(run("wav", path, output, "--attempt", 2)[0], 0)
            with wave.open(str(output)) as wav:
                self.assertEqual(wav.readframes(99), bytes(range(4, 10)))
            self.assertEqual(run("wav", path, output, "--attempt", 2)[0], 1)

    def test_clap_delay_includes_chunk_wait(self):
        """폰 시계 100초에 녹음 시작, 박수는 2·5·8초. 글라스 전송 150ms, 조각 100ms."""
        with tempfile.TemporaryDirectory() as folder:
            samples = array.array("h", [5] * 160_000)
            for second in (2, 5, 8):
                for i in range(160):
                    samples[second * 16_000 + 800 + i] = 12_000 if i % 2 else -12_000
            pcm = samples.tobytes()
            # i번째 조각은 (i+1)*0.1초에 다 차고 0.15초 뒤 도착한다. 박수는 조각 시작 50ms 뒤.
            glass = write_run(folder, [(100 + (i + 1) * 0.1 + 0.15, 3200, False) for i in range(100)], "glass", pcm)
            Path(folder, "phone.pcm").write_bytes(pcm)
            points = "".join(f"{n * 8000},{round((100 + n * 0.5) * 1e9)},{n * 8000},15\n" for n in range(1, 20))
            times = Path(folder, "phone.ts.csv")
            times.write_text(PHONE_HEADER + points, encoding="utf-8")
            code, text = run("clap", glass, Path(folder, "phone"))
            self.assertEqual(code, 0, text)
            self.assertIn("짝지음 3번", text)
            self.assertIn("중앙 200 ", text)

            times.write_text(PHONE_HEADER + points.replace(",15\n", ",7\n"), encoding="utf-8")
            self.assertEqual(run("clap", glass, Path(folder, "phone"))[0], 1)  # 블루투스 마이크로 바뀐 녹음

    def test_missed_clap_is_not_paired_with_the_next_one(self):
        pairs = analyze.match([0, 3, 6], [0.2, 6.3])
        self.assertEqual([at for at, _ in pairs], [0, 6])

    def test_join_keeps_rate_and_rejects_mixed_rates(self):
        with tempfile.TemporaryDirectory() as folder:
            def make(name, rate):
                with wave.open(str(Path(folder, name)), "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(rate)
                    wav.writeframes(bytes(rate * 2))
                return Path(folder, name)

            first, second, other = make("a.wav", 24000), make("b.wav", 24000), make("c.wav", 16000)
            self.assertIn("3.0초", run("join", Path(folder, "ok.wav"), first, second)[1])
            self.assertEqual(run("join", Path(folder, "bad.wav"), first, other)[0], 1)
            self.assertFalse(Path(folder, "bad.wav").exists())


if __name__ == "__main__":
    unittest.main()
