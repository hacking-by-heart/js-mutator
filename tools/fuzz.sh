#!/bin/bash
# Runs groups of js-mutator V8 fuzzers in one run directory.
#
#   fuzz.sh [--run-dir DIR] [--out DIR] COMMAND
#
#   init               create the run directory and a starter group list
#   start              start every group; a process that stops is restarted
#   stop               stop them
#   status             progress and crash counts per group
#   triage             replay new crash files with their group's flags and sort them
#   minimize [TARGET]  shrink the corpus of each target (or one) with libFuzzer
#                      -merge=1; its groups are stopped meanwhile and started again
#
# --run-dir defaults to the current directory. --out is the directory with the
# v8_js_mutator_*_fuzzer binaries; it defaults to $JSM_FUZZ_OUT.
# docs/RUNNING.md describes the group list and the run directory.

set -u

RUN=$PWD
OUT=${JSM_FUZZ_OUT:-}
while [ $# -gt 0 ]; do
  case "$1" in
    --run-dir) RUN=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    *) break ;;
  esac
done
CMD=${1:-}
shift || true
RUN=$(realpath -m "$RUN")
[ -n "$OUT" ] && OUT=$(realpath -m "$OUT")

# libFuzzer flags of every process. -reload=60: pick up the other processes'
# new inputs once a minute (checking every second costs a lot once a corpus has
# tens of thousands of files).
FLAGS="-max_len=2048 -timeout=25 -reload=60"
# Short allocation stacks: ASan's store of them otherwise grows until a
# process reaches libFuzzer's 2 GB limit within minutes. Crash stacks are not
# affected; triage replays with full allocation stacks.
ASAN_RUN=malloc_context_size=4:allocator_release_to_os_interval_ms=500

STARTER_GROUPS='# One group per line: name target processes [V8 flags]
# Targets: parser, compile, diff, streaming. Groups of one target share its corpus.
# About one process per core, leaving a few cores free.
compile          compile    2
compile-bg       compile    1 --stress-background-compile
compile-nolazy   compile    1 --no-lazy
compile-staging  compile    1 --js-staging
parser           parser     1
parser-nolazy    parser     1 --no-lazy
parser-regexp    parser     1 --js-regexp-buffer-boundaries --regexp-possessive-quantifier
diff             diff       1
streaming        streaming  1'

usage() {
  sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
  exit 1
}

read_groups() {
  GROUPS_LIST=()
  [ -f "$RUN/groups" ] || { echo "no group list: $RUN/groups (run: fuzz.sh init)" >&2; exit 1; }
  while IFS= read -r line; do
    line=${line%%#*}
    read -r group target procs v8flags <<< "$line"
    [ -n "${procs:-}" ] || continue
    GROUPS_LIST+=("$group $target $procs ${v8flags:-}")
  done < "$RUN/groups"
}

need_out() {
  [ -n "$OUT" ] || { echo "give --out DIR (the directory with the fuzzer binaries) or set JSM_FUZZ_OUT" >&2; exit 1; }
  for entry in "${GROUPS_LIST[@]}"; do
    read -r _ target _ <<< "$entry"
    [ -x "$OUT/v8_js_mutator_${target}_fuzzer" ] || {
      echo "missing $OUT/v8_js_mutator_${target}_fuzzer" >&2; exit 1; }
  done
}

running() {
  pgrep -f -- "-artifact_prefix=$RUN/$1/crashes/ " > /dev/null
}

init() {
  mkdir -p "$RUN"
  if [ -e "$RUN/groups" ]; then
    echo "$RUN/groups exists; leaving it as it is"
  else
    printf '%s\n' "$STARTER_GROUPS" > "$RUN/groups"
    echo "wrote $RUN/groups (this machine has $(nproc) cores; edit the process counts to fit)"
  fi
  read_groups
  for entry in "${GROUPS_LIST[@]}"; do
    read -r group target _ <<< "$entry"
    mkdir -p "$RUN/$target/corpus" "$RUN/$group/crashes" "$RUN/$group/triaged" "$RUN/$group/logs"
  done
  echo "next: fuzz.sh --run-dir $RUN --out DIR start"
}

# start [group ...]: every group, or the ones named.
start() {
  need_out
  for entry in "${GROUPS_LIST[@]}"; do
    read -r group target procs v8flags <<< "$entry"
    if [ $# -gt 0 ] && [[ " $* " != *" $group "* ]]; then continue; fi
    dir=$RUN/$group
    if running "$group"; then
      echo "$group: already running"
      continue
    fi
    mkdir -p "$RUN/$target/corpus" "$dir/crashes" "$dir/triaged" "$dir/logs"
    rm -f "$dir/STOP"
    corpus=$RUN/$target/corpus
    [ -d "$dir/corpus" ] && corpus="$dir/corpus $RUN/$target/corpus"
    for i in $(seq 1 "$procs"); do
      log=$dir/logs/w$i.log
      echo "=== start $(date '+%F %T')" >> "$log"
      cmd="$OUT/v8_js_mutator_${target}_fuzzer $FLAGS -artifact_prefix=$dir/crashes/ $corpus $v8flags"
      # A --print-* flag prints for every input: keep only libFuzzer's stderr.
      redirect=">> '$log' 2>&1"
      case "$v8flags" in *--print-*) redirect="2>> '$log' > /dev/null" ;; esac
      ASAN_OPTIONS=$ASAN_RUN setsid -f bash -c \
        "cd '$dir'; while [ ! -e STOP ]; do $cmd $redirect; echo \"=== exit \$? \$(date '+%F %T')\" >> '$log'; sleep 2; done" \
        < /dev/null > /dev/null 2>&1
      # Stagger the starts: every process first runs its whole corpus.
      sleep 5
    done
    echo "$group: started $procs ${v8flags:+($v8flags)}"
  done
}

# stop [group ...]: every group, or the ones named.
stop() {
  local stopping=() group alive
  for entry in "${GROUPS_LIST[@]}"; do
    read -r group _ <<< "$entry"
    if [ $# -gt 0 ] && [[ " $* " != *" $group "* ]]; then continue; fi
    running "$group" || continue
    stopping+=("$group")
    touch "$RUN/$group/STOP"
    pkill -INT -f -- "_fuzzer .*-artifact_prefix=$RUN/$group/crashes/ "
  done
  [ ${#stopping[@]} -gt 0 ] || { echo "nothing running"; return; }
  for _ in $(seq 1 15); do
    alive=0
    for group in "${stopping[@]}"; do running "$group" && alive=1; done
    [ "$alive" = 0 ] && break
    sleep 1
  done
  # A process can hang in its exit leak check: kill what is left.
  for group in "${stopping[@]}"; do
    pkill -9 -f -- "-artifact_prefix=$RUN/$group/crashes/ "
  done
  echo "stopped ${stopping[*]}"
}

status() {
  for entry in "${GROUPS_LIST[@]}"; do
    read -r group target procs v8flags <<< "$entry"
    dir=$RUN/$group
    state=stopped
    running "$group" && state=running
    execs=0 rate=0 cov=0 restarts=0
    for i in $(seq 1 "$procs"); do
      log=$dir/logs/w$i.log
      [ -e "$log" ] || continue
      line=$(grep -aE $'^#[0-9]+\t' "$log" | tail -n 1)
      n=$(echo "$line" | sed -nE 's/^#([0-9]+).*/\1/p')
      r=$(echo "$line" | sed -nE 's/.* exec\/s: ([0-9]+).*/\1/p')
      c=$(echo "$line" | sed -nE 's/.* cov: ([0-9]+).*/\1/p')
      execs=$((execs + ${n:-0}))
      rate=$((rate + ${r:-0}))
      [ "${c:-0}" -gt "$cov" ] && cov=$c
      restarts=$((restarts + $(grep -c '^=== exit' "$log")))
    done
    new=$(ls "$dir/crashes" 2>/dev/null | wc -l)
    printf '%-16s %-8s execs %-10s exec/s %-5s edges %-6s restarts %-4s new crash files %s\n' \
      "$group" "$state" "$execs" "$rate" "$cov" "$restarts" "$new"
  done
}

# Replays each new crash file with its group's flags and moves it, with the
# report as <file>.txt, to triaged/<signature>/. The signature is the first V8
# frame of the stack, or the harness message; files that no longer crash go to
# triaged/no-repro/.
triage() {
  need_out
  for entry in "${GROUPS_LIST[@]}"; do
    read -r group target procs v8flags <<< "$entry"
    dir=$RUN/$group
    for file in "$dir"/crashes/*; do
      [ -e "$file" ] || continue
      base=$(basename "$file")
      bin=$OUT/v8_js_mutator_${target}_fuzzer
      # shellcheck disable=SC2086
      case "$v8flags" in
        *--print-*) report=$(ASAN_OPTIONS= timeout 60 "$bin" -timeout=25 "$file" $v8flags 2>&1 > /dev/null) ;;
        *) report=$(ASAN_OPTIONS= timeout 60 "$bin" -timeout=25 "$file" $v8flags 2>&1) ;;
      esac
      if ! echo "$report" | grep -qE 'ERROR: |Test unit written|deadly signal|Debug check failed|Check failed'; then
        sig=no-repro
      else
        sig=$(echo "$report" | grep -m1 -oE 'js-mutator: [a-z]+ (diverged|failed)')
        [ -z "$sig" ] && sig=$(echo "$report" | grep -m1 -E '^ *#[0-9]+ .* in v8::' \
          | sed -E 's/.* in v8::internal::([^(]*).*/\1/; s/.* in v8::([^(]*).*/\1/')
        [ -z "$sig" ] && sig=$(echo "$report" | grep -m1 -oE 'ERROR: [A-Za-z]+: [a-z-]+')
        [ -z "$sig" ] && sig=unknown
      fi
      sig=$(echo "$sig" | tr -c 'A-Za-z0-9_.\n-' '_')
      mkdir -p "$dir/triaged/$sig"
      { echo "flags: ${v8flags:-none}"; echo "$report"; } > "$dir/triaged/$sig/$base.txt"
      mv "$file" "$dir/triaged/$sig/"
      echo "$group: $base -> triaged/$sig"
    done
  done
  echo "triage done"
}

# Independent processes each keep the inputs that are new to them, so a
# corpus grows several times over in hours; merging keeps only the inputs that
# add coverage. The previous corpus stays as corpus-old until the next merge.
minimize() {
  need_out
  local targets=${*:-"parser compile diff streaming"}
  for t in $targets; do
    [ -d "$RUN/$t/corpus" ] || continue
    groups=()
    for entry in "${GROUPS_LIST[@]}"; do
      read -r group target _ <<< "$entry"
      if [ "$target" = "$t" ] && running "$group"; then groups+=("$group"); fi
    done
    [ ${#groups[@]} -gt 0 ] && stop "${groups[@]}" > /dev/null
    before=$(ls "$RUN/$t/corpus" | wc -l)
    rm -rf "$RUN/$t/corpus-new"
    mkdir -p "$RUN/$t/corpus-new"
    echo "$t: merging $before inputs"
    if ASAN_OPTIONS=$ASAN_RUN nice "$OUT/v8_js_mutator_${t}_fuzzer" -merge=1 -max_len=2048 -timeout=25 \
         "$RUN/$t/corpus-new" "$RUN/$t/corpus" > "$RUN/$t/merge.log" 2>&1 \
       && [ -n "$(ls "$RUN/$t/corpus-new")" ]; then
      rm -rf "$RUN/$t/corpus-old"
      mv "$RUN/$t/corpus" "$RUN/$t/corpus-old"
      mv "$RUN/$t/corpus-new" "$RUN/$t/corpus"
      echo "$t: $before -> $(ls "$RUN/$t/corpus" | wc -l) inputs (previous corpus in $t/corpus-old)"
    else
      rm -rf "$RUN/$t/corpus-new"
      echo "$t: merge failed, corpus unchanged (see $t/merge.log)"
    fi
    [ ${#groups[@]} -gt 0 ] && start "${groups[@]}" > /dev/null
  done
}

case "$CMD" in
  init) init ;;
  start) read_groups; start "$@" ;;
  stop) read_groups; stop "$@" ;;
  status) read_groups; status ;;
  triage) read_groups; triage ;;
  minimize) read_groups; minimize "$@" ;;
  *) usage ;;
esac
