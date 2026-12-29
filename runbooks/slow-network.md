# Slow only between two services

Signs: a caller sees one of its calls take much longer than the called service says it spent. Both
services look healthy on their own.

This is the network, not either service: a node, a policy or a proxy between them. No rollback,
restart or scaling fixes it. Escalate to the platform team with the two service names.
