"""Normalize the native Grok SearchReplace hook into the shared Expect observer."""
from datetime import datetime
import os
from pathlib import Path
import re
import sys

# The launcher runs with -I; add only our installed package, never user cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import observe

EVENTS = {observe.PRE: 'pre_tool_use', observe.POST: 'post_tool_use'}
ALIASES = {'toolName': 'tool_name', 'toolInput': 'tool_input', 'toolResult': 'tool_response',
           'sessionId': 'session_id', 'toolUseId': 'tool_use_id'}
RFC3339 = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})'
                     r'(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})')


def path_value(value):
    return isinstance(value, str) and bool(value) and '\0' not in value and '..' not in Path(value).parts


def timestamp(value):
    match = RFC3339.fullmatch(value) if isinstance(value, str) else None
    if match:
        base, fraction, offset = match.groups()
        # Python 3.9 needs six fractional digits and an explicit numeric offset.
        return datetime.fromisoformat(base + '.' + (fraction or '').ljust(6, '0')[:6] +
                                      ('+00:00' if offset == 'Z' else offset)).timestamp()
    return None


def normalized(event, phase):
    if not isinstance(event, dict) or event.get('toolName') != 'search_replace':
        return None
    names = (phase, EVENTS[phase])
    if (event.get('hookEventName') not in names or event.get('hook_event_name', phase) not in names
            or event.get('toolInputTruncated') is not False or event.get('error')
            or any(alias in event and event[alias] != event.get(key) for key, alias in ALIASES.items())):
        return None
    occurred = timestamp(event.get('timestamp'))
    if occurred is None:
        return None
    args, cwd, workspace = event.get('toolInput'), event.get('cwd'), event.get('workspaceRoot')
    if (not isinstance(args, dict) or set(args) - {'file_path', 'old_string', 'new_string', 'replace_all'}
            or not all(path_value(x) and os.path.isabs(x) for x in (cwd, workspace))):
        return None
    file_path, old, new = (args.get(k) for k in ('file_path', 'old_string', 'new_string'))
    replace_all = args.get('replace_all', False)
    if (not path_value(file_path) or not all(isinstance(x, str) for x in (old, new))
            or old == new or type(replace_all) is not bool or (old and not new.strip())):
        return None
    path = str(Path(cwd) / file_path)
    if Path(workspace) not in Path(path).parents:
        return None
    # Retain the exact wire input (hash only in the shared receipt), not just its translation.
    translated = {'file_path': path, '_wire_input': [args, cwd, workspace]}
    if old:
        name = 'Edit'
        translated.update(old_string=old, new_string=new, replace_all=replace_all)
    else:
        name = 'Write'
        translated['content'] = new
    result = {'hook_event_name': phase, 'session_id': event.get('sessionId'),
              'tool_use_id': event.get('toolUseId'), 'tool_name': name, 'tool_input': translated,
              'timestamp_seconds': occurred}
    if phase == observe.POST:
        if event.get('toolResultTruncated') is not False or event.get('isBackgrounded') is not False:
            return None
        wire = event.get('toolResult')
        if (not isinstance(wire, dict) or set(wire) != {'type', 'EditsApplied'}
                or wire['type'] != 'SearchReplace'):
            return None
        applied = wire['EditsApplied']
        if (not isinstance(applied, dict) or applied.get('absolute_path') != path
                or applied.get('old_string') != old or applied.get('new_string') != new
                or applied.get('unicode_normalized', False) is not False):
            return None
        edits = applied.get('edits')
        details = edits.get('details') if isinstance(edits, dict) else None
        if (not isinstance(details, list) or not details or (not replace_all and len(details) != 1)
                or not all(isinstance(d, dict) and d.get('new_string') == new
                           and d.get('old_string') == old for d in details)):
            return None
        result['tool_response'] = {'filePath': path, 'newString': new, 'type': 'update'}
    return result


def main():
    phase = 'tick' if sys.argv[1:] == ['tick'] else None
    event = os.environ.get('GROK_HOOK_EVENT')
    if sys.argv[1:] == []:
        phase = next((key for key, wire in EVENTS.items() if event in (key, wire)), None)
    raw = os.environ.get('GROK_PLUGIN_DATA') or os.environ.get('CLAUDE_PLUGIN_DATA', '')
    if not os.path.isabs(raw):
        return 0
    # Never share a receipt/probe namespace with Claude, even through legacy env aliases.
    return observe.run(phase, data_dir=os.path.join(raw, 'grok-expect'),
                       normalize=normalized, file_only=True)


if __name__ == '__main__':
    sys.exit(main())
