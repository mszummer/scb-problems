In this part:

- The `event_types` of an endpoint from before are patterns without wildcards,
  and its `filter` is `null`. It can be given both. That counts for later events
  only: deliveries that wait are not taken back.
- Secrets and retry rules stay in force. A retry from before falls due when it
  was to fall due.
