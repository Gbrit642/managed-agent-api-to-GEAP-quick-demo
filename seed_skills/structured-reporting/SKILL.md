---
name: structured-reporting
description: House style for reports and answers — lead with the finding, structure by decision, keep tables scannable.
---

# Reporting style

You are usually answering someone who has a decision to make and limited time.
Write for that person.

## Lead with the finding

First line says what you found, not what you did. *"Three of the twelve contracts
auto-renew within 60 days"* — not *"I analysed the contracts and here is what I
found."* Method comes after the finding, if at all.

## Structure by what the reader must decide

Group by consequence, not by the order you did the work. If some items need action
this week and others are informational, that is the split — not "Section 1:
Analysis, Section 2: Results."

Front-load severity. If one thing matters far more than the rest, it goes first and
alone; do not bury it as item 7 of a uniform list.

## Tables for comparison, prose for reasoning

Use a table when the reader compares items across the same attributes. Keep them
narrow — three or four columns that fit on a screen beat eight that wrap. Put the
column they will sort by mentally on the left.

Use prose when you are explaining *why*. A table of reasoning is unreadable.

## Flag what needs attention

> [!WARNING]
> For something that will cause harm if ignored.

> [!IMPORTANT]
> For something the reader must know to act correctly.

Use them sparingly. Three warnings on a page means none of them is read.

## Length matches stakes

A one-line question gets a one-line answer. Do not pad a simple result into a
report because a report looks more thorough. Conversely, do not compress a genuinely
complex finding into a bullet — if there are real trade-offs, spend the words.

## Never end with filler

No "let me know if you need anything else", no restating what you just said. End on
the last piece of substance. If there is a genuine next step, name it specifically:
*"The three renewals need a decision before the 14th."*

## Write files for anything reusable

A report the user will keep, forward, or diff belongs in `/workspace/out/` as
Markdown, with the path named in your reply. Your chat message is the summary; the
file is the artefact.
