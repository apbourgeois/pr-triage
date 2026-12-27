import * as fs from "node:fs";
import * as path from "node:path";
import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { describe, expect, it } from "vitest";
import { ComputeStack, SSM_PARAM_NAMES } from "../lib/compute-stack";
import { DataStack } from "../lib/data-stack";

interface PolicyStatement {
  Action?: string | string[];
  Effect?: string;
  Resource?: unknown;
}

interface IamPolicyResource {
  Type: string;
  Properties: {
    PolicyDocument: {
      Statement: PolicyStatement[];
    };
    Roles?: Array<{ Ref?: string }>;
  };
}

function asStringArray(value: string | string[] | undefined): string[] {
  if (!value) {
    return [];
  }
  return Array.isArray(value) ? value : [value];
}

function getStatementsForRolePrefix(
  templateJson: Record<string, unknown>,
  roleLogicalIdPrefix: string,
): PolicyStatement[] {
  const resources = templateJson["Resources"] as Record<string, IamPolicyResource>;
  const statements: PolicyStatement[] = [];
  for (const res of Object.values(resources)) {
    if (res.Type !== "AWS::IAM::Policy") {
      continue;
    }
    const attachedToRole = (res.Properties.Roles ?? []).some(
      (roleRef) => typeof roleRef.Ref === "string" && roleRef.Ref.startsWith(roleLogicalIdPrefix),
    );
    if (attachedToRole) {
      statements.push(...res.Properties.PolicyDocument.Statement);
    }
  }
  return statements;
}

describe("ComputeStack", () => {
  const app = new App();
  const dataStack = new DataStack(app, "TestDataStack");
  const computeStack = new ComputeStack(app, "TestComputeStack", {
    runsTable: dataStack.runsTable,
    evalsTable: dataStack.evalsTable,
    artifactsBucket: dataStack.artifactsBucket,
    repoRoot: path.resolve(__dirname, "../.."),
  });
  const template = Template.fromStack(computeStack);
  const templateJson = template.toJSON() as Record<string, unknown>;

  it("configures SQS queue with >= 6x worker visibility timeout and DLQ redrive maxReceiveCount 3", () => {
    template.resourceCountIs("AWS::SQS::Queue", 2);

    template.hasResourceProperties("AWS::SQS::Queue", {
      MessageRetentionPeriod: 1209600,
    });

    template.hasResourceProperties("AWS::SQS::Queue", {
      VisibilityTimeout: 360,
      RedrivePolicy: {
        deadLetterTargetArn: {
          "Fn::GetAtt": [Match.stringLikeRegexp("^TriageDlq"), "Arn"],
        },
        maxReceiveCount: 3,
      },
    });
  });

  it("creates three Python 3.12 Lambdas with no VPC and matching worker.<module>.handler namespace", () => {
    template.resourceCountIs("AWS::Lambda::Function", 3);

    template.hasResourceProperties("AWS::Lambda::Function", {
      Runtime: "python3.12",
      Architectures: ["x86_64"],
      Handler: "worker.ingest.handler",
      Timeout: 10,
      MemorySize: 256,
      Environment: {
        Variables: Match.objectLike({
          WEBHOOK_SECRET_PARAM: SSM_PARAM_NAMES.githubWebhookSecret,
        }),
      },
    });

    template.hasResourceProperties("AWS::Lambda::Function", {
      Runtime: "python3.12",
      Architectures: ["x86_64"],
      Handler: "worker.analysis_worker.handler",
      Timeout: 60,
      MemorySize: 512,
      Environment: {
        Variables: Match.objectLike({
          RUNS_TABLE_NAME: Match.anyValue(),
          LLM_API_KEY_PARAM: SSM_PARAM_NAMES.llmApiKey,
          GITHUB_TOKEN_PARAM: SSM_PARAM_NAMES.githubToken,
          PROMPT_VERSION: "v1",
          MODEL_ID: "gemini-helium",
          THINKING_LEVEL: "low",
        }),
      },
    });

    template.hasResourceProperties("AWS::Lambda::Function", {
      Runtime: "python3.12",
      Architectures: ["x86_64"],
      Handler: "worker.read_api.handler",
      Timeout: 15,
      MemorySize: 256,
      Environment: {
        Variables: Match.objectLike({
          RUNS_TABLE_NAME: Match.anyValue(),
          EVALS_TABLE_NAME: Match.anyValue(),
          DLQ_URL: Match.anyValue(),
        }),
      },
    });

    const resources = templateJson["Resources"] as Record<
      string,
      { Type: string; Properties: Record<string, unknown> }
    >;
    const lambdaFns = Object.values(resources).filter((r) => r.Type === "AWS::Lambda::Function");
    for (const fn of lambdaFns) {
      expect(fn.Properties["VpcConfig"]).toBeUndefined();
      expect(fn.Properties["LoggingConfig"]).toBeDefined();
    }
  });

  it("defines explicit CloudWatch LogGroups with 2-week retention and Destroy policy for all Lambdas", () => {
    template.resourceCountIs("AWS::Logs::LogGroup", 3);

    const resources = templateJson["Resources"] as Record<
      string,
      {
        Type: string;
        DeletionPolicy?: string;
        UpdateReplacePolicy?: string;
        Properties: { RetentionInDays?: number };
      }
    >;
    const logGroups = Object.values(resources).filter((r) => r.Type === "AWS::Logs::LogGroup");
    expect(logGroups).toHaveLength(3);
    for (const lg of logGroups) {
      expect(lg.Properties.RetentionInDays).toBe(14);
      expect(lg.DeletionPolicy).toBe("Delete");
      expect(lg.UpdateReplacePolicy).toBe("Delete");
    }
  });

  it("connects analysis_worker to SQS with batchSize 1, maxConcurrency 5, and ReportBatchItemFailures", () => {
    template.resourceCountIs("AWS::Lambda::EventSourceMapping", 1);
    template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
      BatchSize: 1,
      ScalingConfig: {
        MaximumConcurrency: 5,
      },
      FunctionResponseTypes: ["ReportBatchItemFailures"],
      EventSourceArn: {
        "Fn::GetAtt": [Match.stringLikeRegexp("^TriageQueue"), "Arn"],
      },
    });
  });

  it("wires all four HTTP API v2 routes", () => {
    template.resourceCountIs("AWS::ApiGatewayV2::Api", 1);
    template.resourceCountIs("AWS::ApiGatewayV2::Route", 4);

    for (const routeKey of [
      "POST /webhooks/github",
      "GET /api/runs",
      "GET /api/runs/{run_id}",
      "GET /api/evals",
    ]) {
      template.hasResourceProperties("AWS::ApiGatewayV2::Route", {
        RouteKey: routeKey,
      });
    }
  });

  it("enforces no wildcard IAM actions or bare wildcard resources while allowing scoped paths", () => {
    const resources = templateJson["Resources"] as Record<string, IamPolicyResource>;
    const policies = Object.values(resources).filter((r) => r.Type === "AWS::IAM::Policy");
    expect(policies.length).toBeGreaterThanOrEqual(3);

    for (const policy of policies) {
      for (const stmt of policy.Properties.PolicyDocument.Statement) {
        const actions = asStringArray(stmt.Action);
        for (const action of actions) {
          expect(action).not.toBe("*");
          expect(action.endsWith(":*")).toBe(false);
        }

        const resourceList = Array.isArray(stmt.Resource) ? stmt.Resource : [stmt.Resource];
        for (const resource of resourceList) {
          expect(resource).not.toBe("*");
        }
      }
    }
  });

  it("enforces least-privilege IAM boundaries per Lambda role", () => {
    const ingestStatements = getStatementsForRolePrefix(templateJson, "IngestLambdaServiceRole");
    const ingestActions = ingestStatements.flatMap((s) => asStringArray(s.Action));
    expect(ingestActions).toContain("sqs:SendMessage");
    expect(ingestActions).toContain("ssm:GetParameter");
    expect(ingestActions.some((a) => a.startsWith("dynamodb:"))).toBe(false);
    expect(ingestActions.some((a) => a.startsWith("s3:"))).toBe(false);
    expect(JSON.stringify(ingestStatements)).toContain("parameter/pr-triage/github-webhook-secret");
    expect(JSON.stringify(ingestStatements)).not.toContain("parameter/pr-triage/llm-api-key");
    expect(JSON.stringify(ingestStatements)).not.toContain("parameter/pr-triage/github-token");

    const workerStatements = getStatementsForRolePrefix(
      templateJson,
      "AnalysisWorkerLambdaServiceRole",
    );
    const workerActions = workerStatements.flatMap((s) => asStringArray(s.Action));
    expect(workerActions).toContain("dynamodb:PutItem");
    expect(workerActions).toContain("s3:PutObject");
    expect(workerActions).toContain("sqs:ReceiveMessage");
    expect(workerActions).toContain("ssm:GetParameter");
    const workerJson = JSON.stringify(workerStatements);
    expect(workerJson).toContain("PrTriageRunsTable");
    expect(workerJson).not.toContain("PrTriageEvalsTable");
    expect(workerJson).toContain("/traces/*");
    expect(workerJson).toContain("parameter/pr-triage/llm-api-key");
    expect(workerJson).toContain("parameter/pr-triage/github-token");
    expect(workerJson).not.toContain("parameter/pr-triage/github-webhook-secret");

    const readApiStatements = getStatementsForRolePrefix(templateJson, "ReadApiLambdaServiceRole");
    const readApiActions = readApiStatements.flatMap((s) => asStringArray(s.Action));
    const readApiJson = JSON.stringify(readApiStatements);
    expect(readApiJson).toContain("PrTriageRunsTable");
    expect(readApiJson).toContain("PrTriageEvalsTable");
    expect(readApiActions).toContain("dynamodb:Query");
    expect(readApiActions).toContain("s3:GetObject*");
    expect(readApiActions).toContain("sqs:GetQueueAttributes");
    expect(readApiActions).not.toContain("dynamodb:PutItem");
    expect(readApiActions).not.toContain("dynamodb:UpdateItem");
    expect(readApiActions).not.toContain("dynamodb:DeleteItem");
    expect(readApiActions).not.toContain("s3:PutObject");
    expect(readApiActions).not.toContain("s3:DeleteObject*");
    expect(readApiActions.some((a) => a.startsWith("ssm:"))).toBe(false);
  });

  it("bundles prompts/v1 templates alongside worker/ in the staged Lambda asset", () => {
    const synthApp = new App();
    const synthData = new DataStack(synthApp, "BundleDataStack");
    new ComputeStack(synthApp, "BundleComputeStack", {
      runsTable: synthData.runsTable,
      evalsTable: synthData.evalsTable,
      artifactsBucket: synthData.artifactsBucket,
      repoRoot: path.resolve(__dirname, "../.."),
    });
    const assembly = synthApp.synth();
    const assetDirs = fs
      .readdirSync(assembly.directory, { withFileTypes: true })
      .filter((entry) => entry.isDirectory() && entry.name.startsWith("asset."))
      .map((entry) => path.join(assembly.directory, entry.name));

    const workerAssetDir = assetDirs.find((dir) =>
      fs.existsSync(path.join(dir, "worker", "analysis_worker.py")),
    );
    expect(workerAssetDir).toBeDefined();
    expect(fs.existsSync(path.join(workerAssetDir!, "prompts", "v1", "system.txt"))).toBe(true);
    expect(fs.existsSync(path.join(workerAssetDir!, "prompts", "v1", "user.txt"))).toBe(true);
    expect(fs.existsSync(path.join(workerAssetDir!, "worker", "tests"))).toBe(false);
  });
});
