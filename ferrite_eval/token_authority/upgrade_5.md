In this part:

- Access tokens from before do not name their key. They are checked against `k1`
  and end with it, like all its tokens. Until `k1` is retired they stay valid.
- A repeated request from before returns the access token it returned at first,
  so without a `kid` in its header.
- Revocations stay in force, whichever key signs now.

