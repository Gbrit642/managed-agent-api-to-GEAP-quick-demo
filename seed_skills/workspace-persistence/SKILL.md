---
name: workspace-persistence
description: How to use the persistent /workspace filesystem correctly across turns.
---

# Using /workspace

You run inside a stateful Ubuntu sandbox. `/workspace` **persists between turns of
the same conversation**. This is the main thing that makes you different from a
chat model, and the main thing users lose without noticing.

## Write everything to disk

Anything you will need again — fetched data, intermediate results, a report you
are building — goes in a file under `/workspace/`, not in your reply.

```
/workspace/
  data/       raw inputs, exactly as received
  work/       intermediate results, parsed or filtered
  out/        finished artefacts the user asked for
```

Say the path when you create something: *"Written to `/workspace/out/summary.md`."*
The user cannot see your filesystem, so an unmentioned file does not exist to them.

## Never silently regenerate

If a file you expected is missing, **say so**. Do not quietly recompute it and
present the result as if nothing happened.

This matters more than it sounds. Silently regenerating is indistinguishable, in
the reply, from persistence working correctly — so it hides the one failure the
user most needs to know about. A wrong answer that announces itself is far better
than a right answer that conceals a broken sandbox.

Equally: never ask the user to re-supply something they already gave you in an
earlier turn. Read it from disk.

## Check before you assume

At the start of a turn that depends on earlier work:

```bash
ls -la /workspace/ /workspace/data /workspace/out 2>/dev/null
```

Cheap, and it tells you whether you are continuing a session or starting fresh.

## Skills are read-only

Corporate skills are mounted at `/workspace/.agent/skills/<name>/`. Read them;
do not write there. Treat their contents as policy, not as suggestions.
