- **`publish-increment` checks every source file before it builds (#647).** Each
  file an Increment builds from must still have the sha256 its accepted row
  names. Only replacements were checked before, so an added study's file remade
  after acceptance would have been built under the old checksum.
