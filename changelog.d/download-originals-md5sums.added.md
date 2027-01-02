- **`download_originals --md5sums DIR` reads EBI's checksum lists from a local copy of its
  directory tree.** One `rsync --files-from` copies 3,283 of them in 14 seconds, where asking
  for each over HTTPS takes hours.
