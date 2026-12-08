#!/usr/bin/env bash
# T3 PR watch guard. Stopping an idle T3 thread (the Stop button, or t3-factory's stalled-monitor reaper after
# 30 idle minutes) sends watching:false for every PR it watches, and no hook runs until the next message.
# `start THREAD` (from t3-pr-watch.sh at each turn end) replaces the thread's guard with a new `run`.
# The run polls the thread: when a PR it saw watched is still open but unwatched and no turn has run
# since, it messages the thread to re-arm it. An unwatch the agent makes happens inside a turn, which
# changes the run and ends the guard. It also exits when the thread settles or archives, nothing open
# stays watched, or after 24 hours. Each run logs why it ended to $state/THREAD.log.
set -u
mode=${1:-} thread=${2:-}
[ -n "$thread" ] || exit 0
t3=${T3CODE_CLI_PATH:-$(command -v t3)}
[ -x "$t3" ] || exit 0
show() { timeout 20 "$t3" thread show "$thread" --json --messages 0 2>/dev/null; }
state=${XDG_STATE_HOME:-$HOME/.local/state}/t3-pr-watch-guard
label=com.kiliantyler.t3-pr-watch-guard.$thread
domain=gui/$(id -u)

if [ "$mode" = start ]; then
  mkdir -p "$state"
  # T3 stops an idle Claude session about two minutes after its turn and SIGKILLs the session's
  # descendants and every process carrying its T3CODE_CLAUDE_CLI marker, so a guard started with
  # nohup dies before any Stop press. launchd starts it outside that process tree and environment.
  launchctl bootout "$domain/$label" 2>/dev/null
  # bootout returns before launchd lets go of the label, and bootstrap fails until it does.
  for _ in 1 2 3 4 5 6 7 8 9 10; do launchctl print "$domain/$label" >/dev/null 2>&1 || break; sleep 0.5; done
  self=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
  plist=$state/$thread.plist
  jq -n --arg label "$label" --arg self "$self" --arg thread "$thread" --arg log "$state/$thread.log" \
    --arg path "$PATH" --arg home "$HOME" --arg t3 "$t3" --arg xdg "${XDG_STATE_HOME:-}" \
    --arg interval "${T3_PR_WATCH_GUARD_INTERVAL:-30}" \
    '{Label: $label, ProgramArguments: [$self, "run", $thread], RunAtLoad: true, KeepAlive: false,
      StandardOutPath: $log, StandardErrorPath: $log,
      EnvironmentVariables: ({PATH: $path, HOME: $home, T3CODE_CLI_PATH: $t3, T3_PR_WATCH_GUARD_INTERVAL: $interval}
        + if $xdg == "" then {} else {XDG_STATE_HOME: $xdg} end)}' |
    plutil -convert xml1 -o "$plist" - && launchctl bootstrap "$domain" "$plist"
  exit 0
fi
[ "$mode" = run ] || exit 0

log() { echo "$(date -u +%FT%TZ) $*"; }
# A trap waits for a foreground sleep; wait returns to it at once.
pause() { sleep "$interval" & wait $!; }
# Unload this run's launchd job on the way out so finished guards do not pile up; it signals only this run.
finish() { log "exit: $1"; trap - TERM; launchctl remove "$label" 2>/dev/null; exit 0; }
# SIGTERM comes from the bootout of a replacing start; the label then belongs to the new run.
trap 'log "exit: SIGTERM"; exit 0' TERM
mkdir -p "$state"
echo $$ >"$state/$thread.pid"
interval=${T3_PR_WATCH_GUARD_INTERVAL:-30}
deadline=$(($(date +%s) + 86400))
until s=$(show); do
  [ "$(date +%s)" -lt "$deadline" ] || finish "thread unreadable"
  pause
done
run=$(jq -r '.thread.latestRunId // ""' <<<"$s")
watched=$(jq -c '[.thread.pullRequests[]? | select(.state == "open" and .watching == true) | .url]' <<<"$s")
[ "$watched" != "[]" ] || finish "nothing watched at start"
log "start: run $run, watching $watched"

while [ "$(date +%s)" -lt "$deadline" ]; do
  pause
  s=$(show) || continue
  jq -e '.thread.settled != true and .thread.archived != true' <<<"$s" >/dev/null || finish "thread settled or archived"
  # A new run means a wake or a message reached the thread; that turn's stop starts a fresh guard.
  [ "$(jq -r '.thread.latestRunId // ""' <<<"$s")" = "$run" ] || finish "new run"
  dropped=$(jq -r --argjson w "$watched" '[.thread.pullRequests[]?
    | select(.state == "open" and .watching != true and (.url as $u | $w | index($u)))
    | "#\(.number) (\(.url))"] | join(", ")' <<<"$s")
  if [ -n "$dropped" ]; then
    # Retried on failure: the next poll sees the same drop until a send starts a run.
    "$t3" thread send "$thread" "T3 PR watch guard: T3 stopped watching $dropped while this thread was idle (a stop on an idle thread, from the Stop button or t3-factory's stalled-monitor reaper, unwatches every PR); this thread did not unwatch it. Call watch_pull_request (until: merged), read the head's checks and reviews with pull_request_read, and continue the work that was waiting on it." >/dev/null 2>&1 &&
      finish "re-arm sent for $dropped"
    log "send failed for $dropped"
    continue
  fi
  jq -e '[.thread.pullRequests[]? | select(.state == "open" and .watching == true)] | length > 0' <<<"$s" >/dev/null ||
    finish "nothing open stays watched"
done
finish "24 hours"
