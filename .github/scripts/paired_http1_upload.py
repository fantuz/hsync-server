# SPDX-License-Identifier: BSD-3-Clause
"""Compare two server checkouts using the original warm HTTP/1.1 journal-off workload."""

import argparse
import hashlib
import importlib.util
import json
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

FILES = 48
SIZE = 4096
REPEATS = 6
MESSAGE = "HSYNC-BENCH> "


def data_set():
    rng = random.Random(31415)
    payloads = [rng.randbytes(SIZE) for _ in range(FILES)]
    return [(payload, hashlib.sha256(payload).hexdigest()) for payload in payloads]


def worker(root, server):
    from bench.bench_hub_journal_uploads import live_hub, trial
    from hsync_client.config import CONFIG

    origin = Path(importlib.util.find_spec("hsync_server").origin).resolve()
    if not origin.is_relative_to(server):
        raise RuntimeError(f"Unexpected server source {origin}, expected {server}")
    CONFIG["UPLOAD_JOURNAL"] = False
    payloads = data_set()
    with live_hub(root, "1.1") as hub:
        print(MESSAGE + json.dumps({"server": str(server)}), flush=True)
        for line in sys.stdin:
            workers, repetition = json.loads(line)
            result = trial(root, hub, payloads, workers, "off", repetition)
            if result["verified"] != FILES or result["remote_after_failure"]:
                raise RuntimeError(f"Unconfirmed batch {result}")
            print(MESSAGE + json.dumps(result), flush=True)


def read_message(process):
    for line in process.stdout:
        if line.startswith(MESSAGE):
            return json.loads(line.removeprefix(MESSAGE))
        print(line, end="", flush=True)
    raise RuntimeError(f"Benchmark worker exited with {process.wait()}")


@contextmanager
def start_worker(root, server, client, common):
    from bench.check_hub_journal_restart import _environment

    root.mkdir()
    env = _environment(root, None)
    env["PYTHONPATH"] = os.pathsep.join(
        dict.fromkeys([str(server), str(client), str(common), *env["PYTHONPATH"].split(os.pathsep)])
    )
    cmd = [sys.executable, str(Path(__file__).resolve()), "_worker", str(root), str(server)]
    with subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=root, env=env
    ) as process:
        try:
            if read_message(process) != {"server": str(server)}:
                raise RuntimeError("Worker loaded the wrong checkout")
            yield process
        finally:
            process.stdin.close()
            try:
                code = process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            if code:
                raise RuntimeError(f"Server benchmark failed; worker exited with {code}")


def verify_after_shutdown(root):
    from hsync_common.models.folder import server_state_db_path
    from hsync_common.models.tombstone import tombstone_key

    expected = {
        tombstone_key(f"sample-{index:03}.bin"): (f"sample-{index:03}.bin", digest)
        for index, (_, digest) in enumerate(data_set())
    }
    checked = 0
    for workers in (1, 8):
        for rep in range(REPEATS):
            bucket = f"j-{SIZE}-{workers}-{rep}-off"
            path = server_state_db_path(bucket, root / "hub-state")
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise AssertionError((bucket, integrity))
                versions = db.execute("SELECT key,base_hash,version_id,vclock FROM versions")
                rows = {key: (digest, version, json.loads(clock)) for key, digest, version, clock in versions}
                if rows.keys() != expected.keys():
                    raise AssertionError(f"Wrong set of version keys in {path}")
                floor = db.execute("SELECT value FROM counters WHERE name='vclock'").fetchone()[0]
                for key, (filename, digest) in expected.items():
                    actual, version, clock = rows[key]
                    with (root / "buckets" / bucket / filename).open("rb") as fp:
                        on_disk = hashlib.file_digest(fp, "sha256").hexdigest()
                    if actual != digest or on_disk != digest or not version or not clock:
                        raise AssertionError(f"Invalid committed content/version for {bucket}/{filename}")
                    if not all(type(value) is int and 0 < value <= floor for value in clock.values()):
                        raise AssertionError(f"Invalid clock/counter floor for {bucket}/{filename}")
                    checked += 1
    return checked


def report(rows, revisions, checked):
    lines = [
        "## HTTP/1.1 server upload benchmark",
        "",
        "Six alternating pairs of 48 × 4 KiB uploads over warm loopback TLS. "
        "The client journal and compression were disabled.",
        "",
        "| Workers | Main median | PR median | Change in time | Faster PR batches |",
        "| ---: | ---: | ---: | ---: | ---: |",
    ]
    for workers in (1, 8):
        before = [sample["main"] for sample in rows[workers]]
        after = [sample["candidate"] for sample in rows[workers]]
        base_ms, head_ms = statistics.median(before), statistics.median(after)
        faster = sum(b < a for a, b in zip(before, after, strict=True))
        lines.append(
            f"| {workers} | {base_ms:.1f} ms | {head_ms:.1f} ms | "
            f"{100 * (head_ms / base_ms - 1):+.1f}% | {faster}/{REPEATS} |"
        )
    lines.extend(
        ["", f"Verified {checked} file hashes, version records and clock floors after both hubs stopped.",
         "", "Raw batch times are in milliseconds.", "", "| Workers | Pair | Main | PR |",
         "| ---: | ---: | ---: | ---: |"]
    )
    for workers, samples in rows.items():
        for pair, sample in enumerate(samples, 1):
            lines.append(f"| {workers} | {pair} | {sample['main']:.3f} | {sample['candidate']:.3f} |")
    lines.extend(["", *(f"- {label} \x60{revision}\x60" for label, revision in revisions.items())])
    output = "\n".join(lines)
    print(output, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            print(output, file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("main", "candidate", "client", "common"):
        parser.add_argument("--" + argument, required=True, type=Path)
    args = parser.parse_args()
    sources = {name: path.resolve() for name, path in vars(args).items()}
    revisions = {
        name: subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
        ).strip()
        for name, path in sources.items()
    }
    sys.path[:0] = [str(sources["client"]), str(sources["common"])]
    rows = {1: [], 8: []}
    with tempfile.TemporaryDirectory(prefix="hsync-h1-pairs-") as temp:
        root = Path(temp)
        with ExitStack() as processes:
            clients = {
                name: processes.enter_context(
                    start_worker(root / name, sources[name], sources["client"], sources["common"])
                )
                for name in ("main", "candidate")
            }
            for workers, samples in rows.items():
                for rep in range(REPEATS):
                    timings = {}
                    order = ("main", "candidate") if rep % 2 == 0 else ("candidate", "main")
                    for name in order:
                        process = clients[name]
                        print(json.dumps([workers, rep]), file=process.stdin, flush=True)
                        result = read_message(process)
                        if (result["workers"], result["rep"]) != (workers, rep):
                            raise RuntimeError(f"Unexpected batch {result}")
                        timings[name] = result["elapsed"] * 1000
                        print(json.dumps({"server": name, **result}), flush=True)
                    samples.append(timings)
        checked = sum(verify_after_shutdown(root / name) for name in ("main", "candidate"))
        report(rows, revisions, checked)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        worker(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        main()
