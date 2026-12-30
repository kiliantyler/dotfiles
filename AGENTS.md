# Dotfiles

Personal macOS setup managed with [chezmoi](https://www.chezmoi.io/). macOS only. The machine is set up for coding agents, not for a human at a terminal: bash is the login shell, starship draws the prompt only when a human is at the terminal, and nothing prompts 1Password during normal work.

## Layout

```
.
├── dotfiles/                      # chezmoi source (.chezmoiroot points here)
│   ├── .chezmoi.yaml.tmpl         # age encryption + editor; nothing else
│   ├── .chezmoiremove              # retired managed targets
│   ├── .chezmoitemplates/fseventsd-watchdog.py  # memory and CPU recovery policy
│   ├── .chezmoitemplates/hindsight-hook        # optional Claude and Codex memory hooks
│   ├── .chezmoitemplates/agent-instructions.md  # global agent instructions, one source rendered per agent
│   ├── .chezmoiignore
│   ├── .chezmoiscripts/
│   │   ├── run_once_before_decrypt-age-key.sh.tmpl   # unlocks key.txt.age once per machine
│   │   ├── run_onchange_after_brew-bundle.sh.tmpl    # brew bundle install when the Brewfile changes
│   │   ├── run_onchange_after_fseventsd-watchdog.sh.tmpl  # root-owned memory guard
│   │   ├── run_after_sync-simlock.py                # Simlock settings and build limits on the gateway Mac
│   │   ├── run_after_sync-agy-memory.py             # register memory hooks in personal T3 profiles
│   │   ├── run_onchange_after_codex-agent-path.py.tmpl  # set BASH_ENV in Codex's config to agent-path.sh
│   │   ├── run_onchange_after_link-skills.sh.tmpl    # clone kiliantyler/skills if missing, link its skills
│   │   └── run_once_after_set-login-shell.sh.tmpl    # chsh to Homebrew bash, launchctl setenv SHELL
│   ├── dot_bashrc, dot_bash_profile                  # the shell config
│   ├── dot_zshenv                                    # shim: sources ~/.bashrc for stray zsh callers
│   ├── private_dot_local/agent-bin/executable_op     # agent-only op: Connect for reads, service account otherwise
│   ├── private_dot_local/agent-bin/symlink_{xcodebuild,xcrun,swift}  # agent-only links to test-pool
│   ├── private_dot_local/bin/executable_test-pool    # shared queue for agents' Apple builds and tests; Simlock leases
│   ├── private_dot_local/bin/executable_linux-run    # run a repository's Linux builds and tests on a disposable Boat machine
│   ├── private_dot_local/bin/executable_mcp-bridge.tmpl # Bun MCP stdio bridge (Antigravity) and Secret Drop header helper (Claude/Codex)
│   ├── private_dot_local/bin/executable_mac-maintenance # nightly certificate renewal, simulator, temp, cache, and idle worktree cleanup
│   ├── private_dot_gitconfig.tmpl                    # one file, ssh signing with ~/.ssh/id_ed25519
│   ├── private_dot_ssh/private_config                # Apple ssh-agent + Keychain; 1Password only for unifi-dm
│   ├── private_dot_config/
│   │   ├── agent-path.sh                             # puts ~/.local/agent-bin first on PATH; sourced per harness
│   │   ├── deployer/conf.d/                          # app registrations; encrypt private settings with `chezmoi add --encrypt`
│   │   ├── homebrew/Brewfile.tmpl                    # source of truth for brew formulae and casks
│   │   ├── mise/config.toml.tmpl                     # source of truth for CLI tools ([[ ]] delimiters)
│   │   ├── private_work/                             # work-only ssh, git, bash includes (encrypted)
│   │   ├── starship.toml                             # human prompt: folder, slow-command duration, status
│   │   ├── git/{allowed-signers,ignore}
│   │   ├── gh/, ghostty/, sops/age/
│   ├── private_dot_local/bin/executable_hindsight-shared # explicit cross-project recall and updates
│   ├── dot_agents/hooks/                             # PR watch and per-repo memory hooks for the three clients
│   ├── dot_claude/                                   # Claude Code settings, CLAUDE.md, skills
│   ├── dot_codex/AGENTS.md.tmpl                      # Codex copy of agent-instructions.md
│   ├── dot_codex/hooks.json, dot_gemini/config/hooks.json  # Codex and Antigravity hook registrations
│   ├── dot_gemini/GEMINI.md.tmpl                     # Antigravity copy of agent-instructions.md
│   ├── .work/                                        # encrypted work variants of the Claude/Codex files
│   └── private_Library/
│       ├── Application Support/Code/User/settings.json
│       └── LaunchAgents/{com.tailscale.start-at-login.plist,dev.kilian.mac-maintenance.plist.tmpl,private_dev.kilian.xenon-regression.plist.tmpl,private_dev.kilian.simlock-uplink.plist.tmpl}
├── cloudflare/                    # Worker behind install.dotfiles.wiki (generic, serves any GitHub user)
├── docs/                          # Astro Starlight wiki at dotfiles.wiki (bun)
├── references/chezmoi/            # chezmoi reference for agents: naming, scripts, templates, externals, commands
├── tests/                        # memory watchdog, agent op, test queue and T3 PR watch tests
├── install.sh                     # macOS bootstrap: Xcode CLT -> chezmoi -> init --apply
└── Taskfile.yaml                  # `task docs:serve`
```

## Conventions

Before writing or changing a source name prefix, script, template or external, read the matching file in `references/chezmoi/`.


- chezmoi naming: `dot_` = dotfile, `private_` = 0600/0700, `executable_` = +x, `.tmpl` = Go template, `.age` = age-encrypted.
- Templates may use `.chezmoi.homeDir` and `.isWork` (hostname matches `^L\d+-`). There is no OS branching; if a template needs a condition, question the need first.
- Work profile: work-only files are age-encrypted and listed under `{{ else }}` in `.chezmoiignore`. The shared ssh, git and bash configs pick up `~/.config/work/{ssh_config,gitconfig,env.sh}` through an include that is a no-op where the file is absent. `dot_claude/CLAUDE.md`, `dot_claude/private_settings.json`, `dot_codex/AGENTS.md` and `dot_gemini/GEMINI.md` are templates whose work branch decrypts `dotfiles/.work/*.age`; after changing the live work file, refresh it with `chezmoi encrypt <live file> > dotfiles/.work/<name>.age`. `Brewfile` and `mise/config.toml` are templates, so `chezmoi re-add` does not update them; edit the source.
- Secrets never render from a template. Runtime secrets live in `~/.config/secrets.env` (untracked, 0600), sourced by `~/.bashrc`. Do not call `onepassword*` template functions; they prompt 1Password on every `chezmoi status`.
- Packages: edit `Brewfile` or `mise/config.toml`, then `chezmoi apply`. The brew script installs only; removals are `brew uninstall` by hand.
- Shell: bash 5 from Homebrew. PATH puts mise shims first so tools resolve in `bash -c` without `mise activate`.
- Global agent instructions: edit `dotfiles/.chezmoitemplates/agent-instructions.md`, then `chezmoi apply`. It renders `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md` and `~/.gemini/GEMINI.md`, varying sections by the per-agent tool table at its top; the rendered files are output, never sources.
- Agent detection: `is_agent` in `dot_bashrc` is the only check for an agent shell; add new agents there. Agent shells get `~/.local/agent-bin` first on PATH from `~/.config/agent-path.sh`, which `dot_bashrc` sources for `is_agent`. A harness whose tool shells do not read the profile at command time sources that file itself: Claude Code from the `SessionStart` hook in its settings, Codex through `BASH_ENV` in `~/.codex/config.toml`. After adding a harness, run `command -v op` in one of its sessions; it must print `~/.local/agent-bin/op`.
- Prompt: interactive bash only. `is_agent` or `TERM_PROGRAM=claude-desktop` gets plain `PS1='\w \$ '`; every other interactive shell gets starship from Homebrew, with its init cached in `~/.cache/starship/init.bash` keyed to the binary path. Non-interactive shells get no prompt code.
- Git signing: ssh format, `~/.ssh/id_ed25519`, verified via `~/.config/git/allowed-signers`. GitHub access is https through `gh auth git-credential`.
- Edit configs that apps rewrite (VS Code, mise after `mise use`) in place, then `chezmoi re-add`.

## Docs wiki

`docs/` is a Starlight site deployed to https://dotfiles.wiki by `.github/workflows/docs-deploy.yaml`. Content is `.mdx` under `docs/src/content/docs/`; sidebar order is frontmatter `sidebar.order`; Dottie assets live in `docs/assets/Dottie/`. `bun run build` runs a link validator, so internal links must resolve.

Pages: Overview, Installation, Meet Dottie, FAQ, Management Tools (chezmoi, Homebrew, mise, age, Cloudflare Worker), Managed Dotfiles (Shell, Git and SSH, Agents and Editors), Repo Layout, Troubleshooting. When a file, script, or convention changes, update the page that documents it in the same change.
