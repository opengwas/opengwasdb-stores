- **`publish-increment` refuses, before it builds, what the splice and completion would
  refuse later (#647).** The dry run, and every run before its first step, runs the
  engine's own `splice-release --plan` on the Increment's drops from the published
  Store. It also holds a CPRA Increment's completion panel, ancestry and settings to the
  parent's completion. OGS-00011's rehearsal met the splice's refusal of a Y/MT LD Store
  map after 2 h 34 min; now it is met in about half a minute. `stores/OGS-00011/build.yaml`
  declares Y and MT LD Stores for AFR, EAS and EUR, as its published Clumps record holds.
