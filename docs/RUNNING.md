# Running fuzz groups

`tools/fuzz.sh` runs several groups of fuzzers in one run directory, each group with its own harness target and V8 flags, and keeps them running. [Fuzzing dashboard](DASHBOARD.md) shows the same run directory in a browser.

## On a new machine

1. Build the fuzz targets as in [V8 parser integration](V8_INTEGRATION.md).

2. Tell `fuzz.sh` where the binaries are, as an absolute path, and create a run directory anywhere:

   ```sh
   export JSM_FUZZ_OUT=/path/to/v8/out/js-mutator
   mkdir -p /path/to/run && cd /path/to/run
   /path/to/js-mutator/tools/fuzz.sh init
   ```

   `init` writes a starter group list to `groups` and creates the directories.

3. Edit `groups`: about one process per core, leaving a few cores free (`init` prints the number of cores).

4. Start the groups and the dashboard:

   ```sh
   /path/to/js-mutator/tools/fuzz.sh start
   python3 /path/to/js-mutator/tools/dashboard.py --v8 /path/to/v8 start
   ```

   Then open `http://127.0.0.1:8765/`. An empty corpus is fine: the mutator generates programs from scratch.

Every command works from the run directory, or from anywhere with `--run-dir DIR`; `--out DIR` overrides `JSM_FUZZ_OUT`.

## Commands

| Command | What it does |
|---|---|
| `init` | Creates the run directory and a starter `groups` file; an existing `groups` is kept |
| `start [GROUP...]` | Starts every group, or the ones named. A process that stops (crash, timeout, oom) is started again |
| `stop [GROUP...]` | Stops every group, or the ones named |
| `status` | Per group: running or stopped, inputs run, inputs per second, edges, restarts and new crash files |
| `triage` | Replays each new crash file with its group's flags and moves it to `triaged/<signature>/`, with the report next to it |
| `minimize [TARGET...]` | Shrinks the corpus of each target, or the ones named, with libFuzzer `-merge=1`. Its groups are stopped meanwhile and started again |

`minimize` takes minutes per target; run it in the background with `setsid -f fuzz.sh minimize` or `nohup`.

## The group list

One group per line: `name target processes [V8 flags]`. `#` starts a comment.

```text
compile          compile  2
compile-bg       compile  1 --stress-background-compile
compile-nolazy   compile  1 --no-lazy
parser           parser   1
parser-regexp    parser   1 --js-regexp-buffer-boundaries --regexp-possessive-quantifier
diff             diff     1
streaming        streaming 1
```

- The target is one of `parser`, `compile`, `diff` and `streaming`, described in [V8 harnesses](HARNESSES.md).
- Groups of one target share its corpus, so every process gets the inputs the others find.
- A group with a corpus of its own (`<group>/corpus/`, for example seeds for a feature behind a flag) adds its new inputs there and also reads the target's corpus.
- A flag that prints something for every input (`--print-scopes`, `--print-ast`) has its standard output thrown away; the log keeps libFuzzer's messages.
- Always reproduce a crash with the flags of the group that found it; `triage` does.

[V8 parser integration](V8_INTEGRATION.md#flag-groups) lists useful flags.

## How the processes run

Each group runs as separate processes, not with libFuzzer's `-fork`: V8 removes its own flags from the command line when it starts, and the `-fork` children are started from what is left, so they would run without the group's flags.

Every process runs with `-max_len=2048 -timeout=25 -reload=60`:

- `-reload=60` makes a process pick up the other processes' new inputs once a minute. The default, every second, checks every file of the corpus and costs a lot once it has tens of thousands.
- `ASAN_OPTIONS=malloc_context_size=4` keeps AddressSanitizer's record of allocation stacks short. With the default, a process reaches libFuzzer's 2 GB memory limit within minutes. Crash stacks are not affected, and `triage` replays with full allocation stacks.

Processes start five seconds apart, because each one first runs its whole corpus.

Independent processes each keep the inputs that are new to them, so a corpus grows several times over within hours and every start or reload takes longer. Run `minimize` every few hours.

## The run directory

```text
RUN_DIR/
  groups                     the group list
  <target>/corpus/           corpus of each target, shared by its groups
  <target>/corpus-old/       the corpus before the last minimize
  <group>/logs/w1.log ...    output of each process of the group (w1.log, w2.log, ...)
  <group>/crashes/           new crash, timeout and oom files
  <group>/triaged/<sig>/     crash files sorted by triage, with a .txt report each
  <group>/corpus/            optional: the group's own corpus
  <group>/STOP               present while the group is stopped
  dashboard/                 the dashboard's own files
```

Each log has a line `=== start <time>` when its process starts and `=== exit <code> <time>` when it stops. A process is started with `-artifact_prefix=RUN_DIR/<group>/crashes/`, which is how `fuzz.sh` and the dashboard tell the groups' processes apart.

Two optional files are read by the dashboard only:

- `known-crashes`: known crash signatures, one per line, `substring note`. A triaged signature that contains the substring is shown as known.
- `noise/`: crash files set aside as false positives, named `<group>--<file>`; the dashboard counts them.
