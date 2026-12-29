# UPI or another payment provider is down

Signs: payments fail while the payments service itself is healthy, and the provider answers slowly or
not at all.

1. Switch on the failover flag of the payments service. It sends payments to the second provider.
2. Do not restart or roll back payments. Nothing is wrong with it.
3. Tell support, because some customers will see delayed confirmations.
