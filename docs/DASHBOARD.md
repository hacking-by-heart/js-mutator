# Fuzzing dashboard

`tools/dashboard.py` is a web page that shows a running fuzzing session: crashes, the fuzz groups, how coverage changes, and the machine. It updates itself every few seconds. It only reads what the fuzzers write and measures coverage on its own; it never starts or stops fuzzers.

It needs Python 3.8 or later and nothing else. With lm-sensors installed (`sensors`), it also shows the CPU temperature.

## Start it

From the run directory (described below):

```sh
python3 path/to/js-mutator/tools/dashboard.py --v8 path/to/v8 start
```

Then open `http://127.0.0.1:8765/`. `stop` and `status` take the same options. `serve` runs it in the foreground instead of the background.

| Option | Meaning | Default |
|---|---|---|
| `--run-dir DIR` | The run directory | the current directory |
| `--v8 DIR` | The V8 checkout, for the version and the source view | none |
| `--out DIR` | The directory with the `v8_js_mutator_*_fuzzer` binaries, for coverage | `V8/out/js-mutator` |
| `--groups FILE` | The group list | `RUN_DIR/groups` |
| `--listen ADDR` | An address to listen on; repeat it for more | `127.0.0.1` |
| `--port N` | The port | `8765` |
| `--no-coverage` | Do not measure coverage | |

The page has no login. To open it from another device, add `--listen` with an address of a private network that only your own devices reach, for example a VPN address. Do not listen on an address the internet or a shared network can reach.

## Pages

- `/`: status tiles, coverage changes, crashes, fuzz groups, edges over time and CPU temperature.
- `/cov`: coverage of every V8 source file. Click a directory to show its files.
- `/cov/file?f=src/parsing/parser.cc`: the functions of one file, with hits, edges covered of total and the gain in the last 24 hours, and its source: covered lines green, newly covered lines blue, uncovered lines red.

## The run directory

The dashboard reads a run organized in groups. A group runs one harness target with one set of V8 flags, as one or more processes:

```text
RUN_DIR/
  groups                     the group list
  <target>/corpus/           corpus of each target (parser, compile, diff, streaming), shared by its groups
  <group>/logs/w1.log ...    output of each process of the group: w1.log for the first, w2.log for the second
  <group>/crashes/           new crash, timeout and oom files (-artifact_prefix=RUN_DIR/<group>/crashes/)
  <group>/triaged/<sig>/     optional: crash files sorted by signature, with a .txt report next to each
  <group>/corpus/            optional: a corpus of the group's own (for example seeds for a feature behind a flag)
  noise/                     optional: false positives set aside, named <group>--<file>
  known-crashes              optional: known signatures, one per line: `substring note`
  watchdog-events.log        optional: watchdog pauses, `YYYY-MM-DD HH:MM:SS PAUSE ...`
```

The group list has one group per line, `name target processes [V8 flags]`, and `#` starts a comment:

```text
compile          compile  4
compile-nolazy   compile  2 --no-lazy
parser           parser   2
parser-regexp    parser   1 --js-regexp-buffer-boundaries --regexp-possessive-quantifier
```

A shell script that defines the groups as `GROUPS_LIST=( "name target processes flags" ... )` also works as `--groups`.

Start each process with `-artifact_prefix=RUN_DIR/<group>/crashes/` (an absolute path) and the target's corpus, and append its output to its log, for example:

```sh
out/js-mutator/v8_js_mutator_parser_fuzzer -max_len=2048 -timeout=25 \
  -artifact_prefix=$PWD/parser-regexp/crashes/ $PWD/parser/corpus \
  --js-regexp-buffer-boundaries --regexp-possessive-quantifier >> parser-regexp/logs/w1.log 2>&1
```

The dashboard counts a group's running processes by that artifact prefix, and reads speed and edges from the last libFuzzer progress line of each log. If the launcher restarts a process that stopped, a line starting with `=== exit` in the log counts as a restart.

The dashboard keeps its own files in `RUN_DIR/dashboard/`: coverage state, history and its log.

## How coverage is measured

libFuzzer reports coverage only when a process exits, so the dashboard does not read it from the running fuzzers. Every 10 minutes it replays the inputs that were added to the corpora since its last pass, with `-runs=0 -print_coverage=1`, once for each target and V8 flag set in the group list, so code that only a flag reaches is counted too. It runs two replays at a time, at low priority.

Each replay reports, for every function, its edges covered of total and the source line of each uncovered edge. The dashboard adds the replays up line by line: an edge counts as uncovered only while every replay that reached the function left it uncovered. This can only undercount, when one line holds several edges and different replays covered different ones. Compared with one process that replayed 20,000 inputs at once, the result was within 0.4% for every parser directory.

The first pass measures the whole corpus (the baseline) and records no gains, so catching up never shows as progress. After that, every function that gains edges is recorded with its edges before and after and its newly covered lines, in `RUN_DIR/dashboard/changes.jsonl`, and the total after each pass in `totals.jsonl`. The "Coverage changes" section and the file pages show these.

Line colors are approximate: inlined code can be reported at the line of another function. Hits are libFuzzer's count of how often a function was reached and are not exact.
