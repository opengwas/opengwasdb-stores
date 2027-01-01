- **A new Store Release can be registered from its generated candidate record.**
  `generate-candidate` writes a Validation Record whose status is `passed`
  before any Store exists. `register` read it as a published release and refused
  the first build as one the Store had "already served". A record with exactly
  the shape the generator emits, every Store measurement null, now counts as
  having served nothing. Ids that the live Store, an archive or any other
  passing record claims are still refused.
