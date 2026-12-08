# Run: Relay Two

## How the feature was planned

The OS planner wrote a plan for the feature and a short spec to go with it.
The plan was then reviewed on the OS before anything left it.
Once approved, the plan went to the cluster as one order of kind feature, carrying the policy bundle of the OS.
During the run, the manager of the feature on the OS answered the questions of the cluster first.

## How the cluster built it

The lead of the cluster split the order into tasks and briefed one worker per task.
Each worker delivered its task as an internal pull request into the cluster branch.
The final pull request to main was then reviewed by the validation panel of the OS.
Once that review passed, the pull request was merged by the OS.
