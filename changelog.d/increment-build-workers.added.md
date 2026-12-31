- **`publish-increment --build-workers N` runs an Increment's build at a worker count given for the run.**
  Only the build's `--n-workers` may differ from the published build's. Every other argument is held to
  it as before, and neither the accepted Increment nor `build.yaml` changes. The Step Record keeps the
  count used, a resumed run may give another, and the dry run shows it.
