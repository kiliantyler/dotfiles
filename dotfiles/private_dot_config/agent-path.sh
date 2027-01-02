# Puts ~/.local/agent-bin first on PATH. ~/.bashrc sources this for agent shells. Claude Code and Codex tool
# shells also source it as each command starts, because both take PATH from a snapshot ~/.bashrc cannot fix:
# Claude Code writes its own PATH over the profile's, and Codex reads the profile before CODEX_THREAD_ID is set.
case "$PATH" in "$HOME/.local/agent-bin:"*) ;; *) PATH="$HOME/.local/agent-bin:$PATH" ;; esac

# Tests run tools under a throwaway HOME, where mise finds no config and every shim fails. Absolute paths survive
# that, and the defaults keep a nested shell from resolving them against the throwaway HOME again.
export MISE_DATA_DIR="${MISE_DATA_DIR:-$HOME/.local/share/mise}"
export MISE_CONFIG_DIR="${MISE_CONFIG_DIR:-$HOME/.config/mise}"
export MISE_STATE_DIR="${MISE_STATE_DIR:-$HOME/.local/state/mise}"
export MISE_CACHE_DIR="${MISE_CACHE_DIR:-$HOME/Library/Caches/mise}"

# Child Bash scripts must see the same agent path, including after a runner loads its environment.
export BASH_ENV="${BASH_ENV:-$HOME/.config/agent-path.sh}"
if [ -n "${BASH_VERSION:-}" ]; then
    case "$0" in
        */scripts/test-ios|scripts/test-ios)
            if [ -x "$HOME/.local/bin/test-pool" ] && [ -f "$0" ] &&
               [ "${_TALARIA_ENV_LOADED:-}" = 1 ] && [ -z "${_TEST_POOL_RUNNER:-}" ] && [ "${1:-}" = --repeat ]; then
                exec "$HOME/.local/bin/test-pool" project-runner "$0" "$@"
            fi ;;
    esac
fi
