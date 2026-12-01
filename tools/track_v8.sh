#!/bin/bash
# Keeps the js-mutator fuzzers on the newest V8 of a Chrome release channel.
#
#   track_v8.sh status [stable|beta]           what the channel ships, its branch tip,
#                                              and how far the active build is behind
#   track_v8.sh update [stable|beta] [--switch]
#                                              build the branch tip in the idle checkout;
#                                              with --switch, move the fuzzers to it
#   track_v8.sh switch                         move the fuzzers to the idle checkout's build
#
# The fuzzers run from $TRACK_DIR/active/v8/out/js-mutator. "active" is a link to
# one of two V8 checkouts, $TRACK_DIR/a and $TRACK_DIR/b, so an update builds the
# other one and never touches the binaries that are running. See
# docs/TRACKING_V8.md for the layout, first-time setup and the manual steps.
#
# Settings (environment):
#   TRACK_DIR     checkouts, state and logs              default: ~/v8-track
#   SEED          gclient root to copy when a checkout does not exist yet
#                 (a directory with .gclient and v8/)    default: none
#   JSM           js-mutator checkout to link into V8    default: this repository
#   CHERRY_PICKS  V8 commits to apply on top, if the branch lacks them
#   JOBS          parallel build jobs                    default: 8
#   GN_ARGS       GN arguments for out/js-mutator        default: the verified set
#   STOP_CMD      command that stops the fuzzers before a switch
#   START_CMD     command that starts them after a switch
# Exit status of "status": 0 = up to date, 10 = newer commits on the branch.

set -euo pipefail

TRACK_DIR=${TRACK_DIR:-$HOME/v8-track}
JSM=${JSM:-$(cd "$(dirname "$0")/.." && pwd)}
JOBS=${JOBS:-8}
CHERRY_PICKS=${CHERRY_PICKS:-}
GN_ARGS=${GN_ARGS:-use_libfuzzer=true is_asan=true is_debug=false dcheck_always_on=true is_component_build=true symbol_level=1 v8_enable_fuzztest=false use_sysroot=false}
TARGETS="v8_js_mutator_parser_fuzzer v8_js_mutator_compile_fuzzer v8_js_mutator_diff_fuzzer v8_js_mutator_streaming_fuzzer d8"
PARSER_PATHS="src/parsing src/ast src/interpreter src/regexp src/codegen/compiler.cc"
HERE=$(cd "$(dirname "$0")" && pwd)

mkdir -p "$TRACK_DIR/log"
LOG=$TRACK_DIR/log/track-$(date +%Y%m%d).log

say() { echo "$(date '+%F %T') $*" | tee -a "$LOG" >&2; }
die() { say "error: $*"; exit 1; }

active_slot() { [ -L "$TRACK_DIR/active" ] && basename "$(readlink "$TRACK_DIR/active")" || true; }
idle_slot() { [ "$(active_slot)" = a ] && echo b || echo a; }

# release CHANNEL -> "chrome_version v8_branch"
release() {
  local json
  json=$(curl -fsS "https://chromiumdash.appspot.com/fetch_releases?channel=$1&platform=Linux&num=1") \
    || die "cannot reach chromiumdash"
  python3 -c '
import json, sys
r = json.loads(sys.argv[1])[0]
major = int(r["version"].split(".")[0])
# Chrome milestone M ships V8 branch M//10 . M%10 (158 -> 15.8).
print(r["version"], f"{major // 10}.{major % 10}")' "$json"
}

# A git checkout of V8 to ask about branches: the active one, else the idle one, else SEED.
v8_git() {
  local d
  for d in "$TRACK_DIR/active/v8" "$TRACK_DIR/$(idle_slot)/v8" "${SEED:-/nonexistent}/v8"; do
    [ -d "$d/.git" ] || [ -f "$d/.git" ] && { echo "$d"; return; }
  done
  die "no V8 checkout yet: set SEED to a gclient root (see docs/TRACKING_V8.md)"
}

fetch_branch() {  # fetch_branch V8_DIR BRANCH
  git -C "$1" fetch -q origin "+refs/branch-heads/$2:refs/remotes/branch-heads/$2" \
    || die "cannot fetch branch-heads/$2"
}

version_of() {  # version_of V8_DIR REV
  git -C "$1" show "$2:include/v8-version.h" | awk '
    /define V8_MAJOR_VERSION/ {a=$3} /define V8_MINOR_VERSION/ {b=$3}
    /define V8_BUILD_NUMBER/ {c=$3} /define V8_PATCH_LEVEL/ {d=$3}
    END {print a "." b "." c "." d}'
}

cmd_status() {
  local channel=${1:-stable} chrome branch v8 tip built=""
  read -r chrome branch <<< "$(release "$channel")"
  v8=$(v8_git)
  fetch_branch "$v8" "$branch"
  tip=$(git -C "$v8" rev-parse "branch-heads/$branch")
  echo "channel:      $channel (Chrome $chrome, V8 branch $branch)"
  echo "branch tip:   $(git -C "$v8" log -1 --format='%h %cs' "$tip") V8 $(version_of "$v8" "$tip")"
  local slot
  slot=$(active_slot)
  if [ -n "$slot" ] && [ -f "$TRACK_DIR/$slot.built" ]; then
    read -r built _ < "$TRACK_DIR/$slot.built"
    echo "fuzzers run:  $(cat "$TRACK_DIR/$slot.built") (checkout $slot)"
  else
    echo "fuzzers run:  nothing built by this script yet"
  fi
  if [ -z "$built" ] || ! git -C "$v8" cat-file -e "$built" 2>/dev/null; then
    return 10
  fi
  # The active build may carry cherry-picks: compare against the branch commit it was made from.
  local base
  base=$(git -C "$v8" merge-base "$built" "$tip")
  local all parser
  all=$(git -C "$v8" rev-list --count "$base..$tip")
  # shellcheck disable=SC2086
  parser=$(git -C "$v8" rev-list --count "$base..$tip" -- $PARSER_PATHS)
  echo "behind:       $all commits, $parser in parser-area paths"
  # shellcheck disable=SC2086
  git -C "$v8" log --format='              %h %s' "$base..$tip" -- $PARSER_PATHS | head -15
  [ "$all" -eq 0 ] && return 0 || return 10
}

ensure_slot() {  # ensure_slot SLOT -> creates $TRACK_DIR/SLOT if missing
  local dst=$TRACK_DIR/$1 src=""
  [ -d "$dst/v8" ] && return
  if [ -n "$(active_slot)" ]; then
    src=$TRACK_DIR/active/
  elif [ -n "${SEED:-}" ]; then
    src=${SEED%/}/
  else
    die "no checkout to copy from: set SEED to a gclient root (see docs/TRACKING_V8.md)"
  fi
  [ -f "$src/.gclient" ] || die "$src is not a gclient root (no .gclient)"
  say "creating checkout $1 from $src (without out/)"
  mkdir -p "$dst"
  rsync -a --delete --exclude=/v8/out/ "$src" "$dst/"
}

ensure_fuzzer_runtime() {  # ensure_fuzzer_runtime V8_DIR
  local clang=$1/third_party/llvm-build/Release+Asserts/bin/clang++
  local line major commit libdir
  line=$("$clang" --version | head -n1)
  major=$(echo "$line" | sed -nE 's/.*clang version ([0-9]+)\..*/\1/p')
  commit=$(echo "$line" | grep -oE '[0-9a-f]{40}' | head -n1)
  libdir=$1/third_party/llvm-build/Release+Asserts/lib/clang/$major/lib/x86_64-unknown-linux-gnu
  [ -e "$libdir/libclang_rt.fuzzer.a" ] && return
  local cache=$TRACK_DIR/fuzzer-runtime/$commit
  if [ ! -f "$cache/libclang_rt.fuzzer.a" ]; then
    say "building libFuzzer runtime for clang $major ($commit)"
    rm -rf "$cache" && mkdir -p "$cache"
    (
      cd "$cache"
      git init -q src && cd src
      git remote add origin https://github.com/llvm/llvm-project.git
      git sparse-checkout set --no-cone compiler-rt/lib/fuzzer
      git fetch -q --depth 1 --filter=blob:none origin "$commit"
      git checkout -q FETCH_HEAD
      cd compiler-rt/lib/fuzzer
      "$clang" -O2 -fPIC -std=c++17 -fno-omit-frame-pointer -c Fuzzer*.cpp
      ar rcs "$cache/libclang_rt.fuzzer.a" Fuzzer*.o
    ) >> "$LOG" 2>&1 || die "libFuzzer runtime build failed (see $LOG)"
  fi
  mkdir -p "$libdir"
  cp "$cache/libclang_rt.fuzzer.a" "$libdir/"
}

patch_v8() {  # patch_v8 V8_DIR
  local v8=$1
  grep -q 'js_mutator_for_fuzzing' "$v8/BUILD.gn" || cat "$HERE/v8_fuzz_targets.gn" >> "$v8/BUILD.gn"
  # compile.cc uses CallPrinter, which a component build does not export.
  sed -i 's/^class CallPrinter final/class V8_EXPORT_PRIVATE CallPrinter final/' "$v8/src/ast/prettyprinter.h"
  ln -sfn "$JSM" "$v8/test/fuzzer/js_mutator_external"
  [ -d "$JSM/build/_deps/tree_sitter_runtime-src" ] \
    || die "$JSM/build/_deps is missing: run cmake -S $JSM -B $JSM/build once"
}

cmd_update() {
  local channel=${1:-stable} switch=${2:-}
  local chrome branch slot root v8 tip
  read -r chrome branch <<< "$(release "$channel")"
  slot=$(idle_slot)
  ensure_slot "$slot"
  root=$TRACK_DIR/$slot
  v8=$root/v8
  fetch_branch "$v8" "$branch"
  tip=$(git -C "$v8" rev-parse "branch-heads/$branch")
  say "updating checkout $slot to $channel: Chrome $chrome, V8 branch $branch at $(git -C "$v8" log -1 --format=%h "$tip") ($(version_of "$v8" "$tip"))"

  git -C "$v8" checkout -q -f --detach "$tip"
  local c
  for c in $CHERRY_PICKS; do
    git -C "$v8" cat-file -e "$c" 2>/dev/null || git -C "$v8" fetch -q origin main
    if git -C "$v8" merge-base --is-ancestor "$c" HEAD; then
      say "cherry-pick $c: already on the branch"
    elif git -C "$v8" cherry-pick -x --no-edit "$c" >> "$LOG" 2>&1; then
      say "cherry-pick $c: applied"
    else
      git -C "$v8" cherry-pick --abort || true
      die "cherry-pick $c does not apply on $branch"
    fi
  done

  # --revision pins the v8 solution to the commit checked out above; without it
  # gclient would move v8 to origin/main.
  local head
  head=$(git -C "$v8" rev-parse HEAD)
  say "gclient sync (dependencies of this V8 revision)"
  (cd "$root" && DEPOT_TOOLS_UPDATE=0 "$v8/third_party/depot_tools/gclient" sync -D --force \
     --revision "v8@$head" >> "$LOG" 2>&1) \
    || die "gclient sync failed (see $LOG)"
  [ "$(git -C "$v8" rev-parse HEAD)" = "$head" ] || die "gclient moved v8 away from $head"

  patch_v8 "$v8"
  ensure_fuzzer_runtime "$v8"

  say "building $TARGETS with $JOBS jobs (log: $LOG)"
  (cd "$v8" && buildtools/linux64/gn gen out/js-mutator --args="$GN_ARGS" >> "$LOG" 2>&1 \
     && nice -n 19 third_party/ninja/ninja -j "$JOBS" -C out/js-mutator $TARGETS >> "$LOG" 2>&1) \
    || die "build failed (see $LOG)"

  say "smoke test: 200 generated inputs per fuzzer"
  local t tmp
  tmp=$(mktemp -d)
  for t in parser compile diff streaming; do
    mkdir -p "$tmp/$t"
    ASAN_OPTIONS=malloc_context_size=4 "$v8/out/js-mutator/v8_js_mutator_${t}_fuzzer" \
      -runs=200 -max_len=2048 "$tmp/$t" >> "$LOG" 2>&1 \
      || { rm -rf "$tmp"; die "smoke test of $t failed (see $LOG)"; }
  done
  rm -rf "$tmp"

  echo "$(git -C "$v8" rev-parse --short HEAD) V8 $(version_of "$v8" HEAD) $channel Chrome $chrome built $(date '+%F %H:%M')" \
    > "$TRACK_DIR/$slot.built"
  say "built: $(cat "$TRACK_DIR/$slot.built") in checkout $slot"
  [ "$switch" = --switch ] && cmd_switch
  return 0
}

cmd_switch() {
  local slot
  slot=$(idle_slot)
  [ -f "$TRACK_DIR/$slot.built" ] || die "checkout $slot has no finished build"
  [ -n "${STOP_CMD:-}" ] && { say "stopping fuzzers: $STOP_CMD"; bash -c "$STOP_CMD" >> "$LOG" 2>&1 || true; }
  ln -sfnT "$slot" "$TRACK_DIR/active"
  say "fuzzers now use checkout $slot: $(cat "$TRACK_DIR/$slot.built")"
  [ -n "${START_CMD:-}" ] && { say "starting fuzzers: $START_CMD"; bash -c "$START_CMD" >> "$LOG" 2>&1; }
  return 0
}

case "${1:-}" in
  status) shift; cmd_status "$@" ;;
  update) shift; cmd_update "$@" ;;
  switch) cmd_switch ;;
  *) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
