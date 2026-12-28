Running `publish-increment` again after an interrupted stage now carries on from where the stage stopped, instead of refusing the checkpoint the stage left:

- A build or completion resumes its checkpoint with the engine's own resume command when its start record matches.
- A finished step whose record was never written is recorded, not run again.
- A step already recorded as successful is reused.

When the checkpoint is another run's, is damaged, or cannot be resumed (a build killed outright), the command says so and names `--start-afresh`. That flag sets the attempt aside, keeping everything, and builds again. Nothing is deleted.

Publication accepts a step run by the plan's own resume command, and nothing else. A splice killed after committing its output and before its record is set aside and spliced again, and one killed after its record is reused with its plan record, both decided before the splice is planned again, keeping the build and completion. A stage killed between the two derived manifest files refuses, and `--start-afresh` moves both aside.
