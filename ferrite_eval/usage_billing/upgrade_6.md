In this part:

- A subscription from before is `active`; its five new members are `null`. It can be
  cancelled, paused and resumed like any other. If its current period is ended
  early, `unused_credit` is worked out from the end that the period had.
- Drafts from before can still get lines, and are finalised at their time. Open
  invoices, credit notes and what customers owe are as they were; invoices and
  credit notes are numbered on.
- Changes, meters, events and the usage of all periods are there. An event from
  before is a duplicate if it is sent again. Usage and changes from both versions in
  one period count together.
