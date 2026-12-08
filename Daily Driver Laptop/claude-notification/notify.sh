#!/bin/sh
#
# Claude Code notification hook for niri.
#
# Claude Code runs this on three events and passes details as JSON on stdin:
#   UserPromptSubmit - remember the current window and prompt
#   Stop             - notify that the task is done
#   Notification     - notify that Claude needs you
#
# Requires: jq, niri, notify-send

# The Claude desktop app sends its own notifications, so skip its sessions.
# This is checked per session: terminal sessions still notify while the app is open.
if [ "$CLAUDE_CODE_ENTRYPOINT" = "claude-desktop" ]; then
    exit 0
fi

ICON="$HOME/.claude/clawd.svg"

input=$(cat)

# Read one value from the JSON input. Usage: field '.name'
field() {
    printf '%s' "$input" | jq -r "$1"
}

# Prepare text for a notification. Usage: some_command | tidy MAX_LENGTH
# Joins it into one line, shortens it, and escapes markup characters.
tidy() {
    jq -Rrs --argjson max "$1" '
        gsub("\\s+"; " ")
        | gsub("^ | $"; "")
        | if length > $max then .[:$max] + "…" else . end
        | gsub("&"; "&amp;")
        | gsub("<"; "&lt;")
        | gsub(">"; "&gt;")
    '
}

event=$(field '.hook_event_name')
session=$(field '.session_id')

# Per-session files that carry information between events
window_file="${XDG_RUNTIME_DIR:-/tmp}/claude-niri-$session"
task_file="$window_file.task"

# ID of the window that has focus right now (empty if none)
focused=$(niri msg --json focused-window 2>/dev/null | jq -r '.id // empty')

# A prompt was just submitted: the focused window is the one running Claude.
# Save it and the prompt, without sending a notification.
if [ "$event" = "UserPromptSubmit" ]; then
    printf '%s' "$focused" > "$window_file"
    field '.prompt // ""' > "$task_file"
    exit 0
fi

# Stay quiet if you are still looking at Claude's window
if [ -n "$focused" ] && [ "$focused" = "$(cat "$window_file" 2>/dev/null)" ]; then
    exit 0
fi

# Name of the project folder, and a short version of the prompt
dir=$(field '.cwd | split("/") | last')
task=$(cat "$task_file" 2>/dev/null | tidy 60)

# Build the text. ${task:-$dir} falls back to the folder name if there is no task.
if [ "$event" = "Stop" ]; then
    title="Done: ${task:-$dir}"
    message=$(field '.last_assistant_message // "Task finished"' | tidy 160)
else
    title="Needs you: ${task:-$dir}"
    message=$(field '.message // "Needs your attention"' | tidy 160)
fi

# -a sets the app name, -n the app icon. "--" protects titles starting with "-".
notify-send -a "Claude Code" -n "$ICON" -- "$title" "$message ($dir)"
