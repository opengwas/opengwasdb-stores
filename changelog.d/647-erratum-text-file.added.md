- **`generate-candidate` and `emit` read the Release Erratum's text from a file:
  `--erratum-text-file <path>` (#647).** `pixi run` re-quotes its arguments and refuses an
  apostrophe ("Expected closing single quote"), and a real erratum is long, with several
  paragraphs and apostrophes. The splice sequence now uses it, gives the Resolution root as
  `/data/opengwasdb/work/resolution`, shows `--stage resolve`, `verify` and `render`, and says
  to leave out an empty `--readmissions` table or a `--collection-config` the roster takes no
  study from.
