from compression import zstd

from tradingbot.collector.reader import read_raw
from tradingbot.collector.writer import RawWriter

START = 1_797_904_800_000  # 2026-12-22 02:00:00 UTC


def test_new_file_every_hour(tmp_path):
    writer = RawWriter(tmp_path)
    writer.write("aggTrade", "BTCUSDT", START - 1, '{"n":1}')
    writer.write("aggTrade", "BTCUSDT", START, '{"n":2}')
    writer.close()

    files = sorted(tmp_path.rglob("*.zst"))

    assert [path.relative_to(tmp_path).as_posix() for path in files] == [
        "aggTrade/BTCUSDT/2026-12-22/015959999.jsonl.zst",
        "aggTrade/BTCUSDT/2026-12-22/020000000.jsonl.zst",
    ]
    assert [list(read_raw(path)) for path in files] == [[(START - 1, {"n": 1})], [(START, {"n": 2})]]


def test_flushed_lines_are_readable_before_close(tmp_path):
    writer = RawWriter(tmp_path)
    writer.write("aggTrade", "BTCUSDT", START, '{"n":1}')
    writer.flush(START)

    [path] = tmp_path.rglob("*.zst")

    assert list(read_raw(path)) == [(START, {"n": 1})]
    writer.close()


def test_truncated_file_yields_intact_lines(tmp_path):
    writer = RawWriter(tmp_path)
    for n in range(50):
        writer.write("aggTrade", "BTCUSDT", START + n, f'{{"n":{n}}}')
        writer.flush(START + n)
    writer.close()
    [path] = tmp_path.rglob("*.zst")
    content = path.read_bytes()
    path.write_bytes(content[: len(content) // 2])

    numbers = [message["n"] for _, message in read_raw(path)]

    assert 0 < len(numbers) < 50
    assert numbers == list(range(len(numbers)))


def test_flush_finishes_files_from_past_hours(tmp_path):
    writer = RawWriter(tmp_path)
    writer.write("forceOrder", "BTCUSDT", START - 1, '{"n":1}')
    writer.flush(START)

    [path] = tmp_path.rglob("*.zst")

    # 닫히지 않은 파일이라면 여기서 ZstdError가 난다.
    assert zstd.decompress(path.read_bytes()) == b'1797904799999\t{"n":1}\n'
