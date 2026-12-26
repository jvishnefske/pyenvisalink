# Fuzzing

One [atheris](https://github.com/google/atheris) (libFuzzer) target for the
envisalink TPI input path.

| Target | Entry point | Oracles |
| --- | --- | --- |
| `fuzz_data_received.py` | `DSCClient` / `HoneywellClient` `data_received`, which runs `parseHandler` and every `handle_*` on each line | never raises (an exception escaping a protocol callback makes asyncio drop the connection); the alarm state keeps exactly its zones and partitions; every write back is ASCII ending in CRLF |

The first input byte picks the panel (bit 0: DSC, else Honeywell), the
envisalink version (bit 1: 4, else 3) and whether the session is logged in
(bit 2); the rest goes to `data_received` as received from the socket. Seeds in
`corpus/data_received/` are real DSC and Honeywell TPI lines;
`data_received.dict` holds the protocol's codes and sentinels.

## Run locally

```bash
python3 -m pip install atheris
python3 -m pip install -e .
mkdir -p corpus-work/data_received
python3 fuzz/fuzz_data_received.py corpus-work/data_received fuzz/corpus/data_received \
  -dict=fuzz/data_received.dict -max_total_time=60
```

libFuzzer writes new inputs to the first directory only, so the checked-in
seeds stay small.

## CI

`.github/workflows/fuzz.yml` runs the target for 60 s on every pull request and
push to `master`, for 10 minutes daily, and for a chosen time on manual
dispatch. The working corpus is kept in the Actions cache between runs; a crash
input is uploaded as an artifact.
