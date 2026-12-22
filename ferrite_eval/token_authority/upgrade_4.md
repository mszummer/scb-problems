In this part:

- Access tokens, refresh tokens and API keys from before can be introspected, and
  the tokens can be revoked in each of the four ways.
- A revocation by subject or client also covers what earlier versions have issued,
  for it was issued before the revocation.
- A family that was revoked before keeps its `revoked_at`.

