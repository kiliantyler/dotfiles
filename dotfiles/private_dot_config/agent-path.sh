# Puts ~/.local/agent-bin first on PATH. ~/.bashrc sources this for agent shells. Claude Code and Codex tool
# shells also source it as each command starts, because both take PATH from a snapshot ~/.bashrc cannot fix:
# Claude Code writes its own PATH over the profile's, and Codex reads the profile before CODEX_THREAD_ID is set.
case "$PATH" in "$HOME/.local/agent-bin:"*) ;; *) PATH="$HOME/.local/agent-bin:$PATH" ;; esac
