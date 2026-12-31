- **`publish-increment` accepts an Increment that brings a bundle's first
  sidecars (#647).** Its check wrote them into a folder that did not exist, so it
  refused OGS-00009's first Increment before anything was built.
