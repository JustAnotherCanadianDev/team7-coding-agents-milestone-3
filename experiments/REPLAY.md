# Replay the final configuration

Run this from a fresh checkout.

```sh
./tools/replay_final.sh --check
```

This offline check uses Python 3. It verifies the 19 frozen files in [the manifest](final-freeze.json), the complete milestone 3 spec tree and file modes, and the empty starting app. The course's zero-byte `.gitkeep` is allowed. The check does not contact OpenAI, start Docker or change any files.

To generate one new app with all three improvements, start Docker and make sure `uv` is on your PATH. Then run the helper.

```sh
./tools/replay_final.sh
```

Use the course OpenAI key. An exported `OPENAI_API_KEY` works with the supplied `dev.env` template. If the key is missing, the command prompts for it with input hidden. Leave the template unchanged. Do not commit a key.

The helper prepares the standard student spec link if needed, then runs `./run_student_openai.sh 3 --n-attempts 1` from `tasks/slack-clone-course/student-files/`. Harbor defaults to one attempt. Passing that value explicitly also supports the Bash shipped with macOS. The course launcher uses the fixed model, time and spending limits. A live replay incurs API charges. Find the new job under `tasks/slack-clone-course/jobs/`. The generated app and its score can vary between runs.

## Shreya's 5.3 spec with all three improvements

Use this separate command for condition M2A. It combines the complete milestone 2 Run 5.3 spec and checks with compression, the map and the live coach. The primary milestone 3 condition above starts without the 5.3 material.

```sh
./tools/replay_5_3.sh --check
```

The offline check regenerates all 70 spec files, checks the full tree including executable modes, and verifies the model configuration and 91 runtime files against [the M2A-1 freeze](5.3-freeze.json). It requires no Git history, Docker, API key or network access.

```sh
./tools/replay_5_3.sh
```

This starts one paid trial with the same course launcher and limits. It uses an exported `OPENAI_API_KEY` or prompts with hidden input. The helper creates a private sibling directory, prints its location, and starts with an empty app. To choose a new location, pass `--output "/absolute/path/to/new-directory"`. The parent directory must already exist outside the release checkout. Existing directories are never overwritten.

Look under `tasks/slack-clone-course/jobs/` **in the new directory** for the trajectory and app snapshot. Your primary spec, prior jobs and Git history stay in the original checkout. The new directory receives only the files the trial needs. Its credential file references the environment variable and never contains your key. Keep generated job logs private. This command builds a new app whose score can vary. It does not run the 272-point evaluator.

## Earlier experiments

The former `tools/run_m3.sh` batch driver overwrote the active spec and configuration. Its [original text](history/shreya-run_m3.sh.txt) is included for reference. To reproduce Shreya's earlier driver, use a separate checkout of her milestone 3 commit `d1b76b23ce8d70de3a6d7be704fc0ee7bb3a9f8a`. In this checkout, `tools/run_m3.sh` refuses batch arguments and leaves the final inputs alone.
