#!/bin/bash
# Keeps a V8 fuzz build on the newest V8 of a Chrome release channel.
#
#   track_v8.sh status [stable|beta]   what the channel ships, its branch tip, and
#                                      how far the checkout is behind
#   track_v8.sh update [stable|beta]   move the checkout to the branch tip and build
#                                      the fuzzers (stop them first)
#
# Works in place on one V8 checkout: V8_ROOT is its gclient root (the directory
# with .gclient and v8/). See docs/TRACKING_V8.md for the manual steps.
#
# Settings (environment):
#   V8_ROOT       gclient root of the checkout to use (required)
#   JSM           js-mutator checkout to link into V8    default: this repository
#   CHERRY_PICKS  V8 commits to apply on top, if the branch lacks them
#   JOBS          parallel build jobs                    default: 8
#   GN_ARGS       GN arguments for out/js-mutator        default: the verified set
# Exit status of "status": 0 = up to date, 10 = newer commits on the branch.

set -euo pipefail

: "${V8_ROOT:?set V8_ROOT to the gclient root of your V8 checkout (the directory with .gclient and v8/)}"
V8_ROOT=${V8_ROOT%/}
V8=$V8_ROOT/v8
JSM=${JSM:-$(cd "$(dirname "$0")/.." && pwd)}
JOBS=${JOBS:-8}
CHERRY_PICKS=${CHERRY_PICKS:-}
GN_ARGS=${GN_ARGS:-use_libfuzzer=true is_asan=true is_debug=false dcheck_always_on=true is_component_build=true symbol_level=1 v8_enable_fuzztest=false use_sysroot=false}
TARGETS="v8_js_mutator_parser_fuzzer v8_js_mutator_compile_fuzzer v8_js_mutator_diff_fuzzer v8_js_mutator_streaming_fuzzer d8"
PARSER_PATHS="src/parsing src/ast src/interpreter src/regexp src/codegen/compiler.cc"
# Files this script edits in V8; any other uncommitted change stops an update.
OWN_EDITS="BUILD.gn src/ast/prettyprinter.h"
HERE=$(cd "$(dirname "$0")" && pwd)

if [ ! -f "$V8_ROOT/.gclient" ] || [ ! -e "$V8/.git" ]; then
  echo "error: $V8_ROOT is not a gclient root with v8/ in it" >&2
  exit 1
fi

LOG=$V8/out/track_v8.log
mkdir -p "$V8/out"
say() { echo "$(date '+%F %T') $*" | tee -a "$LOG" >&2; }
die() { say "error: $*"; exit 1; }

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

fetch_branch() {
  git -C "$V8" fetch -q origin "+refs/branch-heads/$1:refs/remotes/branch-heads/$1" \
    || die "cannot fetch branch-heads/$1"
}

version_of() {
  git -C "$V8" show "$1:include/v8-version.h" | awk '
    /define V8_MAJOR_VERSION/ {a=$3} /define V8_MINOR_VERSION/ {b=$3}
    /define V8_BUILD_NUMBER/ {c=$3} /define V8_PATCH_LEVEL/ {d=$3}
    END {print a "." b "." c "." d}'
}

cmd_status() {
  local channel=${1:-stable} chrome branch tip base all parser
  read -r chrome branch <<< "$(release "$channel")"
  fetch_branch "$branch"
  tip=$(git -C "$V8" rev-parse "branch-heads/$branch")
  echo "channel:     $channel (Chrome $chrome, V8 branch $branch)"
  echo "branch tip:  $(git -C "$V8" log -1 --format='%h %cs' "$tip") V8 $(version_of "$tip")"
  echo "checkout:    $(git -C "$V8" log -1 --format='%h %cs' HEAD) V8 $(version_of HEAD)"
  # HEAD may carry cherry-picks or local commits: count from where it meets the branch.
  base=$(git -C "$V8" merge-base HEAD "$tip")
  all=$(git -C "$V8" rev-list --count "$base..$tip")
  # shellcheck disable=SC2086
  parser=$(git -C "$V8" rev-list --count "$base..$tip" -- $PARSER_PATHS)
  echo "behind:      $all commits, $parser in parser-area paths"
  # shellcheck disable=SC2086
  git -C "$V8" log -n 15 --format='             %h %s' "$base..$tip" -- $PARSER_PATHS
  [ "$all" -eq 0 ] && return 0 || return 10
}

check_clean() {
  local f others=""
  while read -r f; do
    case " $OWN_EDITS " in *" $f "*) ;; *) others="$others $f" ;; esac
  done < <(git -C "$V8" status --porcelain --untracked-files=no | awk '{print $2}')
  [ -z "$others" ] || die "uncommitted changes in v8/:$others. Commit or stash them first."
}

ensure_fuzzer_runtime() {
  local clang=$V8/third_party/llvm-build/Release+Asserts/bin/clang++
  local line major commit libdir cache
  line=$("$clang" --version | head -n1)
  major=$(echo "$line" | sed -nE 's/.*clang version ([0-9]+)\..*/\1/p')
  commit=$(echo "$line" | grep -oE '[0-9a-f]{40}' | head -n1)
  libdir=$V8/third_party/llvm-build/Release+Asserts/lib/clang/$major/lib/x86_64-unknown-linux-gnu
  [ -e "$libdir/libclang_rt.fuzzer.a" ] && return
  cache=$V8_ROOT/libfuzzer-runtime/$commit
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

patch_v8() {
  grep -q 'js_mutator_for_fuzzing' "$V8/BUILD.gn" || cat "$HERE/v8_fuzz_targets.gn" >> "$V8/BUILD.gn"
  # Export CallPrinter (writes TypeError messages such as "x is not a function")
  # so a compile.cc that uses it links in a component build. Harmless otherwise.
  sed -i 's/^class CallPrinter final/class V8_EXPORT_PRIVATE CallPrinter final/' "$V8/src/ast/prettyprinter.h"
  ln -sfn "$JSM" "$V8/test/fuzzer/js_mutator_external"
  [ -d "$JSM/build/_deps/tree_sitter_runtime-src" ] \
    || die "$JSM/build/_deps is missing: run cmake -S $JSM -B $JSM/build once"
}

cmd_update() {
  local channel=${1:-stable} chrome branch tip head c t tmp
  if pgrep -f "^$V8/out/js-mutator/v8_js_mutator_" > /dev/null; then
    die "fuzzers are running from $V8/out/js-mutator; stop them before updating"
  fi
  check_clean
  read -r chrome branch <<< "$(release "$channel")"
  fetch_branch "$branch"
  tip=$(git -C "$V8" rev-parse "branch-heads/$branch")
  say "updating $V8 to $channel: Chrome $chrome, V8 branch $branch at $(git -C "$V8" log -1 --format=%h "$tip") ($(version_of "$tip"))"

  # -f drops this script's own edits (BUILD.gn, prettyprinter.h); patch_v8 adds them again.
  git -C "$V8" checkout -q -f --detach "$tip"
  for c in $CHERRY_PICKS; do
    git -C "$V8" cat-file -e "$c" 2>/dev/null || git -C "$V8" fetch -q origin main
    if git -C "$V8" merge-base --is-ancestor "$c" HEAD; then
      say "cherry-pick $c: already on the branch"
    elif git -C "$V8" cherry-pick -x --no-edit "$c" >> "$LOG" 2>&1; then
      say "cherry-pick $c: applied"
    else
      git -C "$V8" cherry-pick --abort || true
      die "cherry-pick $c does not apply on $branch"
    fi
  done

  # --revision keeps v8/ on the commit above; without it gclient moves v8 to origin/main.
  head=$(git -C "$V8" rev-parse HEAD)
  say "gclient sync (dependencies of this V8 revision)"
  (cd "$V8_ROOT" && DEPOT_TOOLS_UPDATE=0 "$V8/third_party/depot_tools/gclient" sync -D --force \
     --revision "v8@$head" >> "$LOG" 2>&1) || die "gclient sync failed (see $LOG)"
  [ "$(git -C "$V8" rev-parse HEAD)" = "$head" ] || die "gclient moved v8 away from $head"

  patch_v8
  ensure_fuzzer_runtime

  say "building $TARGETS with $JOBS jobs (log: $LOG)"
  (cd "$V8" && buildtools/linux64/gn gen out/js-mutator --args="$GN_ARGS" >> "$LOG" 2>&1 \
     && nice -n 19 third_party/ninja/ninja -j "$JOBS" -C out/js-mutator $TARGETS >> "$LOG" 2>&1) \
    || die "build failed (see $LOG)"

  say "smoke test: 200 generated inputs per fuzzer"
  tmp=$(mktemp -d)
  for t in parser compile diff streaming; do
    mkdir -p "$tmp/$t"
    ASAN_OPTIONS=malloc_context_size=4 "$V8/out/js-mutator/v8_js_mutator_${t}_fuzzer" \
      -runs=200 -max_len=2048 "$tmp/$t" >> "$LOG" 2>&1 \
      || { rm -rf "$tmp"; die "smoke test of $t failed (see $LOG)"; }
  done
  rm -rf "$tmp"
  say "done: $V8 is at $(git -C "$V8" log -1 --format=%h HEAD) V8 $(version_of HEAD) ($channel, Chrome $chrome)"
}

case "${1:-}" in
  status) shift; cmd_status "$@" ;;
  update) shift; cmd_update "$@" ;;
  *) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
