#!/usr/bin/env bash
# T3 turn hook for PR watches and simulators. Claude Code and Codex call it with Claude's hook format,
# Antigravity with its own (camelCase fields, different outputs); it answers each in its own format.
# In a T3 thread:
# - Stop: refuse to end a turn once while an open PR linked to the thread is not watched. T3 drops
#   watches silently and its wake text says "do not list it again", so the check has to be mechanical.
#   A deliberate hand-back (PR unwatched on purpose) just ends the turn again. Each Stop also starts
#   t3-pr-watch-guard.sh, which re-arms a watch that a Stop press drops while the thread is idle.
#   The same continuation asks about simulators opened by this thread.
# - UserPromptSubmit: tell the turn about unwatched PRs. T3's Stop button on a watching thread sends
#   watching:false for every watched PR (client-runtime commands.ts).
# - SessionStart (resume, compaction): a summary saying a PR is watched is no proof, so re-check.
IFS=$'\t' read -r event active why agy session < <(jq -r '[.hook_event_name // .hookEventName // "Stop",
  # Antigravity documents continuationActive but leaves it false; executionNum > 0 marks an extended turn.
  (.stop_hook_active or .continuationActive or ((.executionNum // 0) > 0)), (.terminationReason // "NO_TOOL_CALL"),
  has("hookEventName"), (.session_id // .sessionId // "")] | @tsv' 2>/dev/null)
[ -n "$event" ] || exit 0

t3_context() {
  # Codex places T3CODE_THREAD_ID in tool shells, but does not pass it to hooks.
  # The thread CLI has no device inventory. A successful device_open result and its
  # still-present T3 launcher identify a candidate. The agent confirms live state in device_list.
  timeout 3 python3 - "${T3CODE_HOME:-$HOME/.t3}" "${T3CODE_THREAD_ID:-}" "$session" "$check_devices" 2>/dev/null <<'PY'
import json
import sqlite3
import sys
from pathlib import Path

state = Path(sys.argv[1]).resolve() / "userdata"
thread, session, check_devices = sys.argv[2:]
targets = state / "device/targets"
database = state / "statev2.sqlite"
if not database.is_file():
    sys.exit()
if not thread and not session:
    sys.exit()

devices = {}
with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
    if not thread:
        matches = db.execute("""
            SELECT DISTINCT thread_id FROM orchestration_v2_projection_provider_threads
            WHERE thread_id IS NOT NULL AND json_extract(payload_json, '$.nativeThreadRef.nativeId') = ?
            LIMIT 2
        """, (session,)).fetchall()
        if len(matches) != 1:
            sys.exit()
        thread = matches[0][0]

    if check_devices != "true" or not targets.is_dir():
        print(json.dumps({"threadId": thread}))
        sys.exit()
    receipts = db.execute("""
        SELECT payload_json FROM orchestration_v2_projection_turn_items
        WHERE thread_id = ? AND type = 'dynamic_tool' AND status = 'completed'
          AND instr(payload_json, 'device_open') > 0
    """, (thread,))
    for (payload,) in receipts:
        item = json.loads(payload)
        if item.get("toolName") not in ("t3-code.device_open", "mcp__t3-code__device_open", "device_open"):
            continue
        result = item.get("output")
        if not isinstance(result, dict):
            continue
        result = result.get("structuredContent", result)
        if not isinstance(result, dict):
            continue
        device = result.get("device") or {}
        launcher = Path((result.get("agentDevice") or {}).get("command") or "").resolve()
        if device.get("physical") is not False or device.get("booted") is not True:
            continue
        if launcher.parent.parent != targets or not launcher.is_file():
            continue
        host_id, device_id = device.get("hostId"), device.get("id")
        if isinstance(host_id, str) and isinstance(device_id, str):
            devices[host_id, device_id] = {"hostId": host_id, "deviceId": device_id}
print(json.dumps({"threadId": thread, "simulators": list(devices.values())}))
PY
}

check_devices=false
[ "$event" = Stop ] && [ "$active" = false ] && [ "$why" = NO_TOOL_CALL ] && check_devices=true
context='{}'
if [ -z "${T3CODE_THREAD_ID:-}" ] || [ "$check_devices" = true ]; then
  context=$(t3_context) || context='{}'
fi
T3CODE_THREAD_ID=${T3CODE_THREAD_ID:-$(jq -r '.threadId // empty' <<<"$context")}
[ -n "$T3CODE_THREAD_ID" ] || exit 0

t3=${T3CODE_CLI_PATH:-$(command -v t3)}
t3=${t3:-${T3CODE_HOME:-$HOME/.t3}/bin/t3}
# The next message is too late after a Stop press: each turn end leaves a guard that re-arms on its own.
[ "$event" = Stop ] && T3CODE_CLI_PATH="$t3" "$(dirname "$0")/t3-pr-watch-guard.sh" start "$T3CODE_THREAD_ID"
# A turn a Stop hook already extended, or one the user cancelled or an error ended, stops as asked.
[ "$active" = true ] && exit 0
[ "$event" = Stop ] && [ "$why" != NO_TOOL_CALL ] && exit 0

show=$(timeout 20 "$t3" thread show "$T3CODE_THREAD_ID" --json --messages 0 2>/dev/null) || show='{}'

# say TEXT: hand TEXT to the agent in its own format; on Stop it also keeps the turn going.
say() {
  case "$event:$agy" in
    Stop:true) jq -n --arg r "$1" '{decision: "continue", reason: $r}' ;;
    Stop:false) jq -n --arg r "$1" '{decision: "block", reason: $r}' ;;
    *:true) jq -n --arg r "$1" '{injectSteps: [{systemMessage: {systemMessage: $r}}]}' ;;
    *) jq -n --arg e "$event" --arg r "$1" '{hookSpecificOutput: {hookEventName: $e, additionalContext: $r}}' ;;
  esac
}

if [ "$event" = SessionStart ]; then
  jq -e '[.thread.pullRequests[]? | select(.state == "open")] | length > 0' <<<"$show" >/dev/null || exit 0
  say "T3 PR watch check: a T3 PR watch can drop silently, a dropped watch never wakes you, and a summary saying a PR is watched is not proof. Before anything else this turn, call T3's list_thread_pull_requests (load T3's tools first if they are deferred), and for every open PR you still wait on that shows watching: false, call watch_pull_request with until: merged. Then read the checks on each such head yourself instead of treating silence as pending."
  exit 0
fi

# T3's PR snapshot lags a merge, so confirm each candidate is still open on GitHub.
unwatched=""
while IFS= read -r url; do
  [ -n "$url" ] || continue
  state=$(timeout 10 gh pr view "$url" --json state -q .state 2>/dev/null) || state=OPEN
  [ "$state" = OPEN ] && unwatched="${unwatched:+$unwatched, }$url"
done < <(jq -r '.thread.pullRequests[]? | select(.state == "open" and .watching != true) | .url' <<<"$show" 2>/dev/null)
if [ "$event" = Stop ]; then
  reason=""
  if [ -n "$unwatched" ]; then
    reason="T3 PR watch check: open PR $unwatched is linked to this thread but not watched, so no check failure, review or merge will wake you. If you are still waiting on it or will act on it, call T3's watch_pull_request (until: merged), read its checks with pull_request_read, and act on what is already finished. If you handed it back on purpose, leave it unwatched."
  fi
  simulators=$(jq -c '.simulators // [] | select(length > 0)' <<<"$context")
  if [ -n "$simulators" ]; then
    reason="${reason:+$reason$'\n\n'}T3 simulator check: do you still need the simulators or emulators you opened? Call T3's device_list (load the T3 tools if needed) and only consider booted, non-physical devices that are still open in this thread and match these host/device pairs: $simulators. Keep each one you need for a specific next step, that the user asked to keep, or that is in use by other work. For each one you no longer need, call device_close with its exact hostId and deviceId and shutdown: true, then use device_list to verify it shut down. Finish the turn after these checks."
  fi
  [ -n "$reason" ] && say "$reason"
else
  [ -n "$unwatched" ] && say "T3 PR watch check: open PR $unwatched is linked to this thread but not watched (a T3 Stop press unwatches every PR on the thread). Before anything else this turn, unless the user asked to stop watching it: call T3's watch_pull_request (until: merged) for it, read its checks with pull_request_read, and act on what already finished."
fi
exit 0
