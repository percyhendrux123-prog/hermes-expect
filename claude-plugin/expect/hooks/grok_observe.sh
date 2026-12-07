#!/bin/sh
# An observer must never return the hook protocol's reserved denial status.
root=${GROK_PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT:-}}
case "$root" in
    /*) python3 -I -B "$root/grok_observe.py" >/dev/null 2>&1 || : ;;
esac
exit 0
