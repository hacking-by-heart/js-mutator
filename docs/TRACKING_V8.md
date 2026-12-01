# Tracking V8 releases

How to move a fuzz build to the newest V8 of a Chrome release channel, by hand or with `tools/track_v8.sh`. It builds on [V8 parser integration](V8_INTEGRATION.md), which covers a single build.

## Which V8 to fuzz

| Target | What it is | Use it for |
|---|---|---|
| Stable release | The V8 commit that users run today | Checking whether a crash affects users today |
| Stable branch tip | The newest commit on the stable V8 branch; users get it with the next Chrome update | Checking whether a crash will affect users after that update |
| Beta branch tip | The newest commit on the beta V8 branch; it becomes stable in about four weeks | Fuzzing: new parser code that has not shipped yet |
| `main` | All V8 development | Fuzzing the newest code; most crashes there never reach a release |

### Stable release and stable branch tip

1. Each Chrome milestone uses one V8 branch. Chrome 158 uses V8 15.8 (`branch-heads/15.8`).
2. When Chrome 158 was released, it shipped one commit from that branch, for example `15.8.62.31`. That commit is the **stable release**.
3. After the release, V8 developers keep adding fixes to the same branch, for example 112 more commits.
4. The newest commit on the branch, for example `15.8.62.85`, is the **stable branch tip**.
5. The next Chrome stable update ships the code up to the tip.

So the stable release is what users run now, and the stable branch tip is what they run after the next update. The beta branch tip works the same way, one milestone ahead.

Merges to a stable branch are mostly security fixes, so the stable tip rarely changes parser code (2 of 112 commits in one 15.8 update). The beta branch carries several weeks of new parser and scope work and the fixes that come with it. Fuzz the beta tip, and reproduce each crash on the stable tip to tell whether it affects users.

Chrome milestone `M` ships V8 branch `M/10 . M%10`: Chrome 158 ships V8 15.8 (`branch-heads/15.8`).

## Before you start

- A V8 checkout made with gclient: a directory with `.gclient` and `v8/` (for example from `fetch v8`).
- A js-mutator checkout.
- Two shell variables with the paths of these checkouts, wherever you keep them. The commands below use them:

  ```sh
  export V8_ROOT=/path/to/v8-checkout   # the directory with .gclient and v8/
  export JSM=/path/to/js-mutator
  ```

- js-mutator configured once, which downloads the Tree-sitter sources that the GN targets compile:

  ```sh
  cmake -S "$JSM" -B "$JSM/build"
  ```

- The fuzzers stopped. The update rebuilds the binaries they run.
- No uncommitted work in `$V8_ROOT/v8` besides the fuzz edits to `BUILD.gn` and `src/ast/prettyprinter.h`. Step 2 discards uncommitted changes to tracked files.

## Update by hand

These are the steps `tools/track_v8.sh update` performs.

1. Find the channel's current Chrome version and its V8 branch:

   ```sh
   curl -s 'https://chromiumdash.appspot.com/fetch_releases?channel=Beta&platform=Linux&num=1'
   ```

   In the reply, `version` is the Chrome version (for example `159.0.8154.33`, so branch `15.9`) and `hashes.v8` is the V8 commit that release ships.

2. Fetch the branch and check out its tip:

   ```sh
   cd "$V8_ROOT/v8"
   git fetch origin +refs/branch-heads/15.9:refs/remotes/branch-heads/15.9
   git checkout -f --detach branch-heads/15.9
   ```

   `-f` drops the previous build's edits to `BUILD.gn` and `src/ast/prettyprinter.h`; step 5 adds them again.

3. Optional: add fixes that are on `main` but not on the branch yet.

   Skip this step unless the fuzzers keep hitting a crash that V8 has already fixed on `main`. Each time a fuzzer hits such a crash, it stops and restarts, which wastes fuzzing time on a bug that is already known. Copying the fix into the checkout stops this.

   For example, `552df1f2286` ("[scopes] Don't mark recalc on deserialized scopes") fixes a crash in private-name scope handling. It is on `main`, but not on 15.8 or 15.9.

   ```sh
   git merge-base --is-ancestor 552df1f2286 HEAD || git cherry-pick -x 552df1f2286
   ```

   - `git merge-base --is-ancestor` checks whether the branch already has the commit. If it does, nothing else runs.
   - `git cherry-pick -x` copies the commit onto the checkout. `-x` records the original commit hash in the message.

   To find the fix for a crash, search `main` for the function in the crash's stack trace: `git log origin/main --oneline -S FunctionName -- src/`.

4. Sync the dependencies for this revision. V8 ships gclient in `third_party/depot_tools`:

   ```sh
   cd "$V8_ROOT"
   v8/third_party/depot_tools/gclient sync -D --force --revision v8@$(git -C v8 rev-parse HEAD)
   ```

   `--revision` keeps `v8/` on the commit from steps 2 and 3. Without it, gclient moves it to `origin/main`.

5. Add the fuzz targets and the js-mutator link:

   ```sh
   cd "$V8_ROOT/v8"
   cat "$JSM/tools/v8_fuzz_targets.gn" >> BUILD.gn
   sed -i 's/^class CallPrinter final/class V8_EXPORT_PRIVATE CallPrinter final/' src/ast/prettyprinter.h
   ln -sfn "$JSM" test/fuzzer/js_mutator_external
   ```

   - `cat` adds the fuzz targets to V8's build file.
   - `ln` makes the js-mutator sources visible inside the V8 tree, where those targets look for them.
   - `sed` lets the compile fuzzer use V8's `CallPrinter` class:
     - `CallPrinter` writes the readable part of JavaScript `TypeError` messages. For `obj.foo()` where `foo` is `undefined`, it produces `obj.foo is not a function`. To do that, V8 parses the function a second time, on a path separate from normal compilation, so the compile fuzzer runs that path on its inputs too. It has nothing to do with how crashes are reported.
     - A component build (`is_component_build=true`) splits V8 into shared libraries, which only export classes marked `V8_EXPORT_PRIVATE`. `CallPrinter` is not marked, so without the `sed` the compile fuzzer fails to link with undefined `v8::internal::CallPrinter` symbols.
     - The `sed` is not needed if `harness/compile.cc` does not include `src/ast/prettyprinter.h`, or with `is_component_build=false`. It does no harm in either case.

   `$JSM` must be a checkout where the `cmake` command from [Before you start](#before-you-start) has run. A new clone or `git worktree` has no `build/_deps` yet. Check it:

   ```sh
   ls "$JSM/build/_deps/tree_sitter_javascript-src/src/parser.c"
   ```

   If the file is missing, run that `cmake` command. Otherwise step 7 fails with `parser.c ... missing and no known rule to make it`.

6. Make sure V8's Clang has the libFuzzer runtime. A new branch often brings a new Clang, which ships without it. See [If linking fails with libclang_rt.fuzzer.a](V8_INTEGRATION.md#if-linking-fails-with-libclang_rtfuzzera-no-such-file-or-directory).

7. Build:

   ```sh
   buildtools/linux64/gn gen out/js-mutator --args='use_libfuzzer=true is_asan=true is_debug=false dcheck_always_on=true is_component_build=true symbol_level=1 v8_enable_fuzztest=false use_sysroot=false'
   third_party/ninja/ninja -C out/js-mutator v8_js_mutator_parser_fuzzer v8_js_mutator_compile_fuzzer v8_js_mutator_diff_fuzzer v8_js_mutator_streaming_fuzzer d8
   ```

   Use the same `ninja` for every build of `out/js-mutator`. If a different version built it before, ninja prints `build log version is too new; starting over` and rebuilds everything.

8. Smoke-test each fuzzer on generated inputs, then start the fuzzers again:

   ```sh
   mkdir -p /tmp/smoke && out/js-mutator/v8_js_mutator_parser_fuzzer -runs=200 -max_len=2048 /tmp/smoke
   ```

## Automated

```text
track_v8.sh status [stable|beta]   what the channel ships, its branch tip, and how far
                                   the checkout is behind (exit 10 if behind)
track_v8.sh update [stable|beta]   steps 2-8; refuses while fuzzers from this checkout run
```

```sh
CHERRY_PICKS=552df1f2286 "$JSM/tools/track_v8.sh" update beta
```

Settings come from the environment:

| Variable | Meaning | Default |
|---|---|---|
| `V8_ROOT` | gclient root of the checkout to update | required |
| `JSM` | js-mutator checkout to link into V8 | the checkout that contains the script |
| `CHERRY_PICKS` | V8 commits to apply when the branch lacks them | none |
| `JOBS` | Parallel build jobs | `8` |
| `GN_ARGS` | GN arguments | the set in step 7 |

The log is `$V8_ROOT/v8/out/track_v8.log`. A failed step stops the update with the reason; the checkout may then be between versions, so fix the cause and run `update` again before restarting the fuzzers. A full build takes about an hour on a 24-thread machine; later updates on the same branch rebuild only what changed.

To update only when the branch has moved, for example from a daily cron job, stop the fuzzers around it (`fuzz.sh` stands for whatever starts and stops your fuzzers):

```sh
"$JSM/tools/track_v8.sh" status beta > /dev/null || { fuzz.sh stop; "$JSM/tools/track_v8.sh" update beta; fuzz.sh start; }
```

## After an update

- Crashes found before the update were found on the old build. Replay them with the new `d8` and fuzzers to see which still reproduce.
- A fix that lands on the branch makes its cherry-pick unnecessary: the script then reports "already on the branch" and skips it.
- The corpora carry over. Coverage numbers can shift a little, because a new build instruments a different set of edges.
