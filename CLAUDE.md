# claude-setup-sync: rules for this repo

- `main` holds the full private history. It is pushed only to `origin` (the private repo) and the NAS.
- The public repo is the remote `public`. It gets only the branch `public` (`git push public public:main`), whose commits use the GitHub noreply address `4441007+OddmarDam@users.noreply.github.com` as author and committer. `main` has older commits with a private email, so it is never pushed there.
- To publish new work: commit on `main`, then `git checkout public && git cherry-pick <commits> && git push public public:main`. The global `user.email` is the noreply address (since 2026-12-18), so new commits already pass; check `git config user.email` on another computer first.
- `.githooks/pre-push` refuses `main` and any non-noreply email on pushes to `public`. Each clone needs `git config core.hooksPath .githooks` once.
- No personal details in the code: NAS addresses, usernames and paths go in `~/.config/claude-setup-sync/config.json`, never in a file in this repo.
- When a script, tab, command or setting is added or changed, update `README.md` (and `config.example.json`) in the same change.
