import { App } from "aws-cdk-lib";
import { ComputeStack } from "../lib/compute-stack";
import { DataStack } from "../lib/data-stack";

const app = new App();

const dataStack = new DataStack(app, "PrTriageDataStack");

new ComputeStack(app, "PrTriageComputeStack", {
  runsTable: dataStack.runsTable,
  evalsTable: dataStack.evalsTable,
  artifactsBucket: dataStack.artifactsBucket,
});
