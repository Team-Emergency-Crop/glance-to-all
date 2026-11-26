"""글라스 음성 측정 기록 분석. 표준 라이브러리만 쓰고 파일을 외부로 보내지 않는다."""

import argparse
import array
import csv
import math
from pathlib import Path
import statistics
import sys
import wave

BYTES_PER_SECOND = 32_000  # 16kHz mono PCM16
FRAME_BYTES = 1024  # VAD 1프레임(512샘플, 32ms)
CURRENT_CAP = 8  # AudioInputQueue.MAX_OUTSTANDING_FRAMES
RATE = 16_000


def percentile(values, q):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * q) - 1)]


def spread(values):
    return {"n": len(values), "median": statistics.median(values), "p95": percentile(values, 0.95),
            "min": min(values), "max": max(values)}


# ---- 기록 읽기 ----

def read_run(csv_path):
    """콜백 행. 저장된 바이트의 PCM 파일 내 시작 위치(byte_start)를 덧붙인다."""
    rows, position = [], 0
    with open(csv_path, encoding="utf-8", newline="") as source:
        for raw in csv.DictReader(source):
            row = {
                "seq": int(raw["seq"]), "attempt": int(raw["attempt"]), "t": int(raw["t_arrival_ns"]) / 1e9,
                "length": int(raw["length"]), "offset": int(raw["offset"]), "valid": raw["valid"],
                "array_id": raw["array_id"], "thread": raw["thread"], "cb_ms": int(raw["cb_us"]) / 1000,
                "playing": raw["playing"] == "1", "byte_start": position,
            }
            if row["valid"] in ("ok", "odd"):
                position += row["length"]
            rows.append(row)
    if not rows:
        raise ValueError("콜백 기록이 없습니다.")
    return rows


def audio_rows(rows, attempt=None):
    return [r for r in rows if r["valid"] in ("ok", "odd") and (attempt is None or r["attempt"] == attempt)]


def read_meta(csv_path):
    path = Path(csv_path).with_suffix(".meta.txt")
    if not path.exists():
        return {}
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def read_pcm(path, start=0, end=None):
    data = Path(path).read_bytes()[start:end]
    samples = array.array("h")
    samples.frombytes(data[: len(data) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


# ---- 계산 ----

def timing(rows):
    """한 입력 시도의 조각 크기·간격·바이트 비율·밀림."""
    if len(rows) < 2:
        raise ValueError("유효한 콜백이 2개 이상 필요합니다.")
    gaps = [(b["t"] - a["t"]) * 1000 for a, b in zip(rows, rows[1:])]
    elapsed = rows[-1]["t"] - rows[0]["t"]
    if elapsed <= 0:
        raise ValueError("도착 시각이 증가하지 않습니다.")
    received = sum(r["length"] for r in rows[1:])
    lag, seconds = [], 0.0
    for row in rows:
        if row is not rows[0]:
            seconds += row["length"] / BYTES_PER_SECOND
        lag.append((row["t"] - rows[0]["t"] - seconds) * 1000)
    # 앞뒤 10% 중앙값 차이. 순간적인 몰림보다 추세를 본다.
    tenth = max(1, len(lag) // 10)
    return {
        "size": spread([r["length"] for r in rows]),
        "gap_ms": spread(gaps),
        "gap_at_s": rows[gaps.index(max(gaps))]["t"] - rows[0]["t"],
        "elapsed_s": elapsed,
        "ratio": received / BYTES_PER_SECOND / elapsed,
        "lag_range_ms": max(lag) - min(lag),
        "lag_trend_ms": statistics.median(lag[-tenth:]) - statistics.median(lag[:tenth]),
    }


def simulate_queue(rows, infer_ms):
    """AudioInputQueue.offer와 같은 세기: 처리 중인 프레임 포함, 덜 찬 프레임 제외. 상한 없이 최댓값을 구한다."""
    pending, finish, peak, index, done_at = 0, rows[0]["t"], 0, 0, []
    head = 0
    for row in rows:
        now = row["t"]
        while head < len(done_at) and done_at[head] <= now:
            head += 1
        complete, pending = divmod(pending + row["length"], FRAME_BYTES)
        for _ in range(complete):
            finish = max(finish, now) + infer_ms[index % len(infer_ms)] / 1000
            index += 1
            done_at.append(finish)
        peak = max(peak, len(done_at) - head)
    return peak


def read_inference(path):
    with open(path, encoding="utf-8", newline="") as source:
        values = [int(r["infer_us"]) / 1000 for r in csv.DictReader(source)]
    if not values:
        raise ValueError("추론 시간 기록이 없습니다.")
    return values


def rms_db(samples):
    if not samples:
        return None
    mean = sum(s * s for s in samples) / len(samples)
    return 20 * math.log10(math.sqrt(mean) / 32768) if mean else -math.inf


def segments(rows):
    """재생 여부가 바뀔 때마다 나눈 구간."""
    result = []
    for row in rows:
        if not result or result[-1][0]["playing"] != row["playing"]:
            result.append([])
        result[-1].append(row)
    return result


def claps(samples, min_gap_s=1.0):
    """큰 소리의 시작 샘플. 1ms 최댓값이 바닥 소음의 8배이면서 전체 최댓값의 25%를 넘는 지점."""
    step = RATE // 1000
    peaks = [max(abs(s) for s in samples[i:i + step]) for i in range(0, len(samples) - step + 1, step)]
    if not peaks:
        return []
    threshold = max(8 * statistics.median(peaks), 0.25 * max(peaks), 200)
    onsets, last = [], -math.inf
    for index, peak in enumerate(peaks):
        if peak < threshold:
            continue
        if index - last >= min_gap_s * 1000:
            onsets.append(index * step)
        last = index  # 울림이 이어지는 동안은 새 박수로 세지 않는다.
    return onsets


def phone_times(ts_path):
    with open(ts_path, encoding="utf-8", newline="") as source:
        points = [(int(r["frame_position"]), int(r["t_boottime_ns"]) / 1e9, int(r["device_type"]))
                  for r in csv.DictReader(source)]
    if len(points) < 2:
        raise ValueError("폰 타임스탬프가 부족합니다. 이 폰에서 getTimestamp를 쓸 수 없으면 영상 방법으로 바꾸세요.")
    if {p[2] for p in points} - {15}:  # AudioDeviceInfo.TYPE_BUILTIN_MIC
        raise ValueError(f"폰 입력이 내장 마이크가 아닙니다: device_type={sorted({p[2] for p in points})}")
    return points


def phone_sample_time(sample, points):
    position, at, _ = min(points, key=lambda p: abs(p[0] - sample))
    return at + (sample - position) / RATE


def arrival_of_sample(sample, rows, base):
    """base부터 시작하는 PCM에서 sample이 들어 있던 콜백의 도착 시각."""
    byte = base + sample * 2
    low, high = 0, len(rows) - 1
    while low < high:
        middle = (low + high) // 2
        if rows[middle]["byte_start"] + rows[middle]["length"] > byte:
            high = middle
        else:
            low = middle + 1
    return rows[low]["t"]


def match(phone, glass, limit_s=2.0):
    """폰 박수마다 뒤이어 도착한 글라스 박수를 순서대로 하나씩 짝짓는다."""
    pairs, start = [], 0
    for at in phone:
        for index in range(start, len(glass)):
            delay = glass[index] - at
            if delay < 0:
                continue
            if delay <= limit_s:
                pairs.append((at, delay * 1000))
                start = index + 1
            break
    return pairs


# ---- 명령 ----

def pick_attempt(rows, requested):
    attempts = sorted({r["attempt"] for r in rows})
    if requested is not None:
        if requested not in attempts:
            raise ValueError(f"시도 {requested}이(가) 없습니다: {attempts}")
        return requested
    if len(attempts) > 1:
        raise ValueError(f"입력 시도가 여러 개입니다. --attempt로 고르세요: {attempts}")
    return attempts[0]


def print_warnings(rows, meta):
    counts = {}
    for row in rows:
        counts[row["valid"]] = counts.get(row["valid"], 0) + 1
    print(f"콜백 {len(rows)}개 · 상태별 {counts}")
    if meta.get("dropped", "0") != "0":
        print(f"!! 기록 누락 {meta['dropped']}건: 이 실행은 버리고 다시 측정하세요.")
    elif not meta:
        print("!! meta 파일이 없어 누락 여부를 확인하지 못했습니다(close 전에 앱이 종료됐을 수 있음).")
    slow = max(r["cb_ms"] for r in rows)
    if slow > 5:
        print(f"!! 기록 코드가 콜백을 최대 {slow:.1f}ms 잡았습니다. 간격 해석에 주의하세요.")


def command_stats(args):
    rows = read_run(args.csv)
    print_warnings(rows, read_meta(args.csv))
    attempt = pick_attempt(rows, args.attempt)
    rows = audio_rows(rows, attempt)
    result = timing(rows)
    size, gap = result["size"], result["gap_ms"]
    print(f"시도 {attempt} · {result['elapsed_s']:.1f}초 · 스레드 {sorted({r['thread'] for r in rows})}"
          f" · 배열 id {len({r['array_id'] for r in rows})}종/{len(rows)}콜백")
    print(f"조각 크기(바이트): 중앙 {size['median']:.0f} · 최소 {size['min']} · 최대 {size['max']}"
          f" (중앙 {size['median'] / 32:.0f}ms 분량)")
    print(f"도착 간격(ms): 중앙 {gap['median']:.1f} · p95 {gap['p95']:.1f} · 최대 {gap['max']:.1f}"
          f" ({result['gap_at_s']:.1f}초 지점)")
    ratio = result["ratio"]
    print(f"바이트 비율: {ratio:.4f} → {'16kHz 모노 16비트와 일치' if 0.99 <= ratio <= 1.01 else '형식·유실 확인 필요'}")
    print(f"밀림(ms): 폭 {result['lag_range_ms']:.0f} · 처음→끝 추세 {result['lag_trend_ms']:+.0f}")

    if args.infer_csv or args.infer_ms is not None:
        infer = read_inference(args.infer_csv) if args.infer_csv else [args.infer_ms]
        peak = simulate_queue(rows, infer)
        print(f"큐 최댓값: {peak}프레임({peak * 32}ms) · 현재 상한 {CURRENT_CAP} "
              f"{'초과' if peak > CURRENT_CAP else '이내'} · 시작값 제안 {max(CURRENT_CAP, peak * 2)}")
    else:
        print("큐 최댓값: 추론 시간이 없어 계산하지 않음(--infer-csv 또는 --infer-ms)")

    parts = segments(rows)
    if len(parts) > 1:
        pcm_path = Path(args.csv).with_suffix(".pcm")
        base = rows[0]["byte_start"]
        print("재생 구간별:")
        for part in parts:
            label = "재생 중" if part[0]["playing"] else "수음만"
            if len(part) < 2 or part[-1]["t"] <= part[0]["t"]:
                print(f"  {label}: 콜백이 부족해 계산하지 않음")
                continue
            one = timing(part)
            level = ""
            if pcm_path.exists():
                start = part[0]["byte_start"]
                start += (start - base) % 2  # 조각이 샘플 중간에서 시작하면 다음 샘플부터
                db = rms_db(read_pcm(pcm_path, start, part[-1]["byte_start"] + part[-1]["length"]))
                level = f" · 크기 {db:.1f}dBFS" if db is not None else ""
            print(f"  {label} {one['elapsed_s']:.1f}초: 간격 중앙 {one['gap_ms']['median']:.1f}"
                  f"/최대 {one['gap_ms']['max']:.1f}ms · 비율 {one['ratio']:.4f}{level}")
    print(f"노션 행: | {Path(args.csv).stem} | {size['median']:.0f} / {size['max']} | "
          f"{gap['median']:.1f} / {gap['p95']:.1f} / {gap['max']:.1f} | {ratio:.4f} |")


def command_events(args):
    with open(args.events, encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    previous = None
    for row in rows:
        at = int(row["t_ns"]) / 1e9
        first = at if previous is None else first
        print(f"{at - first:8.3f}초 (+{0 if previous is None else (at - previous) * 1000:7.0f}ms) "
              f"{row['event']} {row['detail']}".rstrip())
        previous = at
    run = Path(args.events.removesuffix(".events.csv") + ".csv")
    if rows and run.exists():
        with open(run, encoding="utf-8", newline="") as source:
            audio = next((r for r in csv.DictReader(source) if r["valid"] in ("ok", "odd")), None)
        if audio:
            print(f"{int(audio['t_arrival_ns']) / 1e9 - first:8.3f}초 첫 유효 PCM ({audio['length']}바이트)")


def command_infer(args):
    values = spread(read_inference(args.csv))
    print(f"추론 {values['n']}회(ms): 중앙 {values['median']:.2f} · p95 {values['p95']:.2f} · 최대 {values['max']:.2f}"
          f" → 32ms 안에 {'처리됨' if values['p95'] < 32 else '못 따라감'}(p95 기준)")


def command_wav(args):
    if args.source.endswith(".pcm"):
        body = Path(args.source).read_bytes()
    else:
        rows = read_run(args.source)
        rows = audio_rows(rows, pick_attempt(rows, args.attempt))
        data = Path(args.source).with_suffix(".pcm").read_bytes()
        body = b"".join(data[r["byte_start"]:r["byte_start"] + r["length"]] for r in rows)
    body = body[: len(body) // (2 * args.channels) * (2 * args.channels)]
    output = Path(args.output)
    with open(output, "xb") as target, wave.open(target, "wb") as wav:
        wav.setnchannels(args.channels)
        wav.setsampwidth(2)
        wav.setframerate(args.rate)
        wav.writeframes(body)
    print(f"{output} · {len(body) / (2 * args.channels * args.rate):.2f}초 · {args.rate}Hz · {args.channels}채널")
    samples = array.array("h", body)
    if not samples:
        raise ValueError("저장된 음성이 없습니다.")
    clipped = sum(1 for s in samples if s in (32767, -32768))
    level = rms_db(samples)
    print(f"크기 {level:.1f}dBFS · 최댓값 {max(abs(s) for s in samples)} · 클리핑 샘플 {clipped}")


def command_clap(args):
    rows = read_run(args.csv)
    rows = audio_rows(rows, pick_attempt(rows, args.attempt))
    base = rows[0]["byte_start"]
    end = rows[-1]["byte_start"] + rows[-1]["length"]
    glass_samples = read_pcm(Path(args.csv).with_suffix(".pcm"), base, end)
    glass = [arrival_of_sample(s, rows, base) for s in claps(glass_samples)]
    points = phone_times(str(args.phone) + ".ts.csv")
    phone = [phone_sample_time(s, points) for s in claps(read_pcm(str(args.phone) + ".pcm"))]
    pairs = match(phone, glass)
    print(f"박수: 폰 {len(phone)}번 · 글라스 {len(glass)}번 · 짝지음 {len(pairs)}번")
    if not pairs:
        raise ValueError("짝지은 박수가 없습니다. 두 녹음을 들어 보고 글라스 잡음 감소가 박수를 지웠는지 확인하세요.")
    for number, (at, delay) in enumerate(pairs, 1):
        print(f"  {number:2d}. {at - pairs[0][0]:6.1f}초 {delay:6.0f}ms")
    values = spread([delay for _, delay in pairs])
    print(f"지연(ms): 중앙 {values['median']:.0f} · 최소 {values['min']:.0f} · 최대 {values['max']:.0f} (n={values['n']})")
    print(f"끼어들기 감지 추정: 발화 확정 384ms + 지연 = 약 {384 + values['median']:.0f}ms")


def command_join(args):
    body, rate = b"", None
    for path in args.wavs:
        with wave.open(path, "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                raise ValueError(f"mono PCM16 WAV가 아닙니다: {path}")
            if rate not in (None, wav.getframerate()):
                raise ValueError(f"샘플레이트가 다릅니다: {path}")
            rate = wav.getframerate()
            body += wav.readframes(wav.getnframes()) + bytes(rate // 2 * 2)  # 사이 무음 0.5초
    with open(args.output, "xb") as target, wave.open(target, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(body)
    print(f"{args.output} · {len(body) / 2 / rate:.1f}초 · {rate}Hz")


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    stats = commands.add_parser("stats", help="S1·S2·S4·S7·S8: 조각 크기·간격·비율·밀림·큐")
    stats.add_argument("csv")
    stats.add_argument("--attempt", type=int)
    stats.add_argument("--infer-csv", help="InferenceLog로 저장한 폰 추론 시간")
    stats.add_argument("--infer-ms", type=float, help="추론 시간을 고정값으로 가정")
    stats.set_defaults(run=command_stats)

    events = commands.add_parser("events", help="S0·S7: 단계별 시각")
    events.add_argument("events", help="<이름>.events.csv")
    events.set_defaults(run=command_events)

    infer = commands.add_parser("infer", help="폰 VAD 추론 시간")
    infer.add_argument("csv")
    infer.set_defaults(run=command_infer)

    wav = commands.add_parser("wav", help="녹음을 WAV로 저장(형식을 바꿔 들어 볼 수 있음)")
    wav.add_argument("source", help="콜백 CSV 또는 폰 녹음 PCM")
    wav.add_argument("output")
    wav.add_argument("--attempt", type=int)
    wav.add_argument("--rate", type=int, default=RATE)
    wav.add_argument("--channels", type=int, default=1)
    wav.set_defaults(run=command_wav)

    clap = commands.add_parser("clap", help="S3: 글라스 → 폰 지연")
    clap.add_argument("csv", help="글라스 기록 CSV")
    clap.add_argument("phone", type=Path, help="폰 녹음 이름(확장자 없이)")
    clap.add_argument("--attempt", type=int)
    clap.set_defaults(run=command_clap)

    join = commands.add_parser("join", help="S4·S5: 해설 WAV 이어 붙이기")
    join.add_argument("output")
    join.add_argument("wavs", nargs="+")
    join.set_defaults(run=command_join)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (ValueError, OSError, KeyError, wave.Error) as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
