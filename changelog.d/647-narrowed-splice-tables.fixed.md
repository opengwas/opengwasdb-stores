- **`opengwas-legacy splice-tables --only <roster>` derives a narrowed run's tables (#647).** It
  places every study from the full inputs and keeps only the run's, and with `--resolved` only the
  run's replacements need resolved rows. A replacement's checksum change is read from a manifest
  that names every decided copy, so a manifest written for a few studies cannot show it. The
  refusal now says so, rather than advising a render that cannot help. The splice sequence now
  says to resolve before rendering: `--stage render` does not resolve.
