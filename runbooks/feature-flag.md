# A feature flag made things worse

Signs: behaviour changed without a deploy, and the change list shows a flag that was flipped.

1. Turn the flag back, if its owners marked it as safe to flip during an incident.
2. If it is not marked, ask the owners. Some flags guard data formats, and going back corrupts data.
