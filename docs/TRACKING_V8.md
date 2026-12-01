# Tracking V8 releases

How to keep the fuzzers on the newest V8 of a Chrome release channel, by hand or with `tools/track_v8.sh`. It builds on [V8 parser integration](V8_INTEGRATION.md), which covers a single build.

## Which V8 to fuzz

| Target | What it is | Use it for |
|---|---|---|
| Stable release | The V8 commit the current Chrome stable ships (its `DEPS` pins it) | Checking whether a crash affects users today |
| Stable branch tip | `branch-heads/X.Y` for the stable milestone: the release plus merges that ship in the next stable update | The same, a few days ahead |
| Beta branch tip | `branch-heads/X.Y` for the beta milestone: the next stable, about four weeks before release | Fuzzing: new parser code that has not shipped yet |
| `main` | Everything | Fuzzing the newest code; most crashes there never reach a release |

Merges to a stable branch are mostly security fixes, so the stable tip rarely changes parser code (2 of 112 commits in one 15.8 update). The beta branch carries several weeks of new parser and scope work and the fixes that come with it. Fuzz the beta tip, and reproduce each crash on the stable tip to tell whether it affects users.

Chrome milestone `M` ships V8 branch `M/10 . M%10`: Chrome 158 ships V8 15.8 (`branch-heads/15.8`).

## Layout

```text
~/v8-track/
  a/            gclient root: .gclient, v8/ (one V8 checkout)
  b/            gclient root: a second V8 checkout
  active -> a   the checkout the fuzzers run from
  a.built       what a holds: commit, V8 version, channel, Chrome version, date
  log/          one log per day
```

The fuzzers run `~/v8-track/active/v8/out/js-mutator/v8_js_mutator_*_fuzzer`. An update builds the checkout that `active` does not point to, so the running binaries are never rebuilt underneath the fuzzers. A switch stops the fuzzers, moves `active`, and starts them again; corpora and crash directories stay where they are.

## First-time setup

1. Get a V8 gclient root. Any existing one works (a directory with `.gclient` and `v8/`). Otherwise, with [depot_tools](https://commondatastorage.googleapis.com/chrome-infra-docs/flat/depot_tools/docs/html/depot_tools_tutorial.html) on `PATH`:

   ```sh
   mkdir -p ~/v8-seed && cd ~/v8-seed && fetch v8
   ```

2. Configure js-mutator once, which downloads the Tree-sitter sources that the GN targets compile:

   ```sh
   cmake -S ~/js-mutator -B ~/js-mutator/build
   ```

3. Point your fuzzer scripts at `~/v8-track/active/v8/out/js-mutator` instead of a fixed checkout. Process names then stay the same across switches, so `pkill -f`/`pgrep -f` patterns keep working.

## Update by hand

These are the steps `tools/track_v8.sh update` performs. `CHECKOUT` is the gclient root to update (the one the fuzzers do not use).

1. Find the channel's current Chrome version and its V8 branch:

   ```sh
   curl -s 'https://chromiumdash.appspot.com/fetch_releases?channel=Beta&platform=Linux&num=1'
   ```

   In the reply, `version` is the Chrome version (for example `159.0.8154.33`, so branch `15.9`) and `hashes.v8` is the V8 commit that release ships.

2. Fetch the branch and check out its tip:

   ```sh
   cd CHECKOUT/v8
   git fetch origin +refs/branch-heads/15.9:refs/remotes/branch-heads/15.9
   git checkout -f --detach branch-heads/15.9
   ```

   `-f` drops the previous build's edits to `BUILD.gn` and `src/ast/prettyprinter.h`; step 5 adds them again.

3. Optionally apply fixes the branch does not have yet, for example a fix for a crash the fuzzers keep finding:

   ```sh
   git merge-base --is-ancestor 552df1f2286 HEAD || git cherry-pick -x 552df1f2286
   ```

4. Sync the dependencies for this revision. V8 ships gclient in `third_party/depot_tools`:

   ```sh
   cd CHECKOUT
   v8/third_party/depot_tools/gclient sync -D --force --revision v8@$(git -C v8 rev-parse HEAD)
   ```

   `--revision` keeps `v8/` on the commit from steps 2 and 3. Without it, gclient moves it to `origin/main`.

5. Add the fuzz targets and the js-mutator link:

   ```sh
   cd CHECKOUT/v8
   cat ~/js-mutator/tools/v8_fuzz_targets.gn >> BUILD.gn
   sed -i 's/^class CallPrinter final/class V8_EXPORT_PRIVATE CallPrinter final/' src/ast/prettyprinter.h
   ln -sfn ~/js-mutator test/fuzzer/js_mutator_external
   ```

6. Make sure V8's Clang has the libFuzzer runtime. A new branch often brings a new Clang, which ships without it. See [If linking fails with libclang_rt.fuzzer.a](V8_INTEGRATION.md#if-linking-fails-with-libclang_rtfuzzera-no-such-file-or-directory).

7. Build:

   ```sh
   buildtools/linux64/gn gen out/js-mutator --args='use_libfuzzer=true is_asan=true is_debug=false dcheck_always_on=true is_component_build=true symbol_level=1 v8_enable_fuzztest=false use_sysroot=false'
   nice -n 19 third_party/ninja/ninja -C out/js-mutator v8_js_mutator_parser_fuzzer v8_js_mutator_compile_fuzzer v8_js_mutator_diff_fuzzer v8_js_mutator_streaming_fuzzer d8
   ```

8. Smoke-test each fuzzer on generated inputs:

   ```sh
   mkdir -p /tmp/smoke && out/js-mutator/v8_js_mutator_parser_fuzzer -runs=200 -max_len=2048 /tmp/smoke
   ```

9. Switch: stop the fuzzers, point `active` at the new checkout, start them:

   ```sh
   ln -sfnT b ~/v8-track/active
   ```

## Automated

```text
track_v8.sh status [stable|beta]              what the channel ships, its branch tip, and how
                                              far the active build is behind (exit 10 if behind)
track_v8.sh update [stable|beta] [--switch]   steps 2-8 in the idle checkout; --switch also does step 9
track_v8.sh switch                            step 9 for a checkout that is already built
```

The first update copies `SEED` into the idle checkout (later updates copy the active one), then syncs, patches, builds and tests it:

```sh
SEED=~/v8-seed CHERRY_PICKS=552df1f2286 tools/track_v8.sh update beta
```

Settings come from the environment:

| Variable | Meaning | Default |
|---|---|---|
| `TRACK_DIR` | Checkouts, state and logs | `~/v8-track` |
| `SEED` | gclient root to copy when no checkout exists yet | none |
| `JSM` | js-mutator checkout to link into V8 | this repository |
| `CHERRY_PICKS` | V8 commits to apply when the branch lacks them | none |
| `JOBS` | Parallel build jobs | `8` |
| `GN_ARGS` | GN arguments | the set in step 7 |
| `STOP_CMD`, `START_CMD` | Commands run before and after a switch | none |

A check that builds and switches only when the branch has moved, for example once a day from cron:

```sh
tools/track_v8.sh status beta > /dev/null || STOP_CMD='fuzz.sh stop' START_CMD='fuzz.sh start' tools/track_v8.sh update beta --switch
```

An update takes about an hour on a 24-thread machine with the fuzzers running, most of it the ASan build. A failed step stops the update and leaves the active checkout and the running fuzzers as they were; the reason is in `~/v8-track/log/`.

## After a switch

- Crashes found before the switch were found on the old build. Replay them with the new `d8` and fuzzers to see which still reproduce.
- A fix that lands on the branch makes its cherry-pick unnecessary: the script then reports "already on the branch" and skips it.
- The corpora carry over. Coverage numbers can shift a little, because a new build instruments a different set of edges.
