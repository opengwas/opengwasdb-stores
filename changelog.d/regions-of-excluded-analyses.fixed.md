- **A region-filtered candidate no longer carries the regions of an Analysis it excludes.**
  `build-ragged-ssf` refuses a regions table that names an Analysis it is not given, so such a
  release could not be built. No committed bundle had one.
