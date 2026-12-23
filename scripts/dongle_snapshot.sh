#!/bin/bash
# Snapshot of the USB audio dongle state for after-the-fact diagnosis.
# Run it while the problem is visible (no sound, "Cues silent", silent mic),
# BEFORE replugging the dongle. Writes one text file and prints its path.
#
#   scripts/dongle_snapshot.sh [device-name-pattern] [minutes-back]
#
# Defaults: pattern "FlooGoo|Flairmesh|FMA120", 15 minutes.
# Contains device names, serials and HeyVox log lines; no credentials.

PATTERN="${1:-FlooGoo|Flairmesh|FMA120}"
MINUTES="${2:-15}"
OUT_DIR="${HEYVOX_DIAG_DIR:-$HOME/.config/heyvox/diagnostics}"
LOG_FILE="${HEYVOX_LOG:-/tmp/heyvox.log}"
mkdir -p "$OUT_DIR"
OUT="$OUT_DIR/dongle-$(date +%Y-%m-%d-%H%M%S).txt"

section() { printf '\n===== %s =====\n' "$1"; }

{
  echo "snapshot: $(date '+%Y-%m-%d %H:%M:%S %Z')  pattern: $PATTERN  window: ${MINUTES} min"

  section "default devices and volume (osascript)"
  osascript -e 'get volume settings' 2>&1

  section "CoreAudio devices matching pattern (system_profiler SPAudioDataType)"
  system_profiler SPAudioDataType 2>/dev/null | grep -E -i -B1 -A10 "$PATTERN"

  section "USB device entry (ioreg)"
  ioreg -p IOUSB -w0 -l 2>/dev/null | grep -E -i -A22 "o ($PATTERN)" | head -60

  section "coreaudiod: IO overload events per minute (all vs matching device)"
  /usr/bin/log show --last "${MINUTES}m" --info \
    --predicate 'process == "coreaudiod" AND eventMessage CONTAINS "issue_type"' 2>/dev/null \
    | grep -E -i "$PATTERN" | cut -c12-16 | sort | uniq -c

  section "coreaudiod: device add/remove/start/stop for matching device"
  /usr/bin/log show --last "${MINUTES}m" --info \
    --predicate 'process == "coreaudiod" AND (eventMessage CONTAINS "_Deactivate" OR eventMessage CONTAINS "IOWorkLoopInit" OR eventMessage CONTAINS "IOWorkLoopDeinit" OR eventMessage CONTAINS "USB devices are gone")' 2>/dev/null \
    | grep -E -i "$PATTERN|USB devices are gone" | cut -c1-260 | tail -40

  section "coreaudiod: one full overload record (latest)"
  /usr/bin/log show --last "${MINUTES}m" --info \
    --predicate 'process == "coreaudiod" AND eventMessage CONTAINS "issue_type"' 2>/dev/null \
    | grep -E -i "$PATTERN" | tail -1 | cut -c1-2500

  section "HeyVox log: mic and keepalive lines (last 80)"
  grep -E -i "$PATTERN|keepalive|DEF-282|MIC_STALE|WATCHDOG|Using input|Zombie" "$LOG_FILE" 2>/dev/null \
    | tail -80 | cut -c1-240

  section "processes holding audio (likely IO clients)"
  ps -axo pid,etime,comm | grep -E -i "heyvox|chrome|spotify|music|teams|zoom|flocast|obs" | grep -v grep | head -20
} > "$OUT" 2>&1

echo "$OUT"
